"""One proactive text from another of our services, to a member who opted in.

The first caller is hos-notification-system sending share-card campaigns
(hos-energy-app docs/share-cards/SPEC.md, Phase 6): "here is your card" plus the
https://app.entropylifestyle.com/card/<token> link. Generic on purpose — the
caller decides what to say; this decides whether the member may be texted, and
how.

WHO MAY BE TEXTED

The same rule the scheduler and challenge moments use, and nothing looser:

  - fn_is_assistant_member (hos-energy-app cc_c27): an active Sendblue
    activation with a phone number AND messaging consent given and not
    withdrawn (STOP);
  - the number itself from that activation row (channel 'sendblue', active).

`user_profiles.phone_number` is never used: a number typed at signup is not a
number that agreed to be messaged.

HOW

`send_rich` with the link as a link action, which puts the URL on its own line
so iMessage draws the card's preview (the web page's OG image) under the text.
"""
from __future__ import annotations

from typing import Optional

import structlog

from app.services.sendblue_client import get_sendblue_client

logger = structlog.get_logger(__name__)


class NotOptedIn(Exception):
    """The member has no consented, active Sendblue activation."""


class SendFailed(Exception):
    """Sendblue refused or errored."""


def _is_assistant_member(user_id: str, db) -> bool:
    try:
        return db.rpc("fn_is_assistant_member", {"p_user": user_id}).execute().data is True
    except Exception as exc:  # noqa: BLE001
        # Fail closed: an unreadable consent is not consent.
        logger.warning("outbound.member_check_failed", error=str(exc)[:140])
        return False


def outbound_number(user_id: str, db) -> Optional[str]:
    """The member's verified Sendblue number, if they may be texted; else None."""
    if not _is_assistant_member(user_id, db):
        return None
    try:
        res = (
            db.table("imessage_activations")
            .select("phone_number")
            .eq("user_id", user_id)
            .eq("active", True)
            .eq("channel", "sendblue")
            .limit(1)
            .execute()
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("outbound.activation_read_failed", error=str(exc)[:140])
        return None
    rows = res.data or []
    number = (rows[0].get("phone_number") or "").strip() if rows else ""
    return number or None


async def send(user_id: str, text: str, link: Optional[str], db) -> dict:
    """Text one member. Raises NotOptedIn or SendFailed; returns the Sendblue
    result (with message_handle) on success."""
    number = outbound_number(user_id, db)
    if not number:
        logger.info("outbound.not_opted_in")
        raise NotOptedIn(user_id)
    content: dict = {"type": "text", "text": text.strip()}
    if link:
        content["actions"] = [{"type": "link", "uri": link}]
    try:
        res = await get_sendblue_client().send_rich(number, content)
    except Exception as exc:  # noqa: BLE001
        logger.error("outbound.send_error", error=str(exc)[:200])
        raise SendFailed(type(exc).__name__) from exc
    if not res:
        raise SendFailed("rejected")
    logger.info("outbound.sent", has_link=bool(link))
    return res
