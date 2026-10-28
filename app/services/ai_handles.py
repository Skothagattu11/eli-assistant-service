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
  people every other member they share a challenge with — @username, the name
         the member gave them, a board's leader — becomes "Person A" in the
         prompt, the history, their message and tool results; tool arguments
         are mapped back, and the reply gets the real name again.

Why people too: the gateway's tripwire keeps the MEMBER's own name out, but the
people in their challenges are third parties who never agreed to anything, and
"@sam_r is 2 days ahead" ties a real handle to someone's health data. The model
needs to tell people apart, not to know who they are. A name the member types
for the first time ("she's Sarah") is their own words and passes through.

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


#: Keys whose whole value is a person's name in a tool result.
PERSON_KEYS = frozenset({"username", "nickname", "your_name_for_them", "leaderName",
                         "leader", "name_for_them", "display"})

#: Never treated as a name: what members call family, and placeholders.
NOT_NAMES = frozenset({"someone", "mom", "mum", "dad", "wife", "husband", "partner",
                       "brother", "sister", "son", "daughter", "friend", "boss",
                       "me", "you", "them", "him", "her", "eli", "entropy"})


class TurnHandles:
    def __init__(self) -> None:
        self._to_handle: Dict[str, str] = {}
        self._to_real: Dict[str, str] = {}
        self._links: List[str] = []
        self._n = 0
        self._people: Dict[str, str] = {}      # real term (lower) -> "Person A"
        self._person_real: Dict[str, str] = {}  # "Person A" -> how the reply names them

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
            real = self._to_real.get(value.strip())
            if real is not None:
                return real
            return self.restore_people(value)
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
            if key in PERSON_KEYS and value.strip().lower() in self._people:
                return self._people[value.strip().lower()]
            return self.hide_people(value)
        return value

    # ── people ───────────────────────────────────────────────────────────

    def person(self, terms: List[str], shown_as: str) -> str:
        """One person, under every name they go by. `shown_as` is what the reply
        calls them when the stand-in comes back."""
        terms = [t.strip() for t in terms if t and len(t.strip()) >= 2
                 and t.strip().lower().lstrip("@") not in NOT_NAMES]
        if not terms:
            return ""
        for t in terms:
            if t.lower() in self._people:
                return self._people[t.lower()]
        n = len(self._person_real)
        label = "Person " + (chr(65 + n) if n < 26 else f"{chr(65 + n // 26 - 1)}{chr(65 + n % 26)}")
        for t in terms:
            self._people[t.lower()] = label
        self._person_real[label] = shown_as
        return label

    def hide_people(self, text: str) -> str:
        if not text or not self._people:
            return text
        # Longest first, so "@sam_r" goes before a nickname "Sam" inside it.
        for term in sorted(self._people, key=len, reverse=True):
            text = re.sub(r"(?<![\w@])" + re.escape(term) + r"(?!\w)",
                          self._people[term], text, flags=re.IGNORECASE)
        return text

    def restore_people(self, text: str) -> str:
        if not text or not self._person_real:
            return text
        for label in sorted(self._person_real, key=len, reverse=True):
            text = re.sub(re.escape(label) + r"(?![A-Z])", self._person_real[label], text)
        return text
