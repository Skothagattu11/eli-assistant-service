"""Golden tests for the personal care normalizer.

The cases live in tests/fixtures/pc/normalize_cases.json and are shared with the
app's Dart normalizer, so a product resolves identically on server and phone.
"""
import json
from pathlib import Path

import pytest

from app.services.pc_normalizer import RulesetIndex, normalize_name, parse, parse_list

FIX = Path(__file__).parent / "fixtures" / "pc"
CASES = json.loads((FIX / "normalize_cases.json").read_text(encoding="utf-8"))["cases"]
SNAPSHOT = json.loads((FIX / "ruleset_v1.json").read_text(encoding="utf-8"))
INDEX = RulesetIndex(SNAPSHOT)


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_golden(case):
    resolved = INDEX.resolve(parse(case["input"]))
    got = [
        [r.parsed.normalized, r.parsed.position, r.parsed.pct, r.parsed.trace,
         r.parsed.active, r.ingredient_id, r.family]
        for r in resolved
    ]
    assert got == case["expected"]


def test_parse_list_matches_parse():
    items = ["Aqua/Water", "Niacinamide 5%", "May contain: CI 77891"]
    assert parse_list(items) == parse("Aqua/Water, Niacinamide 5%, May contain: CI 77891")


def test_normalize_name_is_idempotent():
    for case in CASES:
        for p in parse(case["input"]):
            assert normalize_name(p.normalized) == p.normalized


def test_every_snapshot_ingredient_resolves_to_itself():
    # A canonical INCI name that does not resolve to its own id means the
    # normalizer and the seed disagree — every scan of it would be "unknown".
    for ing in SNAPSHOT["ingredients"]:
        r = INDEX.resolve(parse(ing["inci"]))
        assert len(r) == 1 and r[0].ingredient_id == ing["id"], ing["inci"]


def test_every_alias_resolves():
    for alias, ing_id in SNAPSHOT["aliases"].items():
        r = INDEX.resolve(parse(alias))
        assert len(r) == 1 and r[0].ingredient_id == ing_id, alias


def test_family_patterns_compile_and_stay_portable():
    # Dart's RegExp shares this subset; lookbehind and named groups would
    # compile here and break the app.
    for p in SNAPSHOT["family_patterns"]:
        assert "(?<" not in p["regex"] and "(?P" not in p["regex"], p["family"]
