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

An inbound message from a number we do not recognise is dropped, deliberately.
The AMB path can afford to create a pending activation because the member had to
open that thread themselves; here, anyone can text the number. Creating an
account-shaped row from an unknown number would let a stranger occupy a slot in
our activation table by sending one message.

Docs: https://docs.sendblue.com/api-v2
"""
from __future__ import annotations

import hmac

import structlog
from fastapi import APIRouter, Request

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import deactivate_user
from app.services.message_dispatch import dispatch
from app.services.sendblue_client import get_sendblue_client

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
        # Unknown number — see the module docstring. Dropped without a reply, so
        # the number does not confirm to a stranger that it is live.
        logger.info("sendblue.unknown_sender")
        return {"status": "unknown_sender"}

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

    async def _send(msg: str):
        await client.send_message(from_number, msg)

    reply, intent = await dispatch(
        user_id=user_id,
        text=text,
        conversation_id=from_number,
        db=db,
        send_fn=_send,
        is_test=False,
    )

    if reply:
        await client.send_message(from_number, reply)

    logger.info(
        "sendblue.inbound_handled",
        intent=intent,
        service=body.get("service"),
        downgraded=bool(body.get("was_downgraded")),
    )
    return {"status": "ok", "intent": intent}
