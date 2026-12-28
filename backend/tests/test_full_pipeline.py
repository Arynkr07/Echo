"""
test_full_pipeline.py
──────────────────────
Live end-to-end integration test against running backend services:
  - FastAPI REST server on http://127.0.0.1:8000
  - Extension WebSocket server on ws://127.0.0.1:3001

Run from backend/:
    python tests/test_full_pipeline.py
"""

import asyncio
import base64
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import websockets

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

BASE_URL   = "http://127.0.0.1:8000"
WS_URL     = "ws://127.0.0.1:3001"
AUDIO_FILE = BACKEND_DIR.parent / "processing" / "meeting.wav"


def http(method: str, path: str, **kwargs):
    r = requests.request(method, BASE_URL + path, timeout=30, **kwargs)
    r.raise_for_status()
    return r.json()


async def stream_audio_via_extension_ws(meeting_id: str, user_id: str):
    audio_bytes = AUDIO_FILE.read_bytes()
    b64 = base64.b64encode(audio_bytes).decode("utf-8")

    async with websockets.connect(WS_URL) as ws:
        now_iso = datetime.now(timezone.utc).isoformat()
        await ws.send(json.dumps({
            "type": "meeting_start",
            "meetingId": meeting_id,
            "tabUrl": "https://meet.google.com/abc-defg-hij",
            "userId": user_id,
        }))
        await ws.send(json.dumps({
            "type": "speaker_update",
            "meetingId": meeting_id,
            "speaker": "Aryan",
            "timestamp": now_iso,
        }))
        await ws.send(json.dumps({
            "type": "audio_chunk",
            "meetingId": meeting_id,
            "timestamp": now_iso,
            "durationSec": 6.0,
            "speaker": "Aryan",
            "audio": b64,
            "mimeType": "audio/wav",
        }))
        await ws.send(json.dumps({
            "type": "meeting_end",
            "meetingId": meeting_id,
        }))

        deadline = asyncio.get_event_loop().time() + 60
        while asyncio.get_event_loop().time() < deadline:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            if msg.get("type") == "status" and "Done!" in msg.get("message", ""):
                break


def main():
    print("\n" + "=" * 60)
    print("  ECHO BACKEND — FULL PIPELINE TEST")
    print("=" * 60)

    if not AUDIO_FILE.exists():
        print(f"ERROR: {AUDIO_FILE} not found. Run: cd processing && python generate_test_audio.py --speech")
        return

    meeting_id = f"echo-test-{int(time.time())}"
    headers = {"x-user-id": "pipeline-test-user"}

    print(f"\n[1] Streaming audio over WS for {meeting_id}...")
    asyncio.run(stream_audio_via_extension_ws(meeting_id, "pipeline-test-user"))

    print("\n[2] Fetching transcript from FastAPI...")
    t = http("GET", f"/api/meeting/{meeting_id}/transcript", headers=headers)
    print(f"    Segments: {t['segment_count']}")
    for seg in t["segments"][:3]:
        print(f"    [{seg['time']}] {seg['speaker']}: {seg['text']}")

    if t["segment_count"] > 0:
        print("\n[3] Fetching AI summary...")
        summary = http("GET", f"/api/meeting/{meeting_id}/summary", headers=headers)
        print(f"    Summary: {summary.get('summary', '')[:160]}")

        print("\n[4] Asking a question...")
        qa = http(
            "POST",
            f"/api/meeting/{meeting_id}/question",
            headers=headers,
            json={"question": "What was discussed?"},
        )
        print(f"    Answer: {qa.get('answer')}")
        print(f"    Source: {qa.get('source')}")

    print("\n[5] Cleaning up test meeting...")
    http("DELETE", f"/api/meeting/{meeting_id}", headers=headers)
    print("    Deleted test meeting cleanly.")


if __name__ == "__main__":
    main()
