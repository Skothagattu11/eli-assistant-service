"""
Operator routes for the messaging channel.

Just one for now: unlink a handset so it can register again from the website.

WHY THIS EXISTS RATHER THAN A SQL SNIPPET

"Deregister and try again" is the only way to test the onboarding conversation
more than once, and doing it by hand means remembering that TWO tables hold the
state. Clearing one and not the other leaves a number that is neither
registered nor fresh — which is precisely the half-state that made a previously
verified number get asked for its email again. A single call that always clears
both is the difference between a repeatable test and a flaky one.

AUTH

The same service key the service already uses to call the personalization API,
sent as `x-service-key`. That key is shared between two of our own services and
nothing else, and this route deletes rows for an arbitrary phone number, so it
must never be reachable without it. An unset key refuses everything rather than
falling open — the same stance as the Sendblue webhook's secret.
"""
from __future__ import annotations

import secrets
from typing import Optional

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.core.config import settings
from app.services import onboarding
from app.services.assistant_tools import revoke_vitals_links

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/messaging", tags=["messaging-admin"])


def _service_only(x_service_key: Optional[str] = Header(None, alias="x-service-key")) -> None:
    expected = getattr(settings, "PERSONALIZATION_SERVICE_KEY", "") or ""
    if not expected:
        logger.error("messaging_admin.no_service_key_configured")
        raise HTTPException(status_code=503, detail="Service key not configured")
    if not x_service_key or not secrets.compare_digest(x_service_key, expected):
        raise HTTPException(status_code=401, detail="Service key required")


class DeregisterRequest(BaseModel):
    # E.164, as the webhook receives it. Matching is exact: a number stored as
    # +15551234567 will not be found by 5551234567, and guessing at formats here
    # would mean sometimes deleting nothing and reporting success.
    phone: str = Field(..., min_length=8, max_length=20)


@router.post("/deregister", dependencies=[Depends(_service_only)])
async def deregister(body: DeregisterRequest):
    """Unlink a handset: clears the activation and the onboarding row.

    After this the next start code from the website is indistinguishable from a
    first-ever visit, which is what makes re-testing the conversation honest.

    Consent columns on the profile are left alone — they record what the member
    actually did, and unlinking a handset is not a reason to rewrite that.
    """
    phone = body.phone.strip()
    if not phone.startswith("+"):
        raise HTTPException(status_code=400, detail="Phone must be E.164, starting with +")
    result = onboarding.deregister(phone)
    # The handset is gone, so the links it was sent must go with it — a number
    # that gets recycled must not open the previous owner's day.
    for uid in result.pop("user_ids", []):
        await revoke_vitals_links(uid)
    if result.get("error"):
        raise HTTPException(status_code=502, detail=result["error"])
    return result
