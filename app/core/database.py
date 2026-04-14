from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from supabase import create_client, Client
from app.core.config import settings

_client: Client | None = None


def get_supabase() -> Client:
    global _client
    if _client is None:
        _client = create_client(settings.SUPABASE_URL, settings.SUPABASE_KEY)
    return _client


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
