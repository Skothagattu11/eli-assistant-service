"""The one path from a barcode or a name to an ingredient list."""
from __future__ import annotations

import pytest

from app.services import dailymed_client, obf_client, pc_products, product_resolve as pr, upc_client
from app.services import web_product_search as web


LIST = "Water, Glycerin, Cetearyl Alcohol, Ceramide NP, Niacinamide"


# ── DailyMed ─────────────────────────────────────────────────────────────────

def test_ndc_candidates_from_an_otc_upc():
    assert dailymed_client.ndc_candidates("301871234567") == ["0187-1234-56", "01871-234-56", "01871-2345-6"]
    assert dailymed_client.ndc_candidates("0301871234567") == dailymed_client.ndc_candidates("301871234567")
    assert dailymed_client.ndc_candidates("012345678905") == [], "not a drug UPC"
    assert dailymed_client.ndc_candidates("12345") == []


SPL = """<document xmlns="urn:hl7-org:v3"><component><structuredBody><component><section><subject>
<manufacturedProduct><manufacturedProduct>
  <name>Sport SPF 50 Sunscreen</name>
  <ingredient classCode="ACTIB"><ingredientSubstance><name>AVOBENZONE</name></ingredientSubstance></ingredient>
  <ingredient classCode="IACT"><ingredientSubstance><name>WATER</name></ingredientSubstance></ingredient>
  <ingredient classCode="IACT"><ingredientSubstance><name>GLYCERIN</name></ingredientSubstance></ingredient>
  <ingredient classCode="ACTIB"><ingredientSubstance><name>OCTISALATE</name></ingredientSubstance></ingredient>
</manufacturedProduct></manufacturedProduct></subject></section></component></structuredBody></component></document>"""


def test_spl_actives_then_inactives_in_label_order():
    spl = dailymed_client.parse_spl(SPL)
    assert spl == {"name": "Sport SPF 50 Sunscreen", "active": ["AVOBENZONE", "OCTISALATE"], "inactive": ["WATER", "GLYCERIN"]}
    assert dailymed_client.parse_spl("<not xml") is None


# ── Web search: grounded or nothing ──────────────────────────────────────────

def _answer(**kw):
    a = {"found": True, "name": "Hydrating Cleanser", "brand": "CeraVe", "category": "face_rinse_off",
         "ingredients": LIST, "source_domain": "cerave.com", "source_url": "https://www.cerave.com/x", "same_product": True}
    return {**a, **kw}


def test_web_answer_kept_only_when_its_site_was_returned_by_google():
    ok = web.accept(_answer(), {"cerave.com", "ulta.com"})
    assert ok["source_domain"] == "cerave.com" and ok["source_url"] == "https://www.cerave.com/x"
    assert web.accept(_answer(), {"ulta.com"}) is None, "cites a site Google never returned"
    assert web.accept(_answer(), set()) is None, "no grounding, no answer"


def test_web_answer_refused_when_wrong_product_short_or_not_found():
    g = {"cerave.com"}
    assert web.accept(_answer(same_product=False), g) is None
    assert web.accept(_answer(ingredients="Water, Glycerin"), g) is None
    assert web.accept(_answer(found=False), g) is None
    assert web.accept(_answer(ingredients="Ingredients: " + LIST), g)["ingredients_raw"] == LIST


def test_web_source_url_off_the_cited_site_falls_back_to_the_site():
    ok = web.accept(_answer(source_url="https://evil.example/cerave"), {"cerave.com"})
    assert ok["source_url"] == "https://cerave.com"


# ── The chain ────────────────────────────────────────────────────────────────

@pytest.fixture
def sources(monkeypatch):
    """Every source missing by default; a test turns on the ones it needs."""
    saved: list[tuple] = []
    calls: list[str] = []
    state = {"cache": None, "obf": None, "dailymed": None, "upc": None, "by_name": None, "web": None}

    monkeypatch.setattr(pr, "_cached_by_barcode", lambda code: state["cache"])

    async def obf(code):
        calls.append("obf")
        return state["obf"]

    async def dm(code):
        calls.append("dailymed")
        return state["dailymed"]

    async def upc(code):
        calls.append("upc")
        return state["upc"]

    async def find(query, *, domain):
        calls.append(f"web:{query}")
        return state["web"]

    monkeypatch.setattr(obf_client, "lookup", obf)
    monkeypatch.setattr(dailymed_client, "lookup", dm)
    monkeypatch.setattr(upc_client, "name_for", upc)
    monkeypatch.setattr(web, "find", find)
    monkeypatch.setattr(pc_products, "find_by_name", lambda n, b: state["by_name"])
    monkeypatch.setattr(pc_products, "write_back", lambda *a: saved.append(a) or True)
    return state, calls, saved


async def test_open_beauty_facts_hit_is_cached_and_attributed(sources):
    state, calls, saved = sources
    state["obf"] = {"barcode": "3606000537484", "name": "Effaclar", "brand": "La Roche-Posay",
                    "category": "face_rinse_off", "ingredients_text": LIST}
    r = await pr.resolve_personal_care(barcode="3606000537484")
    assert r.status == "found" and r.product["source"] == "obf"
    assert r.product["source_label"] == "Open Beauty Facts"
    assert saved and saved[0][0] == "3606000537484"
    assert calls == ["obf"], "no further sources once one answers"


async def test_otc_barcode_goes_to_dailymed(sources):
    state, calls, saved = sources
    state["dailymed"] = {"name": "Sport SPF 50", "brand": None, "ingredients_raw": "Avobenzone, Octisalate, Water, Glycerin",
                         "source_url": "https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid=abc"}
    r = await pr.resolve_personal_care(barcode="301871234567")
    assert r.product["source"] == "dailymed" and r.product["source_label"] == "DailyMed (NIH)"
    assert calls == ["obf", "dailymed"]


async def test_unknown_barcode_is_named_then_found_on_the_web(sources):
    state, calls, saved = sources
    state["upc"] = {"name": "Hydrating Facial Cleanser", "brand": "CeraVe"}
    state["web"] = {"name": "Hydrating Facial Cleanser", "brand": "CeraVe", "category": "face_rinse_off",
                    "ingredients_raw": LIST, "source_domain": "cerave.com", "source_url": "https://www.cerave.com/x",
                    "per_100g": None}
    r = await pr.resolve_personal_care(barcode="301871234500")
    assert r.status == "found" and r.product["source"] == "web"
    assert r.product["source_label"] == "cerave.com" and r.product["barcode"] == "301871234500"
    assert calls[-1] == "web:CeraVe Hydrating Facial Cleanser"
    assert saved[0][0] == "301871234500", "cached under the barcode for the next scan"


async def test_typed_name_with_no_barcode_is_cached_by_name(sources):
    state, calls, saved = sources
    state["web"] = {"name": "Ultra Facial Cream", "brand": "Kiehl's", "category": "face_leave_on",
                    "ingredients_raw": LIST, "source_domain": "kiehls.com", "source_url": "https://www.kiehls.com/u",
                    "per_100g": None}
    r = await pr.resolve_personal_care(name="Ultra Facial Cream", brand="Kiehl's")
    assert r.status == "found" and r.product["barcode"] is None
    assert saved[0][0] == pr.name_key("Ultra Facial Cream", "Kiehl's")


async def test_known_by_name_in_our_cache_skips_the_web(sources):
    state, calls, saved = sources
    state["by_name"] = {"barcode": "name:x", "name": "Ultra Facial Cream", "brand": "Kiehl's", "category": "face_leave_on",
                        "ingredients_raw": LIST, "ingredients": LIST.split(", "), "source": "web",
                        "source_url": "https://www.kiehls.com/u"}
    r = await pr.resolve_personal_care(name="Ultra Facial Cream", brand="Kiehl's")
    assert r.status == "found" and r.product["source_label"] == "kiehls.com"
    assert not [c for c in calls if c.startswith("web:")]


async def test_nothing_anywhere_asks_for_the_label_with_a_clear_message(sources):
    state, calls, saved = sources
    r = await pr.resolve_personal_care(barcode="012345678905")
    assert r.status == "need_input" and r.next_step == "snap_label"
    assert "Snap the ingredient list" in r.message


async def test_named_but_unpublished_asks_for_the_label(sources):
    state, calls, saved = sources
    r = await pr.resolve_personal_care(name="Some Indie Balm", brand="Tiny Co")
    assert r.status == "need_input" and r.next_step == "snap_label"
    assert r.hint == {"name": "Some Indie Balm", "brand": "Tiny Co", "from": "member"}


async def test_no_ai_consent_skips_the_web(sources):
    state, calls, saved = sources
    state["web"] = {"name": "x", "brand": None, "category": "other", "ingredients_raw": LIST,
                    "source_domain": "a.com", "source_url": "https://a.com", "per_100g": None}
    r = await pr.resolve_personal_care(name="Ultra Facial Cream", allow_web=False)
    assert r.status == "need_input" and not [c for c in calls if c.startswith("web:")]


async def test_databases_only_names_the_barcode_and_says_who_named_it(sources):
    """The scanner's parallel lookup: no web search, and a UPCitemdb name is
    marked as such so it never decides the product is personal care."""
    state, calls, saved = sources
    state["upc"] = {"name": "Honey Nut Cheerios", "brand": "General Mills"}
    state["web"] = {"name": "x", "brand": None, "category": "other", "ingredients_raw": LIST,
                    "source_domain": "a.com", "source_url": "https://a.com", "per_100g": None}
    r = await pr.resolve_personal_care(barcode="016000275287", allow_web=False)
    assert r.status == "need_input" and r.hint["from"] == "upcitemdb" and r.hint["name"] == "Honey Nut Cheerios"
    assert not [c for c in calls if c.startswith("web:")]


# ── Food ─────────────────────────────────────────────────────────────────────

from app.services import usda_client  # noqa: E402


def test_usda_keeps_the_first_per_100g_value():
    food = {"fdcId": 1, "description": "CHEERIOS CEREAL", "brandOwner": "General Mills", "ingredients": "Oats, Sugar, Salt",
            "foodNutrients": [{"nutrientNumber": "208", "value": 359}, {"nutrientNumber": "205", "value": 74.4},
                              {"nutrientNumber": "208", "value": 117}, {"nutrientNumber": "307", "value": 487}]}
    p = usda_client.to_product(food, "16000275287")
    assert p["per_100g"] == {"calories": 359.0, "carbs": 74.4, "sodium_mg": 487.0}
    assert p["source"] == "usda" and p["name"] == "Cheerios Cereal"


@pytest.fixture
def food_sources(monkeypatch):
    state = {"usda": None, "usda_name": None, "upc": None, "web": None}
    calls: list[str] = []

    async def by_barcode(code):
        calls.append("usda")
        return state["usda"]

    async def by_name(name, brand=None):
        calls.append(f"usda_name:{name}")
        return state["usda_name"]

    async def upc(code):
        calls.append("upc")
        return state["upc"]

    async def find(query, *, domain):
        calls.append(f"web:{domain}:{query}")
        return state["web"]

    monkeypatch.setattr(usda_client, "by_barcode", by_barcode)
    monkeypatch.setattr(usda_client, "by_name", by_name)
    monkeypatch.setattr(upc_client, "name_for", upc)
    monkeypatch.setattr(web, "find", find)
    return state, calls


async def test_food_barcode_found_in_usda(food_sources):
    state, calls = food_sources
    state["usda"] = {"barcode": "16000275287", "name": "Cheerios", "per_100g": {"calories": 359}, "source": "usda",
                     "source_label": "USDA FoodData Central", "source_url": "https://fdc.nal.usda.gov/x"}
    r = await pr.resolve_food(barcode="016000275287", allow_web=False)
    assert r.status == "found" and r.domain == "food" and r.product["source"] == "usda"
    assert calls == ["usda"]


async def test_food_barcode_miss_names_it_without_searching(food_sources):
    state, calls = food_sources
    state["upc"] = {"name": "Trail Mix", "brand": "Kirkland"}
    r = await pr.resolve_food(barcode="096619000000", allow_web=False)
    assert r.status == "need_input" and r.hint["name"] == "Trail Mix" and r.hint["from"] == "upcitemdb"
    assert "Nutrition Facts" in r.message
    assert not [c for c in calls if c.startswith("web")]


async def test_food_by_name_usda_then_web_and_web_needs_nutrition(food_sources):
    state, calls = food_sources
    state["web"] = {"name": "Protein Bar", "brand": "Rx", "ingredients_raw": "Egg whites, Dates, Almonds",
                    "source_domain": "rxbar.com", "source_url": "https://www.rxbar.com/p", "per_100g": None}
    r = await pr.resolve_food(name="Protein Bar", brand="RXBAR")
    assert r.status == "need_input", "a page without nutrition can't be scored"
    assert calls == ["usda_name:Protein Bar", "web:food:RXBAR Protein Bar"]
    state["web"]["per_100g"] = {"calories": 380, "protein": 23}
    r = await pr.resolve_food(name="Protein Bar", brand="RXBAR")
    assert r.status == "found" and r.product["source"] == "web" and r.product["source_label"] == "rxbar.com"
