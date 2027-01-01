"""Slow cold health reads must not stall the async API event loop."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

from core import reality_bridge
from routers import chat as route


@pytest.mark.parametrize("stream", [False, True])
def test_cold_health_read_runs_off_loop_and_loop_remains_responsive(monkeypatch, stream):
    started = threading.Event()
    release = threading.Event()
    loop_thread = threading.get_ident()

    def health_read():
        started.set()
        assert threading.get_ident() != loop_thread, "blocking health read ran on event loop"
        assert release.wait(3), "event loop failed to release the health read"
        return "watch"

    class Model:
        def invoke(self, messages):
            assert "Health context:" in messages[0].content
            return SimpleNamespace(content="ok")

        async def astream(self, messages):
            assert "Health context:" in messages[0].content
            yield SimpleNamespace(content="ok")

    monkeypatch.setattr(reality_bridge, "current_health_state", health_read)
    monkeypatch.setattr(route, "ChatOllama", lambda **kwargs: Model())
    monkeypatch.setattr(route.llm_drift, "observe", lambda *args: None)
    monkeypatch.setattr(
        route,
        "get_settings",
        lambda: SimpleNamespace(
            llm_model="fixture", ollama_base_url="https://fixture", health_context_enabled=False
        ),
    )
    monkeypatch.setattr(route.lane_tls, "ollama_client_kwargs", lambda: {})

    async def run():
        request = route.ChatRequest(
            messages=[route.Message(role="user", content="hi")], health_context=True, stream=stream
        )
        task = asyncio.create_task(route.chat(request, x_health_context=None))
        try:
            assert await asyncio.wait_for(asyncio.to_thread(started.wait, 2), timeout=2.5)
            # This callback must execute while the health read is still blocked.
            assert not task.done()
            await asyncio.sleep(0)
        finally:
            release.set()
        response = await asyncio.wait_for(task, timeout=2)
        if stream:
            chunks = [chunk async for chunk in response.body_iterator]
            assert chunks == ["ok"]
        else:
            assert response["content"] == "ok"

    asyncio.run(run())
