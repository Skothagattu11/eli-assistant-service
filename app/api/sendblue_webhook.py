"""
Sendblue inbound webhook.

Mirrors sinch_webhook: verify → identify the member → dispatch → reply. The
dispatch layer is shared, so a reply typed into a Sendblue thread lands on
exactly the same handlers as one typed into Apple Messages for Business.

  Configure in the Sendblue dashboard:
    URL:    https://<hos-messaging-service host>/webhooks/sendblue/inbound
    Secret: set SENDBLUE_WEBHOOK_SECRET to the same value

IDENTIFYING THE MEMBER

Sendblue has no conversation object — the thread is the phone number. So the
member is resolved by matching `from_number` against
`imessage_activations.phone_number` where `channel = 'sendblue'`.

That is a different lookup from the AMB clients, which match on
`conversation_sid`, and it is the reason `get_activation_by_phone` exists rather
than reusing `get_activation_by_conversation`.

An inbound message from a number we do not recognise does NOT become an
activation. The AMB path can afford to create a pending one because the member
had to open that thread themselves; here, anyone can text the number, so an
account-shaped row from a stranger would let them occupy a slot by sending one
message.

Such a number goes to onboarding.py instead of being dropped: it is asked for an
email and must prove it with an emailed code before anything is written. Until
then it gets no tools, no context and no writes — see that module for why the
email rather than the handset alone.

Docs: https://docs.sendblue.com/api-v2
"""
from __future__ import annotations

import asyncio
import inspect
import hmac
import re
import time
from typing import Optional
import httpx
import structlog
from fastapi import APIRouter, Request

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import deactivate_user
from app.crud.sessions import append_exchange
from app.services.assistant_tools import _short_url, _vitals_token, revoke_vitals_links
from app.services.message_dispatch import dispatch
from app.services.sendblue_client import get_sendblue_client
from app.services import ai_consent, ai_gateway, eli_groups, onboarding, plain_text

logger = structlog.get_logger(__name__)

router = APIRouter()


_LINK_RE = re.compile(r"https://(?:app\.)?entropylifestyle\.com/[^\s<>\"')]+")


#: The pause before a follow-up bubble. Long enough that it lands as a second
#: message they notice, short enough not to feel like a separate conversation.
BUBBLE_PAUSE_S = 1.5


async def send_bubbles(client, number: str, msg: str) -> None:
    """Send a reply: each BUBBLE_BREAK part as its own message, a beat apart,
    and within each part every link as its own card."""
    for i, bubble in enumerate(plain_text.bubbles(msg)):
        if i:
            await asyncio.sleep(BUBBLE_PAUSE_S)
        for part in split_links(bubble):
            await client.send_message(number, part)


def split_links(msg: str) -> list[str]:
    """The text, then each of our links as its own message.

    iMessage only draws a preview card for a message that is nothing but a URL;
    a link inside a sentence is a long run of blue text. Sent on its own, the
    same link becomes a tappable card with the page's title and image.
    """
    links = [u.rstrip(".,);:") for u in _LINK_RE.findall(msg or "")]
    if not links:
        return [msg]
    text = msg
    for u in links:
        text = text.replace(u, "")
    # "Here you go: " → "Here you go" — the card is what follows.
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip().rstrip(":").strip()
    return ([text] if text else []) + list(dict.fromkeys(links))


async def _with_real_link(msgs: list[str], user_id: str) -> list[str]:
    """The welcome lists "Your vitals: <url>". As written that is the bare /v,
    which without a code shows "this link has expired" — a new member's first
    link was a dead end. Mint theirs; drop the line if that fails."""
    line = f"Your vitals: {onboarding.VITALS_URL}\n"
    if not any(line in m for m in msgs):
        return msgs
    code = await _vitals_token(user_id)
    real = f"Your vitals: {_short_url(code, None, [])}\n" if code else ""
    return [m.replace(line, real) for m in msgs]


def _remember(user_id: str, user_text: str, msgs: list[str], db) -> None:
    """Put an onboarding turn in the same history the assistant reads.

    Onboarding sends straight from here, so none of it reached chat_sessions:
    the assistant's first view of a new member was a bare "Martin", with the
    question that prompted it nowhere in its context.
    """
    if not msgs:
        return
    try:
        append_exchange(user_id, user_text, "\n\n".join(msgs), db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("sendblue.history_append_failed", error=str(exc)[:160])


#: Image types worth attempting. Sendblue also forwards video and audio, and a
#: 30-second clip would be paid for in Gemini tokens before anything could say it
#: was not a plate of food.
_PHOTO_TYPES = ("image/jpeg", "image/jpg", "image/png", "image/heic",
                "image/heif", "image/webp")


async def _fetch_media(url: str) -> tuple[bytes | None, str, str | None]:
    """Download an inbound attachment. (bytes, mime, refusal reason).

    Guarded on type and size BEFORE the model sees it, because both failures are
    cheap to detect here and expensive to discover afterwards. `log_writer` caps
    size too — this is the earlier of the two, so a large image is never held in
    memory twice.
    """
    from app.services.log_writer import PHOTO_MAX_BYTES  # noqa: PLC0415

    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as c:
            r = await c.get(url)
        if r.status_code != 200:
            logger.warning("sendblue.media_fetch_failed", status=r.status_code)
            return None, "", "I could not open that attachment — send it again?"
        mime = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
        if mime and mime not in _PHOTO_TYPES:
            # Said specifically: "that is a video" is a useful answer, "I cannot
            # read that" is not.
            kind = mime.split("/")[0] or "file"
            return None, mime, (f"I can only read photos — that came through as a "
                                f"{kind}. Send a picture and I'll take a look.")
        if len(r.content) > PHOTO_MAX_BYTES:
            return None, mime, "That image is too large for me to read — send a smaller one?"
        return r.content, mime or "image/jpeg", None
    except Exception as exc:  # noqa: BLE001
        logger.warning("sendblue.media_fetch_error", error=str(exc)[:160])
        return None, "", "I could not open that attachment — send it again?"


async def _handle_photo(user_id: str, number: str, media_url: str,
                        caption: str | None, client, db) -> dict | None:
    """An inbound photo, start to finish. None means "not handled, carry on".

    TWO BRANCHES, AND THEY ARE NOT THE SAME KIND OF REPLY

      food         a deterministic breakdown, then "what do you want to do with
                   it". The numbers are formatted here, by hand, and never pass
                   through a chatty model — a kcal figure a model got to re-phrase
                   is one that can be rounded, re-ordered or embellished between
                   the parser and the member.

      anything     the assistant, with the image attached and a grounding block
      else         saying what was read out of the frame. That path can call
                   get_trends, compare_metrics and get_logged_day, so "why was my
                   run bad?" is answered against their last week rather than from
                   the picture alone.

    ONE VISION CALL EITHER WAY

    `photo_reader.read` classifies AND extracts in the same call. When the answer
    is "meal" the meal object is already in that JSON, so the food path hands it
    straight to `log_writer.draft_from_parsed` instead of paying to read the photo
    a second time.
    """
    from app.services import log_writer, photo_reader, photo_store  # noqa: PLC0415

    image, mime, refusal = await _fetch_media(media_url)
    if refusal:
        await client.send_message(number, refusal)
        _remember(user_id, "[photo]", [refusal], db)
        return {"status": "photo_refused"}

    try:
        parsed = await photo_reader.read(image, mime, caption)
    except ValueError:
        msg = "I couldn't read that photo — send it again?"
        await client.send_message(number, msg)
        _remember(user_id, caption or "[photo]", [msg], db)
        return {"status": "photo_unreadable"}

    kind = parsed.get("kind") or "other"

    if kind == "meal":
        result = log_writer.draft_from_parsed(user_id, parsed, caption=caption)
        msg = (f"{result['error'].capitalize()}." if result.get("error")
               else _photo_breakdown(result))
        await client.send_message(number, msg)
        _remember(user_id, caption or "[photo]", [msg], db)
        # Stored AFTER the reply, so a slow bucket never delays an answer. The
        # extraction is the breakdown the member just saw, which is what makes
        # "what did I eat at that restaurant" answerable weeks later.
        await photo_store.save(
            user_id, image, mime, kind="meal", caption=caption,
            extraction={k: result.get(k) for k in ("title", "items", "total")
                        if result.get(k) is not None},
        )
        logger.info("sendblue.photo_handled", kind="meal",
                    outcome="error" if result.get("error") else "estimated")
        return {"status": "photo"}

    # ── everything else goes to the assistant, which can see it ──────────────
    details = parsed.get("details") or {}
    saw = parsed.get("saw") or "a photo"

    grounding = await _grounding_for(user_id, kind, details, db)
    question = _photo_question(kind, saw, caption, grounding)

    async def _send(_conversation_id: str, msg: str) -> None:
        await send_bubbles(client, number, msg)

    reply, _intent = await dispatch(
        user_id=user_id,
        text=question,
        conversation_id=number,
        db=db,
        send_fn=_send,
        is_test=False,
        can_write=True,
        image=image,
        image_mime=mime,
        # What goes in the transcript. The briefing above is for the model; this
        # is what the member actually did, so a later turn reading history sees
        # "[photo: a Strava run screenshot] why was this run so slow?" rather than
        # a paragraph describing them in the third person.
        history_text=_photo_history_line(saw, caption),
    )

    # dispatch already sent through send_fn and wrote the exchange to history.
    extraction = {"saw": saw, "details": details}
    if grounding.get("event"):
        extraction["matched_event"] = grounding["event"]
    await photo_store.save(user_id, image, mime, kind=kind, caption=caption,
                           extraction=extraction)
    logger.info("sendblue.photo_handled", kind=kind, replied=bool(reply),
                matched=bool(grounding.get("event")))
    return {"status": "photo"}


def _photo_history_line(saw: str, caption: str | None) -> str:
    """The transcript entry for a photo turn.

    Short on purpose. History is replayed verbatim for twenty turns, so this is
    paid for on every later message in the conversation.
    """
    head = f"[photo: {saw}]"
    return f"{head} {caption}" if caption else head


async def _grounding_for(user_id: str, kind: str, details: dict, db) -> dict:
    """What the model should be told beyond the picture itself.

    Only the workout case needs a lookup, and it is the case that most needs one:
    the session in the screenshot is nearly always already in the member's account
    with exact numbers, and answering from the pixels while the row exists is how
    the assistant ends up disagreeing with the member's own app.
    """
    if kind != "workout_screenshot":
        return {}

    from app.services import screenshot_match  # noqa: PLC0415

    events = screenshot_match.candidates(user_id, db)
    event, why = screenshot_match.match(details, events)
    if not event:
        return {"event": None, "why": why}
    return {"event": screenshot_match.describe(event), "why": why}


#: What to tell the model about each kind of photo. The member's own words are
#: appended separately — these describe the SITUATION only, and never put words in
#: their mouth.
_PHOTO_FRAME = {
    "workout_screenshot": "They sent a screenshot of a workout from a fitness app.",
    "menu": "They sent a photo of a menu.",
    "ingredient_label": "They sent a photo of a nutrition label or ingredients list.",
    "body": "They sent a photo of themselves.",
    "document": "They sent a photo of a medical document.",
    "other": "They sent a photo.",
}


def _photo_question(kind: str, saw: str, caption: str | None,
                    grounding: dict) -> str:
    """The turn the assistant actually receives.

    A briefing rather than the bare caption, because the model needs three things
    the image does not carry: what kind of photo this is, what was already read out
    of it, and — for a workout — whether the real session was found in their
    account. Without the last one it has no way to know that the numbers it can see
    are not the numbers it should quote.
    """
    lines = [_PHOTO_FRAME.get(kind, _PHOTO_FRAME["other"]),
             f"At a glance it is {saw}."]

    if kind == "workout_screenshot":
        ev = grounding.get("event")
        if ev:
            bits = ", ".join(f"{k}: {v}" for k, v in ev.items() if k != "source")
            lines.append(
                "This session IS in their account, matched by "
                f"{grounding.get('why') or 'activity and duration'}. Use THESE "
                f"figures, not the ones in the picture — {bits}. These came from "
                "their device so they are exact; the screenshot's are read off "
                "pixels and can be wrong.")
        else:
            lines.append(
                f"This session is NOT in their account ({grounding.get('why')}). "
                "Any number you use therefore comes from the picture, so say so, "
                "and offer to log it rather than assuming it already is.")

    if caption:
        lines.append('They wrote: "' + caption + '"')
    else:
        lines.append("They wrote nothing with it. Say what you can see, then ask "
                     "what they want to know about it.")
    return "\n".join(lines)


def _photo_breakdown(draft: dict) -> str:
    """The estimate, written out. Deterministic for the same reason the digests
    are: the numbers came from the parser and nothing should get a chance to
    round, re-order or embellish them between there and the member.

    Ends on "Good to log?" because that is the exact phrase the system prompt
    tells the model to answer with confirm_meal — a photo turn and a text turn
    must leave the conversation in the same place.

    The second sentence exists because logging is not the only thing a member
    wants from a photo of their lunch. Asking whether it fits their day is just as
    common, and a reply that offers only "log / do not log" teaches them that is
    all this can do. It is phrased as an aside and not a second question, so "yes"
    still means log and nothing else — two real questions in one message is how a
    confirmation becomes ambiguous.
    """
    lines = []
    title = (draft.get("title") or "").strip()
    lines.append(f"{title} — here's what I can see:" if title else "Here's what I can see:")

    for item in (draft.get("items") or [])[:8]:
        name = (item.get("name") or "item").strip()
        portion = (item.get("portion") or "").strip()
        kcal = item.get("calories")
        bits = [name + (f", {portion}" if portion else "")]
        if kcal is not None:
            bits.append(f"{int(kcal)} kcal")
        lines.append("• " + " — ".join(bits))

    total = draft.get("total") or {}
    kcal, protein = total.get("calories"), total.get("protein_g")
    if kcal is not None and protein is not None:
        lines.append(f"\nTotal {int(kcal)} kcal, {int(protein)}g protein.")
    elif kcal is not None:
        lines.append(f"\nTotal {int(kcal)} kcal.")

    # The estimate is from a picture. Saying so once is honest; saying it twice
    # is hedging.
    lines.append("Estimated from the photo. Good to log? I can also tell you how "
                 "it fits today, or what to pair it with.")

    # A meal shown earlier and never confirmed. Said here because this reply is
    # written by hand and never passes the assistant's own reminder check.
    others = [o.get("title") for o in (draft.get("other_open_drafts") or []) if o.get("title")]
    if len(others) == 1:
        lines.append(f"\nYour {others[0]} from earlier isn't logged yet either. Say \"both\" to log it too.")
    elif others:
        lines.append(f"\nThese from earlier aren't logged yet either: {', '.join(others)}. "
                     "Say \"all\" to log them too.")
    return "\n".join(lines)


def _verify(request: Request) -> bool:
    """Sendblue sends the configured secret in a header rather than signing the
    body. Compared in constant time.

    An unset secret refuses everything. This endpoint performs writes on behalf
    of a member from an unauthenticated request, so failing open would let
    anyone who found the URL forge 'log my class' for any number they guessed.
    The AMB webhooks can be laxer because their payloads carry a conversation id
    we issued; a phone number is public.
    """
    expected = settings.SENDBLUE_WEBHOOK_SECRET
    if not expected:
        logger.error("sendblue.webhook_secret_not_configured")
        return False
    got = (
        request.headers.get("sb-signing-secret")
        or request.headers.get("x-sendblue-secret")
        or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    )
    return bool(got) and hmac.compare_digest(got, expected)


def _get_activation_by_phone(phone: str, db) -> dict | None:
    try:
        res = (
            db.table("imessage_activations")
            .select("user_id, phone_number, active, channel")
            .eq("phone_number", phone)
            .eq("channel", "sendblue")
            .eq("active", True)
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
        return rows[0] if rows else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("sendblue.activation_lookup_failed", error=str(exc))
        return None


@router.get("/webhooks/sendblue/inbound")
@router.head("/webhooks/sendblue/inbound")
async def sendblue_inbound_probe():
    """Liveness probe for the webhook URL.

    Sendblue's dashboard validates a webhook by fetching it before it will save
    the URL, and a POST-only route answers that with 405 — which surfaces in
    their UI as a 400 on the save call, with nothing to say the URL itself was
    the problem.

    Deliberately returns no data and does no work. Anyone may call this; it
    reveals only that a webhook lives here, which is already implied by the URL
    being configured. Inbound messages still arrive by POST and are still
    rejected without the shared secret.
    """
    return {"status": "ok", "channel": "sendblue"}


# ── once, in order, and fast ────────────────────────────────────────────────
#
# A turn that logs a meal takes ~12s (several model rounds plus the parser).
# Sendblue gave up waiting and redelivered the same message twice, 12s apart,
# and each delivery re-ran the whole turn: three replies to one text, and the
# lunch removed and re-logged three times with three different numbers.
#
# So the webhook acknowledges at once and does the work in the background
# (Cloud Run runs with --no-cpu-throttling, so the task keeps its CPU), and
# every message_handle is processed once. The handle is claimed in the
# database, which holds across instances; a process-local set backs it up if
# that table is unavailable. Messages from one number are handled in order.

_SEEN_LOCAL: dict[str, float] = {}
_SEEN_TTL = 600.0
_PHONE_LOCKS: dict[str, asyncio.Lock] = {}
_TASKS: set[asyncio.Task] = set()  # strong refs, or a running task can be collected


def _first_delivery(handle: str | None) -> bool:
    """True the first time a message handle is seen, False for a redelivery."""
    if not handle:
        return True  # nothing to key on; treat as new
    now = time.monotonic()
    for k, t in list(_SEEN_LOCAL.items()):
        if now - t > _SEEN_TTL:
            _SEEN_LOCAL.pop(k, None)
    if handle in _SEEN_LOCAL:
        return False
    _SEEN_LOCAL[handle] = now
    try:
        get_supabase().table("sendblue_inbound_handles").insert({"handle": handle}).execute()
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "duplicate key" in msg or "23505" in msg:
            return False  # another instance already has it
        logger.info("sendblue.dedupe_store_unavailable", error=msg[:120])
    return True


async def _process_in_order(body: dict) -> None:
    # A group's messages are ordered per group, not per sender: two people
    # talking at once must not get Eli's answers crossed.
    group_id = (body.get("group_id") or "").strip()
    key = f"group:{group_id}" if group_id else (body.get("from_number") or "").strip()
    lock = _PHONE_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        try:
            if group_id:
                await process_group(body)
            else:
                await process_inbound(body)
        except Exception as exc:  # noqa: BLE001
            logger.error("sendblue.process_failed", error=str(exc)[:200])


async def process_group(body: dict) -> dict:
    """A message in an iMessage group Eli's number is in (eli_groups.py).

    Before groups existed every group message was treated as 1:1 from its
    sender: answered privately, and a stranger in the group was walked through
    onboarding. With the feature off they are now ignored instead.
    """
    if not getattr(settings, "ELI_GROUPS_ENABLED", False):
        logger.info("sendblue.group_ignored")
        return {"status": "group_ignored"}

    from_number = (body.get("from_number") or "").strip()
    if not from_number:
        return {"status": "no_sender"}
    db = get_supabase()

    # A carrier-level opt-out is about the number, wherever it was typed.
    if body.get("opted_out"):
        act = _get_activation_by_phone(from_number, db)
        if act:
            deactivate_user(act["user_id"], db)
            await revoke_vitals_links(act["user_id"])
        return {"status": "opted_out"}

    client = get_sendblue_client()

    async def _personal(user_id: str, phone: str, text: str) -> Optional[str]:
        """The sender's 1:1 assistant (with its logging tools); what it says comes
        back for the group instead of going to their own thread."""
        said: list[str] = []

        async def _collect(_conversation_id: str, msg: str) -> None:
            said.append(msg)

        reply, _intent = await dispatch(user_id=user_id, text=text, conversation_id=phone, db=db,
                                        send_fn=_collect, is_test=False, can_write=True)
        return "\n\n".join(said) or reply or None

    out = await eli_groups.handle(body, db, client, _personal)
    logger.info("sendblue.group_handled", status=out.get("status"))
    return out


@router.post("/webhooks/sendblue/inbound")
async def sendblue_inbound(request: Request):
    if not _verify(request):
        logger.warning("sendblue.webhook_rejected")
        return {"status": "unauthorized"}

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return {"status": "bad_payload"}

    # Our own outbound messages echo back on the same webhook. Ignoring them is
    # not an optimisation — dispatching one would have Entropy reply to itself.
    if body.get("is_outbound"):
        return {"status": "ignored_outbound"}

    if not _first_delivery(body.get("message_handle")):
        logger.info("sendblue.redelivery_ignored")
        return {"status": "duplicate"}

    task = asyncio.create_task(_process_in_order(body))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return {"status": "accepted"}


async def process_inbound(body: dict) -> dict:
    """One inbound message, start to finish. Runs after the webhook has
    already answered Sendblue."""
    from_number = (body.get("from_number") or "").strip()
    text = (body.get("content") or "").strip()
    media_url = body.get("media_url")

    if not from_number:
        return {"status": "no_sender"}

    # A member who opted out at the carrier level. Sendblue reports it; honour it
    # immediately and stop sending, regardless of what our own consent column
    # says.
    if body.get("opted_out"):
        db = get_supabase()
        act = _get_activation_by_phone(from_number, db)
        if act:
            deactivate_user(act["user_id"], db)
            await revoke_vitals_links(act["user_id"])
        logger.info("sendblue.carrier_opt_out")
        return {"status": "opted_out"}

    db = get_supabase()
    activation = _get_activation_by_phone(from_number, db)

    # "JOIN K7Q2XA": an invitation to an Eli group chat, from anyone - a guest
    # with no account included. Texting it is their consent to the group.
    code = eli_groups.parse_join(text) if getattr(settings, "ELI_GROUPS_ENABLED", False) else None
    if code:
        client = get_sendblue_client()
        msg = await eli_groups.join(db, client, from_number, code)
        await client.send_message(from_number, msg)
        logger.info("sendblue.group_join")
        return {"status": "group_join"}

    if not activation:
        # A number we do not know. It used to be checked for a pairing code
        # first, which bound the handset immediately for a signed-in member.
        # That is gone: one path now, so everyone proves an email the same way
        # and there is no session state deciding what a text means.
        msgs, new_user_id = onboarding.handle(from_number, text)
        if new_user_id:
            msgs = await _with_real_link(msgs, new_user_id)
        if msgs:
            client = get_sendblue_client()
            for m in msgs:
                await client.send_message(from_number, m)
        if new_user_id:
            # The code itself is a credential, even a spent one — the thread
            # records that one was sent, not what it was.
            _remember(new_user_id, "[verification code]", onboarding.without_name(msgs), db)
        logger.info("sendblue.onboarding", replied=len(msgs), verified=bool(new_user_id))
        return {"status": "onboarding", "verified": bool(new_user_id)}

    user_id = activation["user_id"]
    client = get_sendblue_client()

    if text.lower() in ("stop", "unsubscribe", "stopall", "quit"):
        deactivate_user(user_id, db)
        await revoke_vitals_links(user_id)
        try:
            get_supabase().table("user_profiles").update(
                {"messaging_opted_out_at": "now()"}
            ).eq("user_id", user_id).execute()
        except Exception as exc:  # noqa: BLE001
            logger.warning("sendblue.opt_out_write_failed", error=str(exc))
        await client.send_message(from_number, "You're unsubscribed. Reply START to turn messages back on.")
        return {"status": "deactivated"}

    # "AI OFF" / "AI ON" is the member's switch for AI, so it is read before
    # anything could hand the message to a model.
    confirm = ai_consent.handle_command(user_id, text)
    if confirm:
        await client.send_message(from_number, confirm)
        _remember(user_id, text, [confirm], db)
        return {"status": "ai_consent_set"}

    # Bound, but still answering "what should I call you?". The code binds the
    # handset before the name is asked, so without this the reply went to the
    # assistant, which had never seen the question.
    if onboarding.is_awaiting_name(from_number):
        msgs, _ = onboarding.handle(from_number, text)
        msgs = await _with_real_link(msgs, user_id)
        for m in msgs:
            await client.send_message(from_number, m)
        # History is replayed to the model, and a name is an identifier.
        _remember(user_id, "[their name]" if onboarding.clean_name(text) else text,
                  onboarding.without_name(msgs), db)
        logger.info("sendblue.onboarding_name", replied=len(msgs))
        return {"status": "onboarding_name"}

    # Consent, before the photo reader and the assistant (both are models).
    # Declined: a fixed reply, and the message is not kept for a later model.
    # Never asked: texting Eli is consent; this reply says so, once.
    refusal, disclose = ai_consent.for_inbound(user_id)
    if refusal:
        await client.send_message(from_number, refusal)
        logger.info("sendblue.ai_consent_refused")
        return {"status": "ai_consent_off"}
    # The photo reader and the assistant both call the model; both are for
    # this member (ai_gateway: consent, identifiers).
    with ai_gateway.use_subject(user_id, "imessage"):
        out = await _answer(user_id, from_number, text, media_url, client, db, body)
    if disclose:
        await client.send_message(from_number, ai_consent.DISCLOSURE)
    return out


async def _answer(user_id: str, from_number: str, text: str, media_url, client, db,
                  body: dict) -> dict:
    """A consented member's message: the photo path or the assistant."""
    # "..." on their phone at once. A cold answer takes 5-15 s (context snapshot,
    # then the model), and without it the member sees nothing at all for that long.
    # Its own task: send_typing waits on Sendblue for up to 5 s, and the answer
    # must not wait behind a cosmetic call.
    async def _typing() -> None:
        try:
            pending = client.send_typing(from_number)
            if inspect.isawaitable(pending):
                await pending
        except Exception as exc:  # noqa: BLE001 - cosmetic; never fail an answer over it
            logger.debug("sendblue.typing_failed", error=str(exc)[:120])

    typing = asyncio.create_task(_typing())
    _TASKS.add(typing)
    typing.add_done_callback(_TASKS.discard)

    # ── a photo ──────────────────────────────────────────────────────────────
    #
    # Read it, decide WHAT IT IS, and route on that. Food gets the deterministic
    # breakdown; everything else goes to the assistant with the image attached, so
    # a Strava screenshot can be answered against their last week of sleep and
    # training rather than from the picture alone.
    #
    # Intercepted here rather than left to dispatch because the classification has
    # to happen before anything else can decide what the message means — and
    # because the food branch must NOT go through the model. Its numbers are
    # formatted by hand, which is the whole reason they can be trusted.
    #
    # The text parser's old guard stays exactly where it was: estimate_meal still
    # refuses a "[photo" description outright, because it once invented a 100 kcal
    # "photo of food" from a picture of a water bottle. Nothing on this path feeds
    # it one.
    #
    # The food result lands in the same pending draft the text path uses, so "yes"
    # reaches confirm_meal unchanged. A photo is another way to describe a meal,
    # not a second logging system.
    if media_url:
        handled = await _handle_photo(user_id, from_number, media_url,
                                      caption=text or None, client=client, db=db)
        if handled:
            return handled

    # dispatch calls this as (conversation_id, body) — see its docstring. Taking
    # a single argument raised TypeError on every reply, which never showed
    # because inbound was pointed at a dead tunnel until 2026-10-01.
    async def _send(_conversation_id: str, msg: str) -> None:
        await send_bubbles(client, from_number, msg)

    reply, intent = await dispatch(
        user_id=user_id,
        text=text,
        conversation_id=from_number,
        db=db,
        send_fn=_send,
        is_test=False,
        # The activation row resolved above IS the identity: it exists only
        # because this handset returned an emailed code.
        can_write=True,
    )

    # No send here: dispatch already sent through send_fn. Doing it again is how
    # a member gets every answer twice.

    logger.info(
        "sendblue.inbound_handled",
        intent=intent,
        service=body.get("service"),
        downgraded=bool(body.get("was_downgraded")),
    )
    return {"status": "ok", "intent": intent}
