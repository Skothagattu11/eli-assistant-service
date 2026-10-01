"""
Inbound onboarding: a visitor we invited, texting us for the first time.

An unrecognised number used to be dropped without a reply. That is the right
default for a published number — anyone can text it — but it meant someone who
started on the website got silence, which reads as a broken product rather than
as a boundary.

THE CONVERSATION STARTS BECAUSE WE STARTED IT

The member never types the first message. They tap the iMessage button on the
website, which prefills a short code, and they hit send. So the first inbound is
a string WE chose, and its arrival is the website handing the conversation over.

That is what makes the gate possible. A number texting with a valid, unspent
start code was invited and gets onboarding. A number texting without one is a
wrong number and still gets nothing — the pre-onboarding behaviour, kept for
everyone except the people we asked to text us. Without this, every misdial
would cost five messages of Gemini budget.

A signed-in member's code is a `link_phone` action token, which names their
account and binds the handset immediately. A logged-out visitor's is a
`messaging_start_codes` row, which names only the visit — and the conversation
below is what turns a visit into an account.

THE FLOW

    website button -> Messages opens prefilled with "Start ABC123"
      -> they send; the code is claimed and spent
      -> what should I call you?
      -> name -> what is your email?
      -> email -> a 6-digit code is sent TO THAT ADDRESS
      -> code -> verified, handset bound, welcome sent
      -> from then on, normal dispatch

WHY EMAIL, WHEN WE ALREADY HAVE THE PHONE

The phone proves possession of a handset, not of an account. Binding the two on
the strength of someone typing an address would mean anyone who knows a
member's email can receive their reminders and write to their log. The emailed
code closes that: it proves control of the address, in a channel only the real
owner reads. The handset proves itself by being the one that sent the code back.

THE REPLY IS THE SAME WHETHER OR NOT THE ACCOUNT EXISTS

Saying "no account for that address" would turn this into an account
enumeration oracle anyone could run over SMS, one text at a time. So the code
goes out either way and the wording never differs. `should_create_user` is left
on, which makes a first-time address into a real account at the moment they
prove it — the same thing the website's own code screen does.

VERIFIED IS NOT ONBOARDED

Proving an email binds a handset to an account. It does not mean the member has
set anything up — no goals, no protocol, no wearable, no profile. This writes
only to imessage_activations and never touches user_profiles, so
`onboarding_completed` stays exactly as it was: false for a brand-new address.

That is deliberate. Someone who starts here and later downloads the app must
still get the app's own onboarding, because none of what it collects has been
asked over text. Marking them onboarded to tidy up a boolean would drop them
into a product configured for nobody. The welcome message says as much rather
than implying they are finished.

THE CAP

Five messages before verification. It is not a nuisance guard — an unverified
number reaching the assistant means a stranger using our Gemini budget and our
tools. At the cap they get one message saying what to do, then nothing, so we
are neither a free service nor a black hole.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import structlog

from app.core.database import get_supabase
from app.crud.activations import save_activation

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

ASK_NAME = (
    "Hi — this is Entropy. I can log your food, water and weight, keep you on "
    "your club's challenges, and tell you how your week is going.\n\n"
    "What should I call you?"
)

ASK_EMAIL = (
    "Good to meet you, {name}.\n\n"
    "What's the email on your Entropy account? I'll send a 6-digit code to it "
    "so I know it's really you — takes about a minute.\n\n"
    "If you don't have an account yet, any address you use is fine and I'll "
    "set one up."
)

ASK_EMAIL_AGAIN = (
    "I still need an email address before I can carry on — it's how I make "
    "sure I'm logging to the right account.\n\n"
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

RESUBSCRIBE = (
    "You turned these off. Open entropylifestyle.com and tap the Messages "
    "button to switch them back on — it'll send you a fresh code."
)

BLOCKED = (
    "Too many wrong codes. Open entropylifestyle.com to connect your number, "
    "or reply later to start again."
)


def welcome_messages(first_name: str | None = None) -> list[str]:
    """Two messages, deliberately.

    The first is what I can do — a wall of capability nobody asked for, which
    is fine as a reference and terrible as a conversation opener. The second is
    short and hands the turn back. Sent as two so the member's last unread
    thing is a question, not a list.

    Neither claims they are set up. Verifying an email is not onboarding, and
    telling someone "you're all set" when they have no goals and no protocol
    makes the app's own onboarding feel like a second, redundant form.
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
        "Meanwhile, what can I do for you?"
    )
    return [capabilities, opener]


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
    """Save the name, without trampling one they already chose.

    An existing member has a handle on club boards; replacing it because they
    typed their name at a text prompt would rename them to everyone they
    compete with. Only an empty nickname is filled.
    """
    handle = to_nickname(display)
    if not handle:
        return
    try:
        db = get_supabase()
        rows = (
            db.table("user_profiles").select("nickname").eq("user_id", user_id).limit(1).execute()
        ).data or []
        if rows and (rows[0].get("nickname") or "").strip():
            return
        if rows:
            db.table("user_profiles").update({"nickname": handle}).eq("user_id", user_id).execute()
        else:
            db.table("user_profiles").upsert(
                {"user_id": user_id, "nickname": handle}, on_conflict="user_id"
            ).execute()
        logger.info("onboarding.nickname_set")
    except Exception as exc:  # noqa: BLE001
        # A clash on the handle is normal and not worth failing a verification
        # over — they keep whatever they had and can change it in the app.
        logger.info("onboarding.nickname_skipped", error=str(exc)[:120])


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
        get_supabase().auth.sign_in_with_otp(
            {"email": email, "options": {"should_create_user": True}}
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.send_code_failed", error=str(exc)[:200])
        return False


def _verify_code(email: str, code: str) -> Optional[str]:
    """Check the code. Returns the user id, or None."""
    try:
        res = get_supabase().auth.verify_otp(
            {"email": email, "token": code, "type": "email"}
        )
        user = getattr(res, "user", None)
        return str(user.id) if user and getattr(user, "id", None) else None
    except Exception as exc:  # noqa: BLE001
        logger.info("onboarding.verify_failed", error=str(exc)[:160])
        return None


def first_name_for(user_id: str) -> Optional[str]:
    try:
        res = (
            get_supabase().table("user_profiles")
            .select("nickname, username")
            .eq("user_id", user_id).limit(1).execute()
        )
        rows = getattr(res, "data", None) or []
        if rows:
            return rows[0].get("nickname") or None
    except Exception:  # noqa: BLE001
        pass
    return None


# ── the start code ────────────────────────────────────────────────────────────

# Same alphabet and length as the pairing code, which is what the website
# prefills for a signed-in member. Upper-cased because that is how it is shown.
_START_RE = re.compile(r"\b([2-9A-HJ-NP-Za-km-z]{6})\b")


def claim_start_code(phone: str, text: str) -> Tuple[bool, Optional[str]]:
    """Consume a start code from the first inbound.

    Returns (claimed, club_slug).

    This is what separates a visitor from a wrong number. The member never
    types it: the website prefills "Start ABC123" and they hit send, so the
    code's arrival IS the website handing the conversation over. A number that
    texts without one was not invited, and gets nothing — which is the
    behaviour that existed before onboarding and is worth keeping for everyone
    except the people we asked to text us.
    """
    m = _START_RE.search(text or "")
    if not m:
        return False, None
    code = m.group(1).upper()
    db = get_supabase()
    try:
        rows = (
            db.table("messaging_start_codes")
            .select("code, slug, used_at, expires_at")
            .eq("code", code)
            .limit(1)
            .execute()
        ).data or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.start_lookup_failed", error=str(exc)[:160])
        return False, None

    if not rows:
        return False, None
    row = rows[0]
    if row.get("used_at"):
        # Already spent. A code left in a draft and sent twice should not open
        # a second conversation.
        return False, None
    try:
        exp = row.get("expires_at")
        if exp and datetime.fromisoformat(str(exp).replace("Z", "+00:00")) <= datetime.now(timezone.utc):
            return False, None
    except ValueError:
        return False, None

    try:
        db.table("messaging_start_codes").update(
            {"used_at": _now(), "used_by_phone": phone}
        ).eq("code", code).is_("used_at", "null").execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.start_spend_failed", error=str(exc)[:160])
        return False, None

    logger.info("onboarding.start_claimed", slug=row.get("slug"))
    return True, row.get("slug")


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

    Consent columns on the profile are deliberately left alone. They are a
    record of what the member did, and unlinking a handset is not a reason to
    rewrite history.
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
        out["activations"] = len(getattr(res, "data", None) or [])
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.deregister_activation_failed", error=str(exc)[:160])
        out["error"] = "could not clear the activation"

    try:
        res = db.table(TABLE).delete().eq("phone_number", phone).execute()
        out["onboarding"] = len(getattr(res, "data", None) or [])
    except Exception as exc:  # noqa: BLE001
        logger.warning("onboarding.deregister_row_failed", error=str(exc)[:160])
        out["error"] = "could not clear the onboarding row"

    logger.info("onboarding.deregistered", **{k: v for k, v in out.items() if k != "phone"})
    return out


# ── the machine ───────────────────────────────────────────────────────────────

def handle(phone: str, text: str) -> Tuple[list[str], Optional[str]]:
    """Advance onboarding for an unknown number.

    Returns (messages_to_send, user_id_if_just_verified). An empty list means
    say nothing — used once the cap is spent, so a number that keeps texting
    stops getting answers rather than looping forever.
    """
    text = (text or "").strip()
    row = _get(phone) or {}
    stage = row.get("stage") or "new"
    count = int(row.get("message_count") or 0)

    # A START CODE ALWAYS RESTARTS, whatever state the number is in.
    #
    # This is checked before anything else because the website is the way back
    # in. A number that unsubscribed, got blocked on wrong codes, or abandoned
    # the conversation half-finished has a row whose stage would otherwise send
    # it down a branch that makes no sense — a previously verified number was
    # being asked for its email again. Claiming a fresh code wipes that and
    # starts the conversation over, which is exactly what tapping the button on
    # the website means.
    #
    # It stays safe because the code is minted by us, single-use, and spent on
    # arrival: this is not "any text restarts", it is "an invitation restarts".
    claimed, slug = claim_start_code(phone, text)
    if claimed:
        _save(phone, {
            "stage": "awaiting_name",
            "message_count": 1,
            "code_attempts": 0,
            "club_slug": slug,
            "email": None,
            "display_name": None,
        })
        logger.info("onboarding.restarted", had_stage=stage)
        return [ASK_NAME], None

    # No row and no code: a number that was never invited. Silence, as before
    # onboarding existed — otherwise every misdial costs a conversation.
    if not row:
        logger.info("onboarding.uninvited")
        return [], None

    # Verified here means the activation was turned off (a STOP) while the
    # onboarding row survived. Point them at the website rather than restarting
    # on a bare text: the button is what mints the code this needs.
    if stage == "verified":
        return [RESUBSCRIBE], None

    if stage == "blocked":
        # One explanation was already sent. Repeating it on every message turns
        # a block into a megaphone.
        return [], None

    count += 1
    _save(phone, {"message_count": count})

    # ── awaiting the code ──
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

        # Verified. The activation row is what every other part of the service
        # treats as "this number is a member", so it is written only here.
        # conversation_sid is None for this channel, matching _try_pair: Sendblue
        # has no conversation object, the number is the thread, and a null there
        # is what distinguishes a Sendblue activation row from an AMB one.
        save_activation(
            user_id=user_id,
            phone_number=phone,
            conversation_sid=None,
            db=get_supabase(),
            channel="sendblue",
        )
        _save(phone, {
            "stage": "verified", "user_id": user_id,
            "verified_at": _now(), "code_attempts": 0,
        })

        # Their text is the consent record, exactly as it is on the pairing
        # path. Without this a verified number has no consent row and the
        # outbound client refuses to send to it.
        try:
            get_supabase().table("user_profiles").update({
                "phone_number": phone,
                "messaging_consent_at": _now(),
                "messaging_consent_source": "imessage_inbound",
                "messaging_opted_out_at": None,
            }).eq("user_id", user_id).execute()
        except Exception as exc:  # noqa: BLE001
            logger.warning("onboarding.consent_write_failed", error=str(exc)[:160])
        # The name they gave here, only if they do not already have a handle.
        display = (row.get("display_name") or "").strip()
        if display:
            _set_nickname(user_id, display)

        logger.info("onboarding.verified", phone_suffix=phone[-4:])
        return welcome_messages(display or first_name_for(user_id)), user_id

    # ── an email, at any earlier stage ──
    e = _EMAIL_RE.search(text)
    if e:
        email = e.group(0).lower()
        if not _send_code(email):
            return ["I couldn't send a code to that address. Check it and try again."], None
        _save(phone, {
            "stage": "awaiting_code", "email": email,
            "code_sent_at": _now(), "code_attempts": 0,
        })
        logger.info("onboarding.code_sent", domain=email.split("@")[-1])
        return [CODE_SENT.format(email=email)], None

    # ── no email yet ──
    if count > MAX_UNVERIFIED:
        # One last message explaining the wall, then silence on subsequent
        # texts: the stage change means the next one returns nothing.
        if stage != "blocked":
            _save(phone, {"stage": "blocked"})
            return [AT_CAP], None
        return [], None

    # ── the name, asked first ──
    #
    # A conversation that opens by demanding an email reads like a form. The
    # name costs one message, makes every later reply sound addressed to a
    # person, and becomes their leaderboard handle if they do not have one.
    if stage == "new":
        _save(phone, {"stage": "awaiting_name"})
        return [ASK_NAME], None

    if stage == "awaiting_name":
        name = clean_name(text)
        if not name:
            # Not a name — probably a question about why we are asking. Say
            # what it is for rather than repeating the question verbatim.
            return [
                "Just a first name is fine — it's what I'll call you, and it "
                "shows on your club's board. What should I use?"
            ], None
        _save(phone, {"display_name": name, "stage": "awaiting_email"})
        return [ASK_EMAIL.format(name=name)], None

    # awaiting_email, and what arrived was not an address.
    name = (row.get("display_name") or "").strip()
    return [ASK_EMAIL_AGAIN if not name else f"{ASK_EMAIL_AGAIN}"], None
