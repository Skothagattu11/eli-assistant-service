"""Personal care ingredient-list normalizer.

Turns a printed INCI list ("Aqua/Water, Glycerin, Niacinamide 4%, ... May
contain: CI 77891") into ordered, normalized tokens, and resolves each token to
a known ingredient id and/or family using a published ruleset snapshot.

THIS FILE HAS A TWIN

The app scores on-device, so the same logic exists in Dart
(lib/core/services/personal_care/pc_normalizer.dart). Both are held to the same
golden cases in tests/fixtures/pc/normalize_cases.json; change one without the
other and the fixtures fail. That is the point: a product must resolve the same
way whether the server sees it (OBF proxy, unknowns pipeline) or the phone does.

Keep the logic boring and portable: no Python-only regex features beyond what
Dart's RegExp also supports.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# "Ingredients:", "INCI:", "Composition:" at the very start of the text.
_HEADER = re.compile(r"^\s*(ingredients|ingredient list|inci|composition)\s*[:\-]\s*", re.I)

# OTC drug-facts panels: "Active ingredients: ... Inactive ingredients: ..."
_ACTIVE = re.compile(r"\bactive ingredients?\s*:", re.I)
_INACTIVE = re.compile(r"\binactive ingredients?\s*:", re.I)

# Everything after these is a "may contain" tail (colorants in a range of shades).
_TRACE = re.compile(r"(\bmay contain\b\s*:?|\[\s*\+\s*/\s*-\s*\]|\(\s*\+\s*/\s*-\s*\)|\+\s*/\s*-)", re.I)

_PCT = re.compile(r"\(?\s*(\d+(?:[.,]\d+)?)\s*%\s*\)?")

# Explicit fold table rather than unicodedata NFKD: Dart has no built-in
# Unicode normalization, and the two normalizers must agree exactly. Keep this
# table identical to _fold in pc_normalizer.dart. Applied after lowercasing.
_FOLD = {
    **{c: "a" for c in "àáâãäå"}, "ç": "c", **{c: "e" for c in "èéêë"},
    **{c: "i" for c in "ìíîï"}, "ñ": "n", **{c: "o" for c in "òóôõöø"},
    **{c: "u" for c in "ùúûü"}, "ý": "y", "ÿ": "y",
    "œ": "oe", "æ": "ae", "ß": "ss",
    "’": "'", "‘": "'", " ": " ",
    "–": "-", "—": "-", "−": "-",
}

# Characters that are packaging noise, not part of a name.
_EDGE_PUNCT = " .*†‡:;,·•-[]{}"


@dataclass(frozen=True)
class ParsedIngredient:
    raw: str
    normalized: str
    position: int           # 1-based, after dedupe; actives first
    pct: Optional[float]
    trace: bool
    active: bool


@dataclass(frozen=True)
class ResolvedIngredient:
    parsed: ParsedIngredient
    ingredient_id: Optional[str]
    family: Optional[str]

    @property
    def known(self) -> bool:
        return self.ingredient_id is not None or self.family is not None


# ── Normalization ───────────────────────────────────────────────────────────

def normalize_name(name: str) -> str:
    """Canonical comparable form of one ingredient name.

    lowercase, accents folded (see _FOLD), curly quotes, dashes and nbsp
    straightened, whitespace collapsed, packaging punctuation trimmed from both
    ends. Inner punctuation (slashes, parentheses, hyphens, commas in
    "1,2-hexanediol") is kept because it is part of real INCI names.
    """
    s = "".join(_FOLD.get(c, c) for c in name.lower())
    s = re.sub(r"\s+", " ", s)
    s = s.strip(_EDGE_PUNCT)
    # A dangling "(" or ")" left behind by percentage removal.
    s = re.sub(r"\(\s*\)", "", s).strip(_EDGE_PUNCT)
    if s.count("(") != s.count(")"):
        s = s.replace("(", "").replace(")", "").strip(_EDGE_PUNCT)
    return re.sub(r"\s+", " ", s)


def _split_top_level(text: str) -> list[str]:
    """Split on , and ; that are not inside brackets and not between digits.

    "1,2-Hexanediol" and "2-Bromo-2-Nitropropane-1,3-Diol" keep their commas;
    "Fragrance (Parfum, Linalool)" stays one token.
    """
    out: list[str] = []
    depth = 0
    buf: list[str] = []
    for i, c in enumerate(text):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth = max(0, depth - 1)
        if c in ",;" and depth == 0:
            prev = text[i - 1] if i > 0 else ""
            nxt = text[i + 1] if i + 1 < len(text) else ""
            if c == "," and prev.isdigit() and nxt.isdigit():
                buf.append(c)
                continue
            out.append("".join(buf))
            buf = []
            continue
        buf.append(c)
    out.append("".join(buf))
    return out


def _tokens(text: str, *, trace: bool, active: bool) -> list[tuple[str, str, Optional[float], bool, bool]]:
    result = []
    for tok in _split_top_level(text):
        raw = tok.strip()
        if not raw:
            continue
        pct = None
        m = _PCT.search(raw)
        if m:
            pct = float(m.group(1).replace(",", "."))
            without_pct = (raw[: m.start()] + " " + raw[m.end():]).strip()
        else:
            without_pct = raw
        norm = normalize_name(without_pct)
        if not norm:
            continue
        result.append((raw, norm, pct, trace, active))
    return result


def parse(text: str) -> list[ParsedIngredient]:
    """Printed ingredient text → ordered tokens. No resolution."""
    if not text or not text.strip():
        return []
    body = re.sub(r"[\r\n\t]+", " ", text)
    body = _HEADER.sub("", body, count=1)

    sections: list[tuple[str, bool]] = []  # (text, active)
    a, ina = _ACTIVE.search(body), _INACTIVE.search(body)
    if a and ina and a.start() < ina.start():
        sections.append((body[a.end(): ina.start()], True))
        sections.append((body[ina.end():], False))
    elif ina:
        sections.append((body[ina.end():], False))
    elif a:
        sections.append((body[a.end():], True))
    else:
        sections.append((body, False))

    raw_tokens: list[tuple[str, str, Optional[float], bool, bool]] = []
    for sect, is_active in sections:
        t = _TRACE.search(sect)
        if t:
            raw_tokens += _tokens(sect[: t.start()], trace=False, active=is_active)
            raw_tokens += _tokens(sect[t.end():], trace=True, active=is_active)
        else:
            raw_tokens += _tokens(sect, trace=False, active=is_active)

    seen: set[str] = set()
    out: list[ParsedIngredient] = []
    for raw, norm, pct, trace, active in raw_tokens:
        if norm in seen:
            continue
        seen.add(norm)
        out.append(ParsedIngredient(raw=raw, normalized=norm, position=len(out) + 1,
                                    pct=pct, trace=trace, active=active))
    return out


def parse_list(items: list[str]) -> list[ParsedIngredient]:
    """Already-split list (Gemini output, pc_products.ingredients) → tokens.

    Joined and re-parsed rather than mapped one-to-one so both entry points get
    identical trace/percentage/dedupe handling.
    """
    return parse(", ".join(i for i in items if i and i.strip()))


# ── Resolution ──────────────────────────────────────────────────────────────

class RulesetIndex:
    """Name → id and id → family lookups built once per snapshot."""

    def __init__(self, snapshot: dict):
        self.names: dict[str, str] = {}
        self.family_of: dict[str, Optional[str]] = {}
        for ing in snapshot.get("ingredients", []):
            self.names[normalize_name(ing["inci"])] = ing["id"]
            self.family_of[ing["id"]] = ing.get("family")
        # Aliases are stored normalized; normalize again anyway so a hand-edited
        # alias with a stray capital still matches.
        for alias, ing_id in (snapshot.get("aliases") or {}).items():
            self.names.setdefault(normalize_name(alias), ing_id)
        # Snapshot order (sorted by family) is the match order.
        self.patterns = [(p["family"], re.compile(p["regex"])) for p in snapshot.get("family_patterns", [])]

    def _lookup(self, name: str) -> Optional[str]:
        if name in self.names:
            return self.names[name]
        # "Butyrospermum Parkii (Shea) Butter" → "butyrospermum parkii butter"
        no_paren = re.sub(r"\s*\([^)]*\)\s*", " ", name).strip()
        no_paren = re.sub(r"\s+", " ", no_paren)
        if no_paren and no_paren != name and no_paren in self.names:
            return self.names[no_paren]
        return None

    def _pattern_family(self, name: str) -> Optional[str]:
        for family, rx in self.patterns:
            if rx.search(name):
                return family
        return None

    def resolve_one(self, p: ParsedIngredient) -> ResolvedIngredient:
        name = p.normalized
        ing_id = self._lookup(name)
        if ing_id is None and "/" in name:
            # "aqua/water/eau": the whole string first (real INCI names like
            # "caprylic/capric triglyceride" contain slashes), then each part.
            for part in (s.strip() for s in name.split("/")):
                if part:
                    ing_id = self._lookup(part)
                    if ing_id:
                        break
        if ing_id is not None:
            # A known ingredient's stored family is authoritative, even when it
            # is null. Falling back to patterns here would tag "CI 77891"
            # (titanium dioxide, a UV filter) as a synthetic colorant.
            return ResolvedIngredient(p, ing_id, self.family_of.get(ing_id))
        return ResolvedIngredient(p, None, self._pattern_family(name))

    def resolve(self, parsed: list[ParsedIngredient]) -> list[ResolvedIngredient]:
        return [self.resolve_one(p) for p in parsed]
