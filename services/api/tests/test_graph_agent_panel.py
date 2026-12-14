"""/graph/agent reports each tool call; /graph/agent/tools lists them (Manager#298)."""

from __future__ import annotations

import pytest

pytest.importorskip("langchain_core")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage  # noqa: E402

from routers import graph  # noqa: E402


def _turn():
    return [
        HumanMessage(content="how is my sleep?"),
        AIMessage(
            content="",
            tool_calls=[
                {"name": "health_search", "args": {"query": "sleep"}, "id": "c1"},
                {"name": "list_collections", "args": {}, "id": "c2"},
            ],
        ),
        ToolMessage(content="Sleep is restorative." * 200, tool_call_id="c1"),
        ToolMessage(content='["health_docs"]', tool_call_id="c2"),
        AIMessage(content="Your sleep looks fine."),
    ]


def test_tool_calls_are_joined_to_their_results_in_order():
    calls = graph.tool_calls_of(_turn())
    assert [(c.name, c.args) for c in calls] == [
        ("health_search", {"query": "sleep"}),
        ("list_collections", {}),
    ]
    assert len(calls[0].result) == graph.TOOL_RESULT_CHARS
    assert calls[1].result == '["health_docs"]'


def test_agent_route_reports_the_calls(monkeypatch):
    class _Graph:
        def invoke(self, state, config=None):
            return {"messages": _turn()}

    monkeypatch.setattr(graph, "get_agent_graph", lambda: _Graph())
    app = FastAPI()
    app.include_router(graph.router)
    r = TestClient(app).post(
        "/graph/agent", json={"messages": [{"role": "user", "content": "how is my sleep?"}]}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["answer"] == "Your sleep looks fine."
    assert body["tool_calls_made"] == 2
    assert [c["name"] for c in body["tool_calls"]] == ["health_search", "list_collections"]


def test_tools_route_lists_the_agent_tools_and_model():
    app = FastAPI()
    app.include_router(graph.router)
    body = TestClient(app).get("/graph/agent/tools").json()
    assert [t["name"] for t in body["tools"]] == ["rag_search", "health_search", "list_collections"]
    assert all(t["description"] for t in body["tools"])
    assert body["model"]
