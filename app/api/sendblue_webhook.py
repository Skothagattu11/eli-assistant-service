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
import hmac
import re
import time
import structlog
from fastapi import APIRouter, Request

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import deactivate_user
from app.crud.sessions import append_exchange
from app.services.assistant_tools import _short_url, _vitals_token, revoke_vitals_links
from app.services.message_dispatch import dispatch
from app.services.sendblue_client import get_sendblue_client
from app.services import onboarding

logger = structlog.get_logger(__name__)

router = APIRouter()


_LINK_RE = re.compile(r"https://(?:app\.)?entropylifestyle\.com/[^\s<>\"')]+")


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
    phone = (body.get("from_number") or "").strip()
    lock = _PHONE_LOCKS.setdefault(phone, asyncio.Lock())
    async with lock:
        try:
            await process_inbound(body)
        except Exception as exc:  # noqa: BLE001
            logger.error("sendblue.process_failed", error=str(exc)[:200])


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
            _remember(new_user_id, "[verification code]", msgs, db)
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

    # Bound, but still answering "what should I call you?". The code binds the
    # handset before the name is asked, so without this the reply went to the
    # assistant, which had never seen the question.
    if onboarding.is_awaiting_name(from_number):
        msgs, _ = onboarding.handle(from_number, text)
        msgs = await _with_real_link(msgs, user_id)
        for m in msgs:
            await client.send_message(from_number, m)
        _remember(user_id, text, msgs, db)
        logger.info("sendblue.onboarding_name", replied=len(msgs))
        return {"status": "onboarding_name"}

    # A photo with no caption is a meal. That is the only thing members send
    # images of here, and it saves asking "what is this?" for the one inbound
    # the meal pipeline already handles end to end.
    if media_url and not text:
        # Said plainly, so the model asks rather than guesses. log_meal refuses
        # a "[photo]" description outright.
        text = "[photo — you can't see it; ask what it shows, in words]"

    # dispatch calls this as (conversation_id, body) — see its docstring. Taking
    # a single argument raised TypeError on every reply, which never showed
    # because inbound was pointed at a dead tunnel until 2026-10-01.
    async def _send(_conversation_id: str, msg: str) -> None:
        for part in split_links(msg):
            await client.send_message(from_number, part)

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
