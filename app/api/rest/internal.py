"""Internal server-to-server endpoints for our own services on this host.
Loopback-only, shared-secret guarded, and never exposed through nginx or the
public OpenAPI — nginx forwards only /api/ to this app, so the bare /internal
mount is unreachable from outside on top of the guard below."""
import hmac
import logging
import os
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import resolve_identity
from app.services.purge.account_purge import purge_user as purge_user_data

logger = logging.getLogger(__name__)

_LOOPBACK = {"127.0.0.1", "::1"}
_PROXY_HEADERS = ("x-forwarded-for", "x-real-ip")  # nginx sets these on anything it forwards


def verify_internal_caller(request: Request) -> None:
    """Refuse a request from outside (404, as if there were no such path) and
    one without the right shared secret (403). Matches duniverse-backend's
    own internal-caller guard."""
    client = request.client.host if request.client else ""
    if client not in _LOOPBACK or any(h in request.headers for h in _PROXY_HEADERS):
        raise HTTPException(status_code=404, detail="Not Found")
    secret = os.getenv("INTERNAL_SECRET", "")
    if not secret:
        logger.error("INTERNAL_SECRET is not set, internal calls are refused")
        raise HTTPException(status_code=403, detail="Forbidden")
    if not hmac.compare_digest(request.headers.get("X-Internal-Secret", "").encode(), secret.encode()):
        logger.warning("Rejected an internal call with a missing or wrong secret")
        raise HTTPException(status_code=403, detail="Forbidden")


router = APIRouter(
    prefix="/internal",
    tags=["Internal"],
    dependencies=[Depends(verify_internal_caller)],
    include_in_schema=False,
)


@router.delete("/user")
async def purge_user(
    username: str = Query(..., min_length=1),
    uid: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Erase one Duniverse user's own fileserver content everywhere, and remove
    their org only if they were its last member. user_id and org_id are derived
    exactly as auth derives them for that user's bridged tokens (same
    resolve_identity path, same {sub, uid} payload shape), so the content purged
    is the user's own and the org matches where their uploads were written.
    Idempotent — repeat calls return zero counts and org_removed False."""
    if uid is not None and not uid.isdigit():
        raise HTTPException(status_code=422, detail="uid must be a numeric string")

    payload = {"sub": username}
    if uid is not None:
        payload["uid"] = uid
    # Bridged tokens are never self-issued (issuer != "fileserver"), so their
    # user_id/org_id come from the live lookup / per-user derivation, not a
    # claim — trust_claims=False matches get_current_user for these tokens.
    identity = await resolve_identity(payload, trust_claims=False)
    user_id = identity["user_id"]
    org_id = identity["org_id"]

    counts = await purge_user_data(db, user_id, org_id, int(uid) if uid is not None else None)
    return {
        "ok": True,
        "user_id": user_id,
        "org_id": org_id,
        "deleted": {
            "assets": counts["assets"],
            "folders": counts["folders"],
            "projects": counts["projects"],
            "links": counts["links"],
            "objects_removed": counts["objects_removed"],
        },
        "objects_failed": counts["objects_failed"],
        "org_removed": counts["org_removed"],
        "org_kept_other_members": counts["org_kept_other_members"],
    }
