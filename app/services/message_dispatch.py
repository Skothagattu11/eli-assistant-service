"""
Shared message dispatch logic used by both Twilio and Sunshine webhook handlers.

Both channels receive a (user_id, text, conversation_id) triple and need the
same intent routing → handler → send flow. This module owns that logic so
neither webhook file duplicates it.

Usage:
    reply, intent_val = await dispatch(
        user_id=...,
        text=...,
        conversation_id=...,
        db=...,
        send_fn=async_send_fn,   # async (conversation_id: str, body: str) -> None
        session=...,
    )
"""
from datetime import date, datetime, timezone
from typing import Callable, Optional
import asyncio

import httpx
import structlog
from supabase import Client

from app.core.config import settings, get_p_headers
from app.crud.activations import deactivate_user
from app.crud.sessions import append_exchange, get_session, save_session
from app.handlers.task_handler import (
    handle_task_complete, handle_task_skip, handle_task_swap,
    handle_task_swap_confirm, handle_task_why,
)
from app.handlers.cart_handler import handle_cart_check
from app.handlers.qa_handler import handle_qa
from app.handlers.rehab_handler import handle_rehab
from app.core.database import get_user_local_date
from app.services.context_service import ContextService, context_service
from app.services.intent_router import IntentRouter, Intent
from app.services import ai_gateway, assistant, assistant_tools

logger = structlog.get_logger(__name__)
_intent_router = IntentRouter()
_context_service = context_service  # shared with the reminder loop: one warm cache


async def _fetch_plan(user_id: str, for_date: str) -> Optional[dict]:
    """The member's plan for the day.

    Carries the service key. Without it this is an anonymous request, which the
    personalization API accepts today only because ENABLE_AUTH is false there —
    and the failure mode when that is fixed is the quiet one: a 401 is caught
    below, returns None, and dispatch substitutes an empty plan. The assistant
    then loses the protocol name, the energy zone and the day's tasks on every
    single message, with nothing raised anywhere to say so.
    """
    base = settings.PERSONALIZATION_API_URL
    url = f"{base}/api/v1/personalization/daily-plan/{user_id}/{for_date}"
    try:
        async with httpx.AsyncClient(timeout=8.0, headers=get_p_headers()) as client:
            r = await client.get(url)
            if r.status_code == 200:
                data = r.json()
                return data.get("plan") or data
            logger.warning("Plan fetch non-200", user_id=user_id, status=r.status_code)
            return None
    except Exception as e:
        logger.warning("Plan fetch failed", user_id=user_id, error=str(e))
        return None


#: How long a meal draft keeps "done" / "ok" for itself.
DRAFT_CLAIM_MINUTES = 30


def _fresh_draft(user_id: str, db: Client) -> bool:
    """An open meal draft created in the last DRAFT_CLAIM_MINUTES."""
    try:
        from app.crud import meal_drafts  # noqa: PLC0415

        drafts = meal_drafts.open_drafts(user_id, db)
    except Exception as exc:  # noqa: BLE001
        logger.info("dispatch.drafts_read_failed", error=str(exc)[:120])
        return False
    if not drafts:
        return False
    # A nudge counts: "yes" to "want me to log it?" is an answer, not a task.
    newest = max(meal_drafts.last_touched(d) or "" for d in drafts)
    try:
        ts = datetime.fromisoformat(newest.replace("Z", "+00:00"))
    except ValueError:
        return True
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds() < DRAFT_CLAIM_MINUTES * 60


async def _patch_checkin_rating(user_id: str, date_str: str, rating: int) -> None:
    base = settings.PERSONALIZATION_API_URL
    try:
        async with httpx.AsyncClient(timeout=5.0, headers=get_p_headers()) as client:
            await client.patch(
                f"{base}/api/v1/checkins/{user_id}/{date_str}",
                json={"energy_rating": rating},
            )
    except Exception as e:
        logger.warning("Checkin rating patch failed", user_id=user_id, error=str(e))


async def dispatch(user_id: str, *args, **kwargs) -> tuple[Optional[str], str]:
    """`_dispatch` with every model call inside it attributed to this member,
    so the AI gateway checks their consent and keeps their identifiers out."""
    with ai_gateway.use_subject(user_id, "chat"):
        return await _dispatch(user_id, *args, **kwargs)


async def _dispatch(
    user_id: str,
    text: str,
    conversation_id: str,
    db: Client,
    send_fn: Callable,            # async (conversation_id: str, body: str) -> None
    is_test: bool = False,        # if True, skip the actual send
    chat_id: Optional[str] = None,
    can_write: bool = False,
    image: Optional[bytes] = None,
    image_mime: str = "image/jpeg",
    history_text: Optional[str] = None,
) -> tuple[Optional[str], str]:
    """
    Route an inbound message through intent classification and handlers.

    Returns (reply_text, intent_value_string).
    Calls send_fn(conversation_id, reply) unless is_test=True.

    `history_text` is what gets WRITTEN TO HISTORY in place of `text`, for callers
    whose `text` is a briefing rather than the member's own words. The photo path
    is the one that needs it: the model is handed a block describing what kind of
    photo arrived and what was read out of it, and recording that verbatim would
    put a third-person narration of the member into their own side of the
    transcript — which the next twenty turns then read back as something they
    said. It also costs most of the history window.

    `can_write` says whether THIS caller established who it is talking to. It
    used to be hardcoded True here, which handed the logging tools to every
    caller including `/api/chat`, where the user_id arrived in an
    unauthenticated request body. Defaults to False so a new caller has to state
    its case; see log_writer's module docstring for what counts.
    """
    today, _ = get_user_local_date(user_id, db)
    session = get_session(user_id, db, chat_id=chat_id) or {}

    # Flatten pending flags from last_context
    _lc = session.get("last_context") or {}
    if _lc.get("pending_checkin"):
        session["pending_checkin"] = True
    if _lc.get("pending_swap"):
        session["pending_swap"] = True
    # A meal draft claims "done" / "ok" / 👍 as answers to "Good to log?" — but
    # only while it is fresh. It used to claim them all day, so "done" for a
    # task at 4pm confirmed a breakfast estimate instead. After 30 minutes the
    # router is itself again; the assistant still sees the draft and can ask.
    if can_write and _fresh_draft(user_id, db):
        session["pending_meal"] = True

    intent = _intent_router.classify_regex(text, session)

    # A photo goes to the assistant, whatever the caption says.
    #
    # The regex router only ever sees the caption, and a caption is a terrible
    # description of the message when there is an image attached to it. "done"
    # under a picture of lunch is not a task completion; "this" is not a question
    # about nothing; an empty caption is not silence. The only thing that can
    # decide what a photo means is the model that can see it, so this skips
    # straight to the branch that calls it.
    if image is not None:
        intent = Intent.QUESTION

    # STOP / deactivate
    if intent == Intent.DEACTIVATE:
        deactivate_user(user_id, db)
        if not is_test:
            await send_fn(conversation_id, "You've been unsubscribed from HolisticOS reminders.")
        return "Unsubscribed.", Intent.DEACTIVATE.value

    # Fetch daily plan (needed for most handlers)
    plan = await _fetch_plan(user_id, today)
    if plan is None:
        plan = {
            "user_id": user_id, "date": today, "protocol_name": "", "tasks": [],
            "energy_zone": "green", "reasoning": "", "total_duration_minutes": 0,
            "gaps_analysis": [], "calendar_context": "", "confidence_score": 0.0,
        }

    reply: Optional[str] = None

    if intent == Intent.TASK_COMPLETE:
        # A "done" answering a reminder ends that reminder, and nothing else.
        #
        # Standalone reminders repeat every 20 minutes until stopped, and the
        # message tells the member to reply done. Without this that reply fell
        # through to the plan-task handler, which would mark some unrelated
        # task complete — or nothing — while the reminder carried on
        # repeating, with the member having done exactly what it asked.
        #
        # "STOP" is deliberately not the word: it maps to DEACTIVATE, switches
        # off the whole channel, and is the SMS unsubscribe keyword. Silencing
        # a vitamin nudge must not unsubscribe anyone from the assistant.
        #
        # A plan or protocol task behind the reminder (CPT_...) is ticked on
        # their day as well, the way the app's Done does; before, the reminder
        # stopped and the task stayed open.
        last = (session or {}).get("last_context") or {}
        if last.get("type") == "reminder" and last.get("reminder_id"):
            try:
                row = (
                    db.table("user_task_reminders")
                    .select("task_name, current_task_id, apply_to_recurring")
                    .eq("id", last["reminder_id"]).limit(1).execute()
                ).data or []
                task_id = (row[0].get("current_task_id") if row else "") or ""
                what = (row[0].get("task_name") if row else None) or last.get("what") or "that"
                done = await assistant_tools.mark_reminder_done(user_id, what, task_id)
                if done.get("error"):
                    raise RuntimeError(done["error"])
                again = " — back on its next day" if row and row[0].get("apply_to_recurring") else ""
                return f"Done — no more {what} reminders today{again}.", intent.value
            except Exception as exc:  # noqa: BLE001
                logger.warning("reminder.stop_failed", error=str(exc)[:160])
                try:
                    db.table("user_task_reminders").update({
                        "is_active": False,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }).eq("id", last["reminder_id"]).execute()
                    return (f"Done — I'll stop reminding you about "
                            f"{last.get('what') or 'that'}."), intent.value
                except Exception as exc2:  # noqa: BLE001
                    logger.warning("reminder.stop_fallback_failed", error=str(exc2)[:160])
        reply = await handle_task_complete(user_id, session, plan, db)
    elif intent == Intent.TASK_SKIP:
        reply = await handle_task_skip(user_id, session, plan, db)
    elif intent == Intent.TASK_SWAP:
        reply = await handle_task_swap(user_id, session, plan, db)
    elif intent == Intent.TASK_SWAP_CONFIRM:
        reply = await handle_task_swap_confirm(user_id, text, session, plan, db)
    elif intent == Intent.TASK_WHY:
        reply = await handle_task_why(user_id, session, plan, db)
    elif intent == Intent.REHAB_LOOKUP:
        # Fetch context first (need sc_sport for sport-specific protocol)
        user_ctx = await _context_service.fetch(user_id, today)
        reply = await handle_rehab(user_id, text, user_ctx)
        if not reply:
            # No specific injury matched — fall through to QA with full context
            reply = await handle_qa(user_id, text, user_ctx, session, db, chat_id=chat_id)
    elif intent == Intent.CHECKIN_RATING:
        try:
            rating = int(text)
        except ValueError:
            rating = 0
        if rating:
            await _patch_checkin_rating(user_id, today, rating)
        save_session(user_id, db=db, last_context={"type": "evening_checkin", "pending_followup": True})
        reply = "Noted. Anything worth logging — wins or challenges?\n(Reply 'skip' to finish)"
    else:
        # LLM classification. Vertex returns 429 RESOURCE_EXHAUSTED under load,
        # and an uncaught one here used to escape as a 500 — which on a
        # messaging channel is not an error page, it is silence: the member
        # texts and nothing ever comes back. Treating a classifier failure as
        # "a question" costs one slightly-worse routing decision and keeps the
        # conversation alive.
        async def _classify() -> Intent:
            try:
                return await _intent_router.classify_with_llm(text)
            except Exception as exc:  # noqa: BLE001
                logger.warning("dispatch.classify_failed", error=str(exc)[:160])
                return Intent.QUESTION

        # THE CLASSIFIER IS NOT CALLED WHEN THE ASSISTANT IS ON.
        #
        # It cost 0.8-4.1s of every turn for a value that was then used in
        # exactly one condition: `llm_intent == CART_CHECK and not
        # ASSISTANT_ENABLED`. ASSISTANT_ENABLED is true in production, so that
        # was always false — an LLM round trip on every message, for an answer
        # nothing read. The assistant decides for itself what a message is.
        #
        # It is still needed on the fallback path, where the assistant returned
        # nothing and handle_cart_check/handle_qa have to be chosen between. So
        # it is deferred to there: the rare turn pays for it, not every turn.
        llm_intent: Optional[Intent] = None
        if settings.ASSISTANT_ENABLED:
            user_ctx = await _context_service.fetch(user_id, today)
        else:
            llm_intent, user_ctx = await asyncio.gather(
                _classify(), _context_service.fetch(user_id, today)
            )

        # Merge plan data into ctx if context service returned empty
        if not user_ctx.tasks and plan.get("tasks"):
            user_ctx.tasks = plan["tasks"]
            user_ctx.tasks_total = len(plan["tasks"])
        if not user_ctx.protocol_name and plan.get("protocol_name"):
            user_ctx.protocol_name = plan["protocol_name"]
        if not user_ctx.energy_zone and plan.get("energy_zone"):
            user_ctx.energy_zone = plan["energy_zone"]

        # CART_CHECK used to short-circuit here, and it swallowed food logging:
        # "oatmeal and eggs for breakfast, chicken salad for lunch" classifies as
        # shopping, so a member walking through their day got their meals checked
        # against a shopping list instead of logged. A single-label classifier
        # cannot separate "I ate this" from "should I buy this"; the tool
        # descriptions can, so with the assistant on, it decides. The cart
        # handler stays as the fallback below, which is also what still answers
        # genuine shopping questions — it just no longer gets first refusal.
        if (llm_intent == Intent.CART_CHECK and not settings.ASSISTANT_ENABLED
                and image is None):
            reply = await handle_cart_check(user_id, text, user_ctx, db)
        else:
            # The assistant goes first because it is the only path that can
            # hand over a link that actually writes. It returns None when it
            # has nothing — a model error, an empty candidate, or a reply it
            # refused to send because the links in it were invented — and the
            # QA handler then answers as it always did. Falling back rather
            # than failing means switching this on cannot take the channel
            # down; the worst case is the behaviour from before it existed.
            reply = None
            assistant_answered = False
            if settings.ASSISTANT_ENABLED:
                # user_ctx was already fetched above for the QA path, so the
                # assistant costs no extra round trip to know who it is talking to.
                # can_write comes from the caller now. The webhooks pass True
                # because they resolved an activation row; /api/chat passes it
                # only for an authenticated caller. Neither is a forwarded link,
                # which is what the action tokens defend against.
                history = session.get("history") or []
                reply, _urls = await assistant.run(
                    user_id, text, history,
                    ctx=user_ctx, can_write=can_write,
                    memory=assistant.build_memory(user_id, history, db),
                    image=image, image_mime=image_mime,
                )
                assistant_answered = bool(reply)
            if not reply and image is not None:
                # The fallbacks below are text-only. handle_qa would answer a
                # photo it cannot see, which reads as the assistant confidently
                # discussing something else entirely — worse than admitting the
                # read failed, because the member cannot tell it happened.
                reply = ("I couldn't read that photo just now — send it again, "
                         "or tell me what's in it?")
            if not reply:
                # The last unguarded LLM call on this path. Vertex 429s here
                # escaped as a 500, and a 500 on a messaging channel is not an
                # error page — the member texts and nothing ever arrives.
                try:
                    # A genuine shopping question still lands here, since the
                    # assistant has no shopping tool and returns nothing for it.
                    if llm_intent is None:
                        llm_intent = await _classify()
                    if llm_intent == Intent.CART_CHECK:
                        reply = await handle_cart_check(user_id, text, user_ctx, db)
                    else:
                        reply = await handle_qa(
                            user_id, text, user_ctx, session, db, chat_id=chat_id
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("dispatch.qa_failed", error=str(exc)[:160])
                    reply = None

        # The assistant's turns were never written to history. handle_qa calls
        # append_exchange itself, and the Sendblue and Sinch webhooks never did,
        # so once the assistant started answering most messages the thread lost
        # its memory entirely: a member who replied "sure" to an offer got "ok",
        # because nothing recorded what had been offered.
        #
        # Only when the assistant answered — handle_qa has already appended its
        # own, and doing it twice would feed the model the same turn twice.
        if assistant_answered and reply:
            try:
                append_exchange(user_id, history_text or text, reply, db,
                                chat_id=chat_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("dispatch.history_append_failed", error=str(exc)[:160])

        # The assistant answered without the classifier ever running, so there
        # is no refined intent to report — QUESTION is what it was treated as.
        intent = llm_intent or Intent.QUESTION

    # Something has to come back. Silence reads as the service being broken,
    # and the member has no way to tell a rate limit from a dead number — so a
    # transient failure says so and invites a retry.
    if reply is None:
        reply = "I'm having trouble reaching that right now. Try me again in a minute."

    if reply and not is_test:
        await send_fn(conversation_id, reply)

    intent_val = intent.value if hasattr(intent, "value") else str(intent)
    return reply, intent_val
