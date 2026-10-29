"""Personal care: turn unknown ingredients into rules (spec §8.2–8.4).

Runs every few hours. For each unknown ingredient someone has scanned:

  A. Alias match    — near-identical spelling of a known ingredient → alias.
  B. Family pattern — "*paraben", "PEG-*", "CI #####" … → new ingredient that
                      inherits the family's existing rules.
  C. Gemini         — anything left: proposes per-goal effects with a
                      confidence. Gemini can only propose bonus/penalty in
                      fixed sizes; never a cap, hard stop or pregnancy rule.

Then the promotion policy decides which proposals go live without a person,
and a new ruleset version is published if anything changed.

CONCURRENCY: every Cloud Run instance runs the scheduler. Each unknown is
CLAIMED with a conditional update (status pending → proposed) before any work
on it, so two instances can never both process the same name.
"""
from __future__ import annotations

import asyncio
import os
import difflib
import json
import re
from dataclasses import dataclass
from typing import Any, Optional

import structlog

from app.core import database
from app.services import pc_ruleset
from app.services.gemini_client import FLASH, extract_json, get_client, make_config
from app.services.pc_normalizer import RulesetIndex, normalize_name, parse

logger = structlog.get_logger(__name__)

# Steps A and B are lookups (a near-identical spelling, a known family), so
# they run from the first scan: waiting for three different people kept every
# unknown "pending" while the app had few scanners, and products went unscored.
MIN_DISTINCT_USERS = 1
# Step C asks Gemini to propose effects. Its proposals still pass the
# promotion policy (only small, confident ones go live without a person), so
# one scanner is enough here too; raise it with PC_GEMINI_MIN_USERS if cost or
# noise grows.
MIN_USERS_FOR_GEMINI = int(os.environ.get("PC_GEMINI_MIN_USERS", "1"))
BATCH_LIMIT = 200
GEMINI_BATCH = 40
# Character similarity can't separate typos from different ingredients:
# "niacinimide"~"niacinamide" is 0.909, but so is "ceramide ng"~"ceramide np"
# and "stearyl"~"cetearyl alcohol" is 0.903 (measured 2026-10-04). So this is a
# conservative bar for near-certain matches only; below it, Gemini names the
# canonical INCI and step C links to the existing ingredient by that name.
ALIAS_THRESHOLD = 0.95

ALLOWED_MAGNITUDES = {0, 5, 10, 15}
BANNED_WORDS = ("toxic", "poison", "dangerous", "unsafe", "harmful", "cancer-causing", "carcinogen")
NEVER_AUTO_GOALS = {"pregnancy"}


# ── Promotion policy ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ProposedRule:
    scope: str           # base | goal
    goal_key: Optional[str]
    effect: str          # bonus | penalty   (Gemini cannot propose cap / hard_stop)
    magnitude: int
    confidence: float
    origin: str          # gemini | family | alias


def should_auto_activate(rule: ProposedRule) -> bool:
    """ASYMMETRIC policy (chosen 2026-10-04).

    Fast where a mistake is cheap, gated where a mistake could push a brand's
    product into the red or mislead someone:
      - a confident BONUS goes live (worst case: a product looks slightly better)
      - a confident SMALL penalty (≤ 5) goes live
      - everything else waits for a person in the admin review queue
    """
    if rule.confidence < 0.8:
        return False
    if rule.effect == "bonus":
        return True
    if rule.effect == "penalty":
        return rule.magnitude <= 5
    return False


def _invariants_allow(rule: ProposedRule) -> bool:
    """Hard limits enforced OUTSIDE the policy, so no policy can bypass them."""
    if rule.effect not in ("bonus", "penalty"):
        return False  # caps / hard stops are human-only
    if rule.goal_key in NEVER_AUTO_GOALS:
        return False
    if rule.scope == "base" and rule.effect == "penalty" and rule.magnitude >= 15:
        return False
    return True


def decide_status(rule: ProposedRule) -> str:
    return "active" if _invariants_allow(rule) and should_auto_activate(rule) else "proposed"


# ── Helpers ─────────────────────────────────────────────────────────────────

def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", normalize_name(name)).strip("_")
    return s[:60] or "ingredient"


def best_alias(name: str, index: RulesetIndex) -> Optional[tuple[str, float]]:
    """Closest known name → (ingredient_id, similarity), or None."""
    best: Optional[tuple[str, float]] = None
    for known, ing_id in index.names.items():
        # Cheap length guard before the quadratic ratio.
        if abs(len(known) - len(name)) > max(3, len(name) // 5):
            continue
        r = difflib.SequenceMatcher(None, name, known).ratio()
        if best is None or r > best[1]:
            best = (ing_id, r)
    return best


def _clean_reason(text: Any) -> Optional[str]:
    if not isinstance(text, str):
        return None
    t = text.strip()
    if not t or len(t) > 60 or any(w in t.lower() for w in BANNED_WORDS):
        return None
    return t


def validate_proposal(p: Any, goals: set[str]) -> Optional[dict]:
    """Keep only what the schema allows. Returns None for unusable entries."""
    if not isinstance(p, dict) or not isinstance(p.get("normalized"), str):
        return None
    out = {
        "normalized": p["normalized"].strip(),
        "inci_name": p.get("inci_name") if isinstance(p.get("inci_name"), str) else None,
        "functions": [f for f in (p.get("functions") or []) if isinstance(f, str)][:6],
        "not_an_ingredient": p.get("not_an_ingredient") is True,
        "rules": [],
    }
    entries = []
    base = p.get("base")
    if isinstance(base, dict):
        entries.append(("base", None, base))
    for g in p.get("goals") or []:
        if isinstance(g, dict) and g.get("goal") in goals:
            entries.append(("goal", g["goal"], g))
    for scope, goal, e in entries:
        effect = e.get("effect")
        if effect not in ("bonus", "penalty"):
            continue  # "none", or anything Gemini is not allowed to propose
        try:
            magnitude = int(e.get("magnitude"))
            confidence = float(e.get("confidence"))
        except (TypeError, ValueError):
            continue
        if magnitude not in ALLOWED_MAGNITUDES or magnitude == 0 or not (0 < confidence <= 1):
            continue
        reason = _clean_reason(e.get("reason"))
        if reason is None:
            continue
        if scope == "base" and effect == "bonus":
            continue  # base is safety only; benefits are goal-specific
        out["rules"].append({"scope": scope, "goal_key": goal, "effect": effect,
                             "magnitude": magnitude, "confidence": round(confidence, 2), "reason": reason})
    return out


GEMINI_PROMPT = """You classify cosmetic / personal care ingredients for a rule engine.
For each ingredient name, return what it is and how it bears on each listed user goal.

Return ONLY JSON: {"ingredients": [
  {"normalized": "<exactly as given>",
   "inci_name": "Canonical INCI spelling or null",
   "functions": ["humectant", "surfactant", ...],
   "not_an_ingredient": false,
   "base": {"effect": "none"|"penalty", "magnitude": 0|5|10|15, "confidence": 0.0-1.0,
            "reason": "<=60 chars"},
   "goals": [{"goal": "<goal key>", "effect": "none"|"bonus"|"penalty",
              "magnitude": 0|5|10|15, "confidence": 0.0-1.0, "reason": "<=60 chars"}]}
]}

Rules:
- not_an_ingredient: true for packaging text or OCR junk ("made in france", "net wt").
- base is for broad safety concerns that apply to everyone, backed by regulators
  (EU SCCS, FDA, CIR). Most ingredients are "none".
- goals: only list goals where the ingredient clearly matters; omit the rest.
- confidence: how well-established this is in dermatology / dental literature.
  Folk claims and single small studies are below 0.6.
- reason: plain, about fit for the goal ("Can irritate sensitive skin"). Never
  use the words toxic, poison, dangerous, unsafe, harmful or cancer-causing.
- magnitude: 5 minor, 10 meaningful, 15 strong and well-established.
"""


async def ask_gemini(names: list[dict], goals: list[str]) -> list[Any]:
    client = get_client()
    config = make_config(json_mode=True, temperature=0, max_tokens=8192, thinking_budget=0)
    payload = json.dumps({"goals": goals, "ingredients": names})
    resp = await client.aio.models.generate_content(
        model=FLASH, contents=[GEMINI_PROMPT, payload], config=config)
    parsed = extract_json(resp.text)
    if isinstance(parsed, dict):
        return parsed.get("ingredients") or []
    return parsed if isinstance(parsed, list) else []


# ── Database steps (sync; run via to_thread) ────────────────────────────────

def _db():
    return database.get_supabase()


def _claim(name: str) -> bool:
    """pending → proposed, only if still pending. The winner does the work."""
    res = (_db().table("pc_unknown_ingredients").update({"status": "proposed"})
           .eq("normalized_name", name).eq("status", "pending").execute())
    return bool(res.data)


def _finish(name: str, status: str, resolved_to: Optional[str] = None, proposal: Optional[dict] = None):
    patch: dict[str, Any] = {"status": status}
    if resolved_to:
        patch["resolved_to"] = resolved_to
    if proposal is not None:
        patch["proposal"] = proposal
    _db().table("pc_unknown_ingredients").update(patch).eq("normalized_name", name).execute()


def _release(name: str):
    """Give a claimed name back (e.g. Gemini failed) so the next run retries it."""
    _db().table("pc_unknown_ingredients").update({"status": "pending"}).eq("normalized_name", name).execute()


def _unique_id(base: str, taken: set[str]) -> str:
    cand, i = base, 2
    while cand in taken:
        cand, i = f"{base}_{i}", i + 1
    taken.add(cand)
    return cand


# ── Run ─────────────────────────────────────────────────────────────────────

async def run_once(*, gemini=ask_gemini) -> dict:
    """One pipeline pass. Returns counts for logs and the manual-trigger endpoint."""
    stats = {"candidates": 0, "alias": 0, "family": 0, "gemini": 0, "gemini_alias": 0, "ignored": 0,
             "rules_active": 0, "rules_proposed": 0, "published": False}

    snapshot = await asyncio.to_thread(pc_ruleset.latest)
    if not snapshot:
        logger.warning("pc_pipeline.no_ruleset")
        return stats
    index = RulesetIndex(snapshot)
    goal_keys = sorted(g["key"] for g in snapshot.get("goals", []) if g["key"] not in NEVER_AUTO_GOALS)

    res = await asyncio.to_thread(lambda: _db().table("pc_unknown_ingredients")
                                  .select("normalized_name, distinct_users, sample_products")
                                  .eq("status", "pending").gte("distinct_users", MIN_DISTINCT_USERS)
                                  .order("distinct_users", desc=True).limit(BATCH_LIMIT).execute())
    rows = res.data or []
    stats["candidates"] = len(rows)
    if not rows:
        return stats

    existing = await asyncio.to_thread(lambda: _db().table("pc_ingredients").select("id").execute())
    taken = {r["id"] for r in existing.data or []}
    changed = False
    for_gemini: list[dict] = []

    for row in rows:
        name = row["normalized_name"]
        if not await asyncio.to_thread(_claim, name):
            continue  # another instance has it

        # Already resolvable (the app's ruleset was older than ours)? Done.
        parsed = parse(name)
        resolved = index.resolve_one(parsed[0]) if parsed else None
        if resolved and resolved.ingredient_id:
            await asyncio.to_thread(_finish, name, "mapped", resolved.ingredient_id)
            continue

        # A. alias
        hit = best_alias(name, index)
        if hit and hit[1] >= ALIAS_THRESHOLD:
            ing_id = hit[0]
            await asyncio.to_thread(lambda: _db().table("pc_ingredient_aliases").upsert(
                {"alias_normalized": name, "ingredient_id": ing_id, "origin": "alias_match"}).execute())
            await asyncio.to_thread(_finish, name, "mapped", ing_id, {"step": "alias", "similarity": round(hit[1], 3)})
            stats["alias"] += 1
            changed = True
            continue

        # B. family pattern
        family = resolved.family if resolved else None
        if family:
            ing_id = _unique_id(slug(name), taken)
            await asyncio.to_thread(lambda: _db().table("pc_ingredients").insert(
                {"id": ing_id, "inci_name": name.title(), "family": family}).execute())
            await asyncio.to_thread(_finish, name, "mapped", ing_id, {"step": "family", "family": family})
            stats["family"] += 1
            changed = True
            continue

        if (row.get("distinct_users") or 0) < MIN_USERS_FOR_GEMINI:
            await asyncio.to_thread(_release, name)  # not enough scanners to ask Gemini yet
            continue
        for_gemini.append({"normalized": name, "seen_in": (row.get("sample_products") or [])[:3]})

    # C. Gemini, in batches
    for i in range(0, len(for_gemini), GEMINI_BATCH):
        batch = for_gemini[i:i + GEMINI_BATCH]
        try:
            proposals = await gemini(batch, goal_keys)
        except Exception as e:  # noqa: BLE001
            logger.warning("pc_pipeline.gemini_failed", error=str(e), batch=len(batch))
            for b in batch:
                await asyncio.to_thread(_release, b["normalized"])
            continue

        by_name = {}
        for p in proposals:
            v = validate_proposal(p, set(goal_keys))
            if v:
                by_name[v["normalized"]] = v

        for b in batch:
            name = b["normalized"]
            v = by_name.get(name)
            if v is None:
                await asyncio.to_thread(_release, name)  # model skipped it; retry next run
                continue
            if v["not_an_ingredient"]:
                await asyncio.to_thread(_finish, name, "ignored", None, v)
                stats["ignored"] += 1
                continue

            # Gemini recognised it as an ingredient we ALREADY have, under a
            # spelling we did not ("niacinimide" → "Niacinamide"). Link it;
            # don't create a duplicate, and don't add rules on top of the
            # curated ones that already cover it.
            if v["inci_name"]:
                canon = parse(v["inci_name"])
                existing_id = index.resolve_one(canon[0]).ingredient_id if canon else None
                if existing_id:
                    await asyncio.to_thread(lambda: _db().table("pc_ingredient_aliases").upsert(
                        {"alias_normalized": name, "ingredient_id": existing_id, "origin": "gemini"}).execute())
                    await asyncio.to_thread(_finish, name, "mapped", existing_id, v)
                    stats["gemini_alias"] += 1
                    changed = True
                    continue

            ing_id = _unique_id(slug(v["inci_name"] or name), taken)
            await asyncio.to_thread(lambda: _db().table("pc_ingredients").insert(
                {"id": ing_id, "inci_name": v["inci_name"] or name.title(), "functions": v["functions"]}).execute())
            if normalize_name(v["inci_name"] or name) != name:
                await asyncio.to_thread(lambda: _db().table("pc_ingredient_aliases").upsert(
                    {"alias_normalized": name, "ingredient_id": ing_id, "origin": "gemini"}).execute())

            rule_rows = []
            for r in v["rules"]:
                status = decide_status(ProposedRule(r["scope"], r["goal_key"], r["effect"],
                                                    r["magnitude"], r["confidence"], "gemini"))
                stats["rules_active" if status == "active" else "rules_proposed"] += 1
                rule_rows.append({**r, "ingredient_id": ing_id, "usage": ["leave_on", "rinse_off", "ingested"],
                                  "origin": "gemini", "status": status})
            if rule_rows:
                await asyncio.to_thread(lambda: _db().table("pc_rules").insert(rule_rows).execute())
            # A new KNOWN ingredient changes coverage even with no rules.
            changed = True
            await asyncio.to_thread(_finish, name, "proposed" if any(r["status"] == "proposed" for r in rule_rows)
                                    else "mapped", ing_id, v)
            stats["gemini"] += 1

    if changed:
        out = await asyncio.to_thread(pc_ruleset.publish, "nightly pipeline")
        stats["published"] = bool(out.get("published"))
    logger.info("pc_pipeline.done", **stats)
    return stats
