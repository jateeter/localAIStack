"""Unit tests for localAIStack ACS Wrapped MCP (localAIStack#197)."""

from __future__ import annotations

import asyncio

import pytest

from core.acs_mcp_wrapper import (
    WRAPPED_MCP_METHODS,
    AcsMcpPolicy,
    AcsMcpWrapper,
    jcs_dumps,
)


def test_jcs_determinism() -> None:
    a = {"b": 1, "a": -0.0, "c": {"z": True, "y": None}}
    b = {"c": {"y": None, "z": True}, "a": 0.0, "b": 1}
    assert jcs_dumps(a) == '{"a":0,"b":1,"c":{"z":true}}'
    assert jcs_dumps(a) == jcs_dumps(b)


def test_wraps_all_mcp_surfaces_and_audits_chain() -> None:
    calls: list[str] = []
    handlers = {
        method: (lambda m: lambda _p: calls.append(m) or {"handled": m})(method)
        for method in WRAPPED_MCP_METHODS
    }
    wrapper = AcsMcpWrapper(handlers=handlers)

    async def _run() -> None:
        for idx, method in enumerate(sorted(WRAPPED_MCP_METHODS), start=1):
            params: dict[str, object] = {}
            if method == "protocols/MCP/tools/call":
                params = {"name": "localai.search", "arguments": {"q": "health"}}
            elif method == "protocols/MCP/resources/read":
                params = {"uri": "localai://corpus/doc-1"}
            elif method == "protocols/MCP/prompts/get":
                params = {"name": "summarize"}

            res = await wrapper.handle_rpc(
                {"jsonrpc": "2.0", "id": idx, "method": method, "params": params},
                caller="agent-alpha",
                session_id="sess-mcp-1",
            )
            assert "result" in res
            assert res["result"]["disposition"] == "allow"
            assert res["result"]["mcp"] == {"handled": method}

    asyncio.run(_run())
    assert sorted(calls) == sorted(WRAPPED_MCP_METHODS)
    assert len(wrapper.audit_chain.entries()) == len(WRAPPED_MCP_METHODS)
    assert wrapper.audit_chain.verify() == []


def test_fail_closed_refusal_never_invokes_downstream_and_detects_tamper() -> None:
    invoked: list[str] = []
    policy = AcsMcpPolicy(
        allowed_tools=frozenset({"safe.read"}),
        denied_resource_prefixes=("secret://",),
    )
    wrapper = AcsMcpWrapper(
        policy=policy,
        handlers={
            "protocols/MCP/tools/call": lambda p: invoked.append(str(p)) or {"ok": True},
            "protocols/MCP/resources/read": lambda p: invoked.append(str(p)) or {"ok": True},
        },
    )

    async def _run() -> None:
        # Missing caller/session -> denied before reaching handler
        unauth = await wrapper.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "protocols/MCP/tools/call",
                "params": {"name": "safe.read"},
            }
        )
        assert unauth["error"]["code"] == -32008
        assert unauth["error"]["data"]["reason_code"] == "missing_caller_identity"

        # Disallowed tool -> denied
        bad_tool = await wrapper.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "protocols/MCP/tools/call",
                "params": {"name": "danger.exec"},
            },
            caller="agent-1",
            session_id="sess-2",
        )
        assert bad_tool["error"]["data"]["reason_code"] == "tool_not_allowlisted"

        # Denied resource prefix -> denied
        bad_res = await wrapper.handle_rpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "protocols/MCP/resources/read",
                "params": {"uri": "secret://keys/master"},
            },
            caller="agent-1",
            session_id="sess-2",
        )
        assert bad_res["error"]["data"]["reason_code"] == "resource_denied_by_policy"

        # Unknown MCP method -> denied
        unknown = await wrapper.handle_rpc(
            {"jsonrpc": "2.0", "id": 4, "method": "protocols/MCP/unknown", "params": {}},
            caller="agent-1",
            session_id="sess-2",
        )
        assert unknown["error"]["data"]["reason_code"] == "unsupported_mcp_method"

    asyncio.run(_run())
    assert invoked == []
    assert len(wrapper.audit_chain.entries()) == 4
    assert wrapper.audit_chain.verify() == []

    # Mutating recorded audit chain triggers verification error
    wrapper.audit_chain._items[1].disposition = "allow"
    errors = wrapper.audit_chain.verify()
    assert any("chain_hash mismatch" in err for err in errors)


def test_guardian_error_fails_closed() -> None:
    called: list[bool] = []

    def broken_guardian(_m: str, _p: dict[str, object], _c: str, _s: str) -> dict[str, object]:
        raise RuntimeError("guardian unreachable")

    wrapper = AcsMcpWrapper(
        guardian_evaluator=broken_guardian,
        handlers={"protocols/MCP/resources/list": lambda _p: called.append(True) or {"items": []}},
    )

    res = asyncio.run(
        wrapper.handle_rpc(
            {"jsonrpc": "2.0", "id": 9, "method": "protocols/MCP/resources/list", "params": {}},
            caller="agent-1",
            session_id="sess-g",
        )
    )
    assert res["error"]["data"]["disposition"] == "deny"
    assert res["error"]["data"]["reason_code"] == "guardian_unavailable"
    assert called == []


def test_router_rpc_and_audit_endpoints() -> None:
    fastapi = pytest.importorskip("fastapi")
    testclient = pytest.importorskip("fastapi.testclient")
    from routers import mcp_proxy

    mcp_proxy.get_mcp_wrapper.cache_clear()
    app = fastapi.FastAPI()
    app.include_router(mcp_proxy.router)
    client = testclient.TestClient(app)

    ok_resp = client.post(
        "/api/mcp/rpc",
        headers={"x-acs-caller": "router-agent", "x-acs-session-id": "sess-http"},
        json={
            "jsonrpc": "2.0",
            "id": 10,
            "method": "protocols/MCP/prompts/list",
            "params": {},
        },
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["result"]["disposition"] == "allow"

    deny_resp = client.post(
        "/api/mcp/rpc",
        json={"jsonrpc": "2.0", "id": 11, "method": "protocols/MCP/resources/list", "params": {}},
    )
    assert deny_resp.status_code == 200
    assert deny_resp.json()["error"]["data"]["disposition"] == "deny"

    audit_resp = client.get("/api/mcp/audit")
    assert audit_resp.status_code == 200
    body = audit_resp.json()
    assert body["count"] == 2
    assert body["verified"] is True
    assert set(body["wrapped_methods"]) == WRAPPED_MCP_METHODS
    mcp_proxy.get_mcp_wrapper.cache_clear()
