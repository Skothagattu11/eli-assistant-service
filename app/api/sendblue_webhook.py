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

import hmac
import re
from datetime import datetime, timezone

import structlog
from fastapi import APIRouter, Request

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import deactivate_user, save_activation
from app.services.message_dispatch import dispatch
from app.services.sendblue_client import get_sendblue_client
from app.services import onboarding

logger = structlog.get_logger(__name__)

router = APIRouter()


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


_CODE_RE = re.compile(r"\b([2-9A-HJ-NP-Za-km-z]{6})\b")


def _try_pair(phone: str, text: str, db) -> str | None:
    """Link an unknown number to a member using a pairing code in their text.

    The code was minted by /api/v1/actions/pair while the member was signed in
    on the web, so possession of it proves the sender is that member. Their act
    of sending is the consent, which is why this is also where
    messaging_consent_at is written.

    Returns the member's user id when the number was linked, so the caller can
    greet them by name. A bool would do for the branch, but then the welcome
    would have to look the activation back up to say anything personal.
    """
    m = _CODE_RE.search(text or "")
    if not m:
        return None
    code = m.group(1).upper()

    try:
        res = (
            db.table("action_tokens")
            .select("token, user_id, expires_at, used_at")
            .eq("token", code)
            .eq("action", "link_phone")
            .limit(1)
            .execute()
        )
        rows = getattr(res, "data", None) or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("sendblue.pair_lookup_failed", error=str(exc))
        return None

    if not rows:
        return None
    row = rows[0]
    if row.get("used_at"):
        logger.info("sendblue.pair_code_already_used")
        return None

    expires = row.get("expires_at")
    try:
        if expires and datetime.fromisoformat(str(expires).replace("Z", "+00:00")) <= datetime.now(timezone.utc):
            logger.info("sendblue.pair_code_expired")
            return None
    except ValueError:
        return None

    user_id = row["user_id"]

    # Spend the code first. If anything below fails the member can tap the button
    # again for a fresh one, whereas a code left live is one a forwarded message
    # could still redeem.
    try:
        db.table("action_tokens").update({"used_at": datetime.now(timezone.utc).isoformat()}) \
          .eq("token", code).is_("used_at", "null").execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("sendblue.pair_spend_failed", error=str(exc))
        return None

    try:
        # conversation_sid is null for this channel: Sendblue has no conversation
        # object, the number is the thread. That is also what distinguishes a
        # Sendblue activation row from an AMB one.
        save_activation(
            user_id=user_id,
            phone_number=phone,
            conversation_sid=None,
            db=db,
            channel="sendblue",
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("sendblue.pair_activation_failed", error=str(exc))
        return None

    # Their text is the consent record.
    try:
        db.table("user_profiles").update(
            {
                "phone_number": phone,
                "messaging_consent_at": datetime.now(timezone.utc).isoformat(),
                "messaging_consent_source": "imessage_inbound",
                "messaging_opted_out_at": None,
            }
        ).eq("user_id", user_id).execute()
    except Exception as exc:  # noqa: BLE001
        logger.warning("sendblue.pair_consent_write_failed", error=str(exc))

    logger.info("sendblue.paired")
    return user_id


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
        logger.info("sendblue.carrier_opt_out")
        return {"status": "opted_out"}

    db = get_supabase()
    activation = _get_activation_by_phone(from_number, db)

    if not activation:
        # A number we do not know. The only way in is a pairing code the member
        # was shown while signed in on the web — their text then proves who they
        # are, and sending it is the consent.
        paired = _try_pair(from_number, text, db)
        if paired:
            # The same welcome a new visitor gets. This path used to send one
            # line — "you're connected" — which tells a member nothing about
            # what they just connected TO. Knowing you can text what you ate and
            # have it logged is the whole point, and a signed-in member needs
            # that as much as a stranger does; they simply did not have to prove
            # who they are first.
            #
            # The name comes from their profile rather than being asked for,
            # because pairing already identified them.
            client = get_sendblue_client()
            for msg in onboarding.welcome_messages(onboarding.first_name_for(paired)):
                await client.send_message(from_number, msg)
            return {"status": "paired"}

        # Still unknown. Previously dropped without a reply, which protected the
        # number from confirming it was live but also meant a member who started
        # on the website and texted in got silence — indistinguishable from the
        # product being broken.
        #
        # Onboarding replaces the drop: it asks for an email, proves it with a
        # code, and only then writes the activation row. Until that code comes
        # back the sender is still a stranger, gets no tools, no context and no
        # writes, and is capped at a handful of messages. See onboarding.py.
        msgs, new_user_id = onboarding.handle(from_number, text)
        if msgs:
            client = get_sendblue_client()
            for m in msgs:
                await client.send_message(from_number, m)
        logger.info(
            "sendblue.onboarding",
            replied=len(msgs),
            verified=bool(new_user_id),
        )
        return {"status": "onboarding", "verified": bool(new_user_id)}

    user_id = activation["user_id"]
    client = get_sendblue_client()

    if text.lower() in ("stop", "unsubscribe", "stopall", "quit"):
        deactivate_user(user_id, db)
        try:
            get_supabase().table("user_profiles").update(
                {"messaging_opted_out_at": "now()"}
            ).eq("user_id", user_id).execute()
        except Exception as exc:  # noqa: BLE001
            logger.warning("sendblue.opt_out_write_failed", error=str(exc))
        await client.send_message(from_number, "You're unsubscribed. Reply START to turn messages back on.")
        return {"status": "deactivated"}

    # A photo with no caption is a meal. That is the only thing members send
    # images of here, and it saves asking "what is this?" for the one inbound
    # the meal pipeline already handles end to end.
    if media_url and not text:
        text = "[photo]"

    # dispatch calls this as (conversation_id, body) — see its docstring. Taking
    # a single argument raised TypeError on every reply, which never showed
    # because inbound was pointed at a dead tunnel until 2026-10-01.
    async def _send(_conversation_id: str, msg: str) -> None:
        await client.send_message(from_number, msg)

    reply, intent = await dispatch(
        user_id=user_id,
        text=text,
        conversation_id=from_number,
        db=db,
        send_fn=_send,
        is_test=False,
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
