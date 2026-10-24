"""
The one door to Gemini. Every model call in this service goes through here.

WHY

The privacy policy promises that AI services never receive a member's name,
email, phone number or anything else that identifies them (§5.5), that AI runs
only with consent (§5.6), and that we hold no precise location (§2). Those were
true by convention, call site by call site, and the audit for the Eli privacy
gateway (docs/2026-10-24-eli-ai-privacy-gateway.md) found where convention had
slipped: link access codes, stable database ids, photo GPS metadata and
whatever the member typed all reached Gemini as they were.

So `gemini_client.get_client()` hands out a `GatewayClient` instead of the raw
SDK client. Each request it forwards has been:

  1. consent-checked against the member it is for (the `subject`, set by the
     entry point with `use_subject`),
  2. stripped of media metadata (EXIF/GPS/device on photos, container tags on
     voice notes and videos),
  3. passed through the tripwire: ids, emails, phone numbers, link codes,
     coordinates, card numbers, street addresses, dates of birth and the
     member's own name/handle are replaced with [ID], [EMAIL] … [ME],
  4. cleared of fields no model needs (routes, coordinates, serials, …) inside
     tool results,
  5. counted in ai_egress_log by category, never by content (when enabled).

What this cannot do is make a conversation about one person's own sleep
anonymous: the content is them. It makes each request pseudonymous and
unlinkable on Google's side; the BAA and Vertex's no-training terms cover the
rest. Turn-level work that needs context — swapping record ids and link codes
for per-turn handles — lives in ai_handles, used by the assistant loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import io
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

import structlog
from google.genai import types

logger = structlog.get_logger(__name__)


# ── who a request is for ────────────────────────────────────────────────────

@dataclass(frozen=True)
class Subject:
    """The member a model call is about. Set by the entry point, read here.

    `background` is for work the member did not just ask for (summaries,
    reminders, nudges): those need an explicit yes, where a reply to a message
    they sent only needs them not to have said no — the webhook has already
    applied the inbound rule by then.
    """
    user_id: str
    surface: str = "eli"
    background: bool = False


_subject: contextvars.ContextVar[Optional[Subject]] = contextvars.ContextVar("ai_subject", default=None)


@contextlib.contextmanager
def use_subject(user_id: Optional[str], surface: str = "eli", background: bool = False):
    """Every model call inside this block is for `user_id`."""
    if not user_id:
        yield
        return
    token = _subject.set(Subject(str(user_id), surface, background))
    try:
        yield
    finally:
        _subject.reset(token)


def bind_subject(user_id: Optional[str], surface: str = "app") -> None:
    """For a request handler: the rest of THIS request is for `user_id`.

    Safe without a reset because each request runs in its own task and a
    contextvar set in a task ends with it. Never use it in a loop that serves
    several members in one task — use `use_subject` there."""
    if user_id:
        _subject.set(Subject(str(user_id), surface, False))


def current_subject() -> Optional[Subject]:
    return _subject.get()


class AIConsentRequired(Exception):
    """The member has not allowed AI for this. No request was sent."""


class MediaStripError(Exception):
    """A photo, voice note or video could not be cleaned, so it was not sent."""


# ── consent ─────────────────────────────────────────────────────────────────

_CONSENT_TTL_S = 60.0
_consent_cache: Dict[str, Tuple[float, Optional[str]]] = {}


def _consent(user_id: str) -> Optional[str]:
    hit = _consent_cache.get(user_id)
    if hit and time.monotonic() - hit[0] < _CONSENT_TTL_S:
        return hit[1]
    from app.services import ai_consent  # noqa: PLC0415

    value = ai_consent.get_ai_consent(user_id)
    _consent_cache[user_id] = (time.monotonic(), value)
    return value


def check_consent(subject: Optional[Subject]) -> None:
    """Raise AIConsentRequired when this member's data may not go to a model.

    Interactive: refused only on an explicit no. The inbound webhook has already
    applied the full rule (and turned a first message into a yes, policy §5.6),
    so a consent row that cannot be read mid-turn is not a reason to drop a reply
    to a member who said yes seconds ago.
    Background: an explicit yes is required, and unreadable is not one.
    """
    if subject is None:
        return
    from app.services import ai_consent  # noqa: PLC0415

    state = _consent(subject.user_id)
    if subject.background:
        if state != ai_consent.GRANTED:
            raise AIConsentRequired(subject.surface)
    elif state == ai_consent.DECLINED:
        raise AIConsentRequired(subject.surface)


# ── the member's own identifiers, for [ME] ──────────────────────────────────

_IDENTITY_TTL_S = 600.0
_identity_cache: Dict[str, Tuple[float, Tuple[str, ...]]] = {}


def _identity_terms(user_id: str) -> Tuple[str, ...]:
    """Full display names and handle of the member, for the tripwire.

    Only whole names, never a first name on its own: a member called Rice,
    Basil or Ginger would otherwise have their dinner redacted. A first name
    alone is caught only in "my name is …" / "I'm …" (see _SELF_INTRO).
    """
    hit = _identity_cache.get(user_id)
    if hit and time.monotonic() - hit[0] < _IDENTITY_TTL_S:
        return hit[1]
    terms: List[str] = []
    try:
        from app.core.database import get_supabase  # noqa: PLC0415

        db = get_supabase()
        for table in ("messaging_onboarding", "user_profiles"):
            cols = "display_name,username" if table == "user_profiles" else "display_name"
            rows = (db.table(table).select(cols).eq("user_id", user_id).limit(1).execute()).data or []
            for r in rows:
                name = (r.get("display_name") or "").strip()
                if len(name.split()) >= 2:
                    terms.append(name)
                handle = (r.get("username") or "").strip().lstrip("@")
                if len(handle) >= 3:
                    terms.append("@" + handle)
    except Exception as exc:  # noqa: BLE001
        logger.info("ai_gateway.identity_read_failed", error=str(exc)[:120])
    out = tuple(dict.fromkeys(terms))
    _identity_cache[user_id] = (time.monotonic(), out)
    return out


# ── the tripwire ────────────────────────────────────────────────────────────
#
# Order matters: links before emails (a signed URL can contain an @), UUIDs
# before phone numbers (a UUID group can look like digits).

_LINK = re.compile(
    r"https?://[^\s<>\"')]*entropylifestyle\.com/(?:m[^\s<>\"')#]*#[^\s<>\"')]+|a/[^\s<>\"')]+)"
    r"|https?://[^\s<>\"')]+[?&](?:token|sig|signature|X-Amz-Signature|Signature)=[^\s<>\"')]+",
    re.I)
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
# Separators required between the groups, or a leading +. Ten bare digits are
# left alone on purpose: they are timestamps and ids far more often than phones.
_PHONE = re.compile(r"(?<![\w+])(?:\+?1[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?!\w)"
                    r"|\+\d{10,15}(?!\d)")
_COORDS = re.compile(r"(?<![\d.])-?\d{1,2}\.\d{4,}\s*,\s*-?\d{1,3}\.\d{4,}")
# Card layouts only (4-4-4-3/4, optionally grouped): a run of numbers in a
# list must never be mistaken for one. Barcodes (8/12/13/14 digits) never match.
_CARD = re.compile(r"(?<![\d-])\d{4}([ -]?)\d{4}\1\d{4}\1\d{3,4}(?:\1?\d{1,3})?(?![\d-])")
_ADDRESS = re.compile(
    r"\b\d{1,5}\s+(?:[A-Z][a-z]+\s+){1,3}"
    r"(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Dr|Drive|Ln|Lane|Way|Ct|Court|Pl|Place|"
    r"Ter|Terrace|Pkwy|Parkway|Hwy|Highway|Cir|Circle)\b\.?")
_DOB = re.compile(
    r"(\b(?:born(?:\s+on)?|dob|d\.o\.b\.?|date of birth|birthday is)\b[:\s,]*)"
    r"(\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}|[A-Za-z]{3,9}\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}"
    r"|\d{1,2}\s+[A-Za-z]{3,9},?\s+\d{4})",
    re.I)
# The phrase in any case ("My name is"), the name capitalised. Only phrases
# that cannot mean anything else: "this is Chobani" and "call me Monday at 9"
# are a brand and a reminder, not introductions.
_SELF_INTRO = re.compile(
    r"\b((?i:my name is|my name's|i am called|i'm called)\s+)"
    r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


#: Public constants the prompt may legitimately carry (Eli's own number).
_ALLOWED = {os.getenv("IMESSAGE_ASSISTANT_NUMBER", "+15555550142")}


def tripwire(text: str, names: Iterable[str] = ()) -> Tuple[str, List[str]]:
    """Replace identifiers in `text`. Returns (clean text, pattern names hit)."""
    if not text:
        return text, []
    hits: List[str] = []

    def sub(pattern: re.Pattern, label: str, s: str, check=None) -> str:
        def repl(m: re.Match) -> str:
            if m.group(0).strip() in _ALLOWED:
                return m.group(0)
            if check and not check(m.group(0)):
                return m.group(0)
            hits.append(label)
            return f"[{label}]"
        return pattern.sub(repl, s)

    out = sub(_LINK, "LINK", text)
    out = sub(_UUID, "ID", out)
    out = sub(_EMAIL, "EMAIL", out)
    out = sub(_COORDS, "LOCATION", out)
    out = sub(_CARD, "NUMBER", out, check=lambda s: _luhn(re.sub(r"\D", "", s)))
    out = sub(_PHONE, "PHONE", out)
    out = sub(_ADDRESS, "ADDRESS", out)

    def dob(m: re.Match) -> str:
        hits.append("DOB")
        return m.group(1) + "[DOB]"
    out = _DOB.sub(dob, out)

    for term in names:
        if term and term.lower() in out.lower():
            out = re.sub(re.escape(term), "[ME]", out, flags=re.I)
            hits.append("ME")

    def intro(m: re.Match) -> str:
        hits.append("ME")
        return m.group(1) + "[ME]"
    out = _SELF_INTRO.sub(intro, out)
    return out, hits


# ── fields no model needs ───────────────────────────────────────────────────

#: Dropped wherever they appear inside a tool result. Location and device
#: identity first (policy §2), then contact details and our own internal ids.
DENY_KEYS = frozenset({
    "route", "routes", "polyline", "map", "coordinates", "latitude", "longitude",
    "lat", "lng", "lon", "start_latlng", "end_latlng", "gps", "geo",
    "serial", "serial_number", "device_serial", "device_id",
    "email", "phone", "phone_number", "address", "street",
    "ow_user_id", "sunshine_user_id", "apns_token", "push_token",
    "date_of_birth", "dob", "birthdate",
})


def clean_value(value: Any, names: Iterable[str], hits: List[str]) -> Any:
    """A tool result with denied keys dropped and every string tripwired."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if str(k).lower() in DENY_KEYS:
                hits.append("FIELD")
                continue
            out[k] = clean_value(v, names, hits)
        return out
    if isinstance(value, list):
        return [clean_value(v, names, hits) for v in value]
    if isinstance(value, str):
        cleaned, h = tripwire(value, names)
        hits.extend(h)
        return cleaned
    return value


# ── media ───────────────────────────────────────────────────────────────────

_MAX_SIDE = 1600
_media_cache: Dict[str, Tuple[bytes, str]] = {}
_MEDIA_CACHE_MAX = 64

_FFMPEG_EXT = {
    "audio/mp4": "m4a", "audio/m4a": "m4a", "audio/x-m4a": "m4a", "audio/aac": "aac",
    "audio/mpeg": "mp3", "audio/wav": "wav", "audio/x-wav": "wav", "audio/webm": "webm",
    "audio/ogg": "ogg", "video/mp4": "mp4", "video/quicktime": "mov",
}


def _strip_image(data: bytes) -> Tuple[bytes, str]:
    """Decode and re-encode: nothing but pixels survives (EXIF, GPS, XMP, ICC)."""
    from PIL import Image, ImageOps  # noqa: PLC0415

    try:
        import pillow_heif  # noqa: PLC0415

        pillow_heif.register_heif_opener()
    except Exception:  # noqa: BLE001
        pass
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)  # keep the picture the right way up
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.thumbnail((_MAX_SIDE, _MAX_SIDE))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)  # no exif= argument: none is written
    return buf.getvalue(), "image/jpeg"


def _strip_av(data: bytes, mime: str) -> Tuple[bytes, str]:
    """Container tags out (iPhone videos carry GPS in ©xyz), streams copied as-is."""
    ext = _FFMPEG_EXT.get(mime)
    if not ext:
        raise MediaStripError(f"unsupported {mime}")
    with tempfile.TemporaryDirectory() as d:
        src, dst = os.path.join(d, f"in.{ext}"), os.path.join(d, f"out.{ext}")
        with open(src, "wb") as f:
            f.write(data)
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", src,
             "-map", "0", "-map_metadata", "-1", "-map_chapters", "-1", "-c", "copy", dst],
            capture_output=True, timeout=20, check=False,
        )
        if proc.returncode != 0 or not os.path.exists(dst):
            raise MediaStripError(proc.stderr.decode(errors="ignore")[:160] or "ffmpeg failed")
        with open(dst, "rb") as f:
            return f.read(), mime


def strip_media(data: bytes, mime: str) -> Tuple[bytes, str]:
    """Metadata-free bytes for a model. Raises MediaStripError — fail closed: a
    photo that cannot be cleaned is not sent, rather than sent with its GPS."""
    key = hashlib.sha1(data).hexdigest()
    hit = _media_cache.get(key)
    if hit:
        return hit
    mime = (mime or "").lower()
    try:
        if mime.startswith("image/"):
            out = _strip_image(data)
        elif mime.startswith(("audio/", "video/")):
            out = _strip_av(data, mime)
        else:
            raise MediaStripError(f"unsupported {mime}")
    except MediaStripError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise MediaStripError(str(exc)[:160]) from exc
    if len(_media_cache) >= _MEDIA_CACHE_MAX:
        _media_cache.pop(next(iter(_media_cache)))
    _media_cache[key] = out
    # The cleaned bytes map to themselves: the assistant re-sends the same
    # photo every tool round, and re-encoding a JPEG each round loses quality.
    _media_cache[hashlib.sha1(out[0]).hexdigest()] = out
    return out


# ── request cleaning ────────────────────────────────────────────────────────

@dataclass
class Report:
    hits: List[str] = field(default_factory=list)
    media: List[str] = field(default_factory=list)
    tools: List[str] = field(default_factory=list)
    has_text: bool = False


def _clean_part(part: Any, names: Tuple[str, ...], rep: Report) -> Any:
    if isinstance(part, str):
        rep.has_text = True
        text, h = tripwire(part, names)
        rep.hits.extend(h)
        return text
    if not isinstance(part, types.Part):
        return part
    if part.text is not None:
        rep.has_text = True
        text, h = tripwire(part.text, names)
        rep.hits.extend(h)
        return part.model_copy(update={"text": text}) if h else part
    if part.inline_data is not None and part.inline_data.data:
        data, mime = strip_media(part.inline_data.data, part.inline_data.mime_type or "")
        rep.media.append(mime.split("/")[0])
        return part.model_copy(update={"inline_data": types.Blob(data=data, mime_type=mime)})
    if part.function_response is not None:
        fr = part.function_response
        rep.tools.append(fr.name or "?")
        cleaned = clean_value(fr.response or {}, names, rep.hits)
        return part.model_copy(update={"function_response": fr.model_copy(update={"response": cleaned})})
    return part


def _clean_contents(contents: Any, names: Tuple[str, ...], rep: Report) -> Any:
    if contents is None:
        return None
    if isinstance(contents, (str, types.Part)):
        return _clean_part(contents, names, rep)
    if isinstance(contents, types.Content):
        parts = [_clean_part(p, names, rep) for p in (contents.parts or [])]
        return contents.model_copy(update={"parts": parts})
    if isinstance(contents, list):
        return [_clean_contents(c, names, rep) for c in contents]
    return contents


def _clean_config(config: Any, names: Tuple[str, ...], rep: Report) -> Any:
    if config is None or getattr(config, "system_instruction", None) is None:
        return config
    si = config.system_instruction
    if isinstance(si, str):
        text, h = tripwire(si, names)
        rep.hits.extend(h)
        return config.model_copy(update={"system_instruction": text}) if h else config
    return config.model_copy(update={"system_instruction": _clean_contents(si, names, rep)})


def strict() -> bool:
    """Tests run with AI_TRIPWIRE_STRICT=1: any hit is a failure, so a new tool
    that leaks a field breaks the build instead of being quietly redacted."""
    return os.getenv("AI_TRIPWIRE_STRICT", "") == "1"


class TripwireTripped(Exception):
    pass


def prepare(contents: Any, config: Any) -> Tuple[Any, Any, Report]:
    """Consent, then a cleaned copy of (contents, config). The caller's own
    objects are never modified — the assistant loop re-sends them each round."""
    subject = current_subject()
    check_consent(subject)
    names = _identity_terms(subject.user_id) if subject else ()
    rep = Report()
    clean = _clean_contents(contents, names, rep)
    cfg = _clean_config(config, names, rep)
    if rep.hits:
        logger.warning("ai_gateway.tripwire", hits=sorted(set(rep.hits)), count=len(rep.hits),
                       surface=subject.surface if subject else "unattributed")
        if strict():
            raise TripwireTripped(sorted(set(rep.hits)))
    return clean, cfg, rep


# ── egress log (policy §10: an accounting of disclosures) ───────────────────

def _egress_enabled() -> bool:
    return os.getenv("AI_EGRESS_LOG", "0") == "1"


def _write_egress(subject: Subject, model: str, rep: Report) -> None:
    try:
        from app.core.database import get_supabase  # noqa: PLC0415

        categories = sorted({*(["free_text"] if rep.has_text else []), *rep.media})
        get_supabase().table("ai_egress_log").insert({
            "user_id": subject.user_id,
            "surface": subject.surface,
            "model": model,
            "categories": categories,
            "tools": sorted(set(rep.tools)),
            "media_kinds": sorted(set(rep.media)),
            "tripwire_hits": len(rep.hits),
        }).execute()
    except Exception as exc:  # noqa: BLE001
        logger.info("ai_gateway.egress_write_failed", error=str(exc)[:120])


def record(model: str, rep: Report) -> None:
    subject = current_subject()
    if subject is None:
        logger.info("ai_gateway.unattributed_call", model=model)
        return
    if not _egress_enabled():
        return
    try:
        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, _write_egress, subject, model, rep)
    except RuntimeError:
        _write_egress(subject, model, rep)


# ── the client every caller gets ────────────────────────────────────────────

class _Models:
    def __init__(self, inner: Any):
        self._inner = inner

    async def generate_content(self, *, model: str, contents: Any, config: Any = None, **kw: Any) -> Any:
        clean, cfg, rep = await asyncio.to_thread(prepare, contents, config)
        record(model, rep)
        return await self._inner.generate_content(model=model, contents=clean, config=cfg, **kw)


class _Chat:
    """A chat whose every message is cleaned the same way. The history it was
    created with is cleaned once, at creation."""

    def __init__(self, inner: Any, model: str):
        self._inner = inner
        self._model = model

    async def send_message(self, message: Any, **kw: Any) -> Any:
        clean, _, rep = await asyncio.to_thread(prepare, message, None)
        record(self._model, rep)
        return await self._inner.send_message(clean, **kw)


class _Chats:
    def __init__(self, inner: Any):
        self._inner = inner

    def create(self, *, model: str, config: Any = None, history: Any = None, **kw: Any) -> _Chat:
        clean_hist, cfg, rep = prepare(history or [], config)
        return _Chat(self._inner.create(model=model, config=cfg, history=clean_hist, **kw), model)


class _Aio:
    def __init__(self, inner: Any):
        self.models = _Models(inner.models)
        self.chats = _Chats(inner.chats)


class GatewayClient:
    """What `get_client()` returns. Only the async surface this service uses is
    exposed; anything else is an AttributeError rather than an unguarded call."""

    def __init__(self, inner: Any):
        self._inner = inner
        self.aio = _Aio(inner.aio)
