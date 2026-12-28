"""
test_extension_ws.py
─────────────────────
Simulates the Chrome Extension over WebSocket (port 3001) and checks
live transcript streaming + per-chunk speaker attribution.

Run:
  1. Start extension_ws.py:   python extension_ws.py
  2. Start FastAPI (port 8000): uvicorn main:app --port 8000
  3. Run this test:           python tests/test_extension_ws.py
"""

import asyncio
import base64
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import websockets

BACKEND_WS_URL = "ws://localhost:3001"
MEETING_ID     = f"echo-{int(time.time() * 1000)}-a3f2"
WAV_FILE       = Path(__file__).resolve().parent.parent.parent / "processing" / "meeting.wav"


async def test():
    print(f"\n{'='*60}")
    print("  ECHO EXTENSION PROTOCOL TEST")
    print(f"{'='*60}")
    print(f"  Meeting ID: {MEETING_ID}")
    if not WAV_FILE.exists():
        print(f"  ERROR: {WAV_FILE} not found.")
        return
    print(f"  Audio file: {WAV_FILE.name} ({WAV_FILE.stat().st_size // 1024} KB)")

    async with websockets.connect(BACKEND_WS_URL) as ws:
        print("\n[1] Connected to backend on port 3001")

        async def recv_all(wait: float = 0.5):
            try:
                while True:
                    msg = await asyncio.wait_for(ws.recv(), timeout=wait)
                    data = json.loads(msg)
                    t = data.get("type", "?")
                    if t == "transcript_update":
                        print(f"  [Backend] LIVE transcript: [{data.get('timestamp')}] "
                              f"{data.get('speaker')}: {data.get('text')}")
                    elif t == "ai_update":
                        print(f"  [Backend] AI summary: {data.get('summary', '')[:100]}")
                        print(f"  [Backend] Decisions:  {data.get('decisions', [])}")
                        print(f"  [Backend] Actions:    {data.get('action_items', [])}")
                    else:
                        print(f"  [Backend] {t}: {data.get('message', '')}")
            except asyncio.TimeoutError:
                pass

        # ── Step 1: meeting_start ─────────────────────────────────────────────
        print("\n[2] Sending meeting_start...")
        await ws.send(json.dumps({
            "type":      "meeting_start",
            "meetingId": MEETING_ID,
            "tabUrl":    "https://meet.google.com/abc-defg-hij",
            "userId":    "anonymous",
        }))
        await recv_all(0.5)

        # ── Step 2: send chunk 1 as Rahul, chunk 2 as Aryan ───────────────────
        audio_bytes = WAV_FILE.read_bytes()
        half = len(audio_bytes) // 2
        speakers = ["Rahul", "Aryan"]

        for i, (chunk_bytes, spk) in enumerate(zip([audio_bytes[:half], audio_bytes[half:]], speakers), 1):
            now_iso = datetime.now(timezone.utc).isoformat()
            await ws.send(json.dumps({
                "type":      "speaker_update",
                "meetingId": MEETING_ID,
                "speaker":   spk,
                "timestamp": now_iso,
            }))
            await ws.send(json.dumps({
                "type":        "audio_chunk",
                "meetingId":   MEETING_ID,
                "timestamp":   now_iso,
                "durationSec": 6.0,
                "speaker":     spk,
                "audio":       base64.b64encode(chunk_bytes).decode("utf-8"),
                "mimeType":    "audio/wav",
            }))
            print(f"\n[3.{i}] Sent chunk {i}/2 ({len(chunk_bytes) // 1024} KB, speaker={spk})...")
            await recv_all(2.0)

        # ── Step 3: meeting_end ───────────────────────────────────────────────
        print("\n[4] Sending meeting_end...")
        await ws.send(json.dumps({
            "type":      "meeting_end",
            "meetingId": MEETING_ID,
        }))

        deadline = asyncio.get_event_loop().time() + 60
        while asyncio.get_event_loop().time() < deadline:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=2.0)
                data = json.loads(msg)
                t = data.get("type", "?")
                if t == "transcript_update":
                    print(f"  [Backend] LIVE transcript: [{data.get('timestamp')}] "
                          f"{data.get('speaker')}: {data.get('text')[:80]}")
                elif t == "ai_update":
                    print(f"\n  [Backend] AI Summary:   {data.get('summary', '')[:120]}")
                    print(f"  [Backend] Decisions:    {data.get('decisions', [])}")
                    print(f"  [Backend] Action Items: {data.get('action_items', [])}")
                elif t == "status":
                    print(f"  [Backend] status: {data.get('message')}")
                    if "Done!" in data.get("message", ""):
                        break
            except asyncio.TimeoutError:
                continue
            except websockets.exceptions.ConnectionClosed:
                break

    print(f"\n{'='*60}")
    print("  Extension protocol test complete!")
    print(f"  Check REST API: GET http://localhost:8000/api/meeting/{MEETING_ID}/transcript")
    print(f"{'='*60}\n")


if __name__ == "__main__":
    asyncio.run(test())
