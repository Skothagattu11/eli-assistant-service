#!/usr/bin/env python
"""Render a member's morning digest without sending it.

WHAT THIS IS FOR

`digest.build_morning` is deterministic — no model composes the text — so the
only way it can be wrong is the data going in. This prints that data beside the
message it produces, from the real sources the scheduler reads, so a bad line
can be traced to the number behind it rather than guessed at.

IT NEVER SENDS. There is no Sendblue client in this file. That is deliberate:
the thing you want to check before switching a 07:00 broadcast on is exactly the
thing that must not broadcast while you check it.

USAGE

    # the key is not in .env on purpose — pass it in for the run
    export PERSONALIZATION_SERVICE_KEY=$(gcloud run services describe \
      hos-personalization-api --region=us-central1 --project=your-gcp-project \
      --format="value(spec.template.spec.containers[0].env.filter('name:SERVICE_API_KEY').extract('value'))" \
      | tr -d "[]' ")

    python scripts/morning_preview.py --email you@example.com
    python scripts/morning_preview.py --user <uuid> --date 2026-10-01
    python scripts/morning_preview.py --all          # every active Sendblue member

WHAT IT SHOWS

Four blocks per member: where each input came from, the inputs themselves, the
rendered text, and which sections were dropped and why. A dropped section is the
interesting half — "no readiness" and "readiness 0" look identical in a message
and could not be more different in the data.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import httpx  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.database import get_supabase  # noqa: E402
from app.services import digest
from app.services.reminder_scheduler import (  # noqa: E402
    _morning_extras,
    _SUMMARY_ALLOWLIST,
    log_writer,
)
from app.services.context_service import ContextService  # noqa: E402

BAR = "=" * 74


def _resolve_user(email: str | None, user_id: str | None) -> str | None:
    if user_id:
        return user_id
    db = get_supabase()
    try:
        rows = (
            db.table("user_profiles").select("user_id, email")
            .ilike("email", email or "").limit(1).execute()
        ).data or []
        if rows:
            return str(rows[0]["user_id"])
    except Exception as exc:  # noqa: BLE001
        print(f"  profile lookup failed: {exc}")
    return None


def _active_members() -> list[dict]:
    """Every member the scheduler would consider — the same filter it uses."""
    db = get_supabase()
    try:
        return (
            db.table("imessage_activations")
            .select("user_id, phone_number")
            .eq("channel", "sendblue").eq("active", True)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        print(f"  activation read failed: {exc}")
        return []


async def _vitals(user_id: str, day: str) -> dict:
    """The snapshot, fetched exactly as a service would.

    Two steps because `/api/v1/vitals/{date}` is link-or-member authenticated and
    a service has neither: mint the member's own short code with the service key,
    then present it. Same path assistant_tools uses for every link it sends.
    """
    base = settings.PERSONALIZATION_API_URL.rstrip("/")
    key = os.environ.get("PERSONALIZATION_SERVICE_KEY") or settings.PERSONALIZATION_SERVICE_KEY
    if not key:
        return {"_error": "no PERSONALIZATION_SERVICE_KEY — see the usage note above"}
    try:
        async with httpx.AsyncClient(timeout=30.0) as c:
            r = await c.post(f"{base}/api/v1/vitals/link",
                             headers={"x-service-key": key}, json={"user_id": user_id})
            if r.status_code != 200:
                return {"_error": f"mint failed: HTTP {r.status_code}"}
            token = (r.json() or {}).get("token")
            if not token:
                return {"_error": "mint returned no token"}
            r = await c.get(f"{base}/api/v1/vitals/{day}", headers={"x-vitals-token": token})
            if r.status_code != 200:
                return {"_error": f"snapshot failed: HTTP {r.status_code}"}
            return r.json() or {}
    except Exception as exc:  # noqa: BLE001
        return {"_error": f"unreachable: {str(exc)[:120]}"}


def _classes_this_week(user_id: str, today: date) -> int | None:
    """Logged classes since Monday. None when the table cannot be read, so the
    trend line is dropped rather than reported as zero."""
    monday = (today - timedelta(days=today.weekday())).isoformat()
    try:
        rows = (
            get_supabase().table("club_class_logs").select("log_date")
            .eq("user_id", user_id).gte("log_date", monday).execute()
        ).data or []
        return len(rows)
    except Exception:  # noqa: BLE001
        return None


def _reminders(user_id: str) -> list:
    """Read-only, and only so the preview shows the steer yielding to one."""
    try:
        rows = (
            get_supabase().table("user_task_reminders")
            .select("task_name, remind_at_time").eq("user_id", user_id)
            .eq("is_active", True).execute()
        ).data or []
        return [{"what": r.get("task_name"), "at": (r.get("remind_at_time") or "")[:5]}
                for r in rows if r.get("task_name")]
    except Exception:  # noqa: BLE001
        return []


async def preview(user_id: str, day: str, show_reminders: bool) -> None:
    d = datetime.strptime(day, "%Y-%m-%d").date()
    yday = (d - timedelta(days=1)).isoformat()

    snap = await _vitals(user_id, day)
    readiness = snap.get("readiness") if "_error" not in snap else None
    petals = snap.get("petals") if "_error" not in snap else None

    today_log = log_writer.get_day(user_id, day)
    yesterday_log = log_writer.get_day(user_id, yday)
    classes = _classes_this_week(user_id, d)
    reminders = _reminders(user_id) if show_reminders else []

    ctx = None
    try:
        ctx = await ContextService().fetch(user_id, day)
    except Exception as exc:  # noqa: BLE001
        print(f"  context fetch failed: {str(exc)[:120]}")

    total_min = None
    if ctx and ctx.tasks:
        mins = [t.get("duration_minutes") or 0 for t in ctx.tasks]
        total_min = sum(int(m) for m in mins if m) or None

    print(f"\n{BAR}\n  {user_id}   {day}\n{BAR}")

    print("\n  WHERE EACH INPUT CAME FROM")
    print(f"    readiness, petals   GET /api/v1/vitals/{day}  (minted token)")
    print( "    yesterday           log_writer.get_day(user, yesterday)")
    print( "    today's plan        ContextService.fetch -> protocol, tasks")
    print( "    classes this week   club_class_logs since Monday")
    print( "    reminders           user_task_reminders (active)")

    print("\n  DATA IN")
    if "_error" in snap:
        print(f"    vitals            !! {snap['_error']}")
    else:
        conf = (readiness or {}).get("confidence")
        print(f"    readiness.score       {(readiness or {}).get('score')}")
        print(f"    readiness.delta       {(readiness or {}).get('delta')}")
        print(f"    readiness.confidence  {conf!r}"
              f"{'   <-- NO score available; score is a placeholder 0' if conf == 'none' else ''}")
        worst = digest._furthest_behind(petals)
        print(f"    furthest behind       {(worst or {}).get('id')} "
              f"at {(worst or {}).get('progress')}")
    print(f"    sleep_hours           {getattr(ctx, 'sleep_duration_hours', None)}")
    print(f"    weight logged today   {today_log.get('weight_kg') is not None}")
    print(f"    yesterday meals       {len(yesterday_log.get('meals') or [])}")
    print(f"    yesterday water_ml    {yesterday_log.get('water_ml')}")
    print(f"    yesterday kcal        {(yesterday_log.get('day_totals') or {}).get('calories')}")
    print(f"    classes this week     {classes}")
    print(f"    protocol              {getattr(ctx, 'protocol_name', None)!r}")
    print(f"    tasks / minutes       {len(getattr(ctx, 'tasks', []) or [])} / {total_min}")
    print(f"    active reminders      {len(reminders)}")

    # THE SCHEDULER'S OWN INPUTS, NOT A SECOND SET OF THEM.
    #
    # This used to assemble its arguments by hand, and had drifted: it knew
    # nothing of challenges or coach protocols, so the preview showed a message
    # with sections the member would actually receive simply missing. A preview
    # that renders a subset of the real thing is worse than no preview, because it
    # is trusted.
    #
    # _morning_extras is what the 07:00 job calls. Using it means the only things
    # assembled here are the three the job reads from elsewhere — the night, the
    # scale and the reminders — and anything added to the digest in future appears
    # here without this file being touched.
    # THE ROLLOUT GATE IS NOT A PREVIEW GATE.
    #
    # _morning_extras returns {} for anyone outside MORNING_SUMMARY_USER_IDS, and
    # that variable lives in Cloud Run, not in .env — so run locally this script
    # silently rendered the stripped-down fallback digest (no readiness, no
    # challenges, no coach, no protocol) and labelled it as the member's message.
    # The same class of mistake as the one above: a preview that is a subset of
    # the real thing, and trusted.
    #
    # Scoped to the one member being previewed rather than "*", so this cannot
    # turn into a way of previewing a digest nobody is enrolled in and believing
    # it ships.
    os.environ[_SUMMARY_ALLOWLIST] = str(user_id)

    extras = await _morning_extras(user_id, day, ctx)
    if "sun" not in extras:
        # _morning_extras only fetches the window for allowlisted members; this
        # script exists to look at the message, so fetch it regardless.
        extras["sun"] = await _sun_window(user_id)

    slept = extras.pop("sleep_hours", None)
    sun = extras.get("sun")
    print(f"    sun window            {sun}")
    ch = extras.get("challenges") or []
    print(f"    challenges            {len(ch)}"
          + (f"  ({sum(1 for c in ch if (c.get('today') or {}).get('counted'))} already done today)"
             if ch else "  <- none came back; is the endpoint deployed?"))
    coach = extras.get("coach") or []
    print(f"    coach protocols       {len(coach)}"
          f"  ({sum(1 for c in coach if c.get('tasks'))} with a session today)")
    if slept is not None:
        print(f"    sleep (vitals petal)  {slept}h  <- overrides ctx")

    text = digest.build_morning(
        sleep_hours=(slept if slept is not None
                     else getattr(ctx, "sleep_duration_hours", None)),
        weight_logged=today_log.get("weight_kg") is not None,
        link="https://entropylifestyle.com/m#<code>",
        reminders=reminders,
        # Everything due today, which is what the Today section previews. The
        # scheduler passes the same list.
        agenda=reminders,
        **extras,
    )

    print("\n  MESSAGE OUT")
    if not text:
        print("    (nothing would send)")
    else:
        for line in text.split("\n"):
            print(f"    | {line}")
        prose = [l for l in text.split("\n") if l and not l.startswith("http")]
        sections = [t for t in ("Yesterday", "Today", "Not logged yet")
                    if f"\n{t}\n" in text]
        print(f"\n    {len(prose)} line(s), sections: "
              f"{', '.join(sections) or 'none'}"
              f"{'  <-- unexpectedly long' if len(prose) > 20 else ''}")

    print("\n  WHAT WAS DROPPED, AND WHY")
    if not digest.readiness_line(readiness, petals):
        why = ("confidence is 'none' — no score could be computed, so the text asks "
               "for sleep instead" if readiness else "no vitals snapshot")
        print(f"    readiness         {why}")
    if not digest.yesterday_bullets(yesterday_log, classes):
        print( "    yesterday         nothing logged; a recap of nothing is a scolding")
        print( "                      (the backfill offer appears under 'Not logged yet')")
    if not digest.today_bullets(
            protocol_name=getattr(ctx, 'protocol_name', '') or '',
            task_count=len(getattr(ctx, 'tasks', []) or []),
            reminders=reminders, sun=sun):
        print( "    today             no protocol, no tasks, no reminders, no sun window")
    if not digest.sun_bullet(sun):
        why = {"no_location": "no home location saved",
               "no_uv": "UV fetch failed or returned nothing"}.get(
                   (sun or {}).get("reason"), "not fetched")
        print(f"    sun               {why}")


async def _sun_window(user_id: str) -> dict | None:
    """Today's best sun window, read the way the scheduler reads it.

    None on any failure, which is also what the scheduler does — the line is
    dropped rather than the message.
    """
    import httpx

    from app.core.config import get_p_headers, settings

    try:
        base = settings.PERSONALIZATION_API_URL.rstrip("/")
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(f"{base}/api/v1/vitamin-d/best-window/{user_id}",
                            headers=get_p_headers())
        if r.status_code != 200:
            return {"available": False, "reason": f"http_{r.status_code}"}
        return r.json()
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": f"error: {str(exc)[:80]}"}


async def main() -> None:
    ap = argparse.ArgumentParser(description="Preview a morning digest. Sends nothing.")
    ap.add_argument("--user", help="user_id (uuid)")
    ap.add_argument("--email", help="look the user_id up by email")
    ap.add_argument("--date", default=date.today().isoformat(), help="YYYY-MM-DD")
    ap.add_argument("--all", action="store_true", help="every active Sendblue member")
    ap.add_argument("--no-reminders", action="store_true",
                    help="ignore active reminders, to see the steer line")
    args = ap.parse_args()

    if args.all:
        members = _active_members()
        print(f"{len(members)} active Sendblue member(s)")
        for m in members:
            await preview(str(m["user_id"]), args.date, not args.no_reminders)
        return

    uid = _resolve_user(args.email, args.user)
    if not uid:
        print("no user — pass --user <uuid>, --email <addr>, or --all")
        raise SystemExit(1)
    await preview(uid, args.date, not args.no_reminders)


if __name__ == "__main__":
    asyncio.run(main())
