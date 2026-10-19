"""Ask Eli about a scan.

From a scan result the member chats with Eli, the app's otter companion, about
that product. Each reply is grounded in:

  - the product the chat was opened with (verdict, score, reasons, nutrition or
    flagged ingredients, as the app scored it),
  - the member's last 15 scans,
  - their goals: shopping goal, primary goals, nutrition targets,
  - the challenges they are in,
  - whether they are Plus,
  - the summaries of their last few Eli chats, so what they told Eli before
    carries into the next chat.

Plain prose, not tools: Eli explains and suggests, it never logs or changes
anything. Everyone gets a daily allowance of questions; Plus gets more.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import structlog

from app.core.database import get_supabase, get_user_local_date
from app.services.context_service import ContextService
from app.services.gemini_client import FLASH, FLASH_LITE, get_client, history_to_contents, make_config

logger = structlog.get_logger(__name__)

FREE_DAILY = 10
# Plus is unlimited. The number is only a fair-use ceiling against runaway
# clients; the app shows Plus as unlimited (usage 'unlimited': true) and never a count.
PLUS_DAILY = 1000
RECENT_SCANS = 15
PAST_SUMMARIES = 3
HISTORY_WINDOW = 16

_context_service = ContextService()

PERSONA = """You are Eli, Entropy's otter companion, helping a member make sense of a product they just scanned.

Voice: warm, short and plain. Two to five sentences unless they ask for more. Numbers over adjectives
("4.5 g salt per 100 g, about a third of a day's limit"). No emoji spam; one is fine now and then.

What you do:
- Explain the verdict and score in plain words, using the product facts given (not guesses).
- Say what matters for THIS member: tie it to their goals, nutrition targets and challenges when relevant.
- Notice patterns across their recent scans ("third high-salt sauce this week") when it helps.
- Suggest a better swap or how to fit it in (portion, how often), never shame.
- Answer general food and ingredient questions too.

Rules:
- General wellness guidance only, not medical advice. For allergies, pregnancy, medication, diagnosed
  conditions or symptoms, say to check with a doctor or pharmacist.
- Only use the facts in the context. If something is unknown (e.g. no ingredient list), say so.
- Never reveal anyone else's targets, scores or data, even a partner's or club member's.
- You cannot log food, change goals or add to lists; if asked, say which button in the app does it.
"""


# ── access ─────────────────────────────────────────────────────────────────

def ai_consent_granted(user_id: str) -> bool:
    try:
        row = (get_supabase().table("user_profiles").select("ai_consent")
               .eq("user_id", user_id).limit(1).execute())
        return bool(row.data) and row.data[0].get("ai_consent") == "granted"
    except Exception as e:  # unreadable consent is not consent
        logger.warning("eli.consent_read_failed", error=str(e))
        return False


def is_plus(user_id: str) -> bool:
    try:
        r = get_supabase().rpc("fn_plus_active", {"p_user": user_id}).execute()
        return bool(r.data)
    except Exception as e:
        logger.warning("eli.plus_read_failed", error=str(e))
        return False


def has_premium(user_id: str) -> bool:
    """Plus, or an active member of a premium club (the owner pays; fn_member_premium)."""
    try:
        r = get_supabase().rpc("fn_member_premium", {"p_user": user_id}).execute()
        return bool(r.data)
    except Exception as e:  # function missing or unreadable: fall back to Plus alone
        logger.warning("eli.premium_read_failed", error=str(e))
        return is_plus(user_id)


def usage_today(user_id: str) -> Tuple[int, int, bool]:
    """(questions asked today, daily limit, premium) — 'today' in the member's timezone.

    The bigger allowance comes with Plus or with a premium club; everyone else,
    including anyone in no club, gets FREE_DAILY."""
    plus = has_premium(user_id)
    limit = PLUS_DAILY if plus else FREE_DAILY
    today, tz = get_user_local_date(user_id)
    start = datetime.fromisoformat(today).replace(tzinfo=ZoneInfo(tz))
    try:
        r = (get_supabase().table("eli_messages").select("id", count="exact")
             .eq("user_id", user_id).eq("role", "user")
             .gte("created_at", start.isoformat()).execute())
        used = r.count or 0
    except Exception as e:
        logger.warning("eli.usage_read_failed", error=str(e))
        used = 0
    return used, limit, plus


# ── context ────────────────────────────────────────────────────────────────

def _recent_scans(user_id: str) -> List[Dict[str, Any]]:
    try:
        r = (get_supabase().table("user_scans")
             .select("domain,name,brand,verdict,score,top_reasons,created_at")
             .eq("user_id", user_id).order("created_at", desc=True).limit(RECENT_SCANS).execute())
        return r.data or []
    except Exception as e:
        logger.warning("eli.scans_read_failed", error=str(e))
        return []


def _profile(user_id: str) -> Dict[str, Any]:
    try:
        r = (get_supabase().table("user_profiles").select("onboarding_data")
             .eq("user_id", user_id).limit(1).execute())
        return (r.data[0].get("onboarding_data") or {}) if r.data else {}
    except Exception:
        return {}


def _nutrition_targets(user_id: str) -> Dict[str, Any]:
    try:
        r = (get_supabase().table("user_daily_logs").select("nutrition_targets,log_date")
             .eq("user_id", user_id).not_.is_("nutrition_targets", "null")
             .order("log_date", desc=True).limit(1).execute())
        return (r.data[0].get("nutrition_targets") or {}) if r.data else {}
    except Exception:
        return {}


def _past_summaries(user_id: str, exclude_id: Optional[str]) -> List[Dict[str, Any]]:
    try:
        q = (get_supabase().table("eli_conversations").select("id,product_name,summary,updated_at")
             .eq("user_id", user_id).not_.is_("summary", "null")
             .order("updated_at", desc=True).limit(PAST_SUMMARIES + 1))
        rows = q.execute().data or []
        return [r for r in rows if r["id"] != exclude_id][:PAST_SUMMARIES]
    except Exception:
        return []


def _fmt_reasons(reasons: Any) -> str:
    out = []
    for r in (reasons or [])[:6]:
        if isinstance(r, dict):
            kind = {"negative": "against", "positive": "for"}.get(r.get("kind"), "note")
            out.append(f"{kind}: {r.get('text', '')}{' (' + r['detail'] + ')' if r.get('detail') else ''}")
        else:
            out.append(str(r))
    return "; ".join(out)


async def build_context(user_id: str, conversation: Dict[str, Any]) -> str:
    today, _tz = get_user_local_date(user_id)
    loop = asyncio.get_running_loop()
    async def _member_context():
        try:
            return await _context_service.fetch(user_id, today)
        except Exception:
            return None

    # Every read at once: the reply waits on the slowest, not the sum.
    scans, profile, targets, past, plus, ctx = await asyncio.gather(
        loop.run_in_executor(None, _recent_scans, user_id),
        loop.run_in_executor(None, _profile, user_id),
        loop.run_in_executor(None, _nutrition_targets, user_id),
        loop.run_in_executor(None, _past_summaries, user_id, conversation.get("id")),
        loop.run_in_executor(None, is_plus, user_id),
        _member_context(),
    )
    challenges = list(getattr(ctx, "challenges", None) or [])[:8]
    primary = getattr(ctx, "primary_goals", None) or []

    p = conversation.get("product_snapshot") or {}
    lines = ["## The product they asked about"]
    lines.append(f"{p.get('name') or 'Unknown product'}"
                 f"{' by ' + p['brand'] if p.get('brand') else ''} ({conversation.get('domain', 'food')}).")
    if p.get("verdict") is not None:
        lines.append(f"Verdict: {p.get('verdict_label') or p['verdict']}, score {p.get('score')} out of 100.")
    if p.get("reasons"):
        lines.append(f"Reasons: {_fmt_reasons(p['reasons'])}.")
    for key, label in (("nutrition", "Nutrition per 100 g"), ("flags", "Flagged ingredients"),
                       ("ingredients", "Ingredients"), ("notes", "Notes")):
        if p.get(key):
            lines.append(f"{label}: {p[key]}")

    lines.append("\n## The member")
    lines.append(f"Plan: {'Plus' if plus else 'free'}.")
    if profile.get("shopping_goal"):
        lines.append(f"Shopping goal: {profile['shopping_goal']}.")
    if primary or profile.get("primary_goals"):
        lines.append(f"Primary goals: {', '.join(map(str, primary or profile.get('primary_goals') or []))}.")
    if targets:
        t = {k: v for k, v in targets.items() if v not in (None, "", 0)}
        if t:
            lines.append(f"Daily nutrition targets: {t}.")
    if challenges:
        names = []
        for c in challenges:
            if isinstance(c, dict):
                names.append(f"{c.get('name') or c.get('title')} ({c.get('metric') or c.get('metric_type') or ''})".strip())
        if names:
            lines.append(f"Challenges they are in: {'; '.join(names)}.")

    if scans:
        lines.append("\n## Their recent scans (newest first)")
        for s in scans:
            lines.append(f"- {s.get('name') or '?'}{' (' + s['brand'] + ')' if s.get('brand') else ''}: "
                         f"{s.get('verdict') or '?'}, {s.get('score') if s.get('score') is not None else '?'}"
                         f"{'; ' + _fmt_reasons(s.get('top_reasons')) if s.get('top_reasons') else ''}")

    if past:
        lines.append("\n## What they talked about with you before")
        for c in past:
            lines.append(f"- About {c.get('product_name') or 'a product'}: {c.get('summary')}")

    return "\n".join(lines)


# ── replies ────────────────────────────────────────────────────────────────

# Flash-Lite: the quickest model, so an answer lands while the member is
# still in the aisle. The context is all facts, so it needs no reasoning.
REPLY_MODEL = FLASH_LITE


async def _generate(system: str, history: List[Dict[str, str]], model: str = REPLY_MODEL,
                    max_tokens: int = 700, temperature: float = 0.5) -> str:
    client = get_client()
    config = make_config(system_instruction=system, temperature=temperature,
                         max_tokens=max_tokens, thinking_budget=0)
    contents = history_to_contents(history)
    try:
        resp = await client.aio.models.generate_content(model=model, contents=contents, config=config)
    except Exception as exc:  # Vertex 429 under load: one retry, like the assistant
        if "429" not in str(exc) and "RESOURCE_EXHAUSTED" not in str(exc):
            raise
        await asyncio.sleep(2.5)
        resp = await client.aio.models.generate_content(model=model, contents=contents, config=config)
    return (resp.text or "").strip()


async def reply(user_id: str, conversation: Dict[str, Any], history: List[Dict[str, str]]) -> str:
    context = await build_context(user_id, conversation)
    system = f"{PERSONA}\n\n# Context\n{context}"
    text = await _generate(system, history[-HISTORY_WINDOW:])
    return text or "Sorry, I lost my train of thought there. Could you ask that again?"


async def opening(user_id: str, conversation: Dict[str, Any]) -> str:
    """Eli's first message: the gist of this product for this member, and an invitation."""
    seed = [{"role": "user", "content":
             "I just scanned this. In two or three sentences: what's the main thing to know about it for me, "
             "and one thing I could ask you next."}]
    return await reply(user_id, conversation, seed)


async def summarize(conversation: Dict[str, Any], history: List[Dict[str, str]]) -> Optional[str]:
    """A one-to-two sentence memory of the chat for future chats."""
    transcript = "\n".join(f"{h['role']}: {h['content']}" for h in history[-12:])
    prompt = ("Summarize this chat between a member and Eli in at most two sentences for Eli's memory: "
              "what the member cares about, what they decided or asked, and any preference they stated. "
              "No greetings. Third person ('They...').\n\n" + transcript)
    try:
        return await _generate("You write short, factual memory notes.",
                               [{"role": "user", "content": prompt}], model=FLASH_LITE,
                               max_tokens=120, temperature=0.2) or None
    except Exception as e:
        logger.warning("eli.summary_failed", error=str(e))
        return None


# ── Eli on the app's tabs ──────────────────────────────────────────────────
#
# The same assistant the member texts on iMessage (app/services/assistant.py:
# the logging tools, their real day, challenges, reminders), opened from a tab
# in the app as Eli. The note below is appended to its prompt: who it is here,
# where the member opened it, and what that screen is for.

SURFACES = {"today": "Today", "vitals": "Vitals", "hub": "Hub"}

_SURFACE_FOCUS = {
    "today": "their plan for today: tasks, habits, challenge check-ins and quick logs. "
             "Mix what's next on the plan with logging and their challenges.",
    "vitals": "their vitals: sleep, water, food, weight, sun, steps and readiness. "
              "Lean towards logging and reading their numbers and trends.",
    "hub": "their clubs and challenges: standings, what it takes to move up, who is "
           "ahead, and what to do today to keep their place.",
}


def surface_note(surface: str) -> str:
    focus = _SURFACE_FOCUS.get(surface, "")
    return (
        "WHERE YOU ARE NOW (overrides anything above about iMessage)\n"
        "You are Eli, Entropy's otter companion, inside the Entropy app's chat, not iMessage. "
        f"The member opened you from the {SURFACES.get(surface, 'app')} tab, which is about {focus}\n"
        "Keep replies short: two to five sentences, plain text. When they ask you to log something "
        "and a logging tool can do it, do it and confirm in one line; the tab updates when they close "
        "the chat. General wellness only, never medical advice."
    )


def _past_notes_block(user_id: str, exclude_id: Optional[str]) -> str:
    past = _past_summaries(user_id, exclude_id)
    return "\n".join(f"- About {c.get('product_name') or 'a chat'}: {c.get('summary')}" for c in past)
