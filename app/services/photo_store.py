"""Keeping and recalling the photos a member sent.

The bytes and the reading of them live in GCS, behind the personalization API —
which owns the BAA-certified bucket and already proxies member files. This module
is only the client.

WHY THE SERVICE KEY ALONE, WITH NO MEMBER BEARER

There is no member bearer on this path. Sendblue established who they are from the
paired handset before any of this ran, so the messaging service calls as itself and
names the member explicitly. `get_p_headers()` with no argument sends the service
key only, which is what makes the photo routes skip their ownership check and
accept the user_id in the request.

That is the opposite of the meal path, where a member bearer exists and must be
sent ALONE — sending both there would downgrade the call to a trusted service and
skip the authorization check that proves the bearer owns the row. Same two
headers, opposite rule, because one path has a member token and the other does not.

NOTHING HERE IS ALLOWED TO BREAK A REPLY

Every function swallows its failures and returns an empty result. A member who
sends a photo and asks a question is owed the answer; storage is a side effect of
that turn, not its purpose. A bucket that is unreachable, a route not yet deployed
or an expired object must cost the stored copy, never the reply.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import httpx
import structlog

from app.core.config import get_p_headers, settings

logger = structlog.get_logger(__name__)

#: Generous for a metadata call, short for an upload of a few megabytes. The
#: upload happens while the member is waiting for an answer, so it cannot hang.
_TIMEOUT = 20.0


def _base() -> str:
    return settings.PERSONALIZATION_API_URL.rstrip("/") + "/api/v1/photos"


_EXT_FOR = {
    "image/jpeg": "jpg", "image/jpg": "jpg", "image/png": "png",
    "image/heic": "heic", "image/heif": "heif", "image/webp": "webp",
}


async def save(
    user_id: str,
    image: bytes,
    mime: str,
    *,
    kind: str,
    caption: Optional[str] = None,
    extraction: Optional[Dict[str, Any]] = None,
    pinned: bool = False,
) -> Optional[str]:
    """Store a photo and what was read out of it. Returns its id, or None.

    `pinned` is the difference between a photo shared in passing and one the
    member asked to keep: unpinned objects sit under a prefix GCS expires after 90
    days, pinned ones under a prefix no rule touches.
    """
    files = {
        "file": (f"photo.{_EXT_FOR.get(mime, 'jpg')}", image, mime),
    }
    data = {
        "user_id": user_id,
        "kind": kind,
        "pinned": "true" if pinned else "false",
    }
    if caption:
        data["caption"] = caption[:800]
    if extraction:
        data["extraction"] = json.dumps(extraction, separators=(",", ":"), default=str)

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
            r = await c.post(_base(), files=files, data=data, headers=get_p_headers())
        if r.status_code not in (200, 201):
            logger.warning("photo_store.save_rejected", status=r.status_code,
                           body=r.text[:200])
            return None
        out = r.json()
        if not out.get("stored"):
            logger.warning("photo_store.save_not_stored", id=out.get("id"))
        return out.get("id")
    except Exception as exc:  # noqa: BLE001
        logger.warning("photo_store.save_failed", error=str(exc)[:200])
        return None


async def recall(
    user_id: str,
    *,
    kind: Optional[str] = None,
    days: Optional[int] = None,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    """The member's recent photos and what was read out of them. Never the bytes.

    A question is answered from the reading. Pulling images back would be
    megabytes per turn for data no part of the reply uses.
    """
    params: Dict[str, Any] = {"user_id": user_id, "limit": max(1, min(limit, 50))}
    if kind:
        params["kind"] = kind
    if days:
        params["days"] = days
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
            r = await c.get(_base(), params=params, headers=get_p_headers())
        if r.status_code != 200:
            logger.warning("photo_store.recall_rejected", status=r.status_code)
            return []
        return (r.json() or {}).get("photos") or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("photo_store.recall_failed", error=str(exc)[:200])
        return []


async def pin(user_id: str, photo_id: str) -> bool:
    """Keep this one. Moves it out of the expiring prefix."""
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
            r = await c.post(f"{_base()}/{photo_id}/pin",
                             params={"user_id": user_id}, headers=get_p_headers())
        return r.status_code == 200
    except Exception as exc:  # noqa: BLE001
        logger.warning("photo_store.pin_failed", error=str(exc)[:200])
        return False


async def forget(user_id: str, photo_id: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as c:
            r = await c.delete(f"{_base()}/{photo_id}",
                               params={"user_id": user_id}, headers=get_p_headers())
        return r.status_code == 200
    except Exception as exc:  # noqa: BLE001
        logger.warning("photo_store.forget_failed", error=str(exc)[:200])
        return False
