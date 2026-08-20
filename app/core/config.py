from typing import Optional
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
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
    PERSONALIZATION_SERVICE_KEY: str = ""   # Must match SERVICE_API_KEY on personalization API

    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""

    ANTHROPIC_API_KEY: str = ""

    # ── FatSecret Platform API ─────────────────────────────────────────────────
    # Credentials stay server-side only — never ship in the mobile app bundle.
    # Register this service's egress IP under Manage API Keys → IP Restrictions
    # in the FatSecret console before enabling; Cloud Run needs a VPC connector
    # with Cloud NAT and a reserved static address for a stable egress IP.
    FATSECRET_CLIENT_ID: str = ""
    FATSECRET_CLIENT_SECRET: str = ""

    EXPERT_RELAY_ENABLED: bool = True
    IMAGE_RELAY_ENABLED: bool = False

    PORT: int = 8004

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()


def get_p_headers(user_auth_token: Optional[str] = None) -> dict:
    """Headers for personalization API calls. Adds X-Service-Key + optional user JWT."""
    headers: dict = {}
    if settings.PERSONALIZATION_SERVICE_KEY:
        headers["X-Service-Key"] = settings.PERSONALIZATION_SERVICE_KEY
    if user_auth_token:
        headers["Authorization"] = f"Bearer {user_auth_token}"
    return headers
