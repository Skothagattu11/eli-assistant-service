"""Seed pc_ingredients from the EU CosIng inventory so ordinary ingredients
stop counting as "unknown".

    python scripts/import_cosing.py               # dry run: counts + samples
    python scripts/import_cosing.py --apply       # write ingredients + aliases
    python scripts/import_cosing.py --apply --publish

WHY

A scan only gets a verdict when ≥ min_coverage_for_verdict (0.6) of the
position-weighted list resolves to a known ingredient. With ~176 curated
ingredients, real products (Kiehl's Ultra Facial Cream: 16 unknowns, 0.58)
land on "unknown" because stearic acid, sunflower oil, beeswax … are not in
the vocabulary. A known ingredient with no rules is neutral: it raises coverage
and moves no score. CosIng is the EU Commission's register of ~30k cosmetic
INCI names with their functions — the right source for "this is a real,
ordinary cosmetic ingredient".

WHAT IT NEVER DOES

- Never touches an existing ingredient, alias or rule. Names that already
  resolve are skipped (their US spelling is added as an alias at most).
- Never stores family = NULL for a name a family pattern matches: the index
  treats a known ingredient's family as authoritative, so "methylparaben"
  imported without a family would silently stop the paraben rules firing.
- Never publishes unless --publish: a publish ships to every phone.

SOURCE

The CosIng site's own search backend (webgate.ec.europa.eu/es/search-api, the
public key is in the site's assets/env-json-config.json). It returns at most
10 000 hits per query, so the ID space is split by string range on
substanceId until each slice fits. Responses are cached under --cache so a
re-run does not hit the Commission again.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Optional

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core import database  # noqa: E402
from app.services.pc_normalizer import RulesetIndex, normalize_name, parse  # noqa: E402
from app.services.pc_rule_pipeline import _unique_id, slug  # noqa: E402

SEARCH_URL = "https://webgate.ec.europa.eu/es/search-api/rest/search"
API_KEY = "REPLACE_WITH_COSING_API_KEY"
PAGE = 200            # server maximum
WINDOW = 10_000       # server result cap per query
BASE_QUERY = [{"term": {"itemType": "ingredient"}}, {"term": {"status": "Active"}}]
ANNEX_URL = "https://api.tech.ec.europa.eu/cosing20/1.0/api/annexes"
ANNEXES = ("II", "III", "IV", "V", "VI")
CHUNK = 500


# ── Decision ────────────────────────────────────────────────────────────────

def should_import(item: dict) -> bool:
    """Does this CosIng entry become a known, NEUTRAL ingredient?

    Once imported, an ingredient counts toward coverage and is never sent to
    the rule pipeline again (it is no longer "unknown"), so it stays neutral
    until a person adds a rule. Anything returned False here stays unknown:
    it lowers coverage, but users' scans keep reporting it and the pipeline
    can propose a rule once enough people have seen it.

    item keys: inci (str), usa_name (str|None), functions (list[str], upper
    case, e.g. ["EMOLLIENT", "SKIN CONDITIONING"]), cas (list[str]),
    annexes (list[str] of "II" prohibited, "III" restricted, "IV" colorants,
    "V" preservatives, "VI" UV filters — matched by INCI name or CAS),
    perfuming (bool: fragrance-inventory entry).
    """
    # Neutral means "known and harmless": only for an entry no regulation
    # singles out. Annex II is prohibited, III restricted, IV colorants, V
    # preservatives, VI UV filters; each needs its own rule, and a banned
    # substance counted as neutral would score a product as fine. Perfuming
    # entries include the fragrance allergens. All of these stay unknown, so
    # scans keep reporting them to the pipeline and to a person.
    if item.get("annexes"):
        return False
    if item.get("perfuming"):
        return False
    # A cosmetic ingredient has a cosmetic function. Entries with none, or only
    # "NOT REPORTED", include substance records the annex lists name
    # differently (cadmium cyanide, cadmium fluoride…) beside new peptides:
    # too mixed to call neutral. So are glossary-style names ("A; B", "[1]").
    functions = [f.upper() for f in item.get("functions") or []]
    if not functions or "NOT REPORTED" in functions:
        return False
    # A fragrance material outside the inventory still has PERFUMING as its
    # only function: same reasoning as the flag above.
    if set(functions) == {"PERFUMING"}:
        return False
    if any(ch in item["inci"] for ch in ";[]"):
        return False
    return True


# ── Fetch ───────────────────────────────────────────────────────────────────

def _search(client: httpx.Client, extra: list[dict], page: int, size: int) -> dict:
    query = {"bool": {"must": BASE_QUERY + extra}}
    for attempt in range(4):
        try:
            r = client.post(
                SEARCH_URL,
                params={"apiKey": API_KEY, "text": "*", "pageSize": size, "pageNumber": page},
                files={"query": (None, json.dumps(query), "application/json")},
            )
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)
    raise RuntimeError("unreachable")


def _range(lo: str, hi: Optional[str]) -> list[dict]:
    return [{"range": {"substanceId": {"gte": lo, **({"lt": hi} if hi else {})}}}]


def _slices(client: httpx.Client, lo: str, hi: Optional[str]) -> list[tuple[str, Optional[str]]]:
    """String ranges [lo, hi) of substanceId, each under the result cap.
    Too big → split on the next character: [lo, lo0) holds the id equal to
    lo itself, then lo0..lo9, the last one running to hi."""
    total = _search(client, _range(lo, hi), 1, 1).get("totalResults") or 0
    if total == 0:
        return []
    if total < WINDOW:
        return [(lo, hi)]
    bounds = [lo] + [lo + d for d in "0123456789"] + [hi]
    out: list[tuple[str, Optional[str]]] = []
    for a, b in zip(bounds, bounds[1:]):
        out.extend(_slices(client, a, b))
    return out


def fetch_all(cache: Path) -> list[dict]:
    if cache.exists():
        return json.loads(cache.read_text())
    items: dict[str, dict] = {}
    with httpx.Client(timeout=30, headers={"User-Agent": "EntropyLifestyle-PersonalCare/1.0 (contact@example.com)"}) as c:
        expected = _search(c, [], 1, 1)["totalResults"]
        bounds = ["0", "1", "2", "3", "4", "5", "6", "7", "8", "9", None]
        slices = []
        for lo, hi in zip(bounds, bounds[1:]):
            slices.extend(_slices(c, lo, hi))
        for lo, hi in slices:
            page = 1
            while True:
                res = _search(c, _range(lo, hi), page, PAGE).get("results") or []
                for r in res:
                    m = r["metadata"]
                    sid = (m.get("substanceId") or [None])[0]
                    inci = (m.get("inciName") or [None])[0]
                    if not sid or not inci:
                        continue
                    items[sid] = {
                        "inci": inci,
                        "usa_name": (m.get("inciUsaName") or [None])[0],
                        "functions": m.get("functionName") or [],
                        "cas": _cas_numbers((m.get("casNo") or [""])[0]),
                        "perfuming": (m.get("perfuming") or ["N"])[0] == "Y",
                    }
                if len(res) < PAGE:
                    break
                page += 1
            print(f"  slice [{lo}, {hi}) → {len(items)} so far", file=sys.stderr)
    if len(items) < expected * 0.98:
        raise SystemExit(f"fetched {len(items)} of {expected}: slicing missed entries, not caching")
    out = list(items.values())
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(out))
    return out


_CAS = re.compile(r"\b\d{2,7}-\d{2}-\d\b")
# Glossary cells list several names: "BENZOIC ACID; SODIUM BENZOATE",
# "A / B / C", "SALICYLIC ACID, CALCIUM SALICYLATE". A comma inside an INCI
# name has no space after it ("1,2-hexanediol"), so ", " is a separator.
_GLOSSARY_SPLIT = re.compile(r"\s+/\s+|;\s*|,\s+")


def _cas_numbers(text: str) -> list[str]:
    return _CAS.findall(text or "")


def load_annexes(cache_dir: Path) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """(normalized INCI → annexes, CAS → annexes) from the regulation annexes.

    Ingredient records in the search index carry no annex; the annexes are
    separate "substance" records. Their CSV exports name the substance by its
    INCI glossary name (III–VI) and CAS number (all, and the only key for
    Annex II, which has no INCI column).
    """
    by_name: dict[str, set[str]] = {}
    by_cas: dict[str, set[str]] = {}
    for annex in ANNEXES:
        path = cache_dir / f"cosing_annex_{annex}.csv"
        if not path.exists():
            r = httpx.get(f"{ANNEX_URL}/{annex}/export-csv", timeout=60)
            r.raise_for_status()
            path.write_bytes(r.content)
        rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig", errors="replace"))))
        start = next(i for i, row in enumerate(rows) if row and row[0].startswith("Reference"))
        header = rows[start]
        name_cols = [i for i, h in enumerate(header) if "Glossary" in h]
        cas_cols = [i for i, h in enumerate(header) if h.startswith("CAS")]
        for row in rows[start + 1:]:
            for i in name_cols:
                for name in _GLOSSARY_SPLIT.split(row[i] if i < len(row) else ""):
                    n = normalize_name(name)
                    if n and n != "-":
                        by_name.setdefault(n, set()).add(annex)
            for i in cas_cols:
                for cas in _cas_numbers(row[i] if i < len(row) else ""):
                    by_cas.setdefault(cas, set()).add(annex)
    return by_name, by_cas


def annotate(items: list[dict], by_name: dict[str, set[str]], by_cas: dict[str, set[str]]) -> None:
    for it in items:
        found = set(by_name.get(normalize_name(it["inci"]), ()))
        for cas in it.get("cas", []):
            found |= by_cas.get(cas, set())
        it["annexes"] = sorted(found)


# ── Plan ────────────────────────────────────────────────────────────────────

def _all_rows(db: Any, table: str, cols: str, order: str) -> list[dict]:
    """Every row: PostgREST returns at most 1000 a request, which once made
    29k imported ingredients look new to a second run."""
    out: list[dict] = []
    page = 1000
    while True:
        rows = db.table(table).select(cols).order(order).range(len(out), len(out) + page - 1).execute().data or []
        out.extend(rows)
        if len(rows) < page:
            return out


def _live_index(db: Any) -> tuple[RulesetIndex, set[str]]:
    """Index over the TABLES, not the last snapshot: an ingredient added since
    the last publish must still count as present."""
    ings = _all_rows(db, "pc_ingredients", "id,inci_name,family", "id")
    aliases = _all_rows(db, "pc_ingredient_aliases", "alias_normalized,ingredient_id", "alias_normalized")
    patterns = _all_rows(db, "pc_family_patterns", "family,regex", "family")
    print(f"  in the tables now: {len(ings)} ingredients, {len(aliases)} aliases")
    snap = {
        "ingredients": [{"id": i["id"], "inci": i["inci_name"], "family": i["family"]} for i in ings],
        "aliases": {a["alias_normalized"]: a["ingredient_id"] for a in aliases},
        "family_patterns": patterns,
    }
    return RulesetIndex(snap), {i["id"] for i in ings}


def _resolve(index: RulesetIndex, name: str):
    parsed = parse(name)
    return index.resolve_one(parsed[0]) if parsed else None


def plan(items: list[dict], index: RulesetIndex, taken: set[str]):
    ingredients: list[dict] = []
    aliases: dict[str, str] = {}
    stats: Counter = Counter()
    for it in items:
        norm = normalize_name(it["inci"])
        usa = normalize_name(it["usa_name"]) if it["usa_name"] else None
        hit = _resolve(index, it["inci"])
        if hit and hit.ingredient_id:
            stats["already_known"] += 1
            if usa and usa != norm and not (_resolve(index, it["usa_name"]) or hit).ingredient_id:
                aliases.setdefault(usa, hit.ingredient_id)
            continue
        if not should_import(it):
            stats["left_unknown"] += 1
            continue
        ing_id = _unique_id(slug(it["inci"]), taken)
        family = hit.family if hit else None
        stats["family:" + (family or "none")] += 1
        ingredients.append({
            "id": ing_id,
            "inci_name": it["inci"].title(),
            "family": family,
            "functions": sorted({f.lower().replace(" ", "_") for f in it["functions"]}),
        })
        index.names[norm] = ing_id          # later duplicates resolve to this one
        index.family_of[ing_id] = family
        if usa and usa != norm and usa not in index.names:
            aliases[usa] = ing_id
            index.names[usa] = ing_id
    stats["new_ingredients"] = len(ingredients)
    stats["new_aliases"] = len(aliases)
    return ingredients, aliases, stats


# ── Prune ───────────────────────────────────────────────────────────────────

# The curated seed went in on this day; anything newer came from an import.
SEED_DAY = "2026-10-05"


def prune_regulated(db: Any, items: list[dict], *, apply: bool) -> None:
    """An earlier run imported every CosIng entry as neutral, banned and
    restricted substances included. Remove those it added: entries
    should_import() now refuses, newer than the curated seed, with no rule or
    alias pointing at them. They go back to unknown."""
    refused = {it["inci"].title() for it in items if not should_import(it)}
    rows = _all_rows(db, "pc_ingredients", "id,inci_name,created_at", "id")
    rules = {r["ingredient_id"] for r in _all_rows(db, "pc_rules", "ingredient_id", "ingredient_id") if r.get("ingredient_id")}
    aliased = {a["ingredient_id"] for a in _all_rows(db, "pc_ingredient_aliases", "ingredient_id", "ingredient_id")}
    doomed = [r["id"] for r in rows
              if r["inci_name"] in refused and str(r["created_at"])[:10] > SEED_DAY
              and r["id"] not in rules and r["id"] not in aliased]
    print(f"  regulated entries imported as neutral: {len(doomed)} to remove")
    print("  sample:", doomed[:8])
    if not apply:
        return
    for i in range(0, len(doomed), 200):
        db.table("pc_ingredients").delete().in_("id", doomed[i:i + 200]).execute()
    print(f"  removed {len(doomed)}")


# ── Main ────────────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="write to Supabase (default: dry run)")
    ap.add_argument("--publish", action="store_true", help="publish a new ruleset after --apply")
    ap.add_argument("--prune-regulated", action="store_true",
                    help="remove annex / perfuming entries an earlier run imported as neutral (with --apply)")
    ap.add_argument("--cache", type=Path, default=Path(os.environ.get("TMPDIR", "/tmp")) / "cosing_ingredients.json")
    args = ap.parse_args()

    items = fetch_all(args.cache)
    annotate(items, *load_annexes(args.cache.parent))
    print(f"CosIng active ingredients: {len(items)} ({sum(1 for i in items if i['annexes'])} in a regulation annex)")

    db = database.get_supabase()
    if args.prune_regulated:
        prune_regulated(db, items, apply=args.apply)
    index, taken = _live_index(db)
    ingredients, aliases, stats = plan(items, index, taken)
    for k, v in sorted(stats.items()):
        print(f"  {k:28} {v}")
    print("  sample:", [i["inci_name"] for i in ingredients[:8]])
    # The phone downloads the whole snapshot; say what this costs it.
    added = len(json.dumps([{"id": i["id"], "inci": i["inci_name"], "family": i["family"],
                             "functions": i["functions"]} for i in ingredients]))
    print(f"  snapshot growth ≈ {added / 1e6:.1f} MB raw JSON (+ aliases)")

    if not args.apply:
        print("dry run — nothing written. Re-run with --apply.")
        return
    for i in range(0, len(ingredients), CHUNK):
        db.table("pc_ingredients").insert(ingredients[i:i + CHUNK]).execute()
    rows = [{"alias_normalized": a, "ingredient_id": i, "origin": "cosing"} for a, i in aliases.items()]
    for i in range(0, len(rows), CHUNK):
        db.table("pc_ingredient_aliases").upsert(rows[i:i + CHUNK]).execute()
    print(f"wrote {len(ingredients)} ingredients, {len(rows)} aliases")
    if args.publish:
        print("published:", db.rpc("publish_pc_ruleset", {"p_notes": "CosIng import"}).execute().data)


if __name__ == "__main__":
    main()
