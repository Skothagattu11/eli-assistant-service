"""
Per-turn stand-ins for record ids and links, so neither reaches the model.

A meal id, a draft ref or a challenge id is stable: the same value in every
request for the same member is something that could tie those requests
together, even with no name in any of them. A link's fragment is worse — it
is a week-long access code to their vitals. The model needs neither. It needs
something to point at ("remove that one") and something to paste.

So for one assistant turn:

  ids    every id-like value in a tool result becomes `item_1`, `draft_2` …;
         tool arguments are mapped back before the tool runs.
  links  every `url` in a tool result becomes https://entropylifestyle.com/l/<n>,
         and the real URL replaces it in the reply.

Why a URL-shaped stand-in rather than a {{token}}: the model already handles
URLs well — it phrases around them, puts them on their own line, and
_links_are_real catches one it invents. A placeholder token would change all of
that (see the module docstring of assistant.py on why links are not
post-processed: that argument is about tokens the model mishandles, and a
stand-in that is still a URL keeps every one of its properties).

The registry lives for one turn. Tool results are not replayed into later
turns (history holds text only), so a handle never needs to outlive the turn
that issued it; the UNLOGGED MEALS block is rebuilt, with fresh handles, every
turn.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

LINK_BASE = "https://entropylifestyle.com/l/"

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_STAND_IN = re.compile(re.escape(LINK_BASE) + r"(\d+)")

#: Keys whose value is a record id wherever they appear in a tool result.
ID_KEYS = frozenset({"id", "meal_id", "event_id", "draft_id", "ref", "goal_id",
                     "challenge_id", "replace_id", "user_id", "workout_id", "session_id"})


class TurnHandles:
    def __init__(self) -> None:
        self._to_handle: Dict[str, str] = {}
        self._to_real: Dict[str, str] = {}
        self._links: List[str] = []
        self._n = 0

    # ── ids ──────────────────────────────────────────────────────────────

    def handle(self, real: str, kind: str = "item") -> str:
        real = str(real)
        if real in self._to_handle:
            return self._to_handle[real]
        self._n += 1
        h = f"{kind}_{self._n}"
        self._to_handle[real] = h
        self._to_real[h] = real
        return h

    def resolve(self, value: Any) -> Any:
        """The real value behind a handle; anything else unchanged (so "new",
        "latest" and a ref the model typed from memory still behave as before)."""
        if isinstance(value, str):
            return self._to_real.get(value.strip(), value)
        return value

    def resolve_args(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """Every argument that is a handle this turn issued, whatever its key —
        a model that passes a challenge's handle as `who` still means that one."""
        return {k: self.resolve(v) for k, v in args.items()}

    # ── links ────────────────────────────────────────────────────────────

    def link(self, real_url: str) -> str:
        if real_url in self._links:
            return f"{LINK_BASE}{self._links.index(real_url) + 1}"
        self._links.append(real_url)
        return f"{LINK_BASE}{len(self._links)}"

    def stand_ins(self) -> set[str]:
        return {f"{LINK_BASE}{i + 1}" for i in range(len(self._links))}

    def restore_links(self, text: str) -> str:
        """Stand-in URLs in the reply become the real ones. A stand-in that was
        never issued is left for _links_are_real to reject."""
        def repl(m: re.Match) -> str:
            i = int(m.group(1)) - 1
            return self._links[i] if 0 <= i < len(self._links) else m.group(0)
        return _STAND_IN.sub(repl, text or "")

    # ── a whole tool result ──────────────────────────────────────────────

    def outbound(self, value: Any, key: str = "") -> Any:
        """A tool result as the model may see it: ids and links swapped."""
        if isinstance(value, dict):
            return {k: self.outbound(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [self.outbound(v, key) for v in value]
        if isinstance(value, str):
            if key == "url" and value.startswith("http"):
                return self.link(value)
            if key in ID_KEYS and value and value not in ("new", "latest"):
                return self.handle(value, "draft" if key in ("ref", "draft_id") else "item")
            if _UUID.match(value):
                return self.handle(value)
        return value
