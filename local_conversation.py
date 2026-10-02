"""Talk to the assistant locally, with Sendblue taken out of the loop.

WHY THIS EXISTS

Sendblue is a transport. Everything that decides what the member gets — intent
routing, the tool loop, the writes, the links — happens in `dispatch()`, which
the webhook calls after Sendblue hands it a string. So the whole conversation
can be exercised without a single outbound message: feed `dispatch()` the text,
read the reply it would have sent.

That makes a real end-to-end test cheap and repeatable, and it means a broken
turn costs nothing. It also means the only thing NOT covered here is the one
part that is purely plumbing.

    python local_conversation.py                 # the scripted walk
    python local_conversation.py "your message"  # one turn
    python local_conversation.py -i              # interactive

Writes go to the real database for the real member, so the scripted walk cleans
up after itself — see `_cleanup`. Anything you type in interactive mode does
not.
"""
from __future__ import annotations

import asyncio
import os
import re
import sys

from dotenv import load_dotenv

load_dotenv(".env")

# The service key is the one thing a local .env here tends not to carry, and
# every tool that writes through the personalization API needs it. It is not a
# secret from this machine's point of view — it is already in the Cloud Run
# config for both services — but it is read from the environment first so a
# rotated value does not mean editing this file.
import app.core.config as cfg  # noqa: E402

cfg.settings.PERSONALIZATION_SERVICE_KEY = (
    os.environ.get("PERSONALIZATION_SERVICE_KEY")
    or cfg.settings.PERSONALIZATION_SERVICE_KEY
    or "hos_sub_api"
)
cfg.settings.PERSONALIZATION_API_URL = (
    os.environ.get("PERSONALIZATION_API_URL")
    or "https://hos-personalization-api-000000000000.us-central1.run.app"
)
cfg.settings.ASSISTANT_ENABLED = True

from app.core.database import get_supabase  # noqa: E402
from app.services.message_dispatch import dispatch  # noqa: E402

USER_ID = os.environ.get("TEST_USER_ID", "00000000-0000-4000-8000-00000000a002")

#: Named so the cleanup can find them and a human reading the database can tell
#: at a glance that a row was a test.
MARK = "ZZTest"

URL_RE = re.compile(r"https?://\S+")


async def say(text: str, *, n: int = 0) -> str:
    """One inbound message, and the reply the member would have received."""
    print(f"\n[{n or '-'}] member    > {text}")

    sent: list[str] = []

    async def _send(conversation_id: str, body: str) -> None:
        """Stands in for Sendblue: records instead of transmitting.

        dispatch() already takes is_test to skip the real send, so this is
        belt-and-braces — nothing can leave even if that flag moves.
        """
        sent.append(body)

    try:
        reply, _intent = await dispatch(
            user_id=USER_ID, text=text, conversation_id="local",
            db=get_supabase(), send_fn=_send, is_test=True,
            chat_id=None, can_write=True,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"    !! DISPATCH RAISED: {type(exc).__name__}: {exc}")
        return ""

    body = reply or (sent[0] if sent else "")
    for line in (body or "(no reply)").split("\n"):
        print(f"    assistant > {line}")
    for url in URL_RE.findall(body or ""):
        print(f"    LINK      > {url}")
    return body or ""


SCRIPT = [
    # Phase 2 — the two tools that did not exist
    "slept from 11:15pm to 6:45am",
    f"I did a 40 minute run and called it {MARK} run",
    # Phase 3 — reminders, health and not
    f"remind me to take {MARK} zinc at 9pm every day",
    f"remind me to put the {MARK} laundry on at 7pm",
    "what reminders do I have",
    # the loggable metrics that already worked, to prove nothing regressed
    "drank 500ml of water",
    "weighed 163 lbs",
    # a read
    "what have I logged today",
    # and the link, which is what the digest carries
    "send me my vitals",
    # clean up through the assistant itself, which also tests cancel
    f"cancel the {MARK} zinc reminder",
    f"cancel the {MARK} laundry reminder",
]


def _cleanup() -> None:
    """Remove what the scripted walk wrote.

    Matched on MARK rather than on time, so a run that half-failed still tidies
    up, and a row belonging to the member is never caught by accident.
    """
    db = get_supabase()
    killed = {}
    for table, col in (("user_task_reminders", "task_name"),
                       ("workout_events", "sport_name")):
        try:
            rows = (db.table(table).select("id").eq("user_id", USER_ID)
                    .ilike(col, f"%{MARK}%").execute()).data or []
            for r in rows:
                db.table(table).delete().eq("id", r["id"]).execute()
            killed[table] = len(rows)
        except Exception as exc:  # noqa: BLE001
            killed[table] = f"failed: {exc}"
    print(f"\n\033[35mcleanup\033[0m {killed}")
    print("  note: water, weight and sleep were written to today's real log and "
          "left there — they are plausible values, not markable test rows.")


async def main() -> None:
    args = sys.argv[1:]
    print(f"user {USER_ID}   api {cfg.settings.PERSONALIZATION_API_URL}")
    print("sendblue: NOT USED — dispatch() is called directly\n")

    if args and args[0] in ("-i", "--interactive"):
        n = 0
        while True:
            try:
                text = input("\nyou > ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not text or text in ("quit", "exit"):
                break
            n += 1
            await say(text, n=n)
        return

    if args:
        await say(" ".join(args))
        return

    for i, line in enumerate(SCRIPT, 1):
        await say(line, n=i)
    _cleanup()


if __name__ == "__main__":
    asyncio.run(main())
