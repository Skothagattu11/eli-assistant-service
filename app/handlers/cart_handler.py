import json
import structlog
from supabase import Client
from datetime import datetime, timezone

from app.services.context_service import UserContext
from app.services.gemini_client import get_client, make_config, FLASH

logger = structlog.get_logger(__name__)


def _parse_array(text: str) -> list:
    """Extract a JSON array from text regardless of surrounding content."""
    # Direct parse first
    try:
        result = json.loads(text)
        if isinstance(result, list):
            return result
    except Exception:
        pass
    # Slice from first [ to last ] and parse
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end > start:
        try:
            result = json.loads(text[start : end + 1])
            if isinstance(result, list):
                return result
        except Exception:
            pass
    return []


SYSTEM_PROMPT = """You are a health alignment checker. Evaluate each grocery item against the user's protocol.
Return a JSON array — one object per item, notes under 10 words:
[{"item": "name", "status": "approved|caution|avoid", "note": "short reason"}]
Output ONLY the raw JSON array. No markdown. No explanation before or after."""


async def handle_cart_check(user_id: str, text: str, user_ctx: UserContext, db: Client) -> str:
    goals = ", ".join(user_ctx.primary_goals) if user_ctx.primary_goals else "general wellness"
    prompt = (
        f"User protocol: {user_ctx.protocol_name}\n"
        f"Energy zone: {user_ctx.energy_zone}\n"
        f"Goals: {goals}\n\n"
        f"Items: {text}"
    )

    client = get_client()
    config = make_config(system_instruction=SYSTEM_PROMPT, json_mode=False, temperature=0, max_tokens=2048)

    try:
        response = await client.aio.models.generate_content(
            model=FLASH,
            contents=prompt,
            config=config,
        )
        raw = response.text.strip()
        logger.info("cart_raw_response", repr=repr(raw[:300]))
        items = _parse_array(raw)
        if not items:
            raise ValueError("Empty or unparseable response")
    except Exception as exc:
        logger.warning("cart_check_failed", error=str(exc))
        return "Could not check items right now. Please try again."

    approved = [i for i in items if i.get("status") == "approved"]
    caution  = [i for i in items if i.get("status") == "caution"]
    avoid    = [i for i in items if i.get("status") == "avoid"]

    if approved:
        now = datetime.now(timezone.utc).isoformat()
        db.table("shopping_lists").upsert({
            "user_id": user_id,
            "items": [i["item"] for i in approved],
            "checked_at": now,
            "protocol": user_ctx.protocol_name,
        }).execute()

    lines = [f"Checking against {user_ctx.protocol_name}:\n"]
    for item in approved:
        lines.append(f"✓ {item['item']}")
    for item in caution:
        lines.append(f"⚠ {item['item']} — {item.get('note', '')}")
    for item in avoid:
        lines.append(f"✗ {item['item']} — {item.get('note', '')}")

    if approved:
        lines.append(f"\nSaved {len(approved)} approved items.")
        lines.append("entropy://shopping/saved")

    return "\n".join(lines)
