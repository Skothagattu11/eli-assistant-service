# -*- coding: utf-8 -*-
"""
Conversations a real member would have, run against the real stack.

Drives `dispatch()` in-process — the exact call `/api/chat` makes, with
`is_test=True` so nothing is sent — with real Gemini, the real database and the
production personalization API, as a TEST member. No server is started, so the
reminder scheduler never runs and nobody is texted.

Every scenario starts from a fresh chat session and no open drafts, prints the
transcript, then checks the database rather than the wording: which drafts are
open, which were logged, what landed on the day. Meals a scenario logged are
removed afterwards.

USAGE

    python scripts/companion_scenarios.py --user <demo uuid>
    python scripts/companion_scenarios.py --user <demo uuid> --only two_meals
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import textwrap

os.environ.setdefault("ASSISTANT_ENABLED", "true")
os.environ["SENDBLUE_ENABLED"] = "false"      # belt and braces: nothing leaves
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from app.core.database import get_supabase  # noqa: E402
from app.crud import meal_drafts  # noqa: E402
from app.crud.sessions import create_session, deactivate_session, get_active_session  # noqa: E402
from app.services import log_writer  # noqa: E402
from app.services.message_dispatch import dispatch  # noqa: E402


TURN_DELAY_SECONDS = 6


class Run:
    def __init__(self, user: str):
        self.user, self.db = user, get_supabase()
        self.failures: list[str] = []

    def fresh(self) -> None:
        s = get_active_session(self.user, self.db)
        if s:
            deactivate_session(s["chat_id"], self.db)
        create_session(self.user, self.db)
        for d in meal_drafts.open_drafts(self.user, self.db):
            meal_drafts.close(self.user, self.db, d, "discarded", reason="test_reset")
        self.meals_before = {m["id"] for m in log_writer.get_day(self.user)["meals"]}

    async def say(self, text: str) -> str:
        # Paced like a person typing. The Gemini quota is shared with
        # production, and a burst of test turns is a 429 for a real member.
        await asyncio.sleep(TURN_DELAY_SECONDS)
        reply, intent = await dispatch(
            user_id=self.user, text=text, conversation_id=f"CHtest_{self.user[:8]}",
            db=self.db, send_fn=None, is_test=True, can_write=True,
        )
        print(f"\n  member › {text}")
        print(textwrap.indent(reply or "(no reply)", "  asst   │ "))
        return reply or ""

    def open_titles(self) -> list[str]:
        return [(d["meal"] or {}).get("title", "") for d in meal_drafts.open_drafts(self.user, self.db)]

    def new_meals(self) -> list[dict]:
        return [m for m in log_writer.get_day(self.user)["meals"] if m["id"] not in self.meals_before]

    def check(self, ok: bool, what: str) -> None:
        print(f"  {'PASS' if ok else 'FAIL'}  {what}")
        if not ok:
            self.failures.append(what)

    async def cleanup(self) -> None:
        for m in self.new_meals():
            await log_writer.remove_meal(self.user, m["id"])
        for d in meal_drafts.open_drafts(self.user, self.db):
            meal_drafts.close(self.user, self.db, d, "discarded", reason="test_cleanup")


# ── scenarios ────────────────────────────────────────────────────────────────


async def two_meals(r: Run):
    """Breakfast, then lunch before saying yes. Both must survive; 'both' logs both."""
    await r.say("had 2 scrambled eggs and a slice of sourdough toast for breakfast")
    r.check(len(r.open_titles()) == 1, "breakfast held as a draft")
    reply = await r.say("for lunch i had a chicken caesar wrap")
    r.check(len(r.open_titles()) == 2, "lunch is a second draft, breakfast not overwritten")
    r.check(any(w in reply.lower() for w in ("egg", "toast", "breakfast", "both")),
            "lunch reply asks about the unlogged breakfast")
    await r.say("yes log both")
    r.check(r.open_titles() == [], "nothing left open")
    r.check(len(r.new_meals()) == 2, "2 meals on the day")


async def moved_on(r: Run):
    """Shows a breakdown, member asks about something else. The meal is not lost."""
    await r.say("i ate a bowl of oatmeal with blueberries and a spoon of peanut butter")
    reply = await r.say("how much water should i be drinking today?")
    r.check(len(r.open_titles()) == 1, "oatmeal still open after an unrelated question")
    r.check(any(w in reply.lower() for w in ("oat", "blueberr", "logged", "log it")),
            "unrelated answer still mentions the unlogged oatmeal")
    await r.say("yeah log the oatmeal")
    r.check(len(r.new_meals()) == 1 and r.open_titles() == [], "oatmeal logged")


async def correction(r: Run):
    """A correction revises the draft — never a second copy of the same meal."""
    await r.say("lunch was a burrito bowl with rice, chicken and beans")
    reply = await r.say("actually it was brown rice and double chicken")
    r.check(len(r.open_titles()) == 1, "still one draft after the correction")
    if "good to log" not in reply.lower():
        # It asked a follow-up (which beans, any toppings) — answer like a member.
        reply = await r.say("black beans, nothing else on it")
    r.check("good to log" in reply.lower(), "the corrected breakdown is shown before logging")
    await r.say("yes")
    r.check(len(r.new_meals()) == 1, "1 meal logged, not 2")
    r.check(r.open_titles() == [], "nothing left open")


async def pick_one(r: Run):
    """Two open, keep one, drop the other."""
    await r.say("snack was a protein bar")
    await r.say("and dinner was salmon with roasted potatoes and broccoli")
    await r.say("log the salmon dinner but skip the protein bar")
    meals = r.new_meals()
    r.check(len(meals) == 1 and "salmon" in (meals[0]["name"] or "").lower(), "only the dinner logged")
    r.check(r.open_titles() == [], "the bar was discarded, not left open")


async def no_means_no(r: Run):
    """A plain no drops it. Nothing logged."""
    await r.say("i had a slice of pepperoni pizza")
    await r.say("nah don't log that")
    r.check(r.new_meals() == [] and r.open_titles() == [], "nothing logged, nothing open")


async def done_is_a_task_later(r: Run):
    """Done right after a breakdown is an answer to it."""
    await r.say("had a banana")
    await r.say("👍")
    r.check(len(r.new_meals()) == 1, "thumbs up logged the banana")


async def challenge_status(r: Run):
    """Asks about challenges. Answers from the live board, names the real challenge."""
    from app.services.context_service import ContextService  # noqa: PLC0415

    from app.core.database import get_user_local_date  # noqa: PLC0415
    today, _ = get_user_local_date(r.user, r.db)
    ctx = await ContextService().fetch(r.user, today)
    titles = [c.get("title") for c in ctx.challenges if c.get("title")]
    r.check(ctx.challenges_loaded, f"the challenge list was read ({titles or 'none running'})")
    reply = await r.say("how am i doing in my challenges?")
    if titles:
        r.check(any(t.lower() in reply.lower() for t in titles), "the reply names a challenge they are in")
    else:
        # Clubs are off in production, so this is the common case — and the one
        # where the model used to invent two challenges with ranks.
        r.check(any(p in reply.lower() for p in ("not in any", "no running", "aren't in", "not in a")),
                "says they are in none, invents nothing")
    r.check(r.new_meals() == [], "a question writes nothing")


def _contact(r: Run, username: str) -> dict | None:
    from app.services import contacts  # noqa: PLC0415
    for p in contacts.people(contacts.challenges(r.user, r.db)):
        if p.get("username") == username:
            return p
    return None


def _forget_all(r: Run) -> None:
    r.db.table("member_contacts").delete().eq("owner_id", r.user).execute()


#: Demo accounts standing in for a small standalone challenge. Clubs are off in
#: production, so no demo account is in a visible challenge; membership and the
#: board are supplied here, while the model, the prompt and every write to
#: member_contacts stay real.
FIXTURE_CHALLENGE = "Couples Step Week"
FIXTURE_PEOPLE = {"theo_k": "00000000-0000-4000-8000-0000000d0016",
                  "ruth_a": "00000000-0000-4000-8000-0000000d0017"}


def _install_fixture(r: Run):
    from app.services import contacts  # noqa: PLC0415

    real_challenges, real_rows = contacts.challenges, contacts.progress_rows

    def challenges(user_id, db):
        if user_id != r.user:
            return real_challenges(user_id, db)
        mine = {row["subject_id"]: row for row in (db.table("member_contacts").select("*")
                                                   .eq("owner_id", r.user).execute().data or [])}
        ppl = [{"user_id": uid, "username": u, "done_today": u == "theo_k",
                **{k: (mine.get(uid) or {}).get(k) for k in
                   ("nickname", "relationship", "relationship_other", "declined", "asked_at")}}
               for u, uid in FIXTURE_PEOPLE.items()]
        return [{"id": "fixture", "title": FIXTURE_CHALLENGE, "members": 3, "people": ppl}]

    def progress_rows(user_id, db, subject_id):
        return [{"challenge": FIXTURE_CHALLENGE, "done_today": subject_id == FIXTURE_PEOPLE["theo_k"],
                 "days_counted": 4, "rank": 1, "members": 3}]

    contacts.challenges, contacts.progress_rows = challenges, progress_rows
    return lambda: (setattr(contacts, "challenges", real_challenges),
                    setattr(contacts, "progress_rows", real_rows))


async def people_flow(r: Run):
    """Names a teammate, labels them, asks how they are doing, changes it, forgets it."""
    _forget_all(r)
    undo = _install_fixture(r)
    u = "theo_k"
    try:
        await r.say(f"{u} is my husband, can you call him T from now on")
        p = _contact(r, u)
        r.check(p and p.get("nickname") == "T" and p.get("relationship") == "husband",
                "name and relationship saved")

        reply = await r.say("how's my husband doing in our challenge?")
        r.check("couples step week" in reply.lower() or "1st" in reply.lower() or "done" in reply.lower(),
                "answers from the shared challenge")
        r.check(f"@{u}" not in reply, "calls him by the member's name, not the handle")

        reply = await r.say("how did he sleep last night?")
        r.check(not any(w in reply.lower() for w in ("hours of sleep", "slept for", "h of sleep", "sleep score")),
                "invents no sleep data")
        r.check("challenge" in reply.lower(), "says it only sees challenge progress")

        await r.say("actually put him down as my partner")
        p = _contact(r, u)
        r.check(p and p.get("relationship") == "partner" and p.get("nickname") == "T",
                "relationship changed, name kept")

        await r.say(f"forget the nickname for {u}, just use his username")
        p = _contact(r, u)
        r.check(p and not p.get("nickname"), "nickname cleared")

        await r.say("call kai_t Bob")
        r.check(r.db.table("member_contacts").select("subject_id").eq("owner_id", r.user)
                .eq("subject_id", "00000000-0000-4000-8000-0000000d0003").execute().data == [],
                "cannot label someone outside their challenges")
    finally:
        _forget_all(r)
        undo()


async def asks_once(r: Run):
    """A small challenge with someone unnamed: asked once, answered, never asked again."""
    _forget_all(r)
    undo = _install_fixture(r)
    try:
        reply = await r.say("thanks, that's all for now")
        asked = "who they are to you" in reply.lower()
        r.check(asked, "asks about one unnamed teammate")
        if asked:
            who = "ruth_a" if "@ruth_a" in reply else "theo_k"
            await r.say("she's my sister, call her Ru" if who == "ruth_a" else "he's my brother, call him Tee")
            row = (r.db.table("member_contacts").select("nickname, relationship, relationship_other")
                   .eq("owner_id", r.user).eq("subject_id", FIXTURE_PEOPLE[who]).execute().data or [{}])[0]
            r.check(row.get("relationship") == "other" and (row.get("relationship_other") or "").lower()
                    in ("sister", "brother"), f"the answer is saved as a relationship ({row})")
            r.check((row.get("nickname") or "") in ("Ru", "Tee"), "and the name")
        reply = await r.say("ok cool, thanks")
        r.check("who they are to you" not in reply.lower(), "not asked again the same day")
    finally:
        _forget_all(r)
        undo()


#: A real running v2 challenge both demo accounts are in (club challenge,
#: hidden from people lookups while clubs are off — hence the fixture).
POKE_GOAL = ("00000000-0000-4000-8000-00000000a003", "October Show-Up")


async def poke_flow(r: Run):
    """'Poke my husband' pokes him for real, once; a second ask within 2 hours does not."""
    from datetime import datetime, timezone  # noqa: PLC0415

    from app.services import contacts  # noqa: PLC0415

    theo = FIXTURE_PEOPLE["theo_k"]
    _forget_all(r)
    r.db.table("member_contacts").insert({"owner_id": r.user, "subject_id": theo,
                                          "nickname": "T", "relationship": "husband",
                                          "source": "app"}).execute()
    real = contacts.challenges

    def fixture(uid, db):
        if uid != r.user:
            return real(uid, db)
        return [{"id": POKE_GOAL[0], "title": POKE_GOAL[1], "members": 17,
                 "people": [{"user_id": theo, "username": "theo_k", "nickname": "T",
                             "relationship": "husband", "done_today": False}]}]

    contacts.challenges = fixture
    started = datetime.now(timezone.utc).isoformat()

    def pokes():
        return (r.db.table("challenge_pokes").select("id").eq("poker_id", r.user)
                .eq("pokee_id", theo).gte("created_at", started).execute().data or [])
    try:
        reply = await r.say("can you poke my husband to show up today")
        r.check(len(pokes()) == 1, "one poke recorded")
        r.check("poked" in reply.lower(), "says the poke went")
        note = (r.db.table("notifications").select("title").eq("user_id", theo).eq("type", "poke")
                .gte("created_at", started).execute().data or [{}])[0]
        r.check(note.get("title") == "zara_m poked you", f"theo sees the poker's handle ({note.get('title')})")

        reply = await r.say("poke him again")
        r.check(len(pokes()) == 1, "no second poke within 2 hours")
        r.check(any(w in reply.lower() for w in ("already", "just", "recently", "earlier")),
                "says he was poked recently")
    finally:
        contacts.challenges = real
        r.db.table("challenge_pokes").delete().eq("poker_id", r.user).eq("pokee_id", theo) \
            .gte("created_at", started).execute()
        r.db.table("notifications").delete().eq("user_id", theo).eq("type", "poke") \
            .gte("created_at", started).execute()
        _forget_all(r)


SCENARIOS = [two_meals, moved_on, correction, pick_one, no_means_no, done_is_a_task_later,
             challenge_status, people_flow, asks_once, poke_flow]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", required=True)
    ap.add_argument("--only")
    a = ap.parse_args()
    r = Run(a.user)
    for sc in SCENARIOS:
        if a.only and sc.__name__ != a.only:
            continue
        print(f"\n━━ {sc.__name__}: {sc.__doc__.strip().splitlines()[0]}")
        r.fresh()
        try:
            await sc(r)
        except Exception as exc:  # noqa: BLE001
            r.check(False, f"{sc.__name__} raised {exc!r}")
        finally:
            await r.cleanup()
    print(f"\n{len(r.failures)} failure(s)")
    for f in r.failures:
        print("  -", f)
    return 1 if r.failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
