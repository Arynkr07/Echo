"""
extension_ws.py
────────────────
WebSocket server on port 3001 that speaks the Chrome Extension protocol:
  { "type": "meeting_start",  "meetingId": "echo-xxx", "tabUrl": "...", "userId": "..." }
  { "type": "audio_chunk",    "meetingId": "...", "audio": "<base64>", "mimeType": "audio/webm", "durationSec": 6.0, "speaker": "Aryan", "timestamp": "..." }
  { "type": "speaker_update", "meetingId": "...", "speaker": "Aryan", "timestamp": "..." }
  { "type": "meeting_end",    "meetingId": "..." }

Backend sends back in real time as each chunk finishes:
  { "type": "status",            "message": "..." }
  { "type": "transcript_update", "meetingId": "...", "speaker": "...", "text": "...", "timestamp": "00:12" }
  { "type": "ai_update",         "meetingId": "...", "summary": "...", "decisions": [...], "action_items": [...] }

Run alongside main.py:
  python extension_ws.py
"""

import asyncio
import base64
import json
import time
import wave
from pathlib import Path
from datetime import datetime

import websockets

import services.calendar_service as calendar_service
import services.diarization_service as diarization_service
import services.meeting_service as meeting_service
import services.rag_service as rag_service
import services.vision_service as vision_service
from services.transcription import TranscriptionService
from services.llm_service import analyse_meeting

# ── Config ────────────────────────────────────────────────────────────────────
PORT = 3001
TEMP_DIR = Path(__file__).parent / "temp_audio"
TEMP_DIR.mkdir(exist_ok=True)
DEFAULT_CHUNK_SEC = 6.0

# ── Shared Whisper instance ───────────────────────────────────────────────────
_transcription_service = None


def get_whisper():
    global _transcription_service
    if _transcription_service is None:
        _transcription_service = TranscriptionService()
    return _transcription_service


def _parse_iso_ts(ts_str: str | None) -> float:
    """Convert an ISO-8601 string into epoch seconds, falling back to current wall clock."""
    if not ts_str:
        return time.time()
    try:
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        return time.time()


def _resolve_speaker(speaker_timeline: list[tuple[float, str]], seg_utc: float, fallback: str) -> str:
    """
    Pick the most recent speaker active around `seg_utc` from DOM speaker updates.
    Allows a 0.5s tolerance because DOM polling happens at 1s intervals.
    """
    for ev_ts, spk in reversed(speaker_timeline):
        if ev_ts <= seg_utc + 0.5 and spk and spk.lower() != "unknown":
            return spk
    if fallback and fallback.lower() != "unknown":
        return fallback
    return "unknown"


# ── Per-connection state ──────────────────────────────────────────────────────
class Session:
    def __init__(self, ws):
        self.ws               = ws
        self.meeting_id       = None
        self.user_id          = "anonymous"
        self.current_speaker  = "unknown"
        self.speaker_timeline: list[tuple[float, str]] = []
        self.time_offset      = 0.0
        self.chunk_index      = 0
        self.chunk_queue: asyncio.Queue | None = None
        self.worker_task: asyncio.Task | None  = None
        self.wav_path: Path | None             = None
        self.wav_writer: wave.Wave_write | None = None
        self.calendar_attendees: list[str]     = []
        self.started_at_ts: float              = time.time()
        self.screen_tasks: list[asyncio.Task]  = []
        self.screen_lock: asyncio.Lock         = asyncio.Lock()
        self.finalized        = False

    async def send(self, data: dict):
        try:
            await self.ws.send(json.dumps(data))
        except Exception:
            pass


# ── Live chunk transcription worker ───────────────────────────────────────────
async def _process_single_chunk(session: Session, item: dict):
    meeting_id    = item["meeting_id"]
    chunk_idx     = item["chunk_idx"]
    audio_bytes   = item["audio_bytes"]
    duration_sec  = item["duration_sec"]
    chunk_end_utc = item["chunk_end_utc"]
    fallback_spk  = item["fallback_speaker"]

    chunk_path = TEMP_DIR / f"{meeting_id}_chunk{chunk_idx}.webm"
    loop = asyncio.get_event_loop()
    whisper = get_whisper()

    try:
        chunk_path.write_bytes(audio_bytes)
        if session.wav_writer is not None:
            result = await loop.run_in_executor(None, whisper.transcribe_webm, str(chunk_path), session.wav_writer)
        else:
            result = await loop.run_in_executor(None, whisper.transcribe_webm, str(chunk_path))
        segs = result.get("segments", [])
        print(f"[Ext-WS] Live chunk #{chunk_idx + 1} for {meeting_id}: {len(segs)} segments")

        effective_dur = float(result.get("duration") or duration_sec or DEFAULT_CHUNK_SEC)
        chunk_start_utc = chunk_end_utc - effective_dur
        chunk_segments: list[dict] = []

        for seg in segs:
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            seg_mid_utc = chunk_start_utc + (seg["start"] + seg["end"]) / 2.0
            seg_speaker = _resolve_speaker(session.speaker_timeline, seg_mid_utc, fallback_spk)
            chunk_segments.append({
                "start":                round(session.time_offset + seg["start"], 2),
                "end":                  round(session.time_offset + seg["end"], 2),
                "text":                 text,
                "speaker":              seg_speaker,
                "language":             seg.get("language", "en"),
                "language_probability": seg.get("language_probability", 1.0),
            })

        # Advance running clock using exact decoded WAV duration when available
        if effective_dur > 0:
            session.time_offset += effective_dur
        elif chunk_segments:
            session.time_offset = chunk_segments[-1]["end"]
        else:
            session.time_offset += DEFAULT_CHUNK_SEC

        if chunk_segments:
            merged_chunk = {
                "language":             result.get("language", "en"),
                "language_probability": result.get("language_probability", 1.0),
                "segments":             chunk_segments,
            }
            meeting_service.add_transcript(meeting_id, merged_chunk, speaker=fallback_spk)

            for seg in chunk_segments:
                mins = int(seg["start"] // 60)
                secs = int(seg["start"] % 60)
                await session.send({
                    "type":      "transcript_update",
                    "meetingId": meeting_id,
                    "speaker":   seg["speaker"],
                    "text":      seg["text"],
                    "timestamp": f"{mins:02d}:{secs:02d}",
                    "language":  seg.get("language", "en"),
                })

    except Exception as e:
        print(f"[Ext-WS] Live chunk #{chunk_idx + 1} error: {e}")
        session.time_offset += duration_sec if duration_sec > 0 else DEFAULT_CHUNK_SEC
    finally:
        if chunk_path.exists():
            chunk_path.unlink()


async def _chunk_worker(session: Session):
    """Consume incoming audio chunks strictly in FIFO order."""
    while True:
        item = await session.chunk_queue.get()
        try:
            if item is None:
                break
            await _process_single_chunk(session, item)
        finally:
            session.chunk_queue.task_done()


async def _finalize_meeting(session: Session):
    """Flush remaining queued chunks, run Gemini analysis, and mark meeting ended."""
    if not session.meeting_id or session.finalized:
        return

    session.finalized = True
    meeting_id = session.meeting_id

    if session.chunk_queue is not None and session.worker_task is not None:
        await session.send({"type": "status", "message": "Finishing transcription..."})
        await session.chunk_queue.put(None)
        await session.worker_task
        session.worker_task = None
        session.chunk_queue = None

    if session.screen_tasks:
        await asyncio.gather(*session.screen_tasks, return_exceptions=True)
        session.screen_tasks = []

    if session.wav_writer is not None:
        try:
            session.wav_writer.close()
        except Exception:
            pass
        session.wav_writer = None

    transcript = meeting_service.get_transcript(meeting_id) or []
    screen_notes = (meeting_service.get_meeting(meeting_id) or {}).get("screen_notes") or []
    print(f"[Ext-WS] Finalized transcription for {meeting_id}: {len(transcript)} segments, {len(screen_notes)} screen notes")

    loop = asyncio.get_event_loop()
    try:
        if transcript and session.wav_path and session.wav_path.exists() and diarization_service.is_configured():
            await session.send({"type": "status", "message": "Refining speaker labels..."})
            try:
                turns = await loop.run_in_executor(None, diarization_service.diarize_audio, str(session.wav_path))
                if turns:
                    refined = diarization_service.align_speakers(transcript, turns)
                    meeting_service.replace_transcript(meeting_id, refined)
                    transcript = refined
                    print(f"[Ext-WS] Diarization refined {len(refined)} segments ({len(turns)} turns)")
            except Exception as e:
                print(f"[Ext-WS] Diarization skipped due to error: {e}")

        if transcript or screen_notes:
            await session.send({"type": "status", "message": "Running AI analysis..."})
            ai_summary = None
            ai_decisions = []
            try:
                ai_result = await loop.run_in_executor(
                    None,
                    analyse_meeting,
                    transcript,
                    session.calendar_attendees or None,
                    screen_notes or None,
                )
                ai_summary = ai_result["summary"]
                ai_decisions = ai_result["decisions"]
                meeting_service.save_ai_results(
                    meeting_id,
                    ai_summary,
                    ai_decisions,
                    ai_result["action_items"],
                    ai_result.get("sentiment_score", 50),
                )
                await session.send({
                    "type":         "ai_update",
                    "meetingId":    meeting_id,
                    "summary":      ai_summary,
                    "decisions":    ai_decisions,
                    "action_items": ai_result["action_items"],
                })
                print(f"[Ext-WS] AI analysis done for {meeting_id}")
            except Exception as e:
                print(f"[Ext-WS] AI analysis error: {e}")

            try:
                await loop.run_in_executor(
                    None,
                    rag_service.index_meeting,
                    meeting_id,
                    session.user_id,
                    transcript,
                    ai_summary,
                    ai_decisions,
                    screen_notes,
                )
            except Exception as e:
                print(f"[Ext-WS] RAG indexing error: {e}")
    finally:
        if session.wav_path and session.wav_path.exists():
            try:
                session.wav_path.unlink()
            except Exception:
                pass
        session.wav_path = None

    # Mark meeting ended only after transcript + AI summary are persisted
    meeting_service.end_meeting(meeting_id)

    await session.send({
        "type":    "status",
        "message": f"Done! {len(transcript)} segments transcribed.",
    })


# ── Main handler ──────────────────────────────────────────────────────────────
async def handle_connection(ws):
    session = Session(ws)
    print(f"[Ext-WS] Extension connected from {ws.remote_address}")

    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                print("[Ext-WS] Non-JSON message, ignoring.")
                continue

            msg_type = msg.get("type")
            print(f"[Ext-WS] Received: {msg_type}")

            # ── meeting_start ─────────────────────────────────────────────────
            if msg_type == "meeting_start":
                if session.meeting_id and not session.finalized:
                    await _finalize_meeting(session)

                meeting_id = msg.get("meetingId")
                tab_url    = msg.get("tabUrl", "")
                user_id    = msg.get("userId", "anonymous")

                session.meeting_id         = meeting_id
                session.user_id            = user_id or "anonymous"
                session.current_speaker    = "unknown"
                session.calendar_attendees = []
                session.speaker_timeline   = []
                session.time_offset      = 0.0
                session.chunk_index      = 0
                session.started_at_ts    = time.time()
                session.screen_tasks     = []
                session.finalized        = False
                session.chunk_queue      = asyncio.Queue()
                session.worker_task      = asyncio.create_task(_chunk_worker(session))
                if diarization_service.is_configured():
                    session.wav_path = TEMP_DIR / f"{meeting_id}_session.wav"
                    session.wav_writer = wave.open(str(session.wav_path), "wb")
                    session.wav_writer.setnchannels(1)
                    session.wav_writer.setsampwidth(2)
                    session.wav_writer.setframerate(16000)

                meeting_service.create_meeting_with_id(meeting_id, tab_url, user_id=user_id)
                print(f"[Ext-WS] Meeting started: {meeting_id} for user: {user_id} | {tab_url}")

                # Best-effort Calendar lookup for real title + attendee roster
                if calendar_service.is_connected(session.user_id):
                    try:
                        loop = asyncio.get_event_loop()
                        cal_meta = await loop.run_in_executor(
                            None,
                            calendar_service.match_meeting_metadata,
                            session.user_id,
                            tab_url,
                        )
                        if cal_meta:
                            session.calendar_attendees = cal_meta.get("attendees") or []
                            if cal_meta.get("title"):
                                meeting_service.update_meeting_metadata(meeting_id, title=cal_meta["title"])
                    except Exception as e:
                        print(f"[Ext-WS] Calendar lookup warning: {e}")

                await session.send({
                    "type":    "status",
                    "message": f"Echo connected. Meeting ID: {meeting_id}"
                })

            # ── speaker_update ────────────────────────────────────────────────
            elif msg_type == "speaker_update":
                speaker   = (msg.get("speaker") or "unknown").strip() or "unknown"
                timestamp = msg.get("timestamp", "")
                ev_ts     = _parse_iso_ts(timestamp)
                session.current_speaker = speaker
                session.speaker_timeline.append((ev_ts, speaker))
                print(f"[Ext-WS] Speaker -> {speaker} @ {timestamp}")

            # ── audio_chunk ───────────────────────────────────────────────────
            elif msg_type == "audio_chunk":
                b64_audio = msg.get("audio", "")
                if not b64_audio or not session.meeting_id or session.finalized:
                    continue

                try:
                    audio_bytes = base64.b64decode(b64_audio)
                except Exception as e:
                    print(f"[Ext-WS] Base64 decode error: {e}")
                    continue

                duration_sec  = float(msg.get("durationSec") or DEFAULT_CHUNK_SEC)
                chunk_end_utc = _parse_iso_ts(msg.get("timestamp"))
                chunk_speaker = (msg.get("speaker") or session.current_speaker or "unknown").strip()

                if session.chunk_queue is None:
                    session.chunk_queue = asyncio.Queue()
                    session.worker_task = asyncio.create_task(_chunk_worker(session))

                chunk_idx = session.chunk_index
                session.chunk_index += 1

                await session.chunk_queue.put({
                    "meeting_id":       session.meeting_id,
                    "chunk_idx":        chunk_idx,
                    "audio_bytes":      audio_bytes,
                    "duration_sec":     duration_sec,
                    "chunk_end_utc":    chunk_end_utc,
                    "fallback_speaker": chunk_speaker,
                })

                print(f"[Ext-WS] Queued chunk #{chunk_idx + 1}: {len(audio_bytes)} bytes "
                      f"({duration_sec}s, speaker={chunk_speaker}) for {session.meeting_id}")

                await session.send({
                    "type":    "status",
                    "message": f"Transcribing chunk #{chunk_idx + 1}..."
                })

            # ── screen_frame ──────────────────────────────────────────────────
            elif msg_type == "screen_frame":
                b64_img = msg.get("image", "")
                mime_type = msg.get("mimeType", "image/jpeg")
                if not b64_img or not session.meeting_id or session.finalized:
                    continue
                try:
                    img_bytes = base64.b64decode(b64_img)
                except Exception as e:
                    print(f"[Ext-WS] Screen image decode error: {e}")
                    continue

                frame_ts = _parse_iso_ts(msg.get("timestamp"))
                offset_sec = max(0.0, round(frame_ts - session.started_at_ts, 2))
                target_mid = session.meeting_id

                async def _run_ocr(
                    data: bytes = img_bytes,
                    mtype: str = mime_type,
                    t_sec: float = offset_sec,
                    mid: str = target_mid,
                ):
                    async with session.screen_lock:
                        loop = asyncio.get_event_loop()
                        extracted = await loop.run_in_executor(
                            None, vision_service.extract_screen_context, data, mtype
                        )
                        if not extracted:
                            return
                        current = meeting_service.get_meeting(mid) or {}
                        existing = current.get("screen_notes") or []
                        if vision_service.is_duplicate_note(existing, extracted["extracted_text"]):
                            return

                        mins = int(t_sec // 60)
                        secs = int(t_sec % 60)
                        note = {
                            "timestamp":      f"{mins:02d}:{secs:02d}",
                            "time_sec":       t_sec,
                            "title":          extracted["title"],
                            "extracted_text": extracted["extracted_text"],
                        }
                        meeting_service.add_screen_note(mid, note)
                        print(f"[Ext-WS] Screen OCR saved ({note['timestamp']}): {note['title']}")
                        await session.send({"type": "screen_update", "meetingId": mid, **note})

                session.screen_tasks.append(asyncio.create_task(_run_ocr()))

            # ── meeting_end ───────────────────────────────────────────────────
            elif msg_type == "meeting_end":
                meeting_id = msg.get("meetingId") or session.meeting_id
                print(f"[Ext-WS] Meeting ended: {meeting_id}")
                await _finalize_meeting(session)

    except websockets.exceptions.ConnectionClosed:
        print("[Ext-WS] Extension disconnected")
    except Exception as e:
        print(f"[Ext-WS] Error: {type(e).__name__}: {e}")
    finally:
        if session.meeting_id and not session.finalized:
            print("[Ext-WS] Connection closed mid-session — finalizing remaining audio...")
            await _finalize_meeting(session)


# ── Entry point ───────────────────────────────────────────────────────────────
async def main():
    print(f"[Ext-WS] Starting extension WebSocket server on ws://localhost:{PORT}")
    print("[Ext-WS] Chrome extension connects here.")

    async with websockets.serve(handle_connection, "localhost", PORT):
        await asyncio.Future()   # run forever


if __name__ == "__main__":
    asyncio.run(main())
