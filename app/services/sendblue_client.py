"""
Sendblue client — iMessage/SMS that we can open a conversation with.

Same method signatures as sinch_client and sunshine_client, so the scheduler and
dispatch bind to whichever channel is configured without knowing which it got.

WHY THIS EXISTS ALONGSIDE SINCH

Apple Messages for Business is inbound-initiated: the member opens the thread and
the business answers. That is why `get_or_create_conversation()` on the AMB
clients has to find a `conversation_sid` before anything can be sent, and it is
why production has 4 activations against 264 club members. The channel works.
Almost nobody has opened the door.

Sendblue inverts that — it sends from a number we own to any number that has
consented, so Entropy can start the conversation. That is the entire premise of
the proactive nudge layer.

The trade is real and deliberate: Sendblue is unofficial relative to Apple's
terms and carries suspension, rate-limit and deliverability risk that AMB does
not. It is gated behind SENDBLUE_ENABLED and is a test channel for the workflows
we are building, not a declared replacement for Sinch.

THE CONTACT ID IS A PHONE NUMBER

Sendblue has no conversation object; the number is the thread. So
`get_or_create_conversation()` returns the member's verified E.164 rather than
creating anything, and `imessage_activations` rows for this channel carry
`phone_number` with `conversation_sid` left null.

Docs: https://docs.sendblue.com/api-v2
"""
from __future__ import annotations

import re
from typing import Optional

import httpx
import structlog

from app.core.config import settings
from app.services.plain_text import to_plain

logger = structlog.get_logger(__name__)

_BASE = "https://api.sendblue.com"
_TIMEOUT = 15.0

# Sendblue requires E.164. Anything else is rejected at the API, so catch it here
# where the number came from our own database and the fix is a data fix.
_E164 = re.compile(r"^\+[1-9]\d{7,14}$")


def _auth_header() -> dict:
    return {
        "sb-api-key-id": settings.SENDBLUE_API_KEY,
        "sb-api-secret-key": settings.SENDBLUE_API_SECRET,
        "Content-Type": "application/json",
        # api.sendblue.com sits behind Cloudflare, which rejects clients whose
        # signature it does not like with a 403 and `error code: 1010` — a body
        # that looks nothing like Sendblue's own `{"status":"ERROR"}` shape and
        # is easy to misread as an auth failure. A default urllib agent is
        # blocked outright. Naming ourselves avoids the whole class of problem.
        "User-Agent": "hos-messaging-service/1.0 (+https://entropylifestyle.com)",
    }


class SendblueClient:
    """Drop-in for SinchClient / SunshineClient. `contact_id` is an E.164 number."""

    def __init__(self):
        self._from = (getattr(settings, "SENDBLUE_FROM_NUMBER", "") or "").strip()

    # ── sending ───────────────────────────────────────────────────────────────

    async def send_message(self, contact_id: str, text: str) -> dict:
        """Send plain text. Sendblue picks iMessage or SMS per recipient."""
        number = (contact_id or "").strip()
        if not _E164.match(number):
            logger.error("sendblue.bad_number", number_len=len(number))
            return {}

        # iMessage has no markdown renderer: whatever is in this string is drawn
        # literally. Two of the three paths that reach here go through a model,
        # and 15 of 56 assistant turns in production history carried markdown —
        # "**Action Steps:**" arrives with the asterisks showing.
        #
        # The prompts also ask for plain text, which is the better half of the
        # fix. This is the half that holds when a model regresses, because the
        # failure is silent: nothing errors, the member just reads asterisks.
        payload = {"number": number, "content": to_plain(text)}
        if self._from:
            payload["from_number"] = self._from
        if getattr(settings, "SENDBLUE_STATUS_CALLBACK", ""):
            payload["status_callback"] = settings.SENDBLUE_STATUS_CALLBACK

        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(f"{_BASE}/api/send-message", headers=_auth_header(), json=payload)
            if r.status_code >= 300:
                logger.warning("sendblue.send_failed", status=r.status_code, body=r.text[:200])
                return {}
            data = r.json() if r.content else {}

        # `was_downgraded` means the recipient has no iMessage and this went out
        # as SMS. Worth logging: SMS has no rich fallback, costs differently, and
        # a member who is always downgraded is an Android user whose experience
        # of this channel is materially different.
        if data.get("was_downgraded"):
            logger.info("sendblue.downgraded_to_sms", handle=data.get("message_handle"))
        return data

    async def send_rich(self, contact_id: str, content: dict) -> dict:
        """
        Rich content, degraded to text plus links.

        Sendblue has no interactive buttons — no reply chips, no list pickers.
        AMB does. Rather than let the two channels diverge in capability (which
        would fork every content builder in the scheduler), this flattens the
        same `content` dict the AMB clients accept:

            {"type": "text", "text": "...", "actions": [
                {"type": "reply"|"postback", "text": "Done", "payload": "TASK_COMPLETE"},
                {"type": "link", "text": "View Plan", "uri": "https://..."},
            ]}

        Link actions become their URL on its own line — iMessage renders a rich
        preview for a link that stands alone, so this reads as a card rather than
        as a wall of text.

        Reply/postback actions become a plain instruction, because the member can
        simply type the answer. That is not a downgrade so much as a different
        affordance: `IntentRouter` already parses "done", "skip" and a bare
        number, so a typed reply lands on exactly the same handler a tapped chip
        would have.
        """
        text = (content.get("text") or "").strip()
        actions = content.get("actions") or []
        if not actions:
            return await self.send_message(contact_id, text)

        links = [a for a in actions if a.get("type") == "link" and a.get("uri")]
        replies = [a for a in actions if a.get("type") in ("reply", "postback")]

        parts = [text] if text else []
        for a in links:
            label = (a.get("text") or "").strip()
            parts.append(f"{label}\n{a['uri']}" if label else a["uri"])
        if replies:
            options = " · ".join((a.get("text") or "").strip() for a in replies if a.get("text"))
            if options:
                parts.append(f"Reply: {options}")

        return await self.send_message(contact_id, "\n\n".join(p for p in parts if p))

    async def send_typing(self, contact_id: str) -> None:
        """Best-effort typing indicator. Never blocks or raises — a missing
        indicator is cosmetic, and failing a send over it would not be."""
        number = (contact_id or "").strip()
        if not _E164.match(number):
            return
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(
                    f"{_BASE}/api/send-typing-indicator",
                    headers=_auth_header(),
                    json={"number": number},
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("sendblue.typing_failed", error=str(exc))

    # ── groups ────────────────────────────────────────────────────────────────
    #
    # Sendblue groups API (beta): https://docs.sendblue.com/getting-started/groups
    # A group is addressed by the `group_id` Sendblue returns; that id is the only
    # thing that ties an inbound group message back to our eli_groups row.

    async def send_group_message(self, text: str, group_id: str = "",
                                 numbers: list[str] | None = None) -> dict:
        """Send into a group. `numbers` (without our own line) creates one when
        there is no `group_id` yet - the response carries the new group_id."""
        payload: dict = {"content": to_plain(text)}
        if group_id:
            payload["group_id"] = group_id
        else:
            nums = [n for n in (numbers or []) if _E164.match(n or "")]
            if len(nums) < 2:
                logger.error("sendblue.group_too_small", count=len(nums))
                return {}
            payload["numbers"] = nums
        if self._from:
            payload["from_number"] = self._from
        if getattr(settings, "SENDBLUE_STATUS_CALLBACK", ""):
            payload["status_callback"] = settings.SENDBLUE_STATUS_CALLBACK

        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            r = await client.post(f"{_BASE}/api/send-group-message",
                                  headers=_auth_header(), json=payload)
            if r.status_code >= 300:
                logger.warning("sendblue.group_send_failed", status=r.status_code, body=r.text[:200])
                return {}
            return r.json() if r.content else {}

    async def add_to_group(self, group_id: str, number: str) -> bool:
        """Add someone to an existing iMessage group. False when Sendblue
        refuses - most often because the number has no iMessage."""
        if not group_id or not _E164.match(number or ""):
            return False
        payload = {"group_id": group_id, "modify_type": "add_recipient", "number": number}
        if self._from:
            payload["from_number"] = self._from
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                r = await client.post(f"{_BASE}/api/modify-group",
                                      headers=_auth_header(), json=payload)
            if r.status_code >= 300:
                logger.warning("sendblue.group_add_failed", status=r.status_code, body=r.text[:200])
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("sendblue.group_add_error", error=str(exc)[:160])
            return False

    # ── conversation ──────────────────────────────────────────────────────────

    async def get_or_create_conversation(self, external_id: str, display_name: str = "") -> str:
        """
        Return the thread id for this member — which, for Sendblue, is their
        phone number.

        Nothing is created remotely. `external_id` is the Supabase user_id, and
        the number is read from `user_profiles.phone_number`, which is only
        populated after the member has consented and verified it. A member
        without a verified number returns "" and the caller must not send.
        """
        from app.core.database import get_supabase  # local import: avoids a cycle at module load

        try:
            res = (
                get_supabase()
                .table("user_profiles")
                .select("phone_number, messaging_consent_at, messaging_opted_out_at")
                .eq("user_id", external_id)
                .limit(1)
                .execute()
            )
            rows = getattr(res, "data", None) or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("sendblue.profile_lookup_failed", error=str(exc))
            return ""

        if not rows:
            return ""
        row = rows[0]

        # Consent is checked here, at the last point before a number is handed to
        # a sender, rather than trusting every caller to have checked. Outbound
        # to a phone number without recorded consent is the one failure in this
        # file that is not merely a bug.
        if row.get("messaging_opted_out_at"):
            logger.info("sendblue.opted_out", external_id=external_id)
            return ""
        if not row.get("messaging_consent_at"):
            logger.info("sendblue.no_consent", external_id=external_id)
            return ""

        number = (row.get("phone_number") or "").strip()
        if not _E164.match(number):
            logger.info("sendblue.no_verified_number", external_id=external_id)
            return ""
        return number

    # ── capability ────────────────────────────────────────────────────────────

    async def evaluate_service(self, number: str) -> Optional[str]:
        """Does this number take iMessage? Returns 'iMessage', 'SMS', 'RCS' or
        None when the check fails.

        Used at consent time so the first message can be shaped for the channel
        the member will actually receive it on.
        """
        n = (number or "").strip()
        if not _E164.match(n):
            return None
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(
                    f"{_BASE}/api/evaluate-service",
                    headers=_auth_header(),
                    params={"number": n},
                )
                if r.status_code >= 300:
                    return None
                return (r.json() or {}).get("service")
        except Exception as exc:  # noqa: BLE001
            logger.debug("sendblue.evaluate_failed", error=str(exc))
            return None


def get_sendblue_client() -> SendblueClient:
    return SendblueClient()
