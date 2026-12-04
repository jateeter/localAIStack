"""The Manager's localAI panel routes (Manager#298): list, remove, inspect, status.

Qdrant's in-memory client stands in for the server and a deterministic fake
embedder for Ollama, as in test_rag_seed.py. The seed's own chunks come from
core.rag_seed.reconcile, so "default corpus" here is exactly what startup writes.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

import pytest

pytest.importorskip("qdrant_client")
pytest.importorskip("langchain_core")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from qdrant_client import QdrantClient  # noqa: E402
from qdrant_client.models import Distance, PointStruct, VectorParams  # noqa: E402

from core import rag_documents, rag_seed  # noqa: E402
from routers import rag  # noqa: E402

DIM = 16
COLL = "localai_docs"
HEALTH = "health_docs"


@dataclass
class Doc:
    page_content: str
    metadata: dict = field(default_factory=dict)


class FakeEmbedder:
    def embed_documents(self, texts):
        return [self.embed_query(t) for t in texts]

    @staticmethod
    def embed_query(text):
        h = hashlib.sha256(text.encode()).digest()
        return [b / 255.0 for b in h[:DIM]]


def _client():
    c = QdrantClient(":memory:")
    for name in (COLL, HEALTH):
        c.create_collection(name, vectors_config=VectorParams(size=DIM, distance=Distance.COSINE))
    return c


def _seed(client, coll=COLL):
    chunks = [
        Doc(
            "Sleep is restorative.",
            {"source": "health/sleep_quality.md", "category": "sleep quality"},
        ),
        Doc(
            "Deep sleep matters.",
            {"source": "health/sleep_quality.md", "category": "sleep quality"},
        ),
        Doc("HRV reflects recovery.", {"source": "health/hrv.md", "category": "hrv"}),
    ]
    return rag_seed.reconcile(client, coll, chunks, FakeEmbedder())


def _manual(client, source, *texts, coll=COLL, at="2026-12-04T00:00:00Z"):
    pts = [
        PointStruct(
            id=int(hashlib.sha256(f"{source}{i}".encode()).hexdigest()[:12], 16),
            vector=FakeEmbedder.embed_query(t),
            payload={"page_content": t, "metadata": {"source": source, "ingested_at": at}},
        )
        for i, t in enumerate(texts)
    ]
    client.upsert(coll, pts)


def test_list_sources_counts_chunks_and_marks_the_seed():
    c = _client()
    _seed(c)
    _manual(c, "notes.md", "one", "two")
    out = rag_documents.list_sources(c, COLL)
    assert out["points"] == 5
    assert out["sources"] == [
        {"source": "health/hrv.md", "chunks": 1, "ingestedAt": None, "seed": True},
        {"source": "health/sleep_quality.md", "chunks": 2, "ingestedAt": None, "seed": True},
        {"source": "notes.md", "chunks": 2, "ingestedAt": "2026-12-04T00:00:00Z", "seed": False},
    ]


def test_a_hand_ingested_chunk_under_a_seed_name_is_mixed():
    c = _client()
    _seed(c)
    _manual(c, "health/hrv.md", "my own hrv notes")
    row = {r["source"]: r for r in rag_documents.list_sources(c, COLL)["sources"]}["health/hrv.md"]
    assert (row["chunks"], row["seed"]) == (2, "mixed")


def test_delete_removes_every_chunk_of_one_source_only():
    c = _client()
    _seed(c)
    _manual(c, "notes.md", "one", "two")
    res = rag_documents.delete_source(c, COLL, "notes.md", seed_on_startup=True)
    assert res == {
        "collection": COLL,
        "source": "notes.md",
        "deleted": 2,
        "seed": False,
        "returnsOnRestart": False,
    }
    left = [r["source"] for r in rag_documents.list_sources(c, COLL)["sources"]]
    assert left == ["health/hrv.md", "health/sleep_quality.md"]


def test_deleting_a_seed_source_says_it_returns_and_the_seed_restores_it():
    c = _client()
    _seed(c)
    res = rag_documents.delete_source(c, COLL, "health/sleep_quality.md", seed_on_startup=True)
    assert (res["deleted"], res["seed"], res["returnsOnRestart"]) == (2, True, True)
    off = rag_documents.delete_source(c, COLL, "health/hrv.md", seed_on_startup=False)
    assert (off["seed"], off["returnsOnRestart"]) == (True, False)
    # The next start's reconcile puts both back.
    again = _seed(c)
    assert again.added == 3
    assert rag_documents.list_sources(c, COLL)["points"] == 3


class _Store:
    """similarity_search_with_relevance_scores over the in-memory client."""

    def __init__(self, client, coll):
        self.client, self.coll = client, coll

    def similarity_search_with_relevance_scores(self, q, k):
        hits = self.client.query_points(
            self.coll, query=FakeEmbedder.embed_query(q), limit=k
        ).points
        return [(Doc(h.payload["page_content"], h.payload["metadata"]), h.score) for h in hits]


def test_inspect_returns_top_k_with_scores_and_seed_flags():
    c = _client()
    _seed(c)
    _manual(c, "notes.md", "HRV reflects recovery.")  # same text as a seed chunk: score 1.0
    out = rag_documents.inspect(_Store(c, COLL), "HRV reflects recovery.", 2)
    assert len(out) == 2
    assert {o["source"] for o in out} == {"health/hrv.md", "notes.md"}
    assert all(o["score"] == pytest.approx(1.0) for o in out)
    assert {o["source"]: o["seed"] for o in out} == {"health/hrv.md": True, "notes.md": False}


@pytest.fixture
def api(monkeypatch):
    c = _client()
    monkeypatch.setattr(rag, "get_qdrant_client", lambda: c)
    monkeypatch.setattr(rag, "_store_for", lambda coll: _Store(c, coll))
    app = FastAPI()
    app.include_router(rag.router)
    return c, TestClient(app)


def test_routes_list_delete_and_refuse_an_unknown_collection(api):
    c, client = api
    _seed(c, HEALTH)
    _manual(c, "notes.md", "one", coll=HEALTH)
    r = client.get("/rag/documents", params={"collection": HEALTH})
    assert r.status_code == 200
    assert [s["source"] for s in r.json()["sources"]] == [
        "health/hrv.md",
        "health/sleep_quality.md",
        "notes.md",
    ]
    assert client.get("/rag/documents").json()["points"] == 0  # default: localai_docs
    r = client.delete("/rag/documents", params={"collection": HEALTH, "source": "notes.md"})
    assert r.status_code == 200 and r.json()["deleted"] == 1
    assert (
        client.delete(
            "/rag/documents", params={"collection": HEALTH, "source": "notes.md"}
        ).status_code
        == 404
    )
    assert client.get("/rag/documents", params={"collection": "other"}).status_code == 400


def test_inspect_route_writes_no_retrieval_signal(api, monkeypatch):
    c, client = api
    _seed(c)
    from core import reality_bridge

    pushed = []
    monkeypatch.setattr(reality_bridge, "push_retrieval_signal", lambda **kw: pushed.append(kw))
    r = client.post("/rag/inspect", json={"question": "Sleep is restorative.", "k": 1})
    assert r.status_code == 200
    assert r.json()["chunks"][0]["source"] == "health/sleep_quality.md"
    assert pushed == []


def test_status_reports_inventory_and_the_last_seed(api, monkeypatch):
    c, client = api
    from core import collections as coll_mod

    monkeypatch.setattr(coll_mod, "inventory", lambda *a, **k: [{"logical": COLL, "state": "ok"}])
    rag_seed.record([_seed(c)])
    body = client.get("/rag/status").json()
    assert body["collections"] == [{"logical": COLL, "state": "ok"}]
    assert body["seed"]["tag"] == rag_seed.SEED_TAG
    assert body["seed"]["last"]["results"][0]["added"] == 3
    rag_seed.record([], error="qdrant down")
    assert client.get("/rag/status").json()["seed"]["last"]["error"] == "qdrant down"


def test_ingest_text_takes_a_collection_and_stamps_the_time(api, monkeypatch):
    c, client = api
    added = {}

    class _Add:
        def __init__(self, coll):
            self.coll = coll

        def add_documents(self, chunks):
            added[self.coll] = chunks
            return list(range(len(chunks)))

    monkeypatch.setattr(rag, "_store_for", _Add)
    r = client.post(
        "/rag/ingest/text", params={"collection": HEALTH}, json={"text": "hello", "source": "n.md"}
    )
    assert r.status_code == 200 and r.json()["collection"] == HEALTH
    assert added[HEALTH][0].metadata["ingested_at"].endswith("Z")
    assert (
        client.post("/rag/ingest/text", params={"collection": "x"}, json={"text": "h"}).status_code
        == 400
    )
