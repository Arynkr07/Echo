"""
services/vision_service.py
───────────────────────────
Multimodal Screen-Share OCR using Gemini Vision (gemini-2.5-flash).
Extracts structured text, slide titles, diagrams, and code snippets from
captured Google Meet frames while ignoring empty webcam tiles / Meet UI chrome.
"""

import json
import re
from google.genai import types

import services.llm_service as llm_service


def extract_screen_context(image_bytes: bytes, mime_type: str = "image/jpeg") -> dict | None:
    """
    Inspect a Google Meet screenshot via Gemini Vision.
    Returns {"title": str, "extracted_text": str} when real shared content
    (slides, code, docs, diagrams, terminal) is visible, else None.
    """
    if not image_bytes or llm_service._client is None:
        return None

    prompt = """Inspect this Google Meet screenshot for shared screen content (slides, code editors, documents, spreadsheets, diagrams, dashboards, whiteboards, or terminal output).

Ignore Google Meet UI chrome (participant webcam tiles, names, mute/leave buttons, meeting chat UI, toolbar).

Return ONLY a valid JSON object:
{
  "has_screen_content": true,
  "title": "short 3-8 word label of what is shown",
  "extracted_text": "concise key text, bullet points, code/errors, metrics, or diagram summary"
}

If only participant camera tiles or empty Meet interface are visible (no meaningful shared content), set:
{"has_screen_content": false, "title": "", "extracted_text": ""}

Return valid JSON only, no markdown fences."""

    try:
        image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
        raw = llm_service._call_gemini([prompt, image_part]).strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        parsed = json.loads(raw)
        if not parsed.get("has_screen_content"):
            return None
        text = (parsed.get("extracted_text") or "").strip()
        if not text:
            return None
        return {
            "title":          (parsed.get("title") or "Shared Screen").strip(),
            "extracted_text": text,
        }
    except Exception as e:
        print(f"[Vision] Screen OCR error: {e}")
        return None


def is_duplicate_note(existing_notes: list[dict], new_text: str) -> bool:
    """Skip storing near-identical consecutive slide captures."""
    if not existing_notes:
        return False
    prev_text = (existing_notes[-1].get("extracted_text") or "").strip()
    if not prev_text:
        return False

    norm_prev = re.sub(r"\s+", " ", prev_text.lower()).strip()
    norm_new = re.sub(r"\s+", " ", new_text.lower()).strip()
    if norm_prev == norm_new:
        return True

    tokens_prev = set(re.findall(r"\w+", norm_prev))
    tokens_new = set(re.findall(r"\w+", norm_new))
    if not tokens_prev or not tokens_new:
        return False
    overlap = len(tokens_prev & tokens_new) / max(len(tokens_prev), len(tokens_new))
    return overlap >= 0.88
