"""
Gemini client using the current google-genai SDK (v1.x).
  - FLASH      = gemini-3-flash-preview        → QA, images, voice, multimodal ($0.50/1M)
  - FLASH_LITE = gemini-3.1-flash-lite-preview → meal text parse + intent classification ($0.25/1M)
"""
import json
import re
import structlog
from google import genai
from google.genai import types

from app.core.config import settings

logger = structlog.get_logger(__name__)

FLASH = "gemini-3-flash-preview"
FLASH_LITE = "gemini-3.1-flash-lite-preview"

_client: genai.Client | None = None


def get_client() -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(api_key=settings.GEMINI_API_KEY)
    return _client


def make_config(
    system_instruction: str | None = None,
    json_mode: bool = False,
    temperature: float = 0.3,
    max_tokens: int = 1024,
) -> types.GenerateContentConfig:
    return types.GenerateContentConfig(
        system_instruction=system_instruction,
        temperature=temperature,
        max_output_tokens=max_tokens,
        **({"response_mime_type": "application/json"} if json_mode else {}),
    )


def history_to_contents(history: list[dict]) -> list[types.Content]:
    """Convert stored session history to Gemini Content objects."""
    contents = []
    for entry in history:
        role = "model" if entry["role"] == "assistant" else "user"
        contents.append(
            types.Content(role=role, parts=[types.Part(text=entry["content"])])
        )
    return contents


def extract_json(text: str):
    """Robustly extract JSON — handles markdown fences, arrays, and stray text."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    stripped = re.sub(r"^```json?\s*\n?", "", text.strip(), flags=re.I)
    stripped = re.sub(r"\n?```\s*$", "", stripped)
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    # Try extracting a JSON array first, then an object
    for pattern in (r"\[.*\]", r"\{.*\}"):
        m = re.search(pattern, text, re.DOTALL)
        if m:
            try:
                return json.loads(m.group())
            except json.JSONDecodeError:
                pass
    raise ValueError(f"Could not extract JSON from: {text[:200]}")
