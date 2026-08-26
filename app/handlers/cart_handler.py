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


def _item_label(entry) -> str:
    """Label of one `shopping_lists.items` element, whichever writer wrote it.

    The column has two producers with different element shapes: this handler
    writes bare strings, and the hos-energy-app barcode scanner writes objects
    with an "item" key alongside a score, verdict and macros.
    """
    if isinstance(entry, dict):
        return str(entry.get("item") or "")
    return str(entry or "")


def _merge_into_list(db: Client, user_id: str, new_items: list[str]) -> list:
    """Append `new_items` to the user's existing list instead of replacing it.

    Before migration 005 every cart check inserted its own row, so overwriting
    "items" only ever clobbered the row this call had just created. With one
    row per user that row is shared with the app's scanner, and writing just
    this message's items would delete every product the user had scanned.

    Matched case-insensitively on the label, which is the same identity the app
    de-duplicates on. Existing entries are left exactly as they are so a scanned
    product keeps its score.
    """
    try:
        rows = (
            db.table("shopping_lists")
            .select("items")
            .eq("user_id", user_id)
            .execute()
            .data
            or []
        )
    except Exception as exc:
        # A failed read must not cost the user the items they just approved.
        logger.warning("cart_merge_read_failed", error=str(exc))
        rows = []

    merged = [i for row in rows for i in (row.get("items") or [])]
    seen = {_item_label(i).strip().lower() for i in merged}
    for label in new_items:
        key = label.strip().lower()
        if key and key not in seen:
            merged.append(label)
            seen.add(key)
    return merged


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
        items = _merge_into_list(db, user_id, [i["item"] for i in approved])
        # on_conflict is required, not optional. Without it PostgREST resolves
        # the conflict against the primary key `id`, which is never supplied
        # here, so every call INSERTed another row for the same user instead of
        # updating theirs. See migration 005.
        db.table("shopping_lists").upsert({
            "user_id": user_id,
            "items": items,
            "checked_at": now,
            "protocol": user_ctx.protocol_name,
        }, on_conflict="user_id").execute()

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
