# -*- coding: utf-8 -*-
"""
An Eli group chat with two (or more) real accounts, on this machine, without
Sendblue.

Drives `eli_groups.handle()` in-process: the same function the webhook calls,
with the real database, real clubs, challenges and the production
personalization API for health. Nothing is texted: the Sendblue client is
replaced by one that prints, and members get stand-in numbers (+1555010000N)
that exist only in this script.

The group is a real eli_groups row (sendblue_group_id 'sim-...'), so the
conversation history, sharing switches and fair-use count behave exactly as
they will live. --reset deletes it.

TWO MODES

  offline (default)  No model call. Routing is a keyword guess and Eli's reply
                     is replaced by the context Eli WOULD have answered from -
                     the part worth checking: who shares what, which clubs and
                     challenges, today's health for sharers. No member data
                     leaves the machine except to our own DB and API.
  --live             Real Gemini routing and replies, and the real 1:1 assistant
                     for personal questions (writes refused unless
                     --allow-writes). Sends these members' context to Gemini.

USAGE

    python scripts/simulate_eli_group.py --env ../hos-messaging-service/.env \
        --a <owner uuid> --b <member uuid> --share a,b

    then type lines like:
        a: Eli who's ahead on Water?
        b: Eli how did I sleep?
        b: Eli, share my stats here
        /context        print what Eli would know right now
        /quit

    or non-interactively:
        ... --say "a: Eli ideas for tonight?" --say "b: Eli how am I doing?"
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _load_env(path: str) -> None:
    from dotenv import dotenv_values  # noqa: PLC0415
    for k, v in dotenv_values(path).items():
        if v is not None:
            os.environ.setdefault(k, v)


SIM_PHONES = [f"+155501000{i:02d}" for i in range(1, 10)]
_OWN = re.compile(r"\b(my|me|i|i'm|am i|did i)\b", re.I)
_WRITE = re.compile(r"\b(log|logged|add|record|remind|set|cancel|track)\b", re.I)


class PrintClient:
    def __init__(self, label_by_phone: dict[str, str]):
        self.label = label_by_phone

    async def send_group_message(self, text: str, group_id: str = "", numbers=None) -> dict:
        print(f"\n  [GROUP] Eli: {text}\n")
        return {"group_id": group_id or "sim"}

    async def send_message(self, contact_id: str, text: str) -> dict:
        print(f"  [1:1 -> {self.label.get(contact_id, contact_id)}] Eli: {text}")
        return {}

    async def add_to_group(self, group_id: str, number: str) -> bool:
        return True

    async def send_typing(self, contact_id: str) -> None:
        return None


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default=os.path.join("..", "hos-messaging-service", ".env"))
    ap.add_argument("--a", required=True, help="owner user id (needs Plus)")
    ap.add_argument("--b", required=True, help="second member user id")
    ap.add_argument("--more", action="append", default=[], help="extra member user ids")
    ap.add_argument("--kind", default="couple", choices=["couple", "family", "friends"])
    ap.add_argument("--share", default="", help="who shares health here, e.g. a,b")
    ap.add_argument("--live", action="store_true", help="real Gemini (sends context to Gemini)")
    ap.add_argument("--allow-writes", action="store_true", help="let the 1:1 assistant log for them")
    ap.add_argument("--say", action="append", default=[], help='"a: text" lines to run, then exit')
    ap.add_argument("--reset", action="store_true", help="delete the simulated group and exit")
    args = ap.parse_args()

    _load_env(args.env)
    os.environ["SENDBLUE_ENABLED"] = "false"      # nothing leaves through Sendblue
    os.environ.setdefault("ASSISTANT_ENABLED", "true")

    from app.core.database import get_supabase  # noqa: PLC0415
    from app.services import eli_groups  # noqa: PLC0415

    db = get_supabase()
    users = [args.a, args.b, *args.more]
    letters = "abcdefghi"[: len(users)]
    phone_of = {letters[i]: SIM_PHONES[i] for i in range(len(users))}
    user_of_phone = {SIM_PHONES[i]: users[i] for i in range(len(users))}
    sb_id = f"sim-{args.a[:8]}-{args.b[:8]}"

    existing = eli_groups.group_by_sendblue(db, sb_id)
    if args.reset:
        if existing:
            db.table("eli_groups").delete().eq("id", existing["id"]).execute()
        print("simulated group removed" if existing else "nothing to remove")
        return

    if not existing:
        code = db.rpc("fn_eli_group_code", {}).execute().data
        existing = db.table("eli_groups").insert({
            "owner_id": args.a, "kind": args.kind, "name": "Simulated group",
            "sendblue_group_id": sb_id, "join_code": code, "status": "active"}).execute().data[0]
        for i, uid in enumerate(users):
            db.table("eli_group_members").insert({
                "group_id": existing["id"], "phone_number": SIM_PHONES[i], "user_id": uid,
                "role": "owner" if i == 0 else "member", "invited_via": "owner" if i == 0 else "code",
                "joined_at": eli_groups._now()}).execute()
        print(f"created simulated group {existing['id']}")
    sharers = {s.strip() for s in args.share.split(",") if s.strip()}
    for letter in letters:
        db.table("eli_group_members").update({"share_health": letter in sharers}) \
            .eq("group_id", existing["id"]).eq("phone_number", phone_of[letter]).execute()

    names = eli_groups.names_for(db, users)
    label = {SIM_PHONES[i]: f"{letters[i]} ({names.get(users[i], users[i][:8])})" for i in range(len(users))}
    print("members: " + ", ".join(label.values()))

    # What the database says, not what was asked: a run must never start with
    # someone's health visible to the group that --share did not put there.
    actual = {letters[SIM_PHONES.index(m["phone_number"])]
              for m in eli_groups.members(db, existing["id"])
              if m.get("share_health") and m["phone_number"] in SIM_PHONES[: len(users)]}
    if actual != sharers:
        sys.exit(f"sharing in the database is {sorted(actual)}, expected {sorted(sharers)} - not starting")
    print(f"sharing health (from the database): {', '.join(sorted(actual)) or 'nobody'}   "
          f"mode: {'LIVE (Gemini)' if args.live else 'offline'}")

    # Stand-in numbers resolve to these accounts only inside this script.
    real_activation = eli_groups.activation_for
    eli_groups.activation_for = lambda db_, phone: user_of_phone.get(phone) or real_activation(db_, phone)
    client = PrintClient(label)

    if not args.live:
        async def offline_route(text: str) -> str:
            if _WRITE.search(text):
                return "write"
            return "own" if _OWN.search(text) else "group"

        async def offline_answer(text, sender_name, block, history, names_by_phone):
            return f"(offline - no model call) {sender_name} asked: {text!r}. Eli would answer from:\n\n{block}"

        eli_groups.route = offline_route
        eli_groups.group_answer = offline_answer

    async def personal(user_id: str, phone: str, text: str) -> None:
        if not args.live:
            print(f"  [1:1 -> {label.get(phone)}] (offline) the normal 1:1 assistant would answer: {text!r}")
            return
        from app.services.message_dispatch import dispatch  # noqa: PLC0415

        async def _send(_cid: str, msg: str) -> None:
            await client.send_message(phone, msg)

        await dispatch(user_id=user_id, text=text, conversation_id=phone, db=db, send_fn=_send,
                       is_test=False, can_write=args.allow_writes)

    async def say(line: str) -> None:
        m = re.match(r"^\s*([a-i])\s*:\s*(.+)$", line)
        if not m or m.group(1) not in phone_of:
            print('  say it as "a: text" or "b: text"')
            return
        phone = phone_of[m.group(1)]
        print(f"{label[phone]}: {m.group(2)}")
        out = await eli_groups.handle({"group_id": sb_id, "from_number": phone, "content": m.group(2),
                                       "participants": list(phone_of.values())},
                                      db, client, personal)
        print(f"  ({out.get('status')})")

    async def show_context() -> None:
        group = eli_groups.group_by_sendblue(db, sb_id)
        mem = eli_groups.members(db, group["id"])
        print("\n" + await eli_groups.build_context(db, group, mem, names) + "\n")

    if args.say:
        for line in args.say:
            await (show_context() if line.strip() == "/context" else say(line))
        return

    print('type "a: Eli ..." / "b: ..." , /context, /quit')
    loop = asyncio.get_running_loop()
    while True:
        try:
            line = (await loop.run_in_executor(None, input, "> ")).strip()
        except EOFError:
            # No terminal on stdin (e.g. a `!` command in Claude Code): use --say.
            print('\nno interactive input here - pass lines with --say "a: ..." instead')
            break
        if line in ("/quit", "/q", "exit"):
            break
        if line == "/context":
            await show_context()
        elif line:
            await say(line)


if __name__ == "__main__":
    asyncio.run(main())
