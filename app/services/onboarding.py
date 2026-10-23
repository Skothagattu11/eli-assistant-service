"""
Inbound onboarding: an unknown number texting us for the first time.

An unrecognised number used to be dropped without a reply. That is a safe
default for a published number, but it meant anyone who found the line got
silence — indistinguishable from a broken product.

THE FLOW

    any message from a number we do not know
      -> what is your email?
      -> email arrives: a 6-digit code is sent TO THAT ADDRESS
      -> code arrives: verified, handset bound
      -> have they told us a name before?
           yes -> welcome them by it
           no  -> ask for it, then welcome
      -> from then on, normal dispatch

WHY THE EMAIL, WHEN WE ALREADY HAVE THE PHONE

The phone proves possession of a handset, not of an account. Binding the two on
the strength of someone TYPING an address would mean anyone who knows a
member's email can receive their reminders and write to their food and weight
log, from any handset. The code closes that: it proves control of the address,
in a channel only the owner reads. The handset proves itself by being the one
that sends the code back.

That applies to an existing account as much as a new one. Skipping the code for
an address we recognise would make a known email sufficient to take over the
thread — and a known email is not a secret.

THE SAME REPLY EITHER WAY

Nothing before verification differs between a known address and an unknown one:
the code is sent, and the wording is identical. Saying "no account for that
address" would be an enumeration oracle anyone could run over SMS, one text at
a time. The paths only diverge AFTER the code is proven, where the difference is
visible solely to the person who just proved they own the address.

A NAME IS NOT A HANDLE

Two different things, and conflating them produced a bad greeting.

The NAME is what this conversation calls them. It is asked for after the code,
once, and kept on the onboarding row because that is where they said it.

The HANDLE is `user_profiles.username` — unique, lowercase, and for most members
system-generated: `thoughtful_summit`, `swift_falcon_91`. Keying "do we know
their name" off that meant nobody was ever asked, and members were greeted by a
string they had never chosen.

So the handle is derived from the name only when they have none, and an existing
one is never replaced — renaming someone here renames them to everyone they
compete with on their club's board.

VERIFIED IS NOT ONBOARDED

Proving an email binds a handset. It does not mean goals, protocol, wearable or
profile exist. This writes imessage_activations and the consent columns, and
never touches onboarding_completed — so someone who starts here and later
downloads the app still gets the app's own onboarding, because none of what it
collects has been asked over text.

THE CAP

Five messages before verification, then one message explaining the wall, then
silence. An unverified number reaching the assistant is a stranger holding our
tools, so this is not a nuisance guard. Five wrong codes blocks the number.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import structlog

from app.core.database import get_supabase, new_auth_client
from app.crud.activations import save_activation
from app.services import ai_consent

logger = structlog.get_logger(__name__)

TABLE = "messaging_onboarding"

# How many messages an unverified number may send before we stop answering.
MAX_UNVERIFIED = 5

# Wrong codes before the number is blocked. Six digits is a million
# possibilities, so this is about stopping a script, not a typo.
MAX_CODE_ATTEMPTS = 5

VITALS_URL = "https://entropylifestyle.com/v"
APP_URL = "https://apps.apple.com/us/app/entropy-daily-plan-recovery/id6757645255"

# Deliberately loose: people type their address with odd spacing and iMessage
# likes to capitalise. Anything that looks addressable gets tried; Supabase is
# the real validator.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_CODE_RE = re.compile(r"\b(\d{6})\b")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get(phone: str) -> Optional[Dict[str, Any]]:
    try:
        res = (
            get_supabase().table(TABLE).select("*").eq("phone_number", phone).limit(1).execute()
        )
        rows = getattr(res, "data", None) or []
        return rows[0] if rows else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.read_failed", error=str(exc)[:160])
        return None


def _save(phone: str, patch: Dict[str, Any]) -> None:
    try:
        get_supabase().table(TABLE).upsert(
            {"phone_number": phone, **patch}, on_conflict="phone_number"
        ).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.write_failed", error=str(exc)[:160])


# ── the messages ──────────────────────────────────────────────────────────────

ASK_EMAIL_FIRST = (
    "Hi — this is Entropy. I can log your food, water and weight, keep you on "
    "your club's challenges, and tell you how your week is going.\n\n"
    "What's your email? I'll send a 6-digit code to it so I know it's you."
)

ASK_NAME = (
    "Last thing — what should I call you?\n\n"
    "It's what I'll use here, and it shows on your club's board."
)

ASK_EMAIL_AGAIN = (
    "I need an email address before I can carry on — it's how I make sure I'm "
    "logging to the right account.\n\n"
    "Send it like name@example.com and I'll text you a code to confirm it."
)

CODE_SENT = (
    "Sent a 6-digit code to {email}. Text it back here and you're set.\n\n"
    "Check spam if it's slow."
)

CODE_WRONG = "That code didn't match. Check the email and send the 6 digits again."

CODE_RESEND = "Sent a fresh code to {email}."

AT_CAP = (
    "I can't carry on until I know who you are. Send me the email on your "
    "Entropy account and I'll send a code to confirm it."
)

WELCOME_BACK = (
    "You'd turned these off. Happy to switch them back on.\n\n"
    "What's your email? I'll send a code to confirm it's still you."
)

BLOCKED = (
    "Too many wrong codes. Open entropylifestyle.com to connect your number, "
    "or reply later to start again."
)


def welcome_messages(first_name: str | None = None, disclose_ai: bool = False) -> list[str]:
    """Two messages, deliberately.

    The first is what I can do — a wall of capability nobody asked for, which
    is fine as a reference and terrible as a conversation opener. The second is
    short and hands the turn back. Sent as two so the member's last unread
    thing is a question, not a list.

    Neither claims they are set up. Verifying an email is not onboarding, and
    telling someone "you're all set" when they have no goals and no protocol
    makes the app's own onboarding feel like a second, redundant form.

    HOW TO LEAVE IS PART OF THE WELCOME

    The old pairing message said "reply STOP any time" and that line was lost
    when both paths were unified here. It belongs: someone who has just handed
    over their number should be told how to stop before they wonder, not after
    they resent it, and an opt-out nobody has been told about is one they
    discover by searching for it.

    Coming back is said in the same breath, because "STOP" alone reads
    permanent and it is not — texting again restarts the conversation.

    `disclose_ai`: signing up just set ai_consent to 'granted', so the opener
    says what that means and how to turn it off (ai_consent.DISCLOSURE).
    """
    hello = f"You're in{', ' + first_name if first_name else ''}. Here's what I can do:"
    capabilities = (
        f"{hello}\n\n"
        "• Log food — just tell me what you ate, I'll work out the calories and macros\n"
        "• Log water — \"two glasses\" is enough\n"
        "• Log your weight\n"
        "• Log a class at your club, and see where you stand on challenges\n"
        "• Tell you what you've eaten and how your week is going\n"
        "• Fix anything I get wrong — just say so\n\n"
        f"Your vitals: {VITALS_URL}\n"
        f"Get the app: {APP_URL}"
    )
    opener = (
        "Download the app when you get a chance and it'll walk you through "
        "setting up your goals and protocol — none of that is done yet.\n\n"
        "Reply STOP any time to turn these off, and text me again whenever you "
        "want them back. If you ever need this number on a different account, "
        "just tell me the other email.\n\n"
        + (f"{ai_consent.DISCLOSURE}\n\n" if disclose_ai else "")
        + "Meanwhile, what can I do for you?"
    )
    return [capabilities, opener]


def _welcome(user_id: Optional[str], name: str) -> list[str]:
    """The welcome, recording sign-up as AI consent. Only over NULL: a member
    who said no in the app keeps their no, and is not told twice."""
    flipped = bool(user_id) and ai_consent.set_ai_consent(
        user_id, ai_consent.GRANTED, only_if_unset=True)
    return welcome_messages(name, disclose_ai=flipped)


_HELLO = re.compile(r"^You're in, [^.\n]+\.", re.M)


def without_name(msgs: list[str]) -> list[str]:
    """The welcome as history keeps it: "You're in." with no name, because
    history is replayed to the model and a name is an identifier."""
    return [_HELLO.sub("You're in.", m) for m in msgs]


# ── names ─────────────────────────────────────────────────────────────────────

# "I'm Surya", "this is Surya", "Surya here" — people rarely answer a question
# with a bare noun. Stripped so the stored name is the name.
_NAME_LEAD = re.compile(
    r"^\s*(?:it'?s|i'?m|im|this is|my name'?s?|my name is|call me|name'?s)\s+",
    re.I,
)
_NAME_TAIL = re.compile(r"\s+(?:here|speaking)\s*$", re.I)


def clean_name(text: str) -> Optional[str]:
    """The name to call them, or None if this does not look like one.

    Rejecting is the important half: a member who answers "what should I call
    you" with "why do you need that" must not end up named "why do you need
    that" for the life of the account.
    """
    v = (text or "").strip().strip(".!,")
    v = _NAME_LEAD.sub("", v)
    v = _NAME_TAIL.sub("", v)
    v = v.strip().strip(".!,")
    if not v or len(v) > 40:
        return None
    # A name is a word or two. More than that is a sentence, and a sentence is
    # an answer to a different question.
    words = v.split()
    if len(words) > 3:
        return None
    if any(ch.isdigit() for ch in v) or "@" in v:
        return None
    if not any(ch.isalpha() for ch in v):
        return None
    return " ".join(w.capitalize() if w.islower() else w for w in words)


def to_nickname(display: str) -> Optional[str]:
    """A display name → a handle the leaderboard will accept.

    The app's rule is 3-20 characters of letters, digits and underscores, so
    "Surya Teja" cannot be stored as typed. Spaces become underscores and
    anything else is dropped; too short or empty means we keep the generated
    handle instead of forcing a bad one.
    """
    v = "_".join(display.lower().split())
    v = "".join(ch for ch in v if ch.isalnum() or ch == "_")
    v = v.strip("_")[:20]
    return v if len(v) >= 3 else None


def _set_nickname(user_id: str, display: str) -> None:
    """Save the name as their handle, without trampling one they already chose.

    WHICH COLUMN

    `user_profiles.username`. The UI calls this a nickname and so do the error
    messages, but there is no nickname column — community_routes is explicit:
    "Set the leaderboard handle (user_profiles.username, unique)". Adding a
    second column would give the product two competing handles and a question
    about which one a board shows.

    It is UNIQUE, which is why this cannot be a plain update. Two members called
    Surya both want `surya`, and the second one must not fail the whole
    verification over a name — so a taken handle gets a numbered variant, and if
    even that will not land they keep nothing and can set one in the app.

    An existing handle is never replaced. A member already has one on their
    club's board, and renaming them because they typed their name at a text
    prompt would rename them to everyone they compete with.
    """
    base = to_nickname(display)
    if not base:
        return

    db = get_supabase()
    try:
        rows = (
            db.table("user_profiles").select("username").eq("user_id", user_id).limit(1).execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.handle_read_failed", error=str(exc)[:160])
        return

    if rows and (rows[0].get("username") or "").strip():
        logger.info("onboarding.handle_kept")
        return

    # base, then base2, base3 ... Each is checked rather than caught, because a
    # unique violation inside an upsert is harder to tell from a real failure.
    for attempt in range(4):
        candidate = base if attempt == 0 else f"{base[:18]}{attempt + 1}"
        try:
            taken = (
                db.table("user_profiles").select("user_id")
                .eq("username", candidate).neq("user_id", user_id).limit(1).execute()
            ).data or []
            if taken:
                continue
            db.table("user_profiles").upsert(
                {"user_id": user_id, "username": candidate}, on_conflict="user_id"
            ).execute()
            logger.info("onboarding.handle_set", attempt=attempt)
            return
        except Exception as exc:  # noqa: BLE001
            logger.info("onboarding.handle_attempt_failed", attempt=attempt, error=str(exc)[:120])

    # Nothing landed. Not worth failing a verification over: they are still
    # verified, still have the conversation, and can set a handle in the app.
    logger.warning("onboarding.handle_unavailable")


# ── OTP ───────────────────────────────────────────────────────────────────────

def _send_code(email: str) -> bool:
    """Email a 6-digit code.

    Supabase sends its Magic Link template for sign_in_with_otp, and the code
    only arrives if that template includes {{ .Token }} — the same dependency
    the website's code screen has. If the template is ever changed back, this
    fails silently from our side and loudly from the member's, so it is worth
    knowing where to look.
    """
    try:
        new_auth_client().auth.sign_in_with_otp(
            {"email": email, "options": {"should_create_user": True}}
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.send_code_failed", error=str(exc)[:200])
        return False


def _verify_code(email: str, code: str) -> Optional[str]:
    """Check the code. Returns the user id, or None."""
    try:
        res = new_auth_client().auth.verify_otp(
            {"email": email, "token": code, "type": "email"}
        )
        user = getattr(res, "user", None)
        return str(user.id) if user and getattr(user, "id", None) else None
    except Exception as exc:  # noqa: BLE001
        logger.info("onboarding.verify_failed", error=str(exc)[:160])
        return None


# ── binding ────────────────────────────────────────────────

def _bind(phone: str, user_id: str) -> None:
    """Link the handset, and record the consent.

    Their text is the consent, exactly as on the pairing path. Without the
    consent columns a verified number has no record of agreeing and the
    outbound client refuses to send to it.
    """
    save_activation(
        user_id=user_id,
        phone_number=phone,
        conversation_sid=None,
        db=get_supabase(),
        channel="sendblue",
    )
    try:
        get_supabase().table("user_profiles").update({
            "phone_number": phone,
            "messaging_consent_at": _now(),
            "messaging_consent_source": "imessage_inbound",
            "messaging_opted_out_at": None,
        }).eq("user_id", user_id).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.consent_write_failed", error=str(exc)[:160])


# ── deregister ────────────────────────────────────────────────────────────────

def deregister(phone: str) -> Dict[str, Any]:
    """Unlink a handset completely, so the website can register it again.

    STOP already sets `active = false`, which stops the sending. It does not
    clear the onboarding row, so the number keeps a stage — and a stage is what
    `handle` routes on. Half-cleaned state is how a previously verified number
    ends up being asked for an email it already proved.

    This removes both: the activation rows for that number and the onboarding
    row. The next start code from the website is then indistinguishable from a
    first-ever visit, which is what makes "deregister and try again" a real
    test rather than one that passes because of leftovers.

    `user_profiles.phone_number` is cleared too, on any profile holding this
    number. That one is not history, it is a live pointer: sendblue_client reads
    it to decide where a member's reminders go. Leaving it meant a number could
    be unlinked, bound to a different account, and still receive the previous
    account's scheduled messages — delivered to whoever holds the handset now.

    `messaging_consent_at` and `messaging_consent_source` ARE left alone. They
    record something that actually happened, and unlinking a handset is not a
    reason to rewrite that.
    """
    db = get_supabase()
    out: Dict[str, Any] = {"phone": phone, "activations": 0, "onboarding": 0}

    try:
        res = (
            db.table("imessage_activations")
            .delete()
            .eq("phone_number", phone)
            .eq("channel", "sendblue")
            .execute()
        )
        rows = getattr(res, "data", None) or []
        out["activations"] = len(rows)
        # Whose vitals links to revoke — the caller does it, since that is an
        # async call to the personalization API and this is not async.
        out["user_ids"] = sorted({str(r["user_id"]) for r in rows if r.get("user_id")})
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.deregister_activation_failed", error=str(exc)[:160])
        out["error"] = "could not clear the activation"

    try:
        res = db.table(TABLE).delete().eq("phone_number", phone).execute()
        out["onboarding"] = len(getattr(res, "data", None) or [])
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.deregister_row_failed", error=str(exc)[:160])
        out["error"] = "could not clear the onboarding row"

    # The outbound pointer. Without this the number keeps receiving the old
    # account's reminders after it has been bound to a different one.
    try:
        res = (
            db.table("user_profiles")
            .update({"phone_number": None})
            .eq("phone_number", phone)
            .execute()
        )
        out["profiles_unlinked"] = len(getattr(res, "data", None) or [])
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.deregister_profile_failed", error=str(exc)[:160])
        out["error"] = "could not clear the profile pointer"

    logger.info("onboarding.deregistered",
                **{k: v for k, v in out.items() if k not in ("phone", "user_ids")})
    return out


# ── the machine ───────────────────────────────────────────────────────────────

def is_awaiting_name(phone: str) -> bool:
    """A bound handset we have asked for a name and not yet heard one from.

    The code binds the handset before the name is asked, so the webhook sees an
    activation and would hand the reply to the assistant — which has never seen
    "what should I call you?" and answered "Martin" with "I'm not sure what you
    mean". The webhook checks this first and sends the reply back here instead.
    """
    return (_get(phone) or {}).get("stage") == "awaiting_name"


def handle(phone: str, text: str) -> Tuple[list[str], Optional[str]]:
    """Advance onboarding for a number we do not recognise.

    Returns (messages_to_send, user_id_if_just_verified). An empty list means
    say nothing — used once the cap is spent, so a number that keeps texting
    stops getting answers rather than looping forever.
    """
    text = (text or "").strip()
    row = _get(phone) or {}
    stage = row.get("stage") or "new"
    count = int(row.get("message_count") or 0)

    if stage == "blocked":
        # One explanation was already sent. Repeating it on every message turns
        # a block into a megaphone.
        return [], None

    # Verified here means the activation was switched off — a STOP — while the
    # onboarding row survived. This used to point at the website, which was a
    # dead loop: the website now just opens Messages with "Hi", which lands
    # straight back on this branch. There was no way back in at all.
    #
    # Texting us again IS the request to come back, so it restarts onboarding.
    # The email is asked for again rather than trusted from the old row, because
    # numbers get recycled — whoever holds this handset next must not inherit
    # the previous owner's account by sending one message. Two messages is cheap
    # against that.
    #
    # It also means "start fresh" needs no separate mechanism: give a different
    # address and the handset binds to that account instead.
    if stage == "verified":
        _save(phone, {"stage": "awaiting_email", "message_count": 1,
                      "code_attempts": 0, "email": None})
        logger.info("onboarding.resubscribe_started")
        return [WELCOME_BACK], None

    count += 1
    _save(phone, {"message_count": count})

    # ── waiting for the emailed code ──
    if stage == "awaiting_code":
        email = row.get("email") or ""
        m = _CODE_RE.search(text)
        if not m:
            # They may have sent a different address instead of the code.
            e = _EMAIL_RE.search(text)
            if e:
                new_email = e.group(0).lower()
                if _send_code(new_email):
                    _save(phone, {"email": new_email, "code_sent_at": _now(), "code_attempts": 0})
                    return [CODE_RESEND.format(email=new_email)], None
                return ["I couldn't send a code to that address. Check it and try again."], None
            return [CODE_WRONG], None

        user_id = _verify_code(email, m.group(1))
        if not user_id:
            attempts = int(row.get("code_attempts") or 0) + 1
            if attempts >= MAX_CODE_ATTEMPTS:
                _save(phone, {"stage": "blocked", "code_attempts": attempts})
                logger.warning("onboarding.blocked", attempts=attempts)
                return [BLOCKED], None
            _save(phone, {"code_attempts": attempts})
            return [CODE_WRONG], None

        # Proven. Bind the handset — this row is what the rest of the service
        # treats as "this number is a member", so it is written only here.
        _bind(phone, user_id)

        # Have they told us a NAME before — not whether they have a handle.
        # A handle is generated for everyone, so keying on it meant nobody was
        # ever asked, and members got greeted by a string like
        # `thoughtful_summit` that they never chose.
        known = (row.get("display_name") or "").strip()
        if known:
            _save(phone, {"stage": "verified", "user_id": user_id, "verified_at": _now(),
                          "code_attempts": 0})
            logger.info("onboarding.verified", returning=True)
            return _welcome(user_id, known), user_id

        _save(phone, {"stage": "awaiting_name", "user_id": user_id,
                      "verified_at": _now(), "code_attempts": 0})
        logger.info("onboarding.verified", returning=False)
        return [ASK_NAME], user_id

    # ── the name, asked only of someone who has none ──
    if stage == "awaiting_name":
        name = clean_name(text)
        if not name:
            return [
                "Just a first name is fine — it's what I'll call you, and it "
                "shows on your club's board. What should I use?"
            ], None
        user_id = row.get("user_id")
        if user_id:
            # Their handle, only if they have none. Separate from the name: the
            # name is what this conversation uses, the handle is what a club
            # board shows, and an existing one is never touched.
            _set_nickname(user_id, name)
        _save(phone, {"display_name": name, "stage": "verified"})
        return _welcome(user_id, name), None

    # ── an email, at any earlier stage ──
    e = _EMAIL_RE.search(text)
    if e:
        email = e.group(0).lower()
        if not _send_code(email):
            return ["I couldn't send a code to that address. Check it and try again."], None
        # Sent whether or not the address is known: the reply must not reveal
        # which, or this becomes an enumeration oracle over SMS.
        _save(phone, {"stage": "awaiting_code", "email": email,
                      "code_sent_at": _now(), "code_attempts": 0})
        logger.info("onboarding.code_sent", domain=email.split("@")[-1])
        return [CODE_SENT.format(email=email)], None

    # ── no email yet ──
    if count > MAX_UNVERIFIED:
        if stage != "blocked":
            _save(phone, {"stage": "blocked"})
            return [AT_CAP], None
        return [], None

    if stage == "new":
        _save(phone, {"stage": "awaiting_email"})
        return [ASK_EMAIL_FIRST], None

    return [ASK_EMAIL_AGAIN], None
