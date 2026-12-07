"""FastAPI router exposing localAIStack's ACS Wrapped MCP endpoints (localAIStack#197)."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from fastapi import APIRouter, Request

from core.acs_mcp_wrapper import WRAPPED_MCP_METHODS, AcsMcpWrapper

router = APIRouter(prefix="/api/mcp", tags=["mcp"])


@lru_cache
def get_mcp_wrapper() -> AcsMcpWrapper:
    return AcsMcpWrapper()


@router.post("/rpc")
async def mcp_rpc(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    wrapper = get_mcp_wrapper()
    caller = request.headers.get("x-acs-caller", "")
    session_id = request.headers.get("x-acs-session-id", "")
    return await wrapper.handle_rpc(body, caller=caller, session_id=session_id)


@router.get("/audit")
async def mcp_audit() -> dict[str, Any]:
    wrapper = get_mcp_wrapper()
    errors = wrapper.audit_chain.verify()
    entries = wrapper.audit_chain.entries()
    return {
        "wrapped_methods": sorted(WRAPPED_MCP_METHODS),
        "head_hash": wrapper.audit_chain.head_hash(),
        "count": len(entries),
        "verified": len(errors) == 0,
        "errors": errors,
        "entries": entries,
    }
