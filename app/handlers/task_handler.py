from typing import Optional
import httpx
import structlog

from app.core.config import settings, get_p_headers
from app.crud.sessions import save_session

logger = structlog.get_logger(__name__)

DEEP_LINKS = {
    "plan": "entropy://plan/today",
    "meal": "entropy://log/meal",
    "checkin": "entropy://checkin/today",
}


def _get_task_from_session(session: dict, plan: dict) -> Optional[dict]:
    ctx = session.get("last_context") or {}
    task_id = ctx.get("task_id")
    if not task_id:
        return None
    tasks = plan.get("tasks", [])
    return next((t for t in tasks if t["task_id"] == task_id), None)


def _next_incomplete_task(plan: dict, completed_ids: set) -> Optional[dict]:
    tasks = sorted(plan.get("tasks", []), key=lambda t: t.get("scheduled_time_minutes", 0))
    return next((t for t in tasks if t["task_id"] not in completed_ids), None)


async def _patch_checkin(user_id: str, date: str, payload: dict) -> None:
    base = settings.PERSONALIZATION_API_URL
    try:
        async with httpx.AsyncClient(timeout=5.0, headers=get_p_headers()) as client:
            await client.patch(
                f"{base}/api/v1/checkins/{user_id}/{date}",
                json=payload,
            )
    except Exception as e:
        logger.warning("Checkin patch failed", user_id=user_id, error=str(e))


async def _post_task(user_id: str, date: str, payload: dict) -> None:
    """One task on their day, the same write the app makes.

    _patch_checkin PATCHes /checkins/{user}/{date}, which has no PATCH route:
    every "done" through here answered "done ✓" and saved nothing."""
    base = settings.PERSONALIZATION_API_URL
    try:
        async with httpx.AsyncClient(timeout=5.0, headers=get_p_headers()) as client:
            r = await client.post(f"{base}/api/v1/checkins/{user_id}/{date}/task", json=payload)
            if r.status_code >= 300:
                logger.warning("Task checkin failed", user_id=user_id, status=r.status_code)
    except Exception as e:
        logger.warning("Task checkin failed", user_id=user_id, error=str(e))


async def handle_task_complete(user_id: str, session: dict, plan: dict, db) -> str:
    task = _get_task_from_session(session, plan)
    task_name = task["name"] if task else "Task"
    task_id = task["task_id"] if task else None

    if task_id:
        await _post_task(user_id, plan["date"],
                         {"task_id": task_id, "task_name": task_name, "completed": True})

    completed_ids = {task_id} if task_id else set()
    next_task = _next_incomplete_task(plan, completed_ids)

    msg = f"{task_name} done ✓\n\n"
    if next_task:
        deep_link = f"entropy://session/{next_task['task_id']}"
        msg += f"Next: {next_task['name']} · {next_task.get('duration_minutes', '?')} min\n{deep_link}"
    else:
        msg += f"All tasks complete for today.\n{DEEP_LINKS['checkin']}"

    save_session(user_id, db=db)
    return msg


async def handle_task_skip(user_id: str, session: dict, plan: dict, db) -> str:
    task = _get_task_from_session(session, plan)
    task_name = task["name"] if task else "Task"
    task_id = task["task_id"] if task else None

    if task_id:
        await _post_task(user_id, plan["date"],
                         {"task_id": task_id, "task_name": task_name, "skipped": True})

    completed_ids = {task_id} if task_id else set()
    next_task = _next_incomplete_task(plan, completed_ids)

    msg = f"Skipped {task_name}.\n\n"
    if next_task:
        deep_link = f"entropy://session/{next_task['task_id']}"
        msg += f"Next: {next_task['name']} · {next_task.get('duration_minutes', '?')} min\n{deep_link}"
    return msg


async def handle_task_swap(user_id: str, session: dict, plan: dict, db) -> str:
    task = _get_task_from_session(session, plan)
    if not task or not task.get("alternatives"):
        return f"No alternatives available for this task.\n\nView your full plan:\nentropy://plan/today"

    alts = task["alternatives"][:3]
    lines = [f"Alternatives for {task['name']}:\n"]
    for i, alt in enumerate(alts, 1):
        lines.append(f"{i}. {alt['name']} · {alt['duration_minutes']} min")
    lines.append("\nReply 1, 2, or 3.")

    ctx = session.get("last_context", {})
    ctx["pending_swap"] = True
    ctx["swap_alternatives"] = alts
    save_session(user_id, db=db, last_context=ctx)

    return "\n".join(lines)


async def handle_task_swap_confirm(user_id: str, choice: str, session: dict, plan: dict, db) -> str:
    ctx = session.get("last_context", {})
    alts = ctx.get("swap_alternatives", [])
    idx = int(choice) - 1

    if idx >= len(alts):
        return "Invalid choice. Reply 1, 2, or 3."

    chosen = alts[idx]
    deep_link = f"entropy://session/{chosen['task_id']}"
    ctx["task_id"] = chosen["task_id"]
    ctx["task_name"] = chosen["name"]
    ctx.pop("pending_swap", None)
    save_session(user_id, db=db, last_context=ctx)

    return f"Swapped to {chosen['name']} · {chosen['duration_minutes']} min\n{deep_link}"


async def handle_task_why(user_id: str, session: dict, plan: dict, db) -> str:
    task = _get_task_from_session(session, plan)
    if not task:
        return f"Here's today's full plan:\nentropy://plan/today"

    health_reason = task.get("health_reason", "")
    reasoning = task.get("reasoning", "")

    answer = health_reason or reasoning
    if len(answer) > 200:
        sentences = answer.split(".")
        answer = ". ".join(sentences[:2]).strip() + "."

    deep_link = f"entropy://session/{task['task_id']}/why"
    return f"{answer}\n\n[Learn more]\n{deep_link}"
