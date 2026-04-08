from datetime import date
from typing import Optional
import httpx
import structlog
from fastapi import APIRouter, Form

from app.core.config import settings
from app.core.database import get_supabase
from app.crud.activations import get_activation_by_conversation, deactivate_user
from app.crud.sessions import get_session, save_session
from app.handlers.task_handler import (
    handle_task_complete, handle_task_skip, handle_task_swap,
    handle_task_swap_confirm, handle_task_why,
)
from app.handlers.meal_handler import handle_meal_log
from app.handlers.cart_handler import handle_cart_check
from app.handlers.qa_handler import handle_qa
from app.services.context_service import ContextService
from app.services.intent_router import IntentRouter, Intent
from app.services.twilio_client import get_twilio_client

logger = structlog.get_logger(__name__)
router = APIRouter()
_intent_router = IntentRouter()
_context_service = ContextService()


async def _fetch_plan(user_id: str, for_date: str) -> Optional[dict]:
    base = settings.PERSONALIZATION_API_URL
    url = f"{base}/api/v1/personalization/daily-plan/{user_id}/{for_date}"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(url)
            logger.info("Plan fetch", user_id=user_id, status=r.status_code, url=url)
            if r.status_code == 200:
                data = r.json()
                # Plan endpoint returns {"plan": {...}, "success": ...} — extract nested plan
                plan_data = data.get("plan") or data
                logger.info("Plan tasks", user_id=user_id, task_count=len(plan_data.get("tasks", [])),
                            protocol=plan_data.get("protocol_name"), zone=plan_data.get("energy_zone"))
                return plan_data
            else:
                logger.warning("Plan fetch non-200", user_id=user_id, status=r.status_code, body=r.text[:200])
                return None
    except Exception as e:
        logger.warning("Plan fetch failed", user_id=user_id, error=str(e), url=url)
        return None


@router.post("/webhooks/twilio/inbound")
async def twilio_inbound(
    ConversationSid: str = Form(...),
    Body: str = Form(""),
    Author: str = Form(""),
    MessageSid: str = Form(""),
):
    db = get_supabase()
    text = Body.strip()
    today = date.today().isoformat()

    # Ignore messages sent by the system (avoid processing our own outbound replies)
    if Author == "system":
        return {"status": "ignored"}

    # Look up user from conversation
    activation = get_activation_by_conversation(ConversationSid, db)
    if not activation:
        logger.warning("Unknown conversation", conversation_sid=ConversationSid)
        return {"status": "ignored"}

    twilio = get_twilio_client()

    user_id = activation["user_id"]
    session = get_session(user_id, db) or {}

    # Flatten last_context flags into session for intent router
    # (pending_checkin and pending_swap are stored in last_context, not as DB columns)
    _lc = session.get("last_context") or {}
    if _lc.get("pending_checkin"):
        session["pending_checkin"] = True
    if _lc.get("pending_swap"):
        session["pending_swap"] = True

    # Classify intent
    intent = _intent_router.classify_regex(text, session)

    # Handle STOP immediately
    if intent == Intent.DEACTIVATE:
        deactivate_user(user_id, db)
        twilio.send_message(ConversationSid, "You've been unsubscribed from HolisticOS reminders.")
        return {"status": "deactivated"}

    # For most intents we need the daily plan
    plan = await _fetch_plan(user_id, today)
    if plan is None:
        plan = {"user_id": user_id, "date": today, "protocol_name": "", "tasks": [],
                "energy_zone": "green", "reasoning": "", "total_duration_minutes": 0,
                "gaps_analysis": [], "calendar_context": "", "confidence_score": 0.0}

    reply: Optional[str] = None

    if intent == Intent.TASK_COMPLETE:
        reply = await handle_task_complete(user_id, session, plan, db)
    elif intent == Intent.TASK_SKIP:
        reply = await handle_task_skip(user_id, session, plan, db)
    elif intent == Intent.TASK_SWAP:
        reply = await handle_task_swap(user_id, session, plan, db)
    elif intent == Intent.TASK_SWAP_CONFIRM:
        reply = await handle_task_swap_confirm(user_id, text, session, plan, db)
    elif intent == Intent.TASK_WHY:
        reply = await handle_task_why(user_id, session, plan, db)
    elif intent == Intent.MEAL_FETCH:
        reply = await _fetch_meal_summary(user_id, today)
    elif intent == Intent.MEAL_LOG:
        reply = await handle_meal_log(user_id, text, db)
    elif intent == Intent.RELAY_CONFIRM:
        if settings.EXPERT_RELAY_ENABLED:
            from app.services.expert_relay_service import relay_to_expert
            reply = await relay_to_expert(user_id, session.get("pending_message", text), db)
        else:
            reply = "Expert relay is not active. Ask me directly and I'll help."
        save_session(user_id, db=db, pending_relay=False, pending_message=None)
    elif intent == Intent.RELAY_DENY:
        save_session(user_id, db=db, pending_relay=False, pending_message=None)
        pending = session.get("pending_message", text)
        user_ctx = await _context_service.fetch(user_id, today)
        reply = await handle_qa(user_id, pending, user_ctx, session, db)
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
        # LLM classification
        llm_intent = await _intent_router.classify_with_llm(text)
        user_ctx = await _context_service.fetch(user_id, today)

        # Merge already-fetched plan into ctx if context service came back empty.
        # The plan was fetched above for task handlers; reuse it rather than making
        # a second cold request to the personalization API for the same data.
        if not user_ctx.tasks and plan.get("tasks"):
            user_ctx.tasks = plan["tasks"]
            user_ctx.tasks_total = len(plan["tasks"])
        if not user_ctx.protocol_name and plan.get("protocol_name"):
            user_ctx.protocol_name = plan["protocol_name"]
        if not user_ctx.energy_zone and plan.get("energy_zone"):
            user_ctx.energy_zone = plan["energy_zone"]

        # Offer relay if expert associated and message seems substantive
        if settings.EXPERT_RELAY_ENABLED and len(text) > 20:
            expert_relay = db.table("expert_relay_sessions").select("id").eq("user_id", user_id).eq("active", True).execute()
            if expert_relay.data:
                save_session(user_id, db=db, pending_relay=True, pending_message=text)
                twilio.send_message(ConversationSid, "Send this to your coach?\n\nReply: Yes · No")
                if llm_intent in (Intent.QUESTION, Intent.CART_CHECK, Intent.MEAL_LOG):
                    if llm_intent == Intent.CART_CHECK:
                        ai_reply = await handle_cart_check(user_id, text, user_ctx, db)
                    elif llm_intent == Intent.MEAL_LOG:
                        ai_reply = await handle_meal_log(user_id, text, db)
                    else:
                        ai_reply = await handle_qa(user_id, text, user_ctx, session, db)
                    twilio.send_message(ConversationSid, f"AI: {ai_reply}")
                return {"status": "relay_prompted"}

        if llm_intent == Intent.CART_CHECK:
            reply = await handle_cart_check(user_id, text, user_ctx, db)
        elif llm_intent == Intent.MEAL_LOG:
            reply = await handle_meal_log(user_id, text, db)
        elif llm_intent == Intent.CHITCHAT:
            reply = "Got it."
        else:
            reply = await handle_qa(user_id, text, user_ctx, session, db)

    # Skip real Twilio send for test conversations (CHtest_ prefix).
    # The reply is returned in the JSON response and the chat UI reads it from there.
    if reply and not ConversationSid.startswith("CHtest_"):
        twilio.send_message(ConversationSid, reply)

    return {"status": "ok", "reply": reply, "intent": intent.value if intent else "llm"}


async def _fetch_meal_summary(user_id: str, date_str: str) -> str:
    """Fetch today's logged meals and return a text summary (for SMS/Twilio)."""
    base = settings.PERSONALIZATION_API_URL
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            r = await client.get(f"{base}/api/v1/checkins/{user_id}/{date_str}")
            if r.status_code == 200:
                data = r.json()
                nutrition_log = data.get("nutrition_log") or {}
                meals = nutrition_log.get("meals") or []
                totals = nutrition_log.get("daily_totals") or {}
                if not meals:
                    return "No meals logged yet today. Say what you ate to log it."
                lines = ["Today's meals:"]
                for m in meals:
                    mtype = (m.get("type") or m.get("meal_type") or "meal").capitalize()
                    items = ", ".join(m.get("items") or [])
                    cal = (m.get("totals") or {}).get("calories") or 0
                    lines.append(f"• {mtype}: {items} (~{cal} cal)")
                if totals.get("calories"):
                    lines.append(f"\nTotal: ~{totals['calories']} cal · {totals.get('protein_g',0)}g protein")
                return "\n".join(lines)
    except Exception as e:
        logger.warning("Meal summary fetch failed", user_id=user_id, error=str(e))
    return "Couldn't fetch your meals right now. Try again in a moment."


async def _patch_checkin_rating(user_id: str, date_str: str, rating: int) -> None:
    base = settings.PERSONALIZATION_API_URL
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            await client.patch(
                f"{base}/api/v1/checkins/{user_id}/{date_str}",
                json={"energy_rating": rating},
            )
    except Exception as e:
        logger.warning("Checkin rating patch failed", user_id=user_id, error=str(e))
