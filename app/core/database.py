from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from supabase import create_client, Client
from app.core.config import settings

_client: Client | None = None


def get_supabase() -> Client:
    global _client
    if _client is None:
        # Server-side service: prefer the service-role key so RLS-protected
        # tables (e.g. user_nutrition_goals) are readable. Falls back to the
        # anon key when no service key is configured.
        key = settings.SUPABASE_SERVICE_KEY or settings.SUPABASE_KEY
        _client = create_client(settings.SUPABASE_URL, key)
    return _client


def new_auth_client() -> Client:
    """A throwaway client for auth calls that sign someone in.

    Never the shared one. supabase-py listens for its own SIGNED_IN event and
    swaps the client's PostgREST Authorization header to that user's JWT, so a
    verify_otp on get_supabase() turned the whole process into that member:
    every later read and write ran under their RLS, and messaging_onboarding
    (RLS on, no policies) refused the write that should have moved them to
    awaiting_name — silently, because _save only logs.
    """
    from supabase import ClientOptions  # noqa: PLC0415

    key = settings.SUPABASE_KEY or settings.SUPABASE_SERVICE_KEY
    return create_client(
        settings.SUPABASE_URL, key,
        options=ClientOptions(auto_refresh_token=False, persist_session=False),
    )


def get_user_local_date(user_id: str, db: Client | None = None) -> tuple[str, str]:
    """
    Return (today_str, tz_name) using the user's timezone from user_profiles.
    Falls back to America/New_York if not found.
    """
    tz_name = "America/New_York"
    try:
        if db is None:
            db = get_supabase()
        row = (
            db.table("user_profiles")
            .select("timezone")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if row.data and row.data[0].get("timezone"):
            tz_name = row.data[0]["timezone"]
    except Exception:
        pass
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("America/New_York")
    now = datetime.now(tz)
    return now.strftime("%Y-%m-%d"), tz_name
