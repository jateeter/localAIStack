"""ACS Wrapped MCP admission wrapper for localAIStack (localAIStack#197).

Wraps every ``protocols/MCP/*`` surface (not only ``tools/call``) with
fail-closed policy, mandatory upstream OWASP ACS Guardian evaluation (refuses
to start without ``LOCALAI_ACS_URL`` or an explicit evaluator), RFC 5869
HKDF-SHA256 + RFC 8785 JCS HMAC-SHA256 Guardian response signature
verification, per-request unique ``request_id`` generation, and an RFC 8785
JCS hash-chained audit ledger.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import json
import math
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

GENESIS_PREV_HASH = "0" * 64
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)

WRAPPED_MCP_METHODS: frozenset[str] = frozenset(
    {
        "protocols/MCP/initialize",
        "protocols/MCP/resources/list",
        "protocols/MCP/resources/read",
        "protocols/MCP/prompts/list",
        "protocols/MCP/prompts/get",
        "protocols/MCP/tools/call",
        "protocols/MCP/notifications/resources/updated",
        "protocols/MCP/notifications/progress",
    }
)


def _normalize_jcs(value: Any) -> Any:
    if value is None or isinstance(value, bool | str | int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("JCS does not permit non-finite floats")
        return 0 if value == 0.0 else value
    if isinstance(value, list | tuple):
        return [_normalize_jcs(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _normalize_jcs(v) for k, v in value.items() if v is not None}
    return str(value)


def jcs_dumps(value: Any) -> str:
    """Serialize ``value`` deterministically per RFC 8785 (JCS)."""
    normalized = _normalize_jcs(value)
    return json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def sha256_jcs(value: Any) -> str:
    return hashlib.sha256(jcs_dumps(value).encode("utf-8")).hexdigest()


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int = 32) -> bytes:
    """RFC 5869 HKDF-SHA256 matching RealityEngine_Manager/src/acs/crypto.ts."""
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    okm = bytearray()
    prev = b""
    counter = 1
    while len(okm) < length:
        prev = hmac.new(prk, prev + info + bytes([counter]), hashlib.sha256).digest()
        okm.extend(prev)
        counter += 1
    return bytes(okm[:length])


def derive_acs_session_key(master_key: bytes, session_id: str) -> bytes:
    return hkdf_sha256(master_key, b"\x00" * 32, session_id.encode("utf-8"), 32)


def sign_acs_envelope(session_key: bytes, envelope: dict[str, Any]) -> dict[str, Any]:
    unsigned = {k: v for k, v in envelope.items() if k != "signature" and v is not None}
    sig = hmac.new(session_key, jcs_dumps(unsigned).encode("utf-8"), hashlib.sha256).hexdigest()
    return {**unsigned, "signature": sig}


def verify_acs_envelope(session_key: bytes, envelope: Any) -> bool:
    if not isinstance(envelope, dict):
        return False
    sig = envelope.get("signature")
    if not isinstance(sig, str) or not _HEX64_RE.match(sig):
        return False
    unsigned = {k: v for k, v in envelope.items() if k != "signature" and v is not None}
    expected = hmac.new(
        session_key, jcs_dumps(unsigned).encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(sig.lower(), expected.lower())


def _parse_key_material(raw: str | bytes | None) -> bytes | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw if len(raw) > 0 else None
    text = raw.strip()
    if not text:
        return None
    if len(text) >= 64 and len(text) % 2 == 0 and all(c in "0123456789abcdefABCDEF" for c in text):
        return bytes.fromhex(text)
    return text.encode("utf-8")


def _resolve_master_key_from_env() -> bytes | None:
    for file_var in ("LOCALAI_ACS_MASTER_KEY_FILE", "RE_ACS_MASTER_KEY_FILE"):
        p = os.environ.get(file_var, "").strip()
        if p and Path(p).is_file():
            return _parse_key_material(Path(p).read_text(encoding="utf-8"))
    for raw_var in ("LOCALAI_ACS_MASTER_KEY", "RE_ACS_MASTER_KEY"):
        val = os.environ.get(raw_var, "").strip()
        if val:
            return _parse_key_material(val)
    return None


@dataclass
class AcsMcpAuditEntry:
    seq: int
    prev_hash: str
    request_hash: str
    method: str
    caller: str
    session_id: str
    disposition: str
    reason_code: str
    reason: str
    chain_hash: str

    def unsigned_body(self) -> dict[str, Any]:
        return {
            "caller": self.caller,
            "disposition": self.disposition,
            "method": self.method,
            "prev_hash": self.prev_hash,
            "reason": self.reason,
            "reason_code": self.reason_code,
            "request_hash": self.request_hash,
            "seq": self.seq,
            "session_id": self.session_id,
        }

    def to_dict(self) -> dict[str, Any]:
        d = self.unsigned_body()
        d["chain_hash"] = self.chain_hash
        return d


class AcsMcpAuditChain:
    """Append-only SHA-256 hash chain over wrapped MCP admission decisions."""

    def __init__(self) -> None:
        self._items: list[AcsMcpAuditEntry] = []

    def head_hash(self) -> str:
        return self._items[-1].chain_hash if self._items else GENESIS_PREV_HASH

    def entries(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self._items]

    def append(
        self,
        *,
        request_hash: str,
        method: str,
        caller: str,
        session_id: str,
        disposition: str,
        reason_code: str,
        reason: str,
    ) -> AcsMcpAuditEntry:
        seq = len(self._items)
        prev_hash = self.head_hash()
        unsigned = {
            "caller": caller,
            "disposition": disposition,
            "method": method,
            "prev_hash": prev_hash,
            "reason": reason,
            "reason_code": reason_code,
            "request_hash": request_hash,
            "seq": seq,
            "session_id": session_id,
        }
        chain_hash = sha256_jcs(unsigned)
        rec = AcsMcpAuditEntry(
            seq=seq,
            prev_hash=prev_hash,
            request_hash=request_hash,
            method=method,
            caller=caller,
            session_id=session_id,
            disposition=disposition,
            reason_code=reason_code,
            reason=reason,
            chain_hash=chain_hash,
        )
        self._items.append(rec)
        return rec

    def verify(self) -> list[str]:
        errors: list[str] = []
        for idx, rec in enumerate(self._items):
            expected_prev = GENESIS_PREV_HASH if idx == 0 else self._items[idx - 1].chain_hash
            if rec.seq != idx:
                errors.append(f"seq mismatch at {idx}: got {rec.seq}")
            if rec.prev_hash != expected_prev:
                errors.append(f"prev_hash mismatch at {idx}")
            if rec.chain_hash != sha256_jcs(rec.unsigned_body()):
                errors.append(f"chain_hash mismatch at {idx}")
        return errors


@dataclass
class AcsMcpPolicy:
    allowed_tools: frozenset[str] | None = None
    denied_tools: frozenset[str] = field(default_factory=frozenset)
    allowed_resource_prefixes: tuple[str, ...] | None = None
    denied_resource_prefixes: tuple[str, ...] = ()
    allowed_prompts: frozenset[str] | None = None
    denied_prompts: frozenset[str] = field(default_factory=frozenset)

    def evaluate(self, method: str, params: dict[str, Any]) -> tuple[str, str, str]:
        if method == "protocols/MCP/tools/call":
            tool_name = str(params.get("name") or params.get("toolName") or "").strip()
            if not tool_name:
                return ("deny", "missing_tool_name", "tools/call requires params.name")
            if tool_name in self.denied_tools:
                return ("deny", "tool_denied_by_policy", f"Tool '{tool_name}' is denied")
            if self.allowed_tools is not None and tool_name not in self.allowed_tools:
                return ("deny", "tool_not_allowlisted", f"Tool '{tool_name}' is not allowed")

        elif method == "protocols/MCP/resources/read":
            uri = str(params.get("uri") or "").strip()
            if not uri:
                return ("deny", "missing_resource_uri", "resources/read requires params.uri")
            if any(uri.startswith(prefix) for prefix in self.denied_resource_prefixes):
                return ("deny", "resource_denied_by_policy", f"Resource '{uri}' is denied")
            if self.allowed_resource_prefixes is not None and not any(
                uri.startswith(prefix) for prefix in self.allowed_resource_prefixes
            ):
                return ("deny", "resource_not_allowlisted", f"Resource '{uri}' is not allowed")

        elif method == "protocols/MCP/prompts/get":
            prompt_name = str(params.get("name") or "").strip()
            if not prompt_name:
                return ("deny", "missing_prompt_name", "prompts/get requires params.name")
            if prompt_name in self.denied_prompts:
                return ("deny", "prompt_denied_by_policy", f"Prompt '{prompt_name}' is denied")
            if self.allowed_prompts is not None and prompt_name not in self.allowed_prompts:
                return ("deny", "prompt_not_allowlisted", f"Prompt '{prompt_name}' is not allowed")

        return ("allow", "allow", "admitted by localAI MCP policy")


McpHandler = Callable[[dict[str, Any]], Awaitable[Any] | Any]
GuardianEvaluator = Callable[
    [str, dict[str, Any], str, str],
    Awaitable[dict[str, Any]] | dict[str, Any],
]


class AcsMcpWrapper:
    """Fail-closed admission wrapper across all ``protocols/MCP/*`` methods."""

    def __init__(
        self,
        *,
        policy: AcsMcpPolicy | None = None,
        guardian_evaluator: GuardianEvaluator | None = None,
        handlers: dict[str, McpHandler] | None = None,
        acs_url: str | None = None,
        acs_master_key: str | bytes | None = None,
        timeout_s: float = 3.0,
        require_guardian: bool = True,
    ) -> None:
        self.policy = policy or AcsMcpPolicy()
        self.guardian_evaluator = guardian_evaluator
        self.handlers: dict[str, McpHandler] = dict(handlers or {})
        raw_url = acs_url if acs_url is not None else os.environ.get("LOCALAI_ACS_URL", "")
        self.acs_url = raw_url.strip()
        self.acs_master_key = (
            _parse_key_material(acs_master_key)
            if acs_master_key is not None
            else _resolve_master_key_from_env()
        )
        self.timeout_s = timeout_s
        self.audit_chain = AcsMcpAuditChain()
        self._handshaken_sessions: set[tuple[str, str]] = set()

        if require_guardian and self.guardian_evaluator is None and not self.acs_url:
            raise RuntimeError(
                "LOCALAI_ACS_URL is required for ACS Wrapped MCP (fail-closed startup)"
            )

    def register_handler(self, method: str, handler: McpHandler) -> None:
        self.handlers[method] = handler

    async def _consult_guardian(
        self,
        method: str,
        params: dict[str, Any],
        caller: str,
        session_id: str,
    ) -> tuple[str, str, str]:
        if self.guardian_evaluator is not None:
            try:
                res = self.guardian_evaluator(method, params, caller, session_id)
                if inspect.isawaitable(res):
                    res = await asyncio.wait_for(res, timeout=self.timeout_s)
            except Exception as exc:
                return ("deny", "guardian_unavailable", f"Fail-closed deny: {exc}")
            if not isinstance(res, dict) or res.get("disposition") != "allow":
                rc = (
                    str(res.get("reason_code", "guardian_denied"))
                    if isinstance(res, dict)
                    else "guardian_malformed"
                )
                rsn = (
                    str(res.get("reason", "denied by ACS Guardian"))
                    if isinstance(res, dict)
                    else "malformed ACS Guardian reply"
                )
                return ("deny", rc, rsn)
            return ("allow", str(res.get("reason_code", "allow")), str(res.get("reason", "allow")))

        if not self.acs_url:
            return (
                "deny",
                "guardian_unconfigured",
                "LOCALAI_ACS_URL is not configured (fail-closed)",
            )

        if not self.acs_master_key:
            return (
                "deny",
                "guardian_key_missing",
                "LOCALAI_ACS_MASTER_KEY(_FILE) is required to verify ACS Guardian signatures",
            )

        try:
            import httpx

            session_key = derive_acs_session_key(self.acs_master_key, session_id)
            verify: Any = True
            try:
                from core import lane_tls

                if lane_tls.enabled():
                    verify = lane_tls.client_ssl_context()
            except Exception:
                pass

            async with httpx.AsyncClient(timeout=self.timeout_s, verify=verify) as client:
                session_pair = (session_id, caller)
                if session_pair not in self._handshaken_sessions:
                    hello_payload = {
                        "jsonrpc": "2.0",
                        "id": f"localai-hello-{uuid.uuid4()}",
                        "method": "handshake/hello",
                        "params": {
                            "acs_version": "0.1.5",
                            "session_id": session_id,
                            "agent_id": caller,
                        },
                    }
                    hello_resp = await client.post(self.acs_url, json=hello_payload)
                    hello_resp.raise_for_status()
                    hello_body = hello_resp.json()
                    if not verify_acs_envelope(session_key, hello_body):
                        return (
                            "deny",
                            "guardian_signature_invalid",
                            "ACS Guardian ServerHello signature verification failed",
                        )
                    if not isinstance(hello_body.get("result"), dict):
                        return (
                            "deny",
                            "guardian_handshake_failed",
                            "ACS Guardian handshake/hello returned error",
                        )
                    self._handshaken_sessions.add(session_pair)

                req_id = f"localai-mcp-{uuid.uuid4()}"
                payload = {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": method,
                    "params": {
                        "acs_version": "0.1.5",
                        "request_id": req_id,
                        "timestamp": int(time.time() * 1000),
                        "metadata": {"session_id": session_id, "agent_id": caller},
                        "payload": params,
                    },
                }
                resp = await client.post(self.acs_url, json=payload)
                resp.raise_for_status()
                body = resp.json()

            if not verify_acs_envelope(session_key, body):
                return (
                    "deny",
                    "guardian_signature_invalid",
                    "ACS Guardian response signature verification failed",
                )
            result = body.get("result") if isinstance(body, dict) else None
            if not isinstance(result, dict) or result.get("disposition") != "allow":
                rc = (
                    str(result.get("reason_code", "guardian_denied"))
                    if isinstance(result, dict)
                    else "guardian_denied"
                )
                rsn = (
                    str(result.get("reason", "denied by upstream ACS Guardian"))
                    if isinstance(result, dict)
                    else "upstream ACS Guardian denied or errored"
                )
                return ("deny", rc, rsn)
            return (
                "allow",
                str(result.get("reason_code", "allow")),
                str(result.get("reason", "allow")),
            )
        except Exception as exc:
            return ("deny", "guardian_unavailable", f"Fail-closed deny: {exc}")

    async def handle_rpc(
        self,
        envelope: dict[str, Any],
        *,
        caller: str = "",
        session_id: str = "",
    ) -> dict[str, Any]:
        rpc_id = envelope.get("id")
        method = envelope.get("method")
        raw_params = envelope.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        metadata = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}

        eff_caller = (
            caller or str(metadata.get("caller") or metadata.get("agent_id") or "")
        ).strip()
        eff_session = (session_id or str(metadata.get("session_id") or "")).strip()
        request_hash = sha256_jcs(envelope)

        def _deny(code: int, reason_code: str, reason: str) -> dict[str, Any]:
            entry = self.audit_chain.append(
                request_hash=request_hash,
                method=str(method or "__invalid__"),
                caller=eff_caller or "anonymous",
                session_id=eff_session or "__missing__",
                disposition="deny",
                reason_code=reason_code,
                reason=reason,
            )
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {
                    "code": code,
                    "message": reason,
                    "data": {
                        "disposition": "deny",
                        "reason_code": reason_code,
                        "chain_hash": entry.chain_hash,
                        "request_hash": request_hash,
                    },
                },
            }

        if not isinstance(method, str) or method not in WRAPPED_MCP_METHODS:
            return _deny(
                -32601,
                "unsupported_mcp_method",
                f"Method '{method}' is not in the wrapped protocols/MCP/* surface",
            )

        if not eff_caller or not eff_session:
            return _deny(
                -32008,
                "missing_caller_identity",
                "Authenticated caller and session_id are required for wrapped MCP calls",
            )

        disp, reason_code, reason = self.policy.evaluate(method, params)
        if disp != "allow":
            return _deny(-32008, reason_code, reason)

        g_disp, g_code, g_reason = await self._consult_guardian(
            method, params, eff_caller, eff_session
        )
        if g_disp != "allow":
            err_code = (
                -32005
                if g_code
                in {
                    "guardian_unavailable",
                    "guardian_unconfigured",
                    "guardian_key_missing",
                    "guardian_signature_invalid",
                    "guardian_handshake_failed",
                }
                else -32008
            )
            return _deny(err_code, g_code, g_reason)

        handler = self.handlers.get(method)
        handler_result: Any = {"ok": True, "method": method}
        if handler is not None:
            try:
                maybe = handler(params)
                handler_result = await maybe if inspect.isawaitable(maybe) else maybe
            except Exception as exc:
                return _deny(-32603, "handler_failed", f"MCP handler failed: {exc}")

        entry = self.audit_chain.append(
            request_hash=request_hash,
            method=method,
            caller=eff_caller,
            session_id=eff_session,
            disposition="allow",
            reason_code=g_code,
            reason=g_reason,
        )
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "disposition": "allow",
                "reason_code": g_code,
                "chain_hash": entry.chain_hash,
                "request_hash": request_hash,
                "mcp": handler_result,
            },
        }
