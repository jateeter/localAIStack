"""Run a compiled LangGraph from a route (localAIStack#173).

Two things every route did wrong, in one place:

- The graphs are synchronous (Ollama and Qdrant calls), and the routes are
  ``async def``. ``graph.invoke`` on the event loop blocked it for the whole run:
  /health and every other route hung, and the healthcheck marked the container
  unhealthy. The run goes to the thread pool.
- ``settings.graph_recursion_limit`` (25) was never passed, so a graph that
  looped ran to LangGraph's own default, 10007 supersteps. With the RAG graph's
  documents doubling each cycle, that was an OOM-killed worker, not an error.
"""

from __future__ import annotations

from typing import Any

from starlette.concurrency import run_in_threadpool

from config import get_settings


def graph_config() -> dict[str, Any]:
    return {"recursion_limit": get_settings().graph_recursion_limit}


async def run_graph(graph: Any, state: dict[str, Any]) -> dict[str, Any]:
    return await run_in_threadpool(graph.invoke, state, graph_config())
