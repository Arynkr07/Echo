"""
test_transcription.py
──────────────────────
Quick sanity check — loads Whisper and transcribes processing/meeting.wav.

Run from the backend/ directory:
    python tests/test_transcription.py

If meeting.wav doesn't exist yet:
    cd ../processing
    python generate_test_audio.py --speech
"""

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

AUDIO_FILE = BACKEND_DIR.parent / "processing" / "meeting.wav"

if not AUDIO_FILE.exists():
    print(f"[ERROR] Audio file not found: {AUDIO_FILE}")
    print("  Fix:  cd processing && python generate_test_audio.py --speech")
    sys.exit(1)

print(f"[test] Using audio file: {AUDIO_FILE}\n")

from services.transcription import TranscriptionService

service = TranscriptionService()
result  = service.transcribe(str(AUDIO_FILE))

print(f"\n{'-'*60}")
print(f"  Language : {result['language']}  "
      f"(confidence: {result['language_probability']:.0%})")
print(f"{'-'*60}")

if not result["segments"]:
    print("  (no speech detected -- try --speech flag when generating test audio)")
else:
    for seg in result["segments"]:
        print(f"  [{seg['start']:6.2f}s -> {seg['end']:6.2f}s]  {seg['text']}")

print(f"{'-'*60}\n")
print("[test] Whisper transcription is working!")
