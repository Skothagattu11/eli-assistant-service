#!/usr/bin/env python
"""Send one member their morning summary now, out of schedule.

WHY THIS IS SEPARATE FROM THE SCHEDULER

The scheduler decides WHETHER to send: it waits for the member's wake window,
checks the once-a-day guard, and skips anyone not on the allowlist. All three of
those are correct for a 07:00 broadcast and all three are in the way when you want
to look at one real message on one real handset.

So this skips the window and the allowlist, and is honest about the guard rather
than ignoring it: it tells you whether today's summary has already gone out, and
refuses to send a second copy unless you say so. A member getting the same digest
twice in a morning is the exact noise the three-digest design exists to avoid.

IT PRINTS BEFORE IT SENDS. --send is required to deliver anything; without it this
is morning_preview with the real link minted. The default is deliberately the safe
one, because the argument that makes it send is one keystroke from the argument
that does not.

USAGE

    python scripts/send_morning_now.py --phone 5551234567
    python scripts/send_morning_now.py --phone 5551234567 --send
    python scripts/send_morning_now.py --phone 5551234567 --send --again
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _digits(s: str | None) -> str:
    return "".join(c for c in (s or "") if c.isdigit())


def _find_member(phone: str, db) -> dict | None:
    """The activation row for a number, matched on its last ten digits.

    Sendblue stores E.164 (+1...), a human types ten digits, and comparing the
    strings misses. This is also the check that stops this script texting a
    stranger: no activation row, no send.
    """
    want = _digits(phone)[-10:]
    rows = (db.table("imessage_activations").select("*").execute()).data or []
    for r in rows:
        if _digits(r.get("phone_number")).endswith(want):
            return r
    return None


async def _sun_window(user_id: str) -> dict | None:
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


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--phone", required=True, help="the member's number, any format")
    ap.add_argument("--send", action="store_true",
                    help="actually deliver it (default is preview only)")
    ap.add_argument("--again", action="store_true",
                    help="send even though today's summary already went out")
    args = ap.parse_args()

    from app.core.database import get_supabase, get_user_local_date
    from app.crud.sessions import get_session
    from app.services import digest, log_writer
    from app.services.context_service import ContextService
    from app.services.reminder_scheduler import (
        _already_sent, _due_reminders, _digest_link, _morning_extras,
    )

    db = get_supabase()
    act = _find_member(args.phone, db)
    if not act:
        print(f"No activation for {args.phone}. Refusing to send — a number with no "
              f"activation row is not a member, and texting it would be texting a "
              f"stranger.")
        return 1
    if not act.get("active"):
        print(f"{act['phone_number']} is deactivated. They unsubscribed; not sending.")
        return 1

    user_id = act["user_id"]
    today, tz_name = get_user_local_date(user_id, db)
    now_local = datetime.now(ZoneInfo(tz_name))

    print(f"member     {act['phone_number']}  ({user_id})")
    print(f"their time {now_local.strftime('%H:%M on %A %d %B')}  [{tz_name}]")
    print(f"their date {today}")

    prof = (db.table("user_profiles").select("messaging_opted_out_at")
            .eq("user_id", user_id).limit(1).execute()).data or []
    if prof and prof[0].get("messaging_opted_out_at"):
        print(f"opted out  {prof[0]['messaging_opted_out_at']} — not sending.")
        return 1

    session = get_session(user_id, db) or {}
    already = _already_sent(session, "digest_morning", today)
    print(f"sent today {'YES' if already else 'no'}")
    if already and not args.again:
        print("\nToday's morning summary has already gone out. Pass --again to send a "
              "second copy — but a member getting the same digest twice in a morning "
              "is the noise the three-digest design exists to avoid.")
        return 1

    ctx = await ContextService().fetch(user_id, today)
    day_log = log_writer.get_day(user_id, today)
    reminders = _due_reminders(user_id, db)
    link = await _digest_link(user_id)
    extras = await _morning_extras(user_id, today, ctx)
    if "sun" not in extras:
        # _morning_extras only fetches the window for allowlisted members; this
        # script is for looking at the message, so fetch it regardless.
        extras["sun"] = await _sun_window(user_id)

    # extras may carry sleep_hours read off the vitals sleep petal, which sees a
    # manually logged night where ctx (the wearable snapshot) does not. It wins;
    # ctx is the fallback. Popped because sleep_hours is also passed explicitly.
    slept = extras.pop("sleep_hours", None)
    if slept is not None:
        print(f"    sleep (vitals petal)  {slept}h  <- overrides ctx")

    text = digest.build_morning(
        sleep_hours=(slept if slept is not None
                     else getattr(ctx, "sleep_duration_hours", None)),
        weight_logged=day_log.get("weight_kg") is not None,
        link=link,
        reminders=reminders,
        agenda=reminders,
        **extras,
    )

    print(f"\nreminders  {len(reminders)} active")
    print(f"sun        {extras.get('sun')}")
    print("\n" + "=" * 60)
    if not text:
        print("(nothing would send)")
        return 1
    for line in text.split("\n"):
        print(f"| {line}")
    print("=" * 60)

    if not args.send:
        print("\nPreview only. Re-run with --send to deliver this.")
        return 0

    from app.services.sendblue_client import get_sendblue_client

    client = get_sendblue_client()
    number = act["phone_number"]
    # Links go as their own message so iMessage draws the preview card — the same
    # split the webhook uses for every outbound reply.
    from app.api.sendblue_webhook import split_links

    parts = split_links(text)
    print(f"\nsending {len(parts)} message(s) to {number} ...")

    # CHECK THE RESULT. SendblueClient.send_message returns {} on failure and only
    # logs a warning — it does not raise. An earlier version of this script printed
    # "sent." unconditionally after awaiting it, which reported a delivery that may
    # never have happened and sent us looking at the wrong layer entirely.
    handles: list[str] = []
    failed = 0
    for i, part in enumerate(parts, 1):
        res = await client.send_message(number, part)
        handle = (res or {}).get("message_handle")
        status = (res or {}).get("status")
        if not res or not handle:
            failed += 1
            print(f"  [{i}/{len(parts)}] FAILED — the API returned nothing usable")
            continue
        handles.append(handle)
        print(f"  [{i}/{len(parts)}] {status or 'accepted'}  {handle}")
        if (res or {}).get("error_message"):
            print(f"            error: {res['error_message']}")

    if failed:
        print(f"\n{failed} of {len(parts)} message(s) did not go out. Nothing is "
              f"marked as sent, so this can be retried.")
        return 1

    # QUEUED is acceptance, not arrival. The status endpoint is what distinguishes
    # "Sendblue took it" from "the handset has it", and those are the two
    # possibilities worth telling apart when someone says nothing showed up.
    print("\nconfirming delivery ...")
    import httpx

    from app.services.sendblue_client import _BASE, _auth_header

    undelivered = []
    async with httpx.AsyncClient(timeout=15.0) as hc:
        for h in handles:
            try:
                r = await hc.get(f"{_BASE}/api/message/{h}", headers=_auth_header())
                msg = (r.json() or {}).get("message") or {}
                st = msg.get("status")
                print(f"  {h}  {st}"
                      + (f"  (downgraded to SMS)" if msg.get("was_downgraded") else "")
                      + (f"  error: {msg.get('error_message')}"
                         if msg.get("error_message") else ""))
                if st not in ("DELIVERED", "SENT"):
                    undelivered.append((h, st))
            except Exception as exc:  # noqa: BLE001
                print(f"  {h}  could not read status ({str(exc)[:80]})")

    if undelivered:
        print("\nSendblue accepted these but has not reported them delivered yet. "
              "QUEUED can clear in a few seconds; anything still QUEUED after a "
              "minute is worth chasing on the Sendblue dashboard.")

    # Recorded in exactly the shape _already_sent reads — {"type", "date"} on the
    # session's last_context, which is what the scheduler itself writes. Without
    # this the member gets the same summary a second time at their wake window.
    try:
        from app.crud.sessions import save_session

        save_session(user_id, db=db,
                     last_context={"type": "digest_morning", "date": today})
        print("marked as sent for today.")
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING could not mark it sent ({str(exc)[:120]}).")
        print("        The scheduler may send today's summary again at their wake "
              "window.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
