"""What the RAG collections hold, by source: list, remove, inspect (Manager#298).

The Manager's localAI panel reads and manages the two collections the graphs
answer from, ``localai_docs`` and ``health_docs``, through the routes in
``routers/rag.py``. This module does the work against a Qdrant client, so the
tests run it on Qdrant's in-memory client.

A *source* is ``metadata.source``, the name ingest gives every chunk of one
document (a file name, or the ``source`` of ``/rag/ingest/text``). Each source
is reported with:

- its chunk count;
- ``seed``: whether its chunks are the default corpus's
  (``core.rag_seed.seed_owned``, the same test the startup reconcile uses);
- ``ingestedAt``: the earliest ``metadata.ingested_at`` of its chunks, which
  ``/rag/ingest/*`` records from this change on (absent for older points and
  for the seed).

Removing a source deletes every chunk carrying it. A default-corpus source
comes back at the next start while ``RAG_SEED_ON_STARTUP`` is on and its file
is in the corpus directory; the result says so (``returnsOnRestart``).

``inspect`` is a read: the top-k chunks with their relevance scores, the
search ``graphs.rag_graph.retrieve`` runs, without its threshold, re-rank or
retrieval signal, so looking at the index never writes the perceptual space.
"""

from __future__ import annotations

import datetime
from typing import Any

from core.rag_seed import seed_owned


def collections() -> list[str]:
    """The logical collections the panel may address, in the graphs' order."""
    from config import get_settings

    s = get_settings()
    return [s.collection_name, s.health_collection_name]


def check_collection(name: str | None) -> str:
    """``name``, or the default collection; ValueError for any other."""
    known = collections()
    name = name or known[0]
    if name not in known:
        raise ValueError(f"unknown collection {name!r}: one of {known}")
    return name


def now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scroll(client, collection: str, flt=None):
    offset = None
    while True:
        points, offset = client.scroll(
            collection,
            scroll_filter=flt,
            with_payload=True,
            with_vectors=False,
            limit=256,
            offset=offset,
        )
        yield from points
        if offset is None:
            return


def _source_filter(source: str):
    from qdrant_client.models import FieldCondition, Filter, MatchValue

    return Filter(must=[FieldCondition(key="metadata.source", match=MatchValue(value=source))])


def list_sources(client, collection: str) -> dict[str, Any]:
    """Every source in ``collection`` with its chunk count, seed flag and ingest time."""
    by_source: dict[str, dict[str, Any]] = {}
    total = 0
    for p in _scroll(client, collection):
        total += 1
        meta = (p.payload or {}).get("metadata") or {}
        src = str(meta.get("source") or "unknown")
        row = by_source.setdefault(
            src, {"source": src, "chunks": 0, "seedChunks": 0, "ingestedAt": None}
        )
        row["chunks"] += 1
        # The seed tag, or the loader's fingerprint on an untagged pre-tag copy
        # (seed_owned, with the chunk's own source standing in for the seed's).
        if seed_owned(meta, [src]):
            row["seedChunks"] += 1
        at = meta.get("ingested_at")
        if at and (row["ingestedAt"] is None or str(at) < row["ingestedAt"]):
            row["ingestedAt"] = str(at)
    rows = []
    for row in sorted(by_source.values(), key=lambda r: r["source"]):
        seed, n = row.pop("seedChunks"), row["chunks"]
        row["seed"] = seed == n
        if 0 < seed < n:  # some chunks the seed's, some ingested by hand under the same name
            row["seed"] = "mixed"
        rows.append(row)
    return {"collection": collection, "points": total, "sources": rows}


def delete_source(client, collection: str, source: str, seed_on_startup: bool) -> dict[str, Any]:
    """Delete every chunk of ``source``. Returns what went and whether it returns."""
    from qdrant_client.models import PointIdsList

    ids, seed = [], False
    for p in _scroll(client, collection, _source_filter(source)):
        ids.append(p.id)
        meta = (p.payload or {}).get("metadata") or {}
        seed = seed or seed_owned(meta, [source])
    if ids:
        client.delete(collection, points_selector=PointIdsList(points=ids))
    return {
        "collection": collection,
        "source": source,
        "deleted": len(ids),
        "seed": seed,
        "returnsOnRestart": bool(seed and seed_on_startup),
    }


def inspect(store, question: str, k: int) -> list[dict[str, Any]]:
    """The top ``k`` chunks for ``question`` with relevance scores; writes nothing."""
    out = []
    for doc, score in store.similarity_search_with_relevance_scores(question, k=k):
        meta = dict(doc.metadata or {})
        out.append(
            {
                "source": meta.get("source", "unknown"),
                "score": round(float(score), 6),
                "seed": seed_owned(meta, [str(meta.get("source", ""))]),
                "text": doc.page_content,
                "metadata": {
                    k_: v for k_, v in meta.items() if k_ not in ("_id", "_collection_name")
                },
            }
        )
    return out
