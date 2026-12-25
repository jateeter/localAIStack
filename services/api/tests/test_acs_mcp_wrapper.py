"""Unit tests for localAIStack ACS Wrapped MCP (localAIStack#197)."""

from __future__ import annotations

import asyncio
import json
import shutil
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from core import lane_tls
from core.acs_mcp_wrapper import (
    WRAPPED_MCP_METHODS,
    AcsMcpPolicy,
    AcsMcpWrapper,
    derive_acs_session_key,
    jcs_dumps,
    sign_acs_envelope,
)


def _allow_guardian(_m: str, _p: dict[str, Any], _c: str, _s: str) -> dict[str, Any]:
    return {"disposition": "allow", "reason_code": "allow", "reason": "ok"}


def test_jcs_determinism() -> None:
    a = {"b": 1, "a": -0.0, "c": {"z": True, "y": None}}
    b = {"c": {"y": None, "z": True}, "a": 0.0, "b": 1}
    assert jcs_dumps(a) == '{"a":0,"b":1,"c":{"z":true}}'
    assert jcs_dumps(a) == jcs_dumps(b)


def test_refuses_to_start_without_guardian_url_or_evaluator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOCALAI_ACS_URL", raising=False)
    with pytest.raises(RuntimeError, match="LOCALAI_ACS_URL is required"):
        AcsMcpWrapper()

    # Even if constructed with require_guardian=False, runtime evaluation still fails closed.
    wrapper = AcsMcpWrapper(require_guardian=False)
    res = asyncio.run(
        wrapper.handle_rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "protocols/MCP/resources/list", "params": {}},
            caller="agent-a",
            session_id="sess-none",
        )
    )
    assert res["error"]["code"] == -32005
    assert res["error"]["data"]["disposition"] == "deny"
    assert res["error"]["data"]["reason_code"] == "guardian_unconfigured"


def test_wraps_all_mcp_surfaces_and_audits_chain() -> None:
    calls: list[str] = []
    handlers = {
        method: (lambda m: lambda _p: calls.append(m) or {"handled": m})(method)
        for method in WRAPPED_MCP_METHODS
    }
    wrapper = AcsMcpWrapper(handlers=handlers, guardian_evaluator=_allow_guardian)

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
        guardian_evaluator=_allow_guardian,
        handlers={
            "protocols/MCP/tools/call": lambda p: invoked.append(str(p)) or {"ok": True},
            "protocols/MCP/resources/read": lambda p: invoked.append(str(p)) or {"ok": True},
        },
    )

    async def _run() -> None:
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


def _make_ephemeral_pki(d: Path) -> tuple[Path, Path, Path]:
    def ossl(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=d, check=True, capture_output=True)

    ossl("ecparam", "-name", "secp384r1", "-genkey", "-noout", "-out", "ca.key")
    ossl(
        "req",
        "-x509",
        "-new",
        "-key",
        "ca.key",
        "-sha384",
        "-days",
        "2",
        "-subj",
        "/CN=test-acs-ca",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        "-out",
        "ca.crt",
    )
    ossl("ecparam", "-name", "secp384r1", "-genkey", "-noout", "-out", "svc.key")
    ossl("req", "-new", "-key", "svc.key", "-subj", "/CN=localhost", "-out", "svc.csr")
    (d / "svc.ext").write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=serverAuth,clientAuth\n"
        "subjectAltName=DNS:localhost,IP:127.0.0.1\n"
    )
    ossl(
        "x509",
        "-req",
        "-in",
        "svc.csr",
        "-CA",
        "ca.crt",
        "-CAkey",
        "ca.key",
        "-CAcreateserial",
        "-sha384",
        "-days",
        "2",
        "-extfile",
        "svc.ext",
        "-out",
        "svc.crt",
    )
    return d / "ca.crt", d / "svc.crt", d / "svc.key"


def test_http_guardian_verifies_signatures_and_uses_unique_request_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("httpx")
    if shutil.which("openssl") is None:
        pytest.skip("needs the openssl CLI")
    ca_crt, svc_crt, svc_key = _make_ephemeral_pki(tmp_path)
    master_key = bytes([0x4A] * 32)
    seen_req_ids: list[str] = []
    tamper_next = {"flag": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            params = req.get("params", {})
            sid = params.get("session_id") or params.get("metadata", {}).get("session_id") or ""
            sk = derive_acs_session_key(master_key, sid)
            if req.get("method") == "handshake/hello":
                reply = sign_acs_envelope(
                    sk,
                    {
                        "jsonrpc": "2.0",
                        "id": req.get("id"),
                        "result": {"server_hello": {"session_id": sid}},
                    },
                )
            else:
                seen_req_ids.append(str(params.get("request_id", "")))
                reply = sign_acs_envelope(
                    sk,
                    {
                        "jsonrpc": "2.0",
                        "id": req.get("id"),
                        "result": {"disposition": "allow", "reason_code": "allow", "reason": "ok"},
                    },
                )
                if tamper_next["flag"]:
                    reply["signature"] = "0" * 64
            raw = json.dumps(reply).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = HTTPServer(("127.0.0.1", 0), Handler)
    if hasattr(ssl.SSLContext, "set_ciphersuites"):
        monkeypatch.setenv("RE_TLS_CERT", str(svc_crt))
        monkeypatch.setenv("RE_TLS_KEY", str(svc_key))
        monkeypatch.setenv("RE_TLS_CA", str(ca_crt))
        monkeypatch.delenv("RE_TLS_CRL", raising=False)
        lane_tls.client_context.cache_clear()
        srv_ctx = lane_tls.server_context()
    else:
        monkeypatch.delenv("RE_TLS_CERT", raising=False)
        monkeypatch.setenv("SSL_CERT_FILE", str(ca_crt))
        srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        srv_ctx.load_cert_chain(str(svc_crt), str(svc_key))
    server.socket = srv_ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        wrapper = AcsMcpWrapper(
            acs_url=f"https://127.0.0.1:{port}/api/acs",
            acs_master_key=master_key,
        )

        async def _run() -> None:
            env = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "protocols/MCP/resources/list",
                "params": {},
            }
            r1 = await wrapper.handle_rpc(env, caller="agent-a", session_id="sess-sig")
            r2 = await wrapper.handle_rpc(env, caller="agent-a", session_id="sess-sig")
            assert r1["result"]["disposition"] == "allow"
            assert r2["result"]["disposition"] == "allow"

            tamper_next["flag"] = True
            r3 = await wrapper.handle_rpc(env, caller="agent-a", session_id="sess-sig")
            assert r3["error"]["code"] == -32005
            assert r3["error"]["data"]["reason_code"] == "guardian_signature_invalid"

        asyncio.run(_run())
        assert len(seen_req_ids) == 3
        assert len(set(seen_req_ids)) == 3, (
            "repeated identical MCP calls must carry distinct request_ids"
        )
    finally:
        server.shutdown()
        server.server_close()
        lane_tls.client_context.cache_clear()


def test_router_rpc_and_audit_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    fastapi = pytest.importorskip("fastapi")
    testclient = pytest.importorskip("fastapi.testclient")
    from routers import mcp_proxy

    mcp_proxy.get_mcp_wrapper.cache_clear()
    monkeypatch.setattr(
        mcp_proxy,
        "get_mcp_wrapper",
        lambda wrapper=AcsMcpWrapper(guardian_evaluator=_allow_guardian): wrapper,
    )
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
