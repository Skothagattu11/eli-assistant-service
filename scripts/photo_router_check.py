"""Does the one-call classifier actually put each photo in the right branch?

Run against the real model with synthetic images drawn here — no member data
leaves the machine, and nothing is written to any account.

    python scripts/photo_router_check.py

WHY SYNTHETIC IMAGES

The classification is the one piece of this feature with no deterministic test:
every other part is pure functions over a dict, but "is this a plate or a
screenshot" is the model's judgement. A drawn Strava panel is a fair test of that
judgement — it has the same shape as the real thing, big labelled numbers on a
dark card — and it is reproducible, which a member's actual screenshot is not.

What this cannot test is OCR accuracy on a real photograph. That needs a real
screenshot, and the thing to check there is whether `activity` and
`duration_text` come back well enough for screenshot_match to identify the
session. Everything downstream of that is covered by tests/test_photo_anything.py.
"""
from __future__ import annotations

import argparse
import asyncio
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image, ImageDraw  # noqa: E402


def _png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def strava_screenshot() -> bytes:
    """A dark card with the numbers a run summary shows."""
    img = Image.new("RGB", (720, 1280), (18, 18, 20))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 720, 90], fill=(252, 76, 2))
    d.text((24, 34), "STRAVA", fill=(255, 255, 255))
    d.text((24, 130), "Morning Run", fill=(255, 255, 255))
    d.text((24, 170), "Tuesday, 30 September 2026 at 06:42", fill=(160, 160, 165))

    rows = [("Distance", "7.412 km"), ("Moving Time", "42:18"),
            ("Pace", "5:42 /km"), ("Elevation Gain", "86 m"),
            ("Avg Heart Rate", "148 bpm"), ("Max Heart Rate", "171 bpm"),
            ("Calories", "612")]
    y = 250
    for label, value in rows:
        d.text((24, y), label, fill=(150, 150, 155))
        d.text((380, y), value, fill=(255, 255, 255))
        d.line([24, y + 40, 696, y + 40], fill=(44, 44, 48))
        y += 70
    return _png(img)


def plate_of_food() -> bytes:
    """Not photorealistic, but unmistakably a plate with food on it."""
    img = Image.new("RGB", (800, 800), (238, 232, 222))
    d = ImageDraw.Draw(img)
    d.ellipse([90, 90, 710, 710], fill=(252, 252, 250), outline=(205, 200, 192), width=6)
    d.ellipse([200, 190, 430, 390], fill=(188, 126, 70))          # chicken breast
    d.ellipse([420, 230, 600, 400], fill=(248, 246, 232))         # rice
    d.ellipse([250, 420, 520, 600], fill=(74, 124, 58))           # greens
    for cx, cy in ((300, 470), (380, 520), (450, 460), (340, 560)):
        d.ellipse([cx, cy, cx + 34, cy + 34], fill=(196, 48, 42))  # tomatoes
    return _png(img)


def nutrition_label() -> bytes:
    img = Image.new("RGB", (640, 900), (255, 255, 255))
    d = ImageDraw.Draw(img)
    d.rectangle([40, 40, 600, 860], outline=(0, 0, 0), width=4)
    d.text((60, 60), "Nutrition Facts", fill=(0, 0, 0))
    d.text((60, 110), "Serving size  1 cup (240ml)", fill=(0, 0, 0))
    d.line([50, 150, 590, 150], fill=(0, 0, 0), width=8)
    rows = [("Calories", "120"), ("Total Fat", "5g"), ("Saturated Fat", "0.5g"),
            ("Sodium", "100mg"), ("Total Carbohydrate", "16g"),
            ("Total Sugars", "7g"), ("Added Sugars", "7g"), ("Protein", "3g")]
    y = 180
    for k, v in rows:
        d.text((60, y), k, fill=(0, 0, 0))
        d.text((500, y), v, fill=(0, 0, 0))
        d.line([50, y + 32, 590, y + 32], fill=(0, 0, 0), width=2)
        y += 55
    d.text((60, y + 20), "INGREDIENTS: OAT BASE (WATER, OATS),", fill=(0, 0, 0))
    d.text((60, y + 50), "RAPESEED OIL, CALCIUM CARBONATE, SALT,", fill=(0, 0, 0))
    d.text((60, y + 80), "VITAMINS D2, RIBOFLAVIN, B12.", fill=(0, 0, 0))
    return _png(img)


def menu() -> bytes:
    img = Image.new("RGB", (640, 900), (250, 246, 238))
    d = ImageDraw.Draw(img)
    d.text((200, 50), "GJELINA", fill=(30, 30, 30))
    d.text((210, 90), "— DINNER —", fill=(120, 120, 120))
    items = [("Kale Salad", "fennel, date, ricotta salata", "16"),
             ("Charred Broccolini", "chili, garlic, lemon", "14"),
             ("Margherita Pizza", "tomato, mozzarella, basil", "19"),
             ("Grilled Branzino", "salsa verde, fingerlings", "34"),
             ("Short Rib", "polenta, gremolata", "38")]
    y = 160
    for name, desc, price in items:
        d.text((50, y), name, fill=(20, 20, 20))
        d.text((540, y), price, fill=(20, 20, 20))
        d.text((50, y + 28), desc, fill=(130, 130, 130))
        y += 100
    return _png(img)


def a_dog() -> bytes:
    """Something that is none of the above — the "other" branch."""
    img = Image.new("RGB", (700, 700), (150, 180, 210))
    d = ImageDraw.Draw(img)
    d.ellipse([250, 250, 450, 450], fill=(120, 85, 50))      # head
    d.ellipse([210, 190, 280, 320], fill=(100, 70, 40))      # ear
    d.ellipse([420, 190, 490, 320], fill=(100, 70, 40))      # ear
    d.ellipse([300, 320, 330, 350], fill=(20, 20, 20))       # eye
    d.ellipse([370, 320, 400, 350], fill=(20, 20, 20))       # eye
    d.ellipse([330, 375, 370, 405], fill=(20, 20, 20))       # nose
    d.rectangle([260, 450, 440, 640], fill=(120, 85, 50))    # body
    return _png(img)


#: (label, image factory, expected kind, caption)
#:
#: The drawn plate expects "other", NOT "meal", and that is the gate behaving
#: correctly rather than a weakened test. Coloured ellipses on a white circle are
#: a picture OF food, not food, and the model says so: "stylized meal graphic,
#: abstract shapes". Two real images confirm the same conservatism — a screenshot
#: of the app's own food log and an illustrated bowl both come back "other".
#:
#: That is the bias worth having. A drawing read as a meal logs calories nobody
#: ate; a meal read as "other" asks the member a question. Only one of those is
#: recoverable by the member.
#:
#: So the meal branch is NOT covered here, and cannot be without a photograph of
#: real food. Use --image to point this at one:
#:
#:     python scripts/photo_router_check.py --image ~/lunch.jpg --expect meal
CASES = [
    ("a Strava run summary", strava_screenshot, "workout_screenshot",
     "why was this run so slow?"),
    ("a DRAWING of a plate (not a meal — see above)", plate_of_food, "other", None),
    ("an oat milk nutrition panel", nutrition_label, "ingredient_label",
     "can I drink this?"),
    ("a restaurant dinner menu", menu, "menu", "what should I order?"),
    ("a dog", a_dog, "other", None),
]


async def main(only: str | None, image_path: str | None = None,
               expect_kind: str | None = None,
               caption_override: str | None = None) -> int:
    from app.services import photo_reader, screenshot_match

    if image_path:
        from pathlib import Path as _P

        data = _P(image_path).read_bytes()
        suffix = _P(image_path).suffix.lower().lstrip(".")
        mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                "heic": "image/heic", "webp": "image/webp"}.get(suffix, "image/jpeg")
        cases = [(f"{_P(image_path).name} ({len(data) // 1024} KB)",
                  lambda d=data: d, expect_kind, caption_override)]
        mimes = {label: mime for label, *_ in cases}
    else:
        cases = CASES
        mimes = {}

    failures = 0
    for label, make, expect, caption in cases:
        if only and expect and only not in expect:
            continue
        image = make()
        try:
            # The drawn fixtures are PNG; a --image file may be anything.
            parsed = await photo_reader.read(
                image, mimes.get(label, "image/png"), caption)
        except ValueError as exc:
            print(f"ERR  {label:36} could not be read ({exc})")
            failures += 1
            continue

        got = parsed.get("kind")
        if expect is None:
            print(f"--   {label:36} -> {got}")
            ok = True
        else:
            ok = got == expect
            failures += not ok
            print(f"{'ok  ' if ok else 'FAIL'} {label:36} -> {got}"
                  f"{'' if ok else f'  (expected {expect})'}")

        if got == "meal":
            items = parsed.get("items") or []
            kcal = parsed.get("estimated_calories")
            print(f"       {len(items)} items, {kcal} kcal: "
                  f"{', '.join((i.get('name') or '?') for i in items[:4])}")
        else:
            det = parsed.get("details") or {}
            print(f"       saw: {parsed.get('saw')}")
            if got == "workout_screenshot":
                # The two fields the matcher needs. Everything else is decoration.
                secs = screenshot_match.parse_duration(
                    det.get("duration_text") or (det.get("as_shown") or {}).get("duration"))
                sport = screenshot_match.sport_of(det.get("activity"))
                print(f"       activity={det.get('activity')!r} -> sport={sport}")
                print(f"       duration={det.get('duration_text')!r} -> {secs}s")
                print(f"       as_shown: {det.get('as_shown')}")
                if not sport or not secs:
                    print("       ^^ the matcher needs BOTH of these to identify "
                          "the stored session with confidence")
            elif got == "menu":
                print(f"       {len(det.get('dishes') or [])} dishes from "
                      f"{det.get('restaurant')!r}")
            elif got == "ingredient_label":
                print(f"       {det.get('product_name')!r} "
                      f"per serving: {det.get('per_serving')}")
            elif got == "other":
                print(f"       {det.get('description')}")

    print(f"\n{len(cases)} case(s), {failures} failing")
    return 1 if failures else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--only", help="run just the cases for one kind")
    ap.add_argument("--image", help="classify a real photo from disk instead")
    ap.add_argument("--expect", help="the kind that photo should come back as")
    ap.add_argument("--caption", help="what the member wrote with it")
    args = ap.parse_args()
    raise SystemExit(asyncio.run(
        main(args.only, args.image, args.expect, args.caption)))
