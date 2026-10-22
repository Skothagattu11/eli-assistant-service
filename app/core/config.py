from typing import Optional
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # ── Zendesk Sunshine Conversations (kept for reference, not active channel) ─
    SUNSHINE_APP_ID: str = ""
    SUNSHINE_KEY_ID: str = ""
    SUNSHINE_KEY_SECRET: str = ""
    SUNSHINE_WEBHOOK_SECRET: str = ""

    # ── Sinch Conversation API (active Apple Messages for Business channel) ───
    # Sign up at sinch.com → Conversation API → create app with APPLEBC channel
    SINCH_PROJECT_ID: str = ""
    SINCH_KEY_ID: str = ""
    SINCH_KEY_SECRET: str = ""
    SINCH_APP_ID: str = ""
    SINCH_WEBHOOK_SECRET: str = ""

    # ── SendBlue (proactive channel + expert relay) ────────────────────────
    # Unlike Sinch/Sunshine (Apple Messages for Business), Sendblue can OPEN a
    # conversation. That is why it exists here: every nudge in the messaging
    # action layer is proactive, and AMB is inbound-initiated by design.
    #
    # SENDBLUE_ENABLED is the kill switch. Sendblue is unofficial relative to
    # Apple's terms; if the number is suspended or deliverability degrades, this
    # flips to false and the scheduler falls back to the AMB clients without a
    # deploy.
    SENDBLUE_API_KEY: str = ""
    SENDBLUE_API_SECRET: str = ""
    SENDBLUE_ENABLED: bool = False
    SENDBLUE_FROM_NUMBER: str = ""        # E.164, e.g. +16175551234
    SENDBLUE_WEBHOOK_SECRET: str = ""     # shared secret on the inbound webhook
    SENDBLUE_STATUS_CALLBACK: str = ""    # absolute URL for delivery receipts

    # Eli group chats (eli_groups.py). Off: a message from any iMessage group is
    # ignored, which is also the safe answer to someone adding Eli's number to a
    # group before the feature is on.
    ELI_GROUPS_ENABLED: bool = False
    # On: Eli starts the iMessage group itself when the first invitee joins
    # (/api/send-group-message - needs the Sendblue plan that can create groups).
    # Off: the owner starts it in Messages with Eli's number and Eli adopts it.
    SENDBLUE_GROUP_CREATE: bool = False
    # Fair-use ceiling on Eli's replies per group per day. Plus is "unlimited";
    # this only stops a runaway thread.
    ELI_GROUP_DAILY: int = 200

    # Sent as X-Service-Token to hos-notification-system (its CC-03 check). Its
    # API_AUTH_MODE is 'report' today, so calls without it still land; set this
    # before that service moves to 'enforce'.
    NOTIFICATION_SERVICE_TOKEN: str = ""

    PERSONALIZATION_API_URL: str = "http://localhost:8002"
    PERSONALIZATION_SERVICE_KEY: str = ""   # Must match SERVICE_API_KEY on personalization API

    # The tool-using assistant. Off by default: it can hand a member a link
    # that writes to their account, so it should be switched on deliberately
    # per environment rather than by deploying.
    ASSISTANT_ENABLED: bool = False

    # Proactive texts about meals shown and never confirmed (draft_nudges).
    # Off by default: it is a new kind of unprompted text, so it is switched on
    # once the inline reminder has been watched in production.
    DRAFT_NUDGES_ENABLED: bool = False

    # hos-notification-system, for the push that follows a poke. Same service
    # and endpoint the app calls after fn_challenge_poke.
    NOTIFICATION_API_URL: str = "https://hos-notification-system-000000000000.us-central1.run.app"

    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""
    SUPABASE_SERVICE_KEY: str = ""   # service-role key; preferred by get_supabase() when set

    ANTHROPIC_API_KEY: str = ""

    # ── Local scan diagnostics ────────────────────────────────────────────────
    # When set to a directory path, /extract-label and /estimate-item write the
    # received image plus the model's parsed response to that directory, named
    # by outcome, so a failing capture can actually be looked at.
    #
    # Intentionally empty by default and NOT set on Cloud Run: user photos are
    # processed in memory and discarded in production. This exists to answer
    # "what failed and where" on a developer machine only.
    SCAN_DEBUG_DIR: str = ""

    # ── FatSecret Platform API ─────────────────────────────────────────────────
    # Credentials stay server-side only — never ship in the mobile app bundle.
    # Register this service's egress IP under Manage API Keys → IP Restrictions
    # in the FatSecret console before enabling; Cloud Run needs a VPC connector
    # with Cloud NAT and a reserved static address for a stable egress IP.
    FATSECRET_CLIENT_ID: str = ""
    FATSECRET_CLIENT_SECRET: str = ""

    # ── January AI Nutrition Intelligence API ─────────────────────────────────
    # sk- partner API key, backend-only (never ships in the app bundle).
    # Empty = January disabled everywhere; photo-meal uses pure Gemini.
    JANUARY_API_KEY: str = ""

    # Photo analysis is gated separately from search and glucose estimate.
    #
    # A single key switched on all three, including uploading a user's meal
    # photo to January — so turning on food search meant shipping images to a
    # third party as a side effect. The retention terms for our tier are the
    # open question, and they only concern images, so the image path is the
    # only thing that needs to wait on them.
    #
    # Off by default: the safe state is the one you get by forgetting to set
    # something. Set to true only once retention is confirmed.
    JANUARY_PHOTO_ENABLED: bool = False

    # ── BigQuery scan analytics ────────────────────────────────────────────────
    # No credentials needed on Cloud Run — uses the attached service account.
    GCP_PROJECT: str = "your-gcp-project"
    BQ_DATASET: str = "hos_analytics"
    BQ_TABLE: str = "scan_events"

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
    # The first key only. During a rotation the setting holds two and sending the
    # raw string would send both as one value that matches nothing.
    from app.core.auth import primary_service_key  # noqa: PLC0415

    key = primary_service_key()
    if key:
        headers["X-Service-Key"] = key
    if user_auth_token:
        headers["Authorization"] = f"Bearer {user_auth_token}"
    return headers
