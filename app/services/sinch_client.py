"""
Sinch Conversation API client for Apple Messages for Business.
Same method signatures as sunshine_client — drop-in for the scheduler and webhook.
"""
import base64
import json
import structlog
import httpx
from functools import lru_cache

from app.core.config import settings

logger = structlog.get_logger(__name__)

_BASE = "https://us.conversation.api.sinch.com/v1"


def _auth_header() -> dict:
    creds = base64.b64encode(
        f"{settings.SINCH_KEY_ID}:{settings.SINCH_KEY_SECRET}".encode()
    ).decode()
    return {"Authorization": f"Basic {creds}", "Content-Type": "application/json"}


class SinchClient:
    def __init__(self):
        self.project_id = settings.SINCH_PROJECT_ID
        self.app_id = settings.SINCH_APP_ID

    # ── Outbound ──────────────────────────────────────────────────────────────

    async def send_message(self, contact_id: str, text: str) -> dict:
        url = f"{_BASE}/projects/{self.project_id}/messages:send"
        payload = {
            "app_id": self.app_id,
            "recipient": {"contact_id": contact_id},
            "message": {"text_message": {"text": text}},
            "channel_priority_order": ["APPLEBC"],
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(url, json=payload, headers=_auth_header())
            if r.status_code not in (200, 201):
                logger.warning("Sinch send_message failed", status=r.status_code, body=r.text[:200])
            return r.json() if r.content else {}

    async def send_rich(self, contact_id: str, content: dict) -> dict:
        """
        Translate our internal rich-message dict into an Apple Messages native payload
        sent via Sinch explicit_channel_message.

        content shape (same as sunshine_client):
            {"type": "text", "text": "...", "actions": [
                {"type": "reply"|"postback", "text": "Done", "payload": "TASK_COMPLETE"},
                {"type": "link",   "text": "View Plan", "uri": "entropy://plan/today"},
            ]}
        """
        actions = content.get("actions", [])
        text = content.get("text", "")

        if not actions:
            return await self.send_message(contact_id, text)

        link_actions   = [a for a in actions if a.get("type") == "link"]
        button_actions = [a for a in actions if a.get("type") in ("reply", "postback")]

        # Build Apple native interactive payload
        if button_actions and not link_actions:
            apple_msg = self._reply_select(text, button_actions)
        elif link_actions and not button_actions:
            # Single link → rich link; multiple → list picker
            if len(link_actions) == 1:
                apple_msg = self._rich_link(text, link_actions[0])
            else:
                apple_msg = self._list_picker(text, link_actions)
        else:
            # Mixed — list picker covers all items
            apple_msg = self._list_picker(text, actions)

        url = f"{_BASE}/projects/{self.project_id}/messages:send"
        payload = {
            "app_id": self.app_id,
            "recipient": {"contact_id": contact_id},
            "message": {"explicit_channel_message": {"APPLEBC": json.dumps(apple_msg)}},
            "channel_priority_order": ["APPLEBC"],
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(url, json=payload, headers=_auth_header())
            if r.status_code not in (200, 201):
                logger.warning("Sinch send_rich failed, falling back to text",
                               status=r.status_code, body=r.text[:200])
                return await self.send_message(contact_id, text)
            return r.json() if r.content else {}

    async def send_typing(self, contact_id: str) -> None:
        """Best-effort typing indicator — suppresses errors silently."""
        url = f"{_BASE}/projects/{self.project_id}/conversations/{contact_id}/sendEvent"
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.post(url, json={
                    "app_id": self.app_id,
                    "event": {"composing_event": {}},
                }, headers=_auth_header())
        except Exception as e:
            logger.debug("Sinch typing indicator skipped", error=str(e))

    # ── Contact management ────────────────────────────────────────────────────

    async def get_or_create_conversation(self, external_id: str, display_name: str) -> str:
        """
        Create (or fetch) a Sinch contact for this Apple user.
        Returns the contact_id — stored as conversation_sid in imessage_activations.
        """
        url = f"{_BASE}/projects/{self.project_id}/contacts"
        payload = {
            "channel_identities": [{"channel": "APPLEBC", "identity": external_id}],
            "display_name": display_name,
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.post(url, json=payload, headers=_auth_header())
            data = r.json() if r.content else {}
            return data.get("id", "")

    # ── Apple message builders ────────────────────────────────────────────────

    @staticmethod
    def _reply_select(title: str, actions: list) -> dict:
        items = [
            {
                "identifier": a.get("payload", a.get("text", "")),
                "title": a.get("text", ""),
                "style": "default",
            }
            for a in actions[:10]
        ]
        return {
            "type": "interactive",
            "interactiveData": {
                "type": "replyselect",
                "header": {"style": "default", "title": title[:80] if title else ""},
                "group": [{"order": 0, "title": "", "items": items}],
            },
        }

    @staticmethod
    def _rich_link(text: str, action: dict) -> dict:
        return {
            "type": "richLink",
            "richLinkData": {
                "url": action.get("uri", ""),
                "title": action.get("text", text)[:80],
                "userInfo": {"sectionHeader": text[:80] if text else ""},
            },
        }

    @staticmethod
    def _list_picker(text: str, actions: list) -> dict:
        items = []
        for a in actions[:10]:
            item = {
                "identifier": a.get("payload") or a.get("uri") or a.get("text", ""),
                "title": a.get("text", ""),
                "style": "default",
            }
            if a.get("type") == "link" and a.get("uri"):
                item["identifier"] = a["uri"]
            items.append(item)
        return {
            "type": "interactive",
            "interactiveData": {
                "type": "listPicker",
                "header": {"style": "default", "title": text[:80] if text else ""},
                "group": [{"order": 0, "title": "", "items": items}],
            },
        }


@lru_cache(maxsize=1)
def get_sinch_client() -> SinchClient:
    return SinchClient()
