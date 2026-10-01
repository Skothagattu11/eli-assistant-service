"""
The assistant: one Gemini turn that may call tools before it answers.

HOW IT DIFFERS FROM qa_handler

`handle_qa` answers from a context block — it can explain a protocol but cannot
do anything. This can hand the member a link that performs a real write when
they tap it, which is the difference between "you should log that" and a logged
glass of water.

THE LOOP

    member text
      → model, with the tool declarations
      → zero or more function_calls
      → execute each, feed the results back
      → model composes the reply, links included
      → send

Bounded by MAX_ROUNDS. A model that keeps calling tools without answering is a
bug, not a conversation, and on a messaging channel an unbounded loop is a
member watching three dots forever while the bill runs.

Tool results go back as `function_response` parts in one Content, which is what
the SDK expects when several calls come back in a single turn — appending them
as separate user turns makes the model lose which answer belonged to which call.

WHY THE LINKS ARE NOT POST-PROCESSED

It is tempting to have the model emit a placeholder and substitute real URLs
afterwards, so a token can never be hallucinated. It is also wrong: the model
then cannot phrase around the link ("here's water, and sleep if you get to it"),
and a placeholder it forgets to emit is a reply with no way to act. Instead the
tool returns the real URL and the model is told to use it verbatim — and
`_links_are_real` checks that, dropping to a deterministic reply if it invents
one. Trust, then verify, then fall back.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

import structlog
from google.genai import types

from app.services.assistant_tools import TOOLS, execute
from app.services.gemini_client import FLASH, get_client, make_config

logger = structlog.get_logger(__name__)

MAX_ROUNDS = 4

SYSTEM = """You are Entropy's assistant, texting a member on iMessage.

WHO YOU ARE
Direct and brief. You are a training partner who keeps score, not a wellness
coach. Two or three sentences at most — this is a text message, not an email.
No emoji unless the member uses them first. No exclamation marks.

WHAT YOU CAN AND CANNOT DO
You cannot log anything yourself. Every write happens when the member taps a
link, in their own account. So when they want to record something, call the
right tool and give them the link it returns — do not say "I've logged that",
because you have not.

Use the URL a tool returns EXACTLY as given. Never invent, shorten or guess a
link. If a tool fails, say plainly that you could not make the link.

WHAT YOU DO NOT KNOW
You have no access to their water, sleep, weight or nutrition numbers. There is
no tool for reading those. So never state or estimate one — not "you're at 1.2
of 2 litres", not "you slept well". Hand them the log instead. You DO have real
tools for clubs, challenges and the class schedule; those you can speak to.

LOGGING A CLASS
Just send the link. It asks which club and which class — never ask them to name
the class first, and never ask which club unless they bring it up.

STYLE
Lead with the thing they asked for. One link per message unless they asked for
several. If a message is small talk, answer it like a person and do not reach
for a tool.
"""

_URL_RE = re.compile(r"https?://[^\s<>\"')]+")


def _links_are_real(text: str, issued: set[str]) -> bool:
    """Every Entropy URL in the reply must be one a tool actually returned.

    A hallucinated `/a/<token>` is the dangerous case: it looks exactly like a
    real one, and the member only finds out it is dead after tapping.
    """
    for url in _URL_RE.findall(text):
        host_ok = "entropylifestyle.com" in url
        if host_ok and url.rstrip(".,);") not in issued:
            return False
    return True


async def run(
    user_id: str,
    text: str,
    history: List[Dict[str, str]] | None = None,
) -> tuple[str | None, List[str]]:
    """Answer one message. Returns (reply, urls_issued)."""
    client = get_client()
    config = make_config(system_instruction=SYSTEM, temperature=0.4, max_tokens=700, tools=TOOLS)

    contents: list[types.Content] = []
    for h in (history or [])[-6:]:
        contents.append(
            types.Content(
                role="model" if h.get("role") == "assistant" else "user",
                parts=[types.Part(text=h.get("content") or "")],
            )
        )
    contents.append(types.Content(role="user", parts=[types.Part(text=text)]))

    # A list, not a set: the order is what lets the fallback reply reach for
    # "the last link we actually made". issued_set is the membership check.
    issued: list[str] = []
    issued_set: set[str] = set()

    for round_no in range(MAX_ROUNDS):
        try:
            resp = client.models.generate_content(model=FLASH, contents=contents, config=config)
        except Exception as exc:  # noqa: BLE001
            logger.error("assistant.generate_failed", error=str(exc)[:200])
            return None, list(issued)

        cand = (resp.candidates or [None])[0]
        if not cand or not cand.content or not cand.content.parts:
            return None, list(issued)

        calls = [p.function_call for p in cand.content.parts if getattr(p, "function_call", None)]

        if not calls:
            reply = (resp.text or "").strip()
            if not reply:
                return None, list(issued)
            if not _links_are_real(reply, issued_set):
                logger.warning("assistant.hallucinated_link", user_id=user_id)
                # Do not send a dead link. The one real URL we have beats a
                # plausible-looking token that goes nowhere.
                if issued:
                    return f"Here you go: {issued[-1]}", list(issued)
                return None, list(issued)
            return reply, list(issued)

        # The model's own turn has to go back in, or the function_response has
        # nothing to attach to.
        contents.append(cand.content)

        parts: list[types.Part] = []
        for call in calls:
            args = dict(call.args or {})
            result = await execute(call.name, args, user_id)
            logger.info("assistant.tool", tool=call.name, ok="error" not in result)
            url = result.get("url") if isinstance(result, dict) else None
            if url and url not in issued_set:
                issued.append(url)
                issued_set.add(url)
            parts.append(
                types.Part.from_function_response(name=call.name, response=result)
            )
        contents.append(types.Content(role="user", parts=parts))

    logger.warning("assistant.max_rounds", user_id=user_id)
    # Out of rounds with a link in hand is still a useful answer.
    if issued:
        return f"Here you go: {issued[-1]}", list(issued)
    return None, list(issued)
