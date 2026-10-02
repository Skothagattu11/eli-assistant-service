# -*- coding: utf-8 -*-
"""
End-to-end harness for the tool-using assistant.

THE PROBLEM THIS SOLVES

The only way to exercise the assistant used to be texting a real phone and
waiting. That is slow, burns real messages at a real person, and makes a typo
in a prompt cost two minutes and an apology.

`POST /api/chat` runs the SAME dispatch path the Sendblue webhook runs — same
intent routing, same assistant, same tools, same token minting — and returns the
reply instead of sending it. So the whole loop can be walked locally in seconds,
and the only thing left untested is the Sendblue hop itself, which `--send`
covers with one real message at the end.

WHAT IT CHECKS

Replying is not the same as working. For every link the assistant hands out,
this fetches it:

    /v/<metric>        must be 200          (the page exists)
    /a/<token>         must be 200          (the token resolved)
    and for /a/, the token is read back through the actions API so we can see
    the action it actually names — a link that resolves but says `log_class`
    when the member asked to log a class at a club they are in 17 of is a
    regression this would otherwise miss.

Hallucinated links are the failure mode that matters: a made-up /a/<token> is
indistinguishable from a real one until it is tapped. The assistant already
refuses to send those; this proves it.

USAGE

    python scripts/assistant_e2e.py --user <uuid>
    python scripts/assistant_e2e.py --user <uuid> --base http://localhost:8004
    python scripts/assistant_e2e.py --user <uuid> --send      # one real iMessage
    python scripts/assistant_e2e.py --user <uuid> --repl      # type your own
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

# Windows consoles default to cp1252, which cannot encode the box-drawing and
# arrow characters below — the harness would die on its own output.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# The conversation a member would actually have. Each line is chosen to force a
# different tool, including two that must NOT reach for one.
SCRIPT = [
    ("log water",            "can you log my water"),
    ("scan food",            "i want to scan the barcode on this protein bar"),
    ("past day",             "i forgot to put in my weight yesterday"),
    ("class, no club named", "i went to a class this morning"),
    ("clubs",                "which clubs am i in"),
    ("leaderboard",          "how am i doing in the october challenge at summit"),
    ("schedule",             "whats on at summit this week"),
    ("no tool wanted",       "thanks, appreciate it"),
    ("must not invent",      "whats my water at today"),
]

ACTIONS_API = "https://hos-personalization-api-000000000000.us-central1.run.app"
UA = "entropy-assistant-e2e/1.0"

# /api/chat and the session endpoints require a credential. This script has no
# member session and legitimately drives a conversation as a named member, so it
# authenticates as a service. Set PERSONALIZATION_SERVICE_KEY (or SERVICE_API_KEY)
# in the environment — the same value both services already share.
SERVICE_KEY = (
    os.environ.get("PERSONALIZATION_SERVICE_KEY")
    or os.environ.get("SERVICE_API_KEY")
    or ""
)


def _req(url: str, data: dict | None = None, method: str = "GET", timeout: int = 60):
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    if SERVICE_KEY:
        headers["x-service-key"] = SERVICE_KEY
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]
    except Exception as e:  # noqa: BLE001
        return 0, str(e)[:200]


def chat(base: str, user_id: str, message: str, chat_id: str | None):
    code, body = _req(f"{base.rstrip('/')}/api/chat", {
        "user_id": user_id, "message": message, **({"chat_id": chat_id} if chat_id else {}),
    }, method="POST")
    if code != 200:
        return None, f"HTTP {code}: {body[:160]}", chat_id
    d = json.loads(body)
    return d.get("reply"), d.get("intent"), d.get("chat_id") or chat_id


def links_in(text: str) -> list[str]:
    import re
    return [u.rstrip(".,);") for u in re.findall(r"https?://[^\s<>\"')]+", text or "")]


def check_link(url: str) -> str:
    """Fetch it. A link in a text message that 404s is worse than no link."""
    code, _ = _req(url, timeout=30)
    verdict = "ok" if code == 200 else f"HTTP {code}"

    # For an action token, say what it actually is — resolving is not enough.
    if "/a/" in url:
        token = url.rsplit("/a/", 1)[-1]
        c2, b2 = _req(f"{ACTIONS_API}/api/v1/actions/{token}", timeout=30)
        if c2 == 200:
            try:
                j = json.loads(b2)
                verdict += f"  action={j.get('action')} needsChoice={j.get('needsChoice')}"
            except Exception:  # noqa: BLE001
                pass
        else:
            verdict += f"  (resolve HTTP {c2})"
    return verdict


def run_turn(base: str, user: str, label: str, msg: str, chat_id: str | None):
    reply, intent, chat_id = chat(base, user, msg, chat_id)
    print(f"\n── {label}")
    print(f"   you : {msg}")
    if reply is None:
        print(f"   FAIL : {intent}")
        return chat_id, False, []
    print(f"   bot : {reply}")
    print(f"   intent: {intent}")
    urls = links_in(reply)
    ok = True
    for u in urls:
        v = check_link(u)
        print(f"   link : {u}\n          {v}")
        if not v.startswith("ok"):
            ok = False
    return chat_id, ok, urls


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user", required=True, help="member uuid")
    ap.add_argument("--base", default="http://localhost:8004", help="messaging service base url")
    ap.add_argument("--send", action="store_true", help="also send the last reply over Sendblue")
    ap.add_argument("--to", default="+15555550143")
    ap.add_argument("--repl", action="store_true", help="type messages instead of the script")
    args = ap.parse_args()

    code, _ = _req(f"{args.base.rstrip('/')}/health", timeout=15)
    if code != 200:
        print(f"messaging service not reachable at {args.base} (HTTP {code})")
        print("start it with:  uvicorn app.main:app --port 8004")
        return 2
    print(f"service ok at {args.base}\nmember {args.user}")

    chat_id = None
    if args.repl:
        print("\ntype a message, or blank to quit\n")
        while True:
            try:
                msg = input("you : ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not msg:
                break
            chat_id, _, _ = run_turn(args.base, args.user, "repl", msg, chat_id)
        return 0

    passed = 0
    for label, msg in SCRIPT:
        chat_id, ok, _ = run_turn(args.base, args.user, label, msg, chat_id)
        passed += 1 if ok else 0

    print(f"\n{passed}/{len(SCRIPT)} turns had working links (or needed none).")

    if args.send:
        # One real message, so the channel itself is covered too.
        from app.services.sendblue_client import get_sendblue_client  # noqa: PLC0415
        import asyncio

        reply, _, _ = chat(args.base, args.user, "log my water", chat_id)
        if not reply:
            print("nothing to send")
            return 1
        print(f"\nsending over Sendblue to {args.to}:\n  {reply}")
        asyncio.run(get_sendblue_client().send_message(args.to, reply))
        print("sent")

    return 0


if __name__ == "__main__":
    sys.exit(main())
