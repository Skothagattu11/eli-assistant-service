"""Unknown-ingredient pipeline: policy, validation, and a full pass on a fake DB."""
import copy
import json
from pathlib import Path

import pytest

from app.services import pc_rule_pipeline as pl
from app.services.pc_rule_pipeline import ProposedRule, decide_status, should_auto_activate

SNAPSHOT = json.loads((Path(__file__).parent / "fixtures" / "pc" / "ruleset_v1.json").read_text())


# ── Policy (asymmetric) ─────────────────────────────────────────────────────

@pytest.mark.parametrize("rule,expected", [
    (ProposedRule("goal", "anti_aging", "bonus", 10, 0.85, "gemini"), "active"),
    (ProposedRule("goal", "anti_aging", "bonus", 15, 0.79, "gemini"), "proposed"),   # not confident
    (ProposedRule("goal", "sensitive_skin", "penalty", 5, 0.9, "gemini"), "active"),  # small penalty
    (ProposedRule("goal", "sensitive_skin", "penalty", 10, 0.95, "gemini"), "proposed"),  # big penalty
    (ProposedRule("base", None, "penalty", 5, 0.9, "gemini"), "active"),
    (ProposedRule("base", None, "penalty", 15, 1.0, "gemini"), "proposed"),           # invariant
    (ProposedRule("goal", "pregnancy", "bonus", 5, 1.0, "gemini"), "proposed"),       # invariant
    (ProposedRule("base", None, "cap", 5, 1.0, "gemini"), "proposed"),                # invariant
])
def test_policy(rule, expected):
    assert decide_status(rule) == expected


def test_invariants_hold_even_if_policy_says_yes(monkeypatch):
    monkeypatch.setattr(pl, "should_auto_activate", lambda r: True)
    assert decide_status(ProposedRule("goal", "pregnancy", "penalty", 5, 1.0, "gemini")) == "proposed"
    assert decide_status(ProposedRule("base", None, "hard_stop", 25, 1.0, "gemini")) == "proposed"
    assert decide_status(ProposedRule("base", None, "penalty", 15, 1.0, "gemini")) == "proposed"


# ── Validation ──────────────────────────────────────────────────────────────

def test_validate_drops_everything_gemini_may_not_say():
    goals = {"anti_aging", "sensitive_skin"}
    v = pl.validate_proposal({
        "normalized": "bakuchiol", "inci_name": "Bakuchiol", "functions": ["antioxidant"],
        "base": {"effect": "cap", "magnitude": 49, "confidence": 1, "reason": "x"},
        "goals": [
            {"goal": "anti_aging", "effect": "bonus", "magnitude": 10, "confidence": 0.8, "reason": "Retinol-like, gentler"},
            {"goal": "anti_aging", "effect": "bonus", "magnitude": 7, "confidence": 0.8, "reason": "odd size"},
            {"goal": "pregnancy", "effect": "penalty", "magnitude": 5, "confidence": 1, "reason": "not offered"},
            {"goal": "sensitive_skin", "effect": "penalty", "magnitude": 5, "confidence": 0.7, "reason": "Toxic to skin"},
            {"goal": "sensitive_skin", "effect": "penalty", "magnitude": 5, "confidence": 1.4, "reason": "bad conf"},
            {"goal": "made_up", "effect": "bonus", "magnitude": 5, "confidence": 1, "reason": "unknown goal"},
        ],
    }, goals)
    assert v["rules"] == [{"scope": "goal", "goal_key": "anti_aging", "effect": "bonus",
                           "magnitude": 10, "confidence": 0.8, "reason": "Retinol-like, gentler"}]


def test_alias_similarity():
    index = pl.RulesetIndex(SNAPSHOT)
    ing, sim = pl.best_alias("tocopheryl acetat", index)  # truncated: clears the bar
    assert ing == "tocopheryl_acetate" and sim >= pl.ALIAS_THRESHOLD
    _, sim = pl.best_alias("niacinimide", index)          # one-letter typo: deliberately does not
    assert sim < pl.ALIAS_THRESHOLD
    ing, sim = pl.best_alias("hexylparaben", index)       # a different paraben, not a typo
    assert sim < pl.ALIAS_THRESHOLD


# ── Full pass on an in-memory DB ────────────────────────────────────────────

class _Q:
    def __init__(self, db, table):
        self.db, self.table, self.filters, self.op, self.payload = db, table, [], "select", None
        self._limit = None

    def select(self, *_):
        self.op = "select"; return self
    def update(self, patch):
        self.op, self.payload = "update", patch; return self
    def insert(self, rows):
        self.op, self.payload = "insert", rows; return self
    def upsert(self, row):
        self.op, self.payload = "upsert", row; return self
    def eq(self, k, v):
        self.filters.append(lambda r: r.get(k) == v); return self
    def gte(self, k, v):
        self.filters.append(lambda r: (r.get(k) or 0) >= v); return self
    def order(self, *_, **__):
        return self
    def limit(self, n):
        self._limit = n; return self

    def execute(self):
        rows = self.db.tables.setdefault(self.table, [])
        hit = [r for r in rows if all(f(r) for f in self.filters)]
        if self.op == "select":
            return type("R", (), {"data": [dict(r) for r in hit[: self._limit or None]]})
        if self.op == "update":
            for r in hit:
                r.update(self.payload)
            return type("R", (), {"data": hit})
        if self.op in ("insert", "upsert"):
            new = self.payload if isinstance(self.payload, list) else [self.payload]
            for n in new:
                key = "id" if "id" in n else "alias_normalized" if "alias_normalized" in n else None
                if self.op == "insert" and key == "id" and any(r.get("id") == n["id"] for r in rows):
                    raise RuntimeError("duplicate id")
                rows.append(dict(n))
            return type("R", (), {"data": new})


class FakeDB:
    def __init__(self, unknowns):
        self.tables = {
            "pc_unknown_ingredients": unknowns,
            "pc_ingredients": [{"id": i["id"]} for i in SNAPSHOT["ingredients"]],
            "pc_ingredient_aliases": [],
            "pc_rules": [],
        }
    def table(self, name):
        return _Q(self, name)


def _unknown(name, users=3):
    return {"normalized_name": name, "distinct_users": users, "status": "pending", "sample_products": []}


@pytest.fixture
def env(monkeypatch):
    published = []
    monkeypatch.setattr(pl.pc_ruleset, "latest", lambda: copy.deepcopy(SNAPSHOT))
    monkeypatch.setattr(pl.pc_ruleset, "publish", lambda notes=None: published.append(notes) or {"published": True})
    def install(unknowns):
        db = FakeDB(unknowns)
        monkeypatch.setattr(pl.database, "get_supabase", lambda: db)
        return db
    return install, published


async def test_full_pass(env, monkeypatch):
    install, published = env
    # Gemini's gate set above one scanner so the test shows the split: a lone
    # scan still gets the lookups (A, B) but waits for Gemini.
    monkeypatch.setattr(pl, "MIN_USERS_FOR_GEMINI", 2)
    db = install([
        _unknown("tocopheryl acetat"),      # A: alias (0.97) of tocopheryl acetate
        _unknown("niacinimide"),            # C: typo below the alias bar → Gemini names it → link
        _unknown("hexylparaben"),           # B: paraben family
        _unknown("bakuchiol"),              # C: Gemini, confident bonus → live
        _unknown("polyglyceryl-4 caprate"), # C: Gemini, big penalty → review
        _unknown("made in france"),         # C: junk → ignored
        _unknown("rare thing", users=1),    # one scanner: lookups only, not sent to Gemini
        _unknown("glycerin"),               # already known by the server's ruleset
    ])

    async def fake_gemini(batch, goals):
        assert "pregnancy" not in goals
        names = {b["normalized"] for b in batch}
        assert names == {"niacinimide", "bakuchiol", "polyglyceryl-4 caprate", "made in france"}
        return [
            {"normalized": "niacinimide", "inci_name": "Niacinamide",
             "goals": [{"goal": "acne_prone", "effect": "bonus", "magnitude": 10, "confidence": 0.9,
                        "reason": "Duplicate of a curated rule"}]},
            {"normalized": "bakuchiol", "inci_name": "Bakuchiol", "functions": ["antioxidant"],
             "base": {"effect": "none"},
             "goals": [{"goal": "anti_aging", "effect": "bonus", "magnitude": 10, "confidence": 0.85,
                        "reason": "Retinol-like ingredient, gentler on skin"}]},
            {"normalized": "polyglyceryl-4 caprate", "inci_name": "Polyglyceryl-4 Caprate",
             "goals": [{"goal": "acne_prone", "effect": "penalty", "magnitude": 10, "confidence": 0.9,
                        "reason": "May clog pores"}]},
            {"normalized": "made in france", "not_an_ingredient": True},
        ]

    stats = await pl.run_once(gemini=fake_gemini)
    by = {u["normalized_name"]: u for u in db.tables["pc_unknown_ingredients"]}

    assert stats["candidates"] == 8 and stats["alias"] == 1 and stats["family"] == 1
    assert stats["gemini"] == 2 and stats["gemini_alias"] == 1 and stats["ignored"] == 1
    assert by["tocopheryl acetat"]["resolved_to"] == "tocopheryl_acetate"
    assert by["niacinimide"]["status"] == "mapped" and by["niacinimide"]["resolved_to"] == "niacinamide"
    # No duplicate ingredient, no rule stacked on the curated niacinamide rules.
    assert not any(i["id"].startswith("niacinamide_") for i in db.tables["pc_ingredients"])
    assert not any(r["ingredient_id"] == "niacinamide" for r in db.tables["pc_rules"])
    assert by["hexylparaben"]["status"] == "mapped"
    assert by["glycerin"]["status"] == "mapped" and by["glycerin"]["resolved_to"] == "glycerin"
    assert by["rare thing"]["status"] == "pending", "back in the queue for when more people scan it"
    assert by["made in france"]["status"] == "ignored"
    assert by["rare thing"]["status"] == "pending"
    assert by["bakuchiol"]["status"] == "mapped"           # its only rule went live
    assert by["polyglyceryl-4 caprate"]["status"] == "proposed"  # waits for review

    rules = {r["ingredient_id"]: r for r in db.tables["pc_rules"]}
    assert rules["bakuchiol"]["status"] == "active" and rules["bakuchiol"]["origin"] == "gemini"
    assert rules["polyglyceryl_4_caprate"]["status"] == "proposed"
    assert stats["rules_active"] == 1 and stats["rules_proposed"] == 1
    assert published == ["nightly pipeline"]


async def test_gemini_failure_releases_claims(env):
    install, published = env
    db = install([_unknown("bakuchiol")])

    async def boom(batch, goals):
        raise RuntimeError("429")

    stats = await pl.run_once(gemini=boom)
    assert db.tables["pc_unknown_ingredients"][0]["status"] == "pending"  # retried next run
    assert stats["gemini"] == 0 and published == []


async def test_claimed_by_another_instance_is_skipped(env):
    install, _ = env
    db = install([_unknown("tocopheryl acetat")])
    real_claim = pl._claim
    def lost_race(name):
        db.tables["pc_unknown_ingredients"][0]["status"] = "proposed"  # other instance got there first
        return real_claim(name)
    pl_claim = pl._claim
    pl._claim = lost_race
    try:
        stats = await pl.run_once(gemini=None)
    finally:
        pl._claim = pl_claim
    assert stats["alias"] == 0
    assert db.tables["pc_ingredient_aliases"] == []


async def test_nothing_to_do_does_not_publish(env):
    install, published = env
    install([])
    stats = await pl.run_once(gemini=None)
    assert stats["candidates"] == 0 and published == []


async def test_one_scanner_is_enough(env):
    """A single scan used to wait for two more people before anything ran."""
    install, published = env
    db = install([_unknown("tocopheryl acetat", users=1), _unknown("hexylparaben", users=1)])
    stats = await pl.run_once(gemini=None)
    by = {u["normalized_name"]: u for u in db.tables["pc_unknown_ingredients"]}
    assert stats["alias"] == 1 and stats["family"] == 1
    assert by["tocopheryl acetat"]["status"] == "mapped" and by["hexylparaben"]["status"] == "mapped"
