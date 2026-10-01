"""
Gemini client using the current google-genai SDK (v1.x) via Vertex AI.
  - FLASH      = gemini-2.5-flash      → QA, images, voice, multimodal
  - FLASH_LITE = gemini-2.5-flash-lite → meal text parse + intent classification
"""
import json
import os
import re
import structlog
from google import genai
from google.genai import types

logger = structlog.get_logger(__name__)

FLASH = "gemini-2.5-flash"
FLASH_LITE = "gemini-2.5-flash-lite"

_client: genai.Client | None = None


def get_client() -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(
            vertexai=True,
            project=os.getenv("GOOGLE_CLOUD_PROJECT"),
            location=os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1"),
        )
    return _client


def make_config(
    system_instruction: str | None = None,
    json_mode: bool = False,
    temperature: float = 0.3,
    max_tokens: int = 1024,
    thinking_budget: int | None = None,
    tools: list | None = None,
) -> types.GenerateContentConfig:
    """Build a generation config.

    thinking_budget: pass 0 to disable thinking. This matters for strict-JSON
    extraction. gemini-2.5-flash thinks by default and those tokens are drawn
    from max_output_tokens, so a photo that provokes a long deliberation can
    exhaust the budget mid-object and emit truncated JSON that no parser can
    recover. Structured extraction gains nothing from thinking anyway - the
    schema is fixed and the work is transcription, not reasoning.
   
    tools: function declarations for tool use. Mutually exclusive with
    json_mode in practice - a model deciding between a function call and a
    JSON object does neither reliably - so callers pick one.
    """
    return types.GenerateContentConfig(
        system_instruction=system_instruction,
        temperature=temperature,
        max_output_tokens=max_tokens,
        **({"response_mime_type": "application/json"} if json_mode else {}),
        **({"tools": tools} if tools else {}),
        **(
            {"thinking_config": types.ThinkingConfig(thinking_budget=thinking_budget)}
            if thinking_budget is not None
            else {}
        ),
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
