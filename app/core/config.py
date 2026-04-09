from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # ── Twilio (SMS channel) ───────────────────────────────────────────────
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_CONVERSATIONS_SERVICE_SID: str = ""
    TWILIO_MESSAGING_SERVICE_SID: str = ""
    TWILIO_FROM_NUMBER: str = ""

    # ── Zendesk Sunshine Conversations (Apple Messages for Business) ───────
    # Create API keys in: Zendesk dashboard → Sunshine Conversations → API Keys
    SUNSHINE_APP_ID: str = ""
    SUNSHINE_KEY_ID: str = ""
    SUNSHINE_KEY_SECRET: str = ""
    # Set when creating the webhook in Sunshine dashboard (shared secret / API key)
    SUNSHINE_WEBHOOK_SECRET: str = ""

    # ── SendBlue (expert relay) ────────────────────────────────────────────
    SENDBLUE_API_KEY: str = ""
    SENDBLUE_API_SECRET: str = ""

    PERSONALIZATION_API_URL: str = "http://localhost:8002"

    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""

    ANTHROPIC_API_KEY: str = ""
    GEMINI_API_KEY: str = ""

    EXPERT_RELAY_ENABLED: bool = True
    IMAGE_RELAY_ENABLED: bool = False

    PORT: int = 8004

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()
