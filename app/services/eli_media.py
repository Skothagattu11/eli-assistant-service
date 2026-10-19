"""Voice notes, photos and short videos sent to Eli from the app.

The app uploads straight to the private Supabase bucket `eli-media` under the
member's own folder (`<user_id>/...`, enforced by storage RLS), then sends only
the path with the chat message. This service checks the path belongs to the
caller, the type and the size, and reads the bytes with the service key. Large
files therefore never pass through the API (Cloud Run caps request bodies).

Voice is transcribed first and the transcript is the message: Eli answers the
words, and the chat can show what Eli heard. Photos and videos go to the model
as they are, after the member's question.

Media is kept 30 days (purge_expired, run by the scheduler), then deleted.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import structlog
from google.genai import types

from app.core.database import get_supabase
from app.services.gemini_client import FLASH_LITE, get_client, make_config

logger = structlog.get_logger(__name__)

BUCKET = "eli-media"
KEEP_DAYS = 30
MAX_ATTACHMENTS = 3
VIDEO_MAX_SECONDS = 15
VOICE_MAX_SECONDS = 120

# kind -> (max bytes, allowed mime types)
LIMITS: Dict[str, tuple[int, frozenset[str]]] = {
    "image": (8 * 1024 * 1024, frozenset({"image/jpeg", "image/png", "image/webp", "image/heic", "image/heif"})),
    "audio": (10 * 1024 * 1024, frozenset({"audio/mp4", "audio/m4a", "audio/x-m4a", "audio/aac", "audio/mpeg",
                                           "audio/wav", "audio/x-wav", "audio/webm", "audio/ogg"})),
    # 15 s of iPhone 1080p HEVC is ~8-10 MB; 4K is not. Inline media to Gemini
    # is capped near 20 MB per request, hence TOTAL_MAX as well.
    "video": (18 * 1024 * 1024, frozenset({"video/mp4", "video/quicktime"})),
}
TOTAL_MAX = 18 * 1024 * 1024

_PATH_OK = re.compile(r"^[0-9a-fA-F-]{36}/[A-Za-z0-9._/-]{1,200}$")


class MediaError(ValueError):
    """A bad attachment: the message to show the member is the exception text."""


@dataclass
class Media:
    kind: str
    path: str
    mime: str
    data: bytes
    seconds: Optional[float] = None

    def stored(self) -> Dict[str, Any]:
        """What eli_messages.attachments keeps (no bytes)."""
        d: Dict[str, Any] = {"kind": self.kind, "path": self.path, "mime": self.mime}
        if self.seconds is not None:
            d["seconds"] = round(self.seconds, 1)
        return d


def check(user_id: str, att: Dict[str, Any]) -> tuple[str, str, str, Optional[float]]:
    """Validate one attachment description. Raises MediaError."""
    kind = att.get("kind")
    path = (att.get("path") or "").strip()
    mime = (att.get("mime") or "").lower().strip()
    seconds = att.get("seconds")
    if kind not in LIMITS:
        raise MediaError("Eli can take photos, voice notes and short videos.")
    if not _PATH_OK.match(path) or ".." in path or not path.startswith(f"{user_id}/"):
        raise MediaError("That file isn't yours to send.")
    if mime not in LIMITS[kind][1]:
        raise MediaError("Eli can't open that kind of file.")
    if seconds is not None:
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            seconds = None
    if kind == "video" and seconds is not None and seconds > VIDEO_MAX_SECONDS + 0.5:
        raise MediaError(f"Videos can be up to {VIDEO_MAX_SECONDS} seconds.")
    if kind == "audio" and seconds is not None and seconds > VOICE_MAX_SECONDS + 0.5:
        raise MediaError("Voice notes can be up to 2 minutes.")
    return kind, path, mime, seconds


def _download(path: str) -> bytes:
    return get_supabase().storage.from_(BUCKET).download(path)


async def load(user_id: str, attachments: List[Dict[str, Any]]) -> List[Media]:
    """Check and fetch every attachment. Raises MediaError on the first bad one."""
    if len(attachments) > MAX_ATTACHMENTS:
        raise MediaError(f"Send up to {MAX_ATTACHMENTS} at a time.")
    checked = [check(user_id, a) for a in attachments]
    out: List[Media] = []
    for kind, path, mime, seconds in checked:
        try:
            data = await asyncio.to_thread(_download, path)
        except Exception as e:
            logger.warning("eli_media.download_failed", error=str(e))
            raise MediaError("That upload didn't arrive. Try sending it again.") from e
        if not data:
            raise MediaError("That upload didn't arrive. Try sending it again.")
        if len(data) > LIMITS[kind][0]:
            raise MediaError("That file is too big for Eli.")
        out.append(Media(kind, path, mime, data, seconds))
    if sum(len(m.data) for m in out) > TOTAL_MAX:
        raise MediaError("That's too much for one message. Send them one at a time.")
    return out


_TRANSCRIBE = (
    "Transcribe this voice note word for word, in the language it is spoken. "
    "Return only the words said, with normal punctuation. If nothing intelligible is said, return an empty string."
)


async def transcribe(media: Media) -> str:
    """A voice note's words. Flash-Lite: this is transcription, not reasoning."""
    resp = await get_client().aio.models.generate_content(
        model=FLASH_LITE,
        contents=[types.Content(role="user", parts=[
            types.Part(text=_TRANSCRIBE),
            types.Part.from_bytes(data=media.data, mime_type=media.mime),
        ])],
        config=make_config(temperature=0.0, max_tokens=800, thinking_budget=0),
    )
    return (resp.text or "").strip()


def history_note(attachments: List[Dict[str, Any]] | None) -> str:
    """How an earlier media message reads in the text-only history."""
    if not attachments:
        return ""
    names = {"image": "a photo", "video": "a video", "audio": "a voice note"}
    kinds = [names.get(a.get("kind"), "a file") for a in attachments if a.get("kind") != "audio"]
    return f"[They sent {', '.join(kinds)}.]" if kinds else ""


def signed(attachments: List[Dict[str, Any]] | None, ttl: int = 3600) -> List[Dict[str, Any]]:
    """Attachments with a short-lived URL each, for showing a chat again."""
    out: List[Dict[str, Any]] = []
    for a in attachments or []:
        item = dict(a)
        try:
            r = get_supabase().storage.from_(BUCKET).create_signed_url(a["path"], ttl)
            item["url"] = r.get("signedURL") or r.get("signedUrl") if isinstance(r, dict) else None
        except Exception:
            item["url"] = None  # deleted after KEEP_DAYS, or unreadable: the bubble says so
        out.append(item)
    return out


def purge_expired(batch: int = 500) -> int:
    """Delete media older than KEEP_DAYS. Returns how many files went."""
    sb = get_supabase()
    total = 0
    while True:
        names = sb.rpc("fn_eli_media_expired", {"p_days": KEEP_DAYS, "p_limit": batch}).execute().data or []
        names = [n["name"] if isinstance(n, dict) else n for n in names]
        if not names:
            break
        sb.storage.from_(BUCKET).remove(names)
        total += len(names)
        if len(names) < batch:
            break
    if total:
        logger.info("eli_media.purged", files=total)
    return total
