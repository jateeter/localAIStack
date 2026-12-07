"""ACS Wrapped MCP admission wrapper for localAIStack (localAIStack#197).

Wraps every ``protocols/MCP/*`` surface (not only ``tools/call``) with
fail-closed policy and optional upstream OWASP ACS Guardian evaluation plus an
RFC 8785 JCS hash-chained audit ledger.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import math
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

GENESIS_PREV_HASH = "0" * 64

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
        timeout_s: float = 3.0,
    ) -> None:
        self.policy = policy or AcsMcpPolicy()
        self.guardian_evaluator = guardian_evaluator
        self.handlers: dict[str, McpHandler] = dict(handlers or {})
        self.acs_url = acs_url if acs_url is not None else os.environ.get("LOCALAI_ACS_URL", "")
        self.timeout_s = timeout_s
        self.audit_chain = AcsMcpAuditChain()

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

        if self.acs_url:
            try:
                import httpx

                payload = {
                    "jsonrpc": "2.0",
                    "id": "localai-mcp",
                    "method": method,
                    "params": {
                        "acs_version": "0.1.5",
                        "metadata": {"session_id": session_id, "agent_id": caller},
                        "payload": params,
                    },
                }
                verify: Any = True
                try:
                    from core import lane_tls

                    if lane_tls.enabled():
                        verify = lane_tls.client_ssl_context()
                except Exception:
                    pass
                async with httpx.AsyncClient(timeout=self.timeout_s, verify=verify) as client:
                    resp = await client.post(self.acs_url, json=payload)
                    resp.raise_for_status()
                    body = resp.json()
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
            except Exception as exc:
                return ("deny", "guardian_unavailable", f"Fail-closed deny: {exc}")

        return ("allow", "allow", "admitted")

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
        eff_method = method if isinstance(method, str) and method else "__missing_method__"

        disposition = "allow"
        reason_code = "allow"
        reason = "admitted"

        if (
            envelope.get("jsonrpc") != "2.0"
            or not isinstance(method, str)
            or method not in WRAPPED_MCP_METHODS
        ):
            disposition = "deny"
            reason_code = "unsupported_mcp_method"
            reason = f"Unsupported or unwrapped MCP method '{eff_method}'"
        elif raw_params is not None and not isinstance(raw_params, dict):
            disposition = "deny"
            reason_code = "invalid_params"
            reason = "params must be an object"
        elif not eff_caller or not eff_session:
            disposition = "deny"
            reason_code = "missing_caller_identity"
            reason = "Authenticated caller and session_id are required"
        else:
            disposition, reason_code, reason = self.policy.evaluate(method, params)
            if disposition == "allow":
                disposition, reason_code, reason = await self._consult_guardian(
                    method,
                    params,
                    eff_caller,
                    eff_session,
                )

        audit = self.audit_chain.append(
            request_hash=request_hash,
            method=eff_method,
            caller=eff_caller or "anonymous",
            session_id=eff_session or "__none__",
            disposition=disposition,
            reason_code=reason_code,
            reason=reason,
        )

        if disposition != "allow":
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {
                    "code": -32008,
                    "message": reason,
                    "data": {
                        "disposition": "deny",
                        "reason_code": reason_code,
                        "chain_hash": audit.chain_hash,
                        "request_hash": request_hash,
                    },
                },
            }

        handler = self.handlers.get(eff_method)
        if handler is not None:
            output = handler(params)
            if inspect.isawaitable(output):
                output = await output
        else:
            output = {"accepted": True, "method": eff_method}

        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "disposition": "allow",
                "reason_code": reason_code,
                "chain_hash": audit.chain_hash,
                "request_hash": request_hash,
                "mcp": output,
            },
        }
