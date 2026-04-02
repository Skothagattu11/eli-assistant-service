import structlog
from twilio.rest import Client
from app.core.config import settings

logger = structlog.get_logger(__name__)


class TwilioClient:
    def __init__(self):
        self._client = Client(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN)
        self._service_sid = settings.TWILIO_CONVERSATIONS_SERVICE_SID
        self._messaging_service_sid = settings.TWILIO_MESSAGING_SERVICE_SID

    def create_conversation_for_user(self, phone_number: str, user_id: str) -> str:
        """Create a Twilio Conversation and add user's phone as SMS participant.
        Returns conversation_sid."""
        conversation = self._client.conversations.v1.conversations.create(
            friendly_name=f"user-{user_id}",
            messaging_service_sid=self._messaging_service_sid,
        )
        self._client.conversations.v1.conversations(conversation.sid).participants.create(
            messaging_binding_address=phone_number,
            messaging_binding_proxy_address=settings.TWILIO_FROM_NUMBER,
        )
        logger.info("Created conversation", user_id=user_id, conversation_sid=conversation.sid)
        return conversation.sid

    def send_message(self, conversation_sid: str, body: str) -> bool:
        """Send a text message to a conversation. Returns True on success."""
        try:
            self._client.conversations.v1.conversations(conversation_sid).messages.create(
                author="system",
                body=body,
            )
            return True
        except Exception as e:
            logger.error("Twilio send failed", conversation_sid=conversation_sid, error=str(e))
            return False


_twilio_client: TwilioClient | None = None


def get_twilio_client() -> TwilioClient:
    global _twilio_client
    if _twilio_client is None:
        _twilio_client = TwilioClient()
    return _twilio_client
