"""
Zendesk Sunshine Conversations v2 client.

Auth:  Basic auth — base64(keyId:keySecret)
Docs:  https://developer.zendesk.com/api-reference/conversations/sunshine-conversations-api/

Key IDs/secrets are created in the Zendesk dashboard under
  Settings → Sunshine Conversations → API Keys
"""
import base64
import structlog
import httpx

from app.core.config import settings

logger = structlog.get_logger(__name__)

_BASE = "https://api.smooch.io"


def _auth_header() -> dict:
    creds = f"{settings.SUNSHINE_KEY_ID}:{settings.SUNSHINE_KEY_SECRET}"
    token = base64.b64encode(creds.encode()).decode()
    return {"Authorization": f"Basic {token}", "Content-Type": "application/json"}


class SunshineClient:
    """Thin async wrapper around the Sunshine Conversations v2 REST API."""

    def __init__(self):
        self._app_id = settings.SUNSHINE_APP_ID

    async def get_or_create_conversation(self, external_id: str, display_name: str = "") -> str:
        """
        Ensure a user + personal conversation exists for this external_id.
        Returns the conversation_id.

        Flow:
          1. POST /v2/apps/{appId}/users  (idempotent via externalId)
          2. GET  /v2/apps/{appId}/users/{userId}/conversations
          3. If none, POST /v2/apps/{appId}/conversations
        """
        headers = _auth_header()
        async with httpx.AsyncClient(timeout=10.0) as client:
            # 1 — create/get user
            user_payload = {"externalId": external_id}
            if display_name:
                user_payload["profile"] = {"displayName": display_name}

            r = await client.post(
                f"{_BASE}/v2/apps/{self._app_id}/users",
                headers=headers,
                json=user_payload,
            )
            if r.status_code not in (200, 201, 409):
                raise RuntimeError(f"Sunshine create user failed: {r.status_code} {r.text[:200]}")

            # 409 = already exists → fetch by externalId
            if r.status_code == 409:
                r2 = await client.get(
                    f"{_BASE}/v2/apps/{self._app_id}/users/{external_id}",
                    headers=headers,
                )
                r2.raise_for_status()
                sun_user_id = r2.json()["user"]["_id"]
            else:
                sun_user_id = r.json()["user"]["_id"]

            # 2 — list conversations for this user
            r3 = await client.get(
                f"{_BASE}/v2/apps/{self._app_id}/users/{sun_user_id}/conversations",
                headers=headers,
            )
            if r3.status_code == 200:
                convs = r3.json().get("conversations", [])
                if convs:
                    return convs[0]["id"]

            # 3 — create a personal conversation
            r4 = await client.post(
                f"{_BASE}/v2/apps/{self._app_id}/conversations",
                headers=headers,
                json={"type": "personal", "participants": [{"userId": sun_user_id}]},
            )
            r4.raise_for_status()
            conv_id = r4.json()["conversation"]["id"]
            logger.info("Sunshine conversation created", external_id=external_id, conversation_id=conv_id)
            return conv_id

    async def send_message(self, conversation_id: str, text: str) -> bool:
        """Send a text message from the business to a conversation."""
        return await self._send(conversation_id, {"type": "text", "text": text})

    async def send_rich(self, conversation_id: str, content: dict) -> bool:
        """Send any structured message (text+actions, carousel, list, form)."""
        return await self._send(conversation_id, content)

    async def send_with_buttons(self, conversation_id: str, text: str,
                                buttons: list[dict]) -> bool:
        """Send text with quick-reply buttons. Falls back to plain text if empty."""
        content = {"type": "text", "text": text}
        if buttons:
            content["actions"] = buttons
        return await self._send(conversation_id, content)

    async def send_typing(self, conversation_id: str) -> None:
        """Send typing indicator before processing a response."""
        if conversation_id.startswith("SCtest_"):
            return
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                await client.post(
                    f"{_BASE}/v2/apps/{self._app_id}/conversations/{conversation_id}/activity",
                    headers=_auth_header(),
                    json={"author": {"type": "business"}, "type": "typing:start"},
                )
        except Exception:
            pass  # Non-critical

    async def _send(self, conversation_id: str, content: dict) -> bool:
        """Internal: post a message with any content type."""
        if conversation_id.startswith("SCtest_"):
            logger.info("Sunshine test mode — message not sent", conversation_id=conversation_id)
            return True
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.post(
                    f"{_BASE}/v2/apps/{self._app_id}/conversations/{conversation_id}/messages",
                    headers=_auth_header(),
                    json={
                        "author": {"type": "business"},
                        "content": content,
                    },
                )
                if r.status_code in (200, 201):
                    return True
                logger.error("Sunshine send failed", conversation_id=conversation_id,
                             status=r.status_code, body=r.text[:200])
                return False
        except Exception as e:
            logger.error("Sunshine send exception", conversation_id=conversation_id, error=str(e))
            return False


_client: SunshineClient | None = None


def get_sunshine_client() -> SunshineClient:
    global _client
    if _client is None:
        _client = SunshineClient()
    return _client
