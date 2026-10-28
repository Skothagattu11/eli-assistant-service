"""The day outlook and trend data, built ahead of the question.

WHY

The readiness detail API reads every wearable day in the window from Open
Wearables before it answers, and measured 13-35 s on 2026-10-28. Asked live,
that is the wait for "What's my day outlook?", and again for every follow-up
about a trend. The numbers do not change between the morning and the question,
so they are built once in the background and read from `daily_outlooks`.

WHAT IS STORED

Per member per local day: the 30-day readiness payload (every vital, daily,
beside their usual) and trends.week_compare of it. Numbers only — no model is
called here, and nothing a model wrote is stored. The reply is still written
when they ask, from these numbers, through the gateway like any other turn.

WHEN

`run_due` (every 15 minutes, from the reminder scheduler) builds a row for each
member with recent readiness once their local time passes BUILD_FROM_HOUR, and
rebuilds it while last night's sleep has not arrived yet, because a watch often
syncs after the member is up. A turn that finds no row for today builds one
live, the old way, and stores it.
"""
from __future__ import annotations

import asyncio
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import structlog

logger = structlog.get_logger(__name__)

#: Window stored: the most any trend tool asks for.
WINDOW_DAYS = 30

#: Local hour from which today's row is built. Early enough to be ready before
#: most people open the app, late enough that most watches have synced the night.
BUILD_FROM_HOUR = 5

#: Until this local hour, a row without last night's sleep is rebuilt, at most
#: once per RETRY_MINUTES. After it, the night is not coming.
RETRY_UNTIL_HOUR = 13
RETRY_MINUTES = 45

#: Members are built two at a time: each build is one slow API call, and three
#: at once pushed each one to 42-75 s on 2026-10-28.
CONCURRENCY = 2

#: How long a background build waits for the readiness window. Nobody is waiting
#: on it, so it can outlast the live path's 40 s: the first run timed out on
#: every member at 40 s while the API answered in 42-75 s.
BUILD_TIMEOUT_S = 180.0

#: A member whose build failed (no data, or the API down) is not tried again
#: for this long, so one 404 is not retried every 15 minutes all day.
FAILED_COOLDOWN_S = 2 * 3600

#: Members with a readiness score in this many days are built for.
ACTIVE_DAYS = 7


def _db():
    from app.core.database import get_supabase  # noqa: PLC0415

    return get_supabase()


def _tz(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo(name or "America/New_York")
    except Exception:  # noqa: BLE001
        return ZoneInfo("America/New_York")


def _local_now(user_id: str) -> datetime:
    from app.core.database import get_user_local_date  # noqa: PLC0415

    _day, tz_name = get_user_local_date(user_id)
    return datetime.now(_tz(tz_name))


def has_last_night(summary: Dict[str, Any]) -> bool:
    return any(r.get("metric") == "sleep" and r.get("when") == "last night"
               for r in summary.get("last_day") or [])


# ── read ────────────────────────────────────────────────────────────────────

def _row(user_id: str, day: date) -> Optional[Dict[str, Any]]:
    try:
        rows = (_db().table("daily_outlooks").select("payload,summary,has_last_night,built_at")
                .eq("user_id", user_id).eq("local_date", day.isoformat()).limit(1).execute()).data
        return rows[0] if rows else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("daily_outlook.read_failed", error=str(exc)[:160])
        return None


async def today(user_id: str) -> Optional[Dict[str, Any]]:
    """Today's stored row, or None. Never builds: for turns that only want the
    numbers if they are already there."""
    now = await asyncio.to_thread(_local_now, user_id)
    return await asyncio.to_thread(_row, user_id, now.date())


# ── build ───────────────────────────────────────────────────────────────────

def _store(user_id: str, day: date, payload: Dict[str, Any], summary: Dict[str, Any]) -> None:
    try:
        _db().table("daily_outlooks").upsert({
            "user_id": user_id, "local_date": day.isoformat(),
            "payload": payload, "summary": summary,
            "has_last_night": has_last_night(summary),
            "built_at": datetime.now(timezone.utc).isoformat(),
        }, on_conflict="user_id,local_date").execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("daily_outlook.store_failed", error=str(exc)[:160])


#: user_id -> monotonic time of the last failed build (this instance only).
_failed: Dict[str, float] = {}


async def build(user_id: str, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Fetch the window, compute the outlook, store both. Returns the row shape
    ({"payload", "summary"}) or None when the data did not load.

    `timeout` is the live path's 40 s unless the caller can wait longer."""
    from app.services import trends  # noqa: PLC0415
    from app.services.assistant_tools import _readiness_window  # noqa: PLC0415

    now = await asyncio.to_thread(_local_now, user_id)
    payload = await _readiness_window(user_id, WINDOW_DAYS, timeout=timeout)
    if payload is None:
        _failed[user_id] = time.monotonic()
        return None
    _failed.pop(user_id, None)
    summary = trends.week_compare(payload, now.date())
    await asyncio.to_thread(_store, user_id, now.date(), payload, summary)
    logger.info("daily_outlook.built", last_night=has_last_night(summary),
                weeks=len(summary["this_week_vs_last_week"]))
    return {"payload": payload, "summary": summary, "has_last_night": has_last_night(summary)}


async def today_or_build(user_id: str) -> Optional[Dict[str, Any]]:
    """Today's row, built now if there is none yet."""
    row = await today(user_id)
    return row if row else await build(user_id)


# ── the background job ──────────────────────────────────────────────────────

def _due(now_local: datetime, row: Optional[Dict[str, Any]]) -> bool:
    """Whether this member's row should be (re)built at this local time."""
    if now_local.hour < BUILD_FROM_HOUR:
        return False
    if row is None:
        return True
    if row.get("has_last_night") or now_local.hour >= RETRY_UNTIL_HOUR:
        return False
    try:
        built = datetime.fromisoformat(str(row["built_at"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return True
    return datetime.now(timezone.utc) - built >= timedelta(minutes=RETRY_MINUTES)


def _candidates() -> List[Dict[str, Any]]:
    """Members with recent readiness, their timezone, and any rows already built
    for the dates their today could be."""
    db = _db()
    since = (date.today() - timedelta(days=ACTIVE_DAYS)).isoformat()
    ids = sorted({r["user_id"] for r in (db.table("hos_daily_scores").select("user_id")
                                         .gte("score_date", since).execute()).data or []})
    if not ids:
        return []
    tzs = {r["user_id"]: r.get("timezone") for r in (db.table("user_profiles")
                                                    .select("user_id,timezone")
                                                    .in_("user_id", ids).execute()).data or []}
    window = [(date.today() + timedelta(days=k)).isoformat() for k in (-1, 0, 1)]
    rows = {(r["user_id"], str(r["local_date"])[:10]): r
            for r in (db.table("daily_outlooks").select("user_id,local_date,has_last_night,built_at")
                      .in_("user_id", ids).in_("local_date", window).execute()).data or []}
    out = []
    for uid in ids:
        now_local = datetime.now(_tz(tzs.get(uid)))
        out.append({"user_id": uid, "now": now_local,
                    "row": rows.get((uid, now_local.date().isoformat()))})
    return out


async def run_due() -> int:
    """Build every row that is due. Returns how many were built."""
    try:
        members = await asyncio.to_thread(_candidates)
    except Exception as exc:  # noqa: BLE001
        logger.error("daily_outlook.candidates_failed", error=str(exc)[:160])
        return 0
    cooled = time.monotonic() - FAILED_COOLDOWN_S
    due = [m["user_id"] for m in members
           if _due(m["now"], m["row"]) and _failed.get(m["user_id"], cooled - 1) < cooled]
    if not due:
        return 0
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(uid: str) -> bool:
        async with gate:
            try:
                return await build(uid, timeout=BUILD_TIMEOUT_S) is not None
            except Exception as exc:  # noqa: BLE001
                logger.warning("daily_outlook.build_failed", error=str(exc)[:160])
                return False

    built = sum(await asyncio.gather(*(one(u) for u in due)))
    logger.info("daily_outlook.run", due=len(due), built=built)
    return built


# ── trend tools on the stored window ────────────────────────────────────────

def window(payload: Dict[str, Any], days: int) -> Dict[str, Any]:
    """The stored 30-day payload cut to its last `days` days, the shape the API
    returns for ?days=N, so trends.summarise and correlate read it unchanged."""
    def last(values: List[Any]) -> List[Any]:
        return list(values or [])[-days:]

    out = dict(payload)
    out["history"] = last(payload.get("history"))
    for key in ("metrics", "more_metrics"):
        if key in payload:
            out[key] = [{**m, "values": last(m.get("values"))} for m in payload.get(key) or []]
    return out
