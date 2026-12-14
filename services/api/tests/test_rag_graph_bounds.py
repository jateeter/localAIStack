"""The RAG graph stays bounded with no engine to route it (localAIStack#173).

With the bridge degraded, push_grading_signal answers "rewrite" every time. The
documents list used operator.add, so each grade appended its kept subset of
everything before and each retrieve appended again: one /rag/query held a core
at 100% and grew the API from 0.4 to 3.0 GiB in four minutes, until the worker
was OOM-killed. These run the real graph with the store, the LLM and the bridge
stubbed.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("langgraph")

from langchain_core.documents import Document  # noqa: E402

from core.graph_run import graph_config, run_graph  # noqa: E402
from graphs import rag_graph  # noqa: E402


class _Store:
    def __init__(self, n):
        self.n = n
        self.calls = 0

    def similarity_search_with_relevance_scores(self, question, k, score_threshold):
        self.calls += 1
        return [
            (Document(page_content=f"long enough document number {i} " * 3), 0.9)
            for i in range(self.n)
        ]


class _Reply:
    def __init__(self, content):
        self.content = content


class _LLM:
    def __init__(self, *a, **kw):
        pass

    def invoke(self, messages):
        return _Reply("rephrased question")


@pytest.fixture
def degraded(monkeypatch):
    """No engine routes the graph: the bridge falls back to "rewrite"."""
    store = _Store(4)
    monkeypatch.setattr(rag_graph, "get_vector_store", lambda: store)
    monkeypatch.setattr(rag_graph, "ChatOllama", _LLM)
    from core import health_rerank, reality_bridge

    monkeypatch.setattr(health_rerank, "health_focus", lambda: ())
    monkeypatch.setattr(health_rerank, "rerank", lambda docs, *a: docs)
    monkeypatch.setattr(reality_bridge, "push_retrieval_signal", lambda **kw: None)
    seen = []

    def grading(**kw):
        seen.append(kw)
        return "rewrite"

    monkeypatch.setattr(reality_bridge, "push_grading_signal", grading)
    return store, seen


def test_ends_after_the_rewrite_bound_without_an_engine(degraded):
    store, seen = degraded
    result = rag_graph.build_rag_graph().invoke(
        {"question": "q", "documents": [], "rewrite_count": 0}, graph_config()
    )
    limit = rag_graph.get_settings().rag_max_rewrites
    assert result["rewrite_count"] == limit
    assert store.calls == limit + 1  # the first retrieve and one per rewrite
    assert result["generation"] == "rephrased question"


def test_documents_never_accumulate(degraded):
    _, seen = degraded
    result = rag_graph.build_rag_graph().invoke(
        {"question": "q", "documents": [], "rewrite_count": 0}, graph_config()
    )
    # Every grade sees one retrieval's documents, never the sum of all before.
    assert [s["retrieved_count"] for s in seen] == [4] * len(seen)
    assert len(result["documents"]) == 4


def test_an_engine_decision_still_wins(degraded, monkeypatch):
    from core import reality_bridge

    monkeypatch.setattr(reality_bridge, "push_grading_signal", lambda **kw: "generate")
    result = rag_graph.build_rag_graph().invoke(
        {"question": "q", "documents": [], "rewrite_count": 0}, graph_config()
    )
    assert result["rewrite_count"] == 0


def test_query_does_not_block_the_event_loop(degraded, monkeypatch):
    """/rag/query runs the graph in a thread: another coroutine runs meanwhile."""
    import threading

    from routers import rag

    gate = threading.Event()

    class _Graph:
        def invoke(self, state, config=None):
            assert config == graph_config()
            assert gate.wait(5), "the event loop was blocked while the graph ran"
            return {"documents": [], "generation": "ok", "rewrite_count": 0}

    monkeypatch.setattr(rag, "get_rag_graph", lambda: _Graph())
    monkeypatch.setattr(rag.llm_drift, "observe", lambda *a, **kw: None)

    async def main():
        task = asyncio.create_task(rag.query(rag.QueryRequest(question="q")))
        await asyncio.sleep(0.05)
        gate.set()  # only reachable if query() yielded the loop
        return await task

    assert asyncio.run(main()).answer == "ok"


def test_run_graph_applies_the_configured_recursion_limit():
    """graph_recursion_limit (25) was never passed: LangGraph ran to 10007."""
    from typing import TypedDict

    from langgraph.errors import GraphRecursionError
    from langgraph.graph import StateGraph

    class S(TypedDict):
        n: int

    g = StateGraph(S)
    g.add_node("spin", lambda s: {"n": s["n"] + 1})
    g.set_entry_point("spin")
    g.add_edge("spin", "spin")
    graph = g.compile()
    with pytest.raises(GraphRecursionError):
        asyncio.run(run_graph(graph, {"n": 0}))
    assert graph_config()["recursion_limit"] == rag_graph.get_settings().graph_recursion_limit == 25
