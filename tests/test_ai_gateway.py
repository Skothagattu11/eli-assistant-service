"""The privacy gateway in front of Gemini (docs/2026-10-24-eli-ai-privacy-gateway.md).

What a model may and may not receive, tested at each layer: the tripwire, tool
results, media metadata, consent, the client wrapper, the per-turn handles, the
assistant loop end to end, and the nightly summary.
"""
from __future__ import annotations

import asyncio
import io
import pathlib
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from google.genai import types

from app.services import ai_gateway as gw
from app.services.ai_handles import LINK_BASE, TurnHandles

UUID = "00000000-0000-4000-8000-00000000a002"
REAL_LINK = "https://entropylifestyle.com/m?d=2026-10-24#Abc123def456GHI789/sleep"


@pytest.fixture(autouse=True)
def _no_db(monkeypatch):
    """No Supabase in these tests: consent and identity come from fixtures."""
    monkeypatch.setattr(gw, "_consent", lambda uid: "granted")
    monkeypatch.setattr(gw, "_identity_terms", lambda uid: ("Surya Teja", "@surya"))
    monkeypatch.delenv("AI_TRIPWIRE_STRICT", raising=False)
    monkeypatch.delenv("AI_EGRESS_LOG", raising=False)


# ── the tripwire ────────────────────────────────────────────────────────────

class TestTripwireCatches:
    @pytest.mark.parametrize("text,label", [
        (f"id {UUID}", "ID"),
        ("mail me at a.b+c@gmail.com", "EMAIL"),
        ("call (508) 617-3253", "PHONE"),
        ("text +15555550143", "PHONE"),
        ("508-617-3253", "PHONE"),
        (REAL_LINK, "LINK"),
        ("https://entropylifestyle.com/a/Zx9Zx9Zx9Zx9", "LINK"),
        ("https://x.supabase.co/storage/v1/object/sign/eli-media/a.jpg?token=eyJhbGciOi", "LINK"),
        ("I was at 42.36011, -71.05891", "LOCATION"),
        ("card 4111 1111 1111 1111", "NUMBER"),
        ("I live at 12 Oak Tree Lane", "ADDRESS"),
        ("born on 03/14/1990", "DOB"),
        ("my birthday is March 14, 1990", "DOB"),
        ("my name is Surya", "ME"),
        ("My name is Jane Doe, call me later", "ME"),     # caught live 2026-10-24
        ("this is Surya Teja here", "ME"),
        ("message @surya", "ME"),
    ])
    def test_replaced(self, text, label):
        out, hits = gw.tripwire(text, ("Surya Teja", "@surya"))
        assert f"[{label}]" in out
        assert label in hits


class TestTripwireLeavesFoodAndNumbersAlone:
    """False positives here would break meal logging, barcodes and the prompt."""

    @pytest.mark.parametrize("text", [
        "had 2 eggs, 300ml almond milk and a banana for breakfast",
        "514 257 570 540 600 kcal across the day",
        "barcode 0196633820426, upc 196633820426, ean8 12438112",
        "on 2026-10-24 at 07:30 I slept 5h12",
        "post-gym shake x2, 1 scoop whey",
        "meal asst-1729800000-abc123",
        "text Eli on +15555550142",               # Eli's own public number
        f"{LINK_BASE}1",                            # our stand-in, not a code
        "Rice and basil with ginger",              # names that are also foods
        "HRV 42.5, resting heart rate 61",
        "call me tomorrow about lunch",
        "call me Monday at 9",
        "this is my usual lunch",
        "This is Chobani greek yogurt",
    ])
    def test_untouched(self, text):
        out, hits = gw.tripwire(text, ("Surya Teja", "@surya"))
        assert out == text and hits == []


def test_the_static_prompts_carry_no_identifiers():
    """If this fails, a prompt edit added something the tripwire would redact
    on every single request - fix the prompt, not the test."""
    from app.services import assistant

    _, hits = gw.tripwire(assistant.SYSTEM)
    assert hits == []


# ── tool results ────────────────────────────────────────────────────────────

def test_denied_fields_are_dropped_and_strings_cleaned():
    hits: list = []
    out = gw.clean_value({
        "workout": {"sport": "run", "distance_km": 5.1, "route": [[42.3, -71.0]],
                    "start_latlng": [42.3, -71.0], "device_serial": "ABC123"},
        "contact": {"nickname": "Sammy", "email": "s@x.com", "phone_number": "+15550001111"},
        "note": f"see {UUID}",
    }, ("Surya Teja",), hits)
    assert out["workout"] == {"sport": "run", "distance_km": 5.1}
    assert out["contact"] == {"nickname": "Sammy"}
    assert out["note"] == "see [ID]"
    assert "FIELD" in hits and "ID" in hits


# ── media ───────────────────────────────────────────────────────────────────

def _jpeg_with_gps() -> bytes:
    from PIL import Image

    img = Image.new("RGB", (40, 20), (200, 30, 30))
    exif = Image.Exif()
    exif[0x0110] = "iPhone 17 Pro"                      # Model
    gps = exif.get_ifd(0x8825)
    gps[1], gps[2] = "N", (42.0, 21.0, 36.0)            # latitude
    gps[3], gps[4] = "W", (71.0, 3.0, 32.0)             # longitude
    exif[0x0112] = 6                                    # orientation: rotate 90
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


class TestImages:
    def test_gps_and_device_are_gone(self):
        from PIL import Image

        raw = _jpeg_with_gps()
        assert Image.open(io.BytesIO(raw)).getexif().get_ifd(0x8825)  # fixture really has GPS
        out, mime = gw.strip_media(raw, "image/jpeg")
        img = Image.open(io.BytesIO(out))
        assert mime == "image/jpeg"
        assert len(img.getexif()) == 0
        assert b"iPhone" not in out

    def test_orientation_is_applied_not_lost(self):
        from PIL import Image

        out, _ = gw.strip_media(_jpeg_with_gps(), "image/jpeg")
        assert Image.open(io.BytesIO(out)).size == (20, 40)

    def test_large_photos_are_scaled_down(self):
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (4000, 3000)).save(buf, format="PNG")
        out, _ = gw.strip_media(buf.getvalue(), "image/png")
        assert max(Image.open(io.BytesIO(out)).size) == 1600

    def test_heic(self):
        pillow_heif = pytest.importorskip("pillow_heif")
        from PIL import Image

        pillow_heif.register_heif_opener()
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), (10, 200, 10)).save(buf, format="HEIF")
        out, mime = gw.strip_media(buf.getvalue(), "image/heic")
        assert mime == "image/jpeg" and Image.open(io.BytesIO(out)).size == (32, 32)

    def test_a_photo_that_cannot_be_cleaned_is_not_sent(self):
        with pytest.raises(gw.MediaStripError):
            gw.strip_media(b"not an image", "image/jpeg")

    def test_cleaning_twice_does_not_re_encode(self):
        """The assistant re-sends the same photo every tool round."""
        once, _ = gw.strip_media(_jpeg_with_gps(), "image/jpeg")
        twice, _ = gw.strip_media(once, "image/jpeg")
        assert once == twice


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_voice_note_tags_are_gone(tmp_path):
    src = tmp_path / "v.m4a"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=1",
                    "-metadata", "location=+42.3601-071.0589/", "-metadata", "title=Home",
                    "-c:a", "aac", str(src)], check=True)
    out, mime = gw.strip_media(src.read_bytes(), "audio/m4a")
    dst = tmp_path / "o.m4a"
    dst.write_bytes(out)
    probe = subprocess.run(["ffprobe", "-loglevel", "error", "-show_entries", "format_tags",
                            "-of", "json", str(dst)], capture_output=True, text=True).stdout
    assert "42.3601" not in probe and "Home" not in probe
    assert mime == "audio/m4a"


# ── consent ─────────────────────────────────────────────────────────────────

class TestConsent:
    def test_no_subject_is_not_blocked(self):
        gw.check_consent(None)

    def test_interactive_refused_only_on_an_explicit_no(self, monkeypatch):
        for state, refused in [("granted", False), (None, False), ("unreadable", False),
                               ("declined", True)]:
            monkeypatch.setattr(gw, "_consent", lambda uid, s=state: s)
            subject = gw.Subject("u1", "imessage")
            if refused:
                with pytest.raises(gw.AIConsentRequired):
                    gw.check_consent(subject)
            else:
                gw.check_consent(subject)

    def test_background_needs_an_explicit_yes(self, monkeypatch):
        for state, refused in [("granted", False), (None, True), ("unreadable", True),
                               ("declined", True)]:
            monkeypatch.setattr(gw, "_consent", lambda uid, s=state: s)
            subject = gw.Subject("u1", "summary", background=True)
            if refused:
                with pytest.raises(gw.AIConsentRequired):
                    gw.check_consent(subject)
            else:
                gw.check_consent(subject)

    def test_subject_is_scoped(self):
        assert gw.current_subject() is None
        with gw.use_subject("u1", "imessage"):
            assert gw.current_subject().user_id == "u1"
            with gw.use_subject("u2", "summary", background=True):
                assert gw.current_subject().user_id == "u2"
            assert gw.current_subject().user_id == "u1"
        assert gw.current_subject() is None


# ── the client every caller gets ────────────────────────────────────────────

class _FakeModels:
    def __init__(self):
        self.calls: list = []

    async def generate_content(self, *, model, contents, config=None, **kw):
        self.calls.append(SimpleNamespace(model=model, contents=contents, config=config))
        return SimpleNamespace(text="ok")


def _fake_client():
    models = _FakeModels()
    inner = SimpleNamespace(aio=SimpleNamespace(models=models, chats=SimpleNamespace()))
    return gw.GatewayClient(inner), models


class TestGatewayClient:
    def test_everything_is_cleaned_and_the_callers_objects_are_not(self):
        client, models = _fake_client()
        photo = types.Part.from_bytes(data=_jpeg_with_gps(), mime_type="image/jpeg")
        contents = [types.Content(role="user", parts=[
            types.Part(text=f"my number is 508-617-3253 and id {UUID}"), photo])]
        config = types.GenerateContentConfig(system_instruction=f"Member Surya Teja, {REAL_LINK}")

        with gw.use_subject("u1", "imessage"):
            asyncio.run(client.aio.models.generate_content(model="m", contents=contents, config=config))

        sent = models.calls[0]
        text = sent.contents[0].parts[0].text
        assert "[PHONE]" in text and "[ID]" in text
        assert b"iPhone" not in sent.contents[0].parts[1].inline_data.data
        assert "[ME]" in sent.config.system_instruction and "[LINK]" in sent.config.system_instruction
        # The assistant loop re-sends these objects every round: untouched.
        assert "508-617-3253" in contents[0].parts[0].text
        assert b"iPhone" in contents[0].parts[1].inline_data.data
        assert "Surya Teja" in config.system_instruction

    def test_tool_results_lose_denied_fields(self):
        client, models = _fake_client()
        part = types.Part.from_function_response(
            name="get_workouts", response={"sport": "run", "route": [[1, 2]], "email": "a@b.co"})
        asyncio.run(client.aio.models.generate_content(
            model="m", contents=[types.Content(role="user", parts=[part])]))
        resp = models.calls[0].contents[0].parts[0].function_response.response
        assert resp == {"sport": "run"}

    def test_declined_member_sends_nothing(self, monkeypatch):
        monkeypatch.setattr(gw, "_consent", lambda uid: "declined")
        client, models = _fake_client()
        with gw.use_subject("u1", "imessage"):
            with pytest.raises(gw.AIConsentRequired):
                asyncio.run(client.aio.models.generate_content(model="m", contents="hi"))
        assert models.calls == []

    def test_strict_mode_fails_instead_of_redacting(self, monkeypatch):
        monkeypatch.setenv("AI_TRIPWIRE_STRICT", "1")
        client, models = _fake_client()
        with pytest.raises(gw.TripwireTripped):
            asyncio.run(client.aio.models.generate_content(model="m", contents=f"id {UUID}"))
        assert models.calls == []


def test_get_client_hands_out_the_gateway(monkeypatch):
    from app.services import gemini_client

    monkeypatch.setattr(gemini_client, "_client", None)
    monkeypatch.setattr(gemini_client.genai, "Client", lambda **kw: SimpleNamespace(
        aio=SimpleNamespace(models=_FakeModels(), chats=SimpleNamespace())))
    assert isinstance(gemini_client.get_client(), gw.GatewayClient)
    monkeypatch.setattr(gemini_client, "_client", None)


def test_nothing_builds_its_own_gemini_client():
    """One door. A module that constructs genai.Client itself bypasses every
    check in the gateway."""
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    offenders = [str(p.relative_to(root)) for p in root.rglob("*.py")
                 if re.search(r"genai\.Client\(", p.read_text(encoding="utf-8"))
                 and p.name != "gemini_client.py"]
    assert offenders == []


def test_api_key_is_flagged(monkeypatch, capsys):
    from app.services import gemini_client

    seen = []
    monkeypatch.setattr(gemini_client.logger, "error", lambda event, **kw: seen.append((event, kw)))
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    gemini_client.warn_if_api_key()
    assert seen and seen[0][0] == "gemini_client.api_key_present"


# ── per-turn handles ────────────────────────────────────────────────────────

class TestHandles:
    def test_ids_and_links_are_swapped_and_resolved(self):
        h = TurnHandles()
        out = h.outbound({"meals": [{"id": "asst-1729800000-abc123", "name": "salad"}],
                          "url": REAL_LINK, "other": UUID, "ref": "4f2a9c"})
        assert out["meals"][0]["id"] == "item_1"
        assert out["url"] == f"{LINK_BASE}2" or out["url"].startswith(LINK_BASE)
        assert out["other"].startswith("item_")
        assert out["ref"].startswith("draft_")
        assert h.resolve_args({"meal_id": "item_1", "day": "today"}) == {
            "meal_id": "asst-1729800000-abc123", "day": "today"}
        assert h.restore_links(f"here: {out['url']}") == f"here: {REAL_LINK}"

    def test_a_handle_is_stable_within_the_turn(self):
        h = TurnHandles()
        assert h.handle("abc") == h.handle("abc")
        assert h.link(REAL_LINK) == h.link(REAL_LINK)

    def test_words_the_model_uses_are_not_ids(self):
        h = TurnHandles()
        assert h.outbound({"draft_id": "new"}) == {"draft_id": "new"}
        assert h.resolve_args({"draft_id": "latest"}) == {"draft_id": "latest"}

    def test_an_invented_stand_in_is_not_a_real_link(self):
        from app.services.assistant import _links_are_real

        h = TurnHandles()
        h.link(REAL_LINK)
        assert _links_are_real(f"{LINK_BASE}1", h.stand_ins())
        assert not _links_are_real(f"{LINK_BASE}7", h.stand_ins())


# ── the assistant loop, end to end ──────────────────────────────────────────

class _ScriptedModels:
    """Answers with a scripted list of model turns; records what it was sent."""

    def __init__(self, script):
        self.script = list(script)
        self.sent: list = []

    async def generate_content(self, *, model, contents, config=None, **kw):
        self.sent.append(contents)
        parts = self.script.pop(0)
        content = types.Content(role="model", parts=parts)
        return SimpleNamespace(candidates=[SimpleNamespace(content=content)],
                               text="".join(p.text or "" for p in parts if p.text))


def _run_turn(monkeypatch, script, tool_results, text="show me my sleep", image=None):
    from app.services import assistant, gemini_client

    models = _ScriptedModels(script)
    client = gw.GatewayClient(SimpleNamespace(aio=SimpleNamespace(models=models,
                                                                  chats=SimpleNamespace())))
    monkeypatch.setattr(gemini_client, "_client", client)
    monkeypatch.setattr(assistant, "get_client", gemini_client.get_client)
    executed = []

    async def fake_execute(name, args, user_id, can_write=False):
        executed.append((name, args))
        return tool_results[name]

    async def no_follow_up(reply, *a, **k):
        return reply

    monkeypatch.setattr(assistant, "execute", fake_execute)
    monkeypatch.setattr(assistant, "_follow_up_link", no_follow_up)
    reply, issued = asyncio.run(assistant.run(UUID, text, [], ctx=None, can_write=False, image=image))
    monkeypatch.setattr(gemini_client, "_client", None)
    return reply, issued, models, executed


def _all_text(contents) -> str:
    out = []
    for c in contents:
        for p in c.parts or []:
            if p.text:
                out.append(p.text)
            if p.function_response:
                out.append(str(p.function_response.response))
    return "\n".join(out)


class TestAssistantTurn:
    def test_the_model_sees_a_stand_in_and_the_member_gets_the_real_link(self, monkeypatch):
        reply, issued, models, _ = _run_turn(
            monkeypatch,
            script=[[types.Part(function_call=types.FunctionCall(name="vitals_link", args={}))],
                    [types.Part(text=f"Here's your night:\n{LINK_BASE}1")]],
            tool_results={"vitals_link": {"url": REAL_LINK, "note": "a week"}})
        sent = _all_text(models.sent[1])
        assert "Abc123def456GHI789" not in sent and f"{LINK_BASE}1" in sent
        assert REAL_LINK in reply and LINK_BASE not in reply
        assert issued == [REAL_LINK]

    def test_meal_ids_go_out_as_handles_and_come_back_real(self, monkeypatch):
        meal_id = "f1e2d3c4-b5a6-4789-8abc-def012345678"
        reply, _, models, executed = _run_turn(
            monkeypatch,
            script=[[types.Part(function_call=types.FunctionCall(name="get_logged_day", args={}))],
                    [types.Part(function_call=types.FunctionCall(
                        name="remove_meal", args={"meal_id": "item_1"}))],
                    [types.Part(text="Removed the salad.")]],
            tool_results={"get_logged_day": {"meals": [{"id": meal_id, "name": "salad"}]},
                          "remove_meal": {"ok": True}},
            text="remove the salad")
        assert meal_id not in _all_text(models.sent[1])
        assert executed[1] == ("remove_meal", {"meal_id": meal_id})
        assert reply == "Removed the salad."

    def test_an_invented_link_is_never_sent(self, monkeypatch):
        reply, _, _, _ = _run_turn(
            monkeypatch,
            script=[[types.Part(function_call=types.FunctionCall(name="vitals_link", args={}))],
                    [types.Part(text=f"Try {LINK_BASE}5")]],
            tool_results={"vitals_link": {"url": REAL_LINK}})
        assert reply == f"Here you go: {REAL_LINK}"

    def test_the_photo_reaches_the_model_without_its_metadata(self, monkeypatch):
        _, _, models, _ = _run_turn(
            monkeypatch, script=[[types.Part(text="Nice run.")]], tool_results={},
            text="how was this run?", image=_jpeg_with_gps())
        photo = [p for c in models.sent[0] for p in c.parts or [] if p.inline_data][0]
        assert b"iPhone" not in photo.inline_data.data

    def test_no_identifier_leaves_in_any_round(self, monkeypatch):
        monkeypatch.setenv("AI_TRIPWIRE_STRICT", "1")
        _run_turn(
            monkeypatch,
            script=[[types.Part(function_call=types.FunctionCall(name="vitals_link", args={}))],
                    [types.Part(text=f"{LINK_BASE}1")]],
            tool_results={"vitals_link": {"url": REAL_LINK, "user_id": UUID}})


# ── the nightly summary ─────────────────────────────────────────────────────

def test_summary_keeps_what_they_logged_and_drops_wearable_readings():
    from app.services.archive_service import strip_wearable_numbers

    out = strip_wearable_numbers(
        "They slept 5h12 with HRV 38 ms and resting heart rate 61 bpm. "
        "They logged 2 eggs and 300ml milk, 514 kcal. Weight was 74.5 kg. Recovery 42%.")
    assert not re.search(r"5h12|38 ms|61 bpm|42%", out)
    assert "2 eggs" in out and "300ml" in out and "514 kcal" in out and "74.5 kg" in out
