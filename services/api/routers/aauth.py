"""AAuth draft 00 discovery and runtime verification policy routes (AAUTH-13, #233)."""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import APIRouter, Body, Header, HTTPException

from core.aauth_resource import AAuthResourceError, get_verifier

log = structlog.get_logger()

router = APIRouter(tags=["aauth"])


@router.get("/.well-known/aauth-resource.json")
async def aauth_resource_metadata():
    """Publish AAuth draft 00 resource metadata + suite extras (AAUTH_PROFILE §5.2)."""
    try:
        return get_verifier().resource_metadata()
    except AAuthResourceError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "message": exc.message},
        ) from exc


@router.get("/aauth/verification-policy")
async def get_aauth_verification_policy(authorization: str = Header(default="")):
    """Read current runtime AAuth verification policy (AAUTH_PROFILE §5.5)."""
    verifier = get_verifier()
    try:
        verifier.authorize_policy_request(authorization)
    except AAuthResourceError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "message": exc.message},
        ) from exc
    return verifier.get_policy()


@router.put("/aauth/verification-policy")
async def put_aauth_verification_policy(
    patch: Any = Body(...),
    authorization: str = Header(default=""),
):
    """Update runtime AAuth verification policy without restart (AAUTH_PROFILE §5.5)."""
    verifier = get_verifier()
    try:
        verifier.authorize_policy_request(authorization)
        updated = verifier.set_policy(patch)
    except AAuthResourceError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "message": exc.message},
        ) from exc
    log.info("aauth.verification_policy.updated", **updated)
    return updated
