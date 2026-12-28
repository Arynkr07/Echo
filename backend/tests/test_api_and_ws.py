"""
Automated unit + integration test suite for Echo backend.
Uses an isolated temp DB file and mocked external services so it runs
offline without touching backend/meetings_db.json or live Supabase.

Run from backend/:
    venv\\Scripts\\python.exe -m unittest tests/test_api_and_ws.py -v
"""

import asyncio
import base64
import json
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient

import extension_ws
import services.calendar_service as calendar_service
import services.diarization_service as diarization_service
import services.meeting_service as meeting_service
import services.rag_service as rag_service
import services.vision_service as vision_service
from main import app


class FakeWS:
    def __init__(self, messages: list[str]):
        self._messages = list(messages)
        self.sent: list[dict] = []
        self.remote_address = ("127.0.0.1", 50000)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def send(self, raw: str):
        self.sent.append(json.loads(raw))


# ─── Minimal In-Memory Fake Supabase Client ───────────────────────────────────

class _FakeResult:
    def __init__(self, data):
        self.data = data


class _FakeTableQuery:
    def __init__(self, db: dict[str, list[dict]], table_name: str):
        self._db = db
        self._table = table_name
        self._op = "select"
        self._payload = None
        self._filters: list[tuple[str, str, object]] = []
        self._orders: list[tuple[str, bool]] = []

    def select(self, _cols="*"):
        self._op = "select"
        return self

    def insert(self, payload):
        self._op = "insert"
        self._payload = payload
        return self

    def upsert(self, payload, on_conflict=None):
        self._op = "upsert"
        self._payload = payload
        return self

    def update(self, payload):
        self._op = "update"
        self._payload = payload
        return self

    def delete(self):
        self._op = "delete"
        return self

    def eq(self, col, val):
        self._filters.append(("eq", col, val))
        return self

    def in_(self, col, vals):
        self._filters.append(("in", col, set(vals)))
        return self

    def order(self, col, desc=False):
        self._orders.append((col, desc))
        return self

    def _matches(self, row: dict) -> bool:
        for op, col, val in self._filters:
            if op == "eq" and row.get(col) != val:
                return False
            if op == "in" and row.get(col) not in val:
                return False
        return True

    def execute(self):
        rows = self._db.setdefault(self._table, [])

        if self._op == "select":
            matched = [dict(r) for r in rows if self._matches(r)]
            for col, desc in reversed(self._orders):
                matched.sort(key=lambda r: (r.get(col) is None, r.get(col)), reverse=desc)
            return _FakeResult(matched)

        if self._op == "insert":
            items = self._payload if isinstance(self._payload, list) else [self._payload]
            inserted = []
            for item in items:
                row = dict(item)
                if "id" not in row:
                    seq = self._db.setdefault(f"__seq_{self._table}", [0])
                    seq[0] += 1
                    row["id"] = seq[0]
                rows.append(row)
                inserted.append(dict(row))
            return _FakeResult(inserted)

        if self._op == "upsert":
            item = dict(self._payload)
            for idx, existing in enumerate(rows):
                if existing.get("id") == item.get("id"):
                    rows[idx] = {**existing, **item}
                    return _FakeResult([dict(rows[idx])])
            rows.append(item)
            return _FakeResult([dict(item)])

        if self._op == "update":
            updated = []
            for row in rows:
                if self._matches(row):
                    row.update(self._payload)
                    updated.append(dict(row))
            return _FakeResult(updated)

        if self._op == "delete":
            kept = []
            deleted = []
            for row in rows:
                if self._matches(row):
                    deleted.append(dict(row))
                else:
                    kept.append(row)
            self._db[self._table] = kept
            # Simulate ON DELETE CASCADE from meetings
            if self._table == "meetings" and deleted:
                del_ids = {d["id"] for d in deleted}
                for child in ("transcript_segments", "action_items"):
                    self._db[child] = [r for r in self._db.get(child, []) if r.get("meeting_id") not in del_ids]
            return _FakeResult(deleted)

        return _FakeResult([])


class FakeSupabaseClient:
    def __init__(self):
        self.db: dict[str, list[dict]] = {
            "meetings": [],
            "transcript_segments": [],
            "action_items": [],
        }

    def table(self, name: str):
        return _FakeTableQuery(self.db, name)


# ─── Tests ────────────────────────────────────────────────────────────────────

class EchoBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_meetings_db.json"
        self.db_patch = patch.object(meeting_service, "DB_PATH", self.db_path)
        self.sb_patch = patch.object(meeting_service, "get_supabase_client", return_value=None)
        self.db_patch.start()
        self.sb_patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.sb_patch.stop()
        self.db_patch.stop()
        self.tmpdir.cleanup()

    def test_action_item_persistence_and_per_user_metrics(self):
        meeting_service.create_meeting_with_id("m-user-a", user_id="user-a")
        meeting_service.add_transcript("m-user-a", {
            "language": "en",
            "language_probability": 1.0,
            "segments": [
                {"start": 0.0, "end": 4.0, "text": "Hi", "speaker": "Aryan"},
                {"start": 4.5, "end": 8.0, "text": "Hello", "speaker": "Riddhima"},
            ],
        })
        # While active, /summary should not invoke Gemini prematurely
        with patch("services.llm_service.analyse_meeting") as mock_analyse:
            r_active = self.client.get("/api/meeting/m-user-a/summary", headers={"x-user-id": "user-a"})
            self.assertEqual(r_active.status_code, 200)
            self.assertIsNone(r_active.json()["summary"])
            mock_analyse.assert_not_called()

        meeting_service.save_ai_results(
            "m-user-a",
            summary="Reviewed API status.",
            decisions=["Ship Friday"],
            action_items=[
                {"task": "Send API docs", "owner": "Aryan", "deadline": "Fri"},
                {"task": "Build UI", "owner": "Riddhima", "deadline": None},
            ],
            sentiment_score=90,
        )
        meeting_service.end_meeting("m-user-a", user_id="user-a")

        # Separate meeting for user-b (should not leak into user-a metrics)
        meeting_service.create_meeting_with_id("m-user-b", user_id="user-b")
        meeting_service.end_meeting("m-user-b", user_id="user-b")

        m_before = self.client.get("/api/metrics", headers={"x-user-id": "user-a"}).json()
        self.assertEqual(m_before["totalMeetings"], 1)
        self.assertEqual(m_before["totalActions"], 2)
        self.assertEqual(m_before["completedPercent"], 0)
        self.assertEqual(m_before["teamEngagementPercent"], 100)

        r_patch = self.client.patch(
            "/api/meeting/m-user-a/actions/1",
            headers={"x-user-id": "user-a"},
            json={"done": True},
        )
        self.assertEqual(r_patch.status_code, 200)
        self.assertTrue(r_patch.json()["done"])

        r_sum = self.client.get("/api/meeting/m-user-a/summary", headers={"x-user-id": "user-a"}).json()
        self.assertTrue(r_sum["actions"][0]["done"])
        self.assertFalse(r_sum["actions"][1]["done"])

        m_after = self.client.get("/api/metrics", headers={"x-user-id": "user-a"}).json()
        self.assertEqual(m_after["completedPercent"], 50)

        self.assertEqual(
            self.client.patch(
                "/api/meeting/m-user-a/actions/1",
                headers={"x-user-id": "user-b"},
                json={"done": False},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                "/api/meeting/m-user-a/question",
                headers={"x-user-id": "user-b"},
                json={"question": "What happened?"},
            ).status_code,
            404,
        )

    def test_live_chunk_transcription_and_multi_speaker_attribution(self):
        fake_whisper = MagicMock()
        fake_whisper.transcribe_webm.side_effect = [
            {
                "language": "en",
                "language_probability": 0.99,
                "segments": [
                    {"start": 0.2, "end": 2.4, "text": "Hello from Rahul.", "language": "en", "language_probability": 0.99},
                    {"start": 3.5, "end": 5.5, "text": "And Aryan replying.", "language": "en", "language_probability": 0.98},
                ],
            },
            {
                "language": "en",
                "language_probability": 0.99,
                "segments": [
                    {"start": 0.5, "end": 2.0, "text": "Second chunk line.", "language": "en", "language_probability": 0.99},
                ],
            },
        ]

        ai_payload = {
            "summary": "Rahul and Aryan synced.",
            "decisions": ["Proceed"],
            "action_items": [],
            "sentiment_score": 88,
        }

        b64_dummy = base64.b64encode(b"WEBM_FAKE_BYTES").decode("ascii")
        messages = [
            json.dumps({
                "type": "meeting_start",
                "meetingId": "echo-live-1",
                "tabUrl": "https://meet.google.com/abc-defg-hij",
                "userId": "user-live",
            }),
            json.dumps({
                "type": "speaker_update",
                "meetingId": "echo-live-1",
                "speaker": "Rahul",
                "timestamp": "2026-12-28T10:00:00+00:00",
            }),
            json.dumps({
                "type": "speaker_update",
                "meetingId": "echo-live-1",
                "speaker": "Aryan",
                "timestamp": "2026-12-28T10:00:03+00:00",
            }),
            json.dumps({
                "type": "audio_chunk",
                "meetingId": "echo-live-1",
                "timestamp": "2026-12-28T10:00:06+00:00",
                "durationSec": 6.0,
                "speaker": "Aryan",
                "audio": b64_dummy,
                "mimeType": "audio/webm",
            }),
            json.dumps({
                "type": "audio_chunk",
                "meetingId": "echo-live-1",
                "timestamp": "2026-12-28T10:00:12+00:00",
                "durationSec": 6.0,
                "speaker": "Aryan",
                "audio": b64_dummy,
                "mimeType": "audio/webm",
            }),
            json.dumps({
                "type": "meeting_end",
                "meetingId": "echo-live-1",
            }),
        ]

        ws = FakeWS(messages)

        async def run_ws():
            with patch.object(extension_ws, "get_whisper", return_value=fake_whisper), \
                 patch.object(extension_ws, "TEMP_DIR", Path(self.tmpdir.name)), \
                 patch.object(extension_ws, "analyse_meeting", return_value=ai_payload):
                await extension_ws.handle_connection(ws)

        asyncio.run(run_ws())

        # Also verify live persistence mid-call (before meeting_end arrives)
        live_statuses: list[tuple[str, int]] = []

        class SlowEndWS(FakeWS):
            async def __anext__(self):
                if len(self._messages) == 1:
                    await asyncio.sleep(0.05)
                    m_live = meeting_service.get_meeting("echo-live-2")
                    live_statuses.append((m_live["status"], len(m_live["transcript"])))
                return await super().__anext__()

        fake_whisper_2 = MagicMock()
        fake_whisper_2.transcribe_webm.return_value = {
            "language": "en",
            "language_probability": 0.99,
            "segments": [{"start": 0.1, "end": 1.8, "text": "Live words.", "language": "en", "language_probability": 0.99}],
        }
        mid_call_ws = SlowEndWS([
            json.dumps({"type": "meeting_start", "meetingId": "echo-live-2", "tabUrl": "https://meet.google.com/abc-defg-hij", "userId": "user-live"}),
            json.dumps({"type": "audio_chunk", "meetingId": "echo-live-2", "timestamp": "2026-12-28T10:00:06+00:00", "durationSec": 6.0, "speaker": "Ritika", "audio": b64_dummy, "mimeType": "audio/webm"}),
            json.dumps({"type": "meeting_end", "meetingId": "echo-live-2"}),
        ])

        async def run_mid_call_ws():
            with patch.object(extension_ws, "get_whisper", return_value=fake_whisper_2), \
                 patch.object(extension_ws, "TEMP_DIR", Path(self.tmpdir.name)), \
                 patch.object(extension_ws, "analyse_meeting", return_value=ai_payload):
                await extension_ws.handle_connection(mid_call_ws)

        asyncio.run(run_mid_call_ws())
        self.assertEqual(live_statuses, [("active", 1)])

        transcript_updates = [m for m in ws.sent if m.get("type") == "transcript_update"]
        self.assertEqual(len(transcript_updates), 3)
        self.assertEqual(transcript_updates[0]["speaker"], "Rahul")
        self.assertEqual(transcript_updates[0]["timestamp"], "00:00")
        self.assertEqual(transcript_updates[1]["speaker"], "Aryan")
        self.assertEqual(transcript_updates[2]["speaker"], "Aryan")
        self.assertEqual(transcript_updates[2]["timestamp"], "00:06")

        saved = meeting_service.get_meeting("echo-live-1", user_id="user-live")
        self.assertEqual(saved["status"], "ended")
        self.assertEqual(len(saved["transcript"]), 3)
        self.assertEqual(saved["transcript"][0]["speaker"], "Rahul")
        self.assertEqual(saved["transcript"][1]["speaker"], "Aryan")
        self.assertEqual(saved["transcript"][2]["start"], 6.5)
        self.assertEqual(saved["summary"], "Rahul and Aryan synced.")

    def test_supabase_storage_path_end_to_end(self):
        fake_sb = FakeSupabaseClient()
        with patch.object(meeting_service, "get_supabase_client", return_value=fake_sb):
            meeting_service.create_meeting_with_id("sb-1", "https://meet.google.com/aaa-bbbb-ccc", user_id="sb-user")
            meeting_service.add_transcript("sb-1", {
                "language": "en",
                "language_probability": 0.99,
                "segments": [
                    {"start": 0.0, "end": 3.0, "text": "Deploying Supabase", "speaker": "Aryan"},
                    {"start": 3.5, "end": 6.0, "text": "Looks good", "speaker": "Ritika"},
                ],
            })
            meeting_service.save_ai_results(
                "sb-1",
                summary="Moving DB to Supabase.",
                decisions=["Use pgvector"],
                action_items=[{"task": "Apply schema.sql", "owner": "Aryan", "deadline": "Today"}],
                sentiment_score=95,
            )
            meeting_service.end_meeting("sb-1", user_id="sb-user")

            # Verify REST routes read, toggle, compute metrics, and cascade delete via Supabase mode
            r_list = self.client.get("/api/meeting", headers={"x-user-id": "sb-user"})
            self.assertEqual(r_list.status_code, 200)
            self.assertEqual(len(r_list.json()), 1)
            self.assertTrue(r_list.json()[0]["has_transcript"])
            self.assertTrue(r_list.json()[0]["has_summary"])

            r_patch = self.client.patch(
                "/api/meeting/sb-1/actions/1",
                headers={"x-user-id": "sb-user"},
                json={"done": True},
            )
            self.assertEqual(r_patch.status_code, 200)
            self.assertTrue(r_patch.json()["done"])

            r_metrics = self.client.get("/api/metrics", headers={"x-user-id": "sb-user"}).json()
            self.assertEqual(r_metrics["totalMeetings"], 1)
            self.assertEqual(r_metrics["completedPercent"], 100)
            self.assertEqual(r_metrics["teamEngagementPercent"], 100)

            r_del = self.client.delete("/api/meeting/sb-1", headers={"x-user-id": "sb-user"})
            self.assertEqual(r_del.status_code, 200)
            self.assertEqual(fake_sb.db["meetings"], [])
            self.assertEqual(fake_sb.db["transcript_segments"], [])
            self.assertEqual(fake_sb.db["action_items"], [])

    def test_cross_meeting_rag_endpoint_and_tenant_isolation(self):
        meeting_service.create_meeting_with_id("rag-a", user_id="rag-user-a")
        meeting_service.add_transcript("rag-a", {
            "language": "en",
            "language_probability": 0.99,
            "segments": [
                {"start": 0.0, "end": 4.0, "text": "We migrated our Postgres database to Supabase with pgvector.", "speaker": "Aryan"},
            ],
        })
        meeting_service.create_meeting_with_id("rag-b", user_id="rag-user-b")
        meeting_service.add_transcript("rag-b", {
            "language": "en",
            "language_probability": 0.99,
            "segments": [
                {"start": 0.0, "end": 4.0, "text": "Secret budget figures for tenant B.", "speaker": "Bob"},
            ],
        })

        with patch("services.llm_service._call_gemini", return_value='{"answer": "Aryan noted the Supabase pgvector migration.", "used_indices": [1]}'):
            res = self.client.post(
                "/api/meetings/question",
                headers={"x-user-id": "rag-user-a"},
                json={"question": "What happened with Supabase pgvector?"},
            )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertIn("Supabase", body["answer"])
        self.assertEqual(len(body["sources"]), 1)
        self.assertEqual(body["sources"][0]["meeting_id"], "rag-a")

        # Tenant A must never retrieve Tenant B's meeting
        with patch("services.llm_service._call_gemini") as mock_llm:
            res_isolated = self.client.post(
                "/api/meetings/question",
                headers={"x-user-id": "rag-user-a"},
                json={"question": "budget figures tenant"},
            )
        self.assertEqual(res_isolated.status_code, 200)
        self.assertEqual(res_isolated.json()["sources"], [])
        mock_llm.assert_not_called()

        # Blank question rejected cleanly
        self.assertEqual(
            self.client.post(
                "/api/meetings/question",
                headers={"x-user-id": "rag-user-a"},
                json={"question": "  "},
            ).status_code,
            400,
        )

    def test_diarization_alignment_waveform_and_ws_refinement(self):
        # 1. Alignment reconciles DOM labels onto matching acoustic clusters
        segments = [
            {"start": 0.0, "end": 3.0, "text": "Part 1", "speaker": "Aryan"},
            {"start": 3.2, "end": 6.0, "text": "Part 2", "speaker": "unknown"},
            {"start": 6.2, "end": 9.0, "text": "Part 3", "speaker": "unknown"},
        ]
        turns = [
            {"start": 0.0, "end": 3.1, "speaker": "SPEAKER_00"},
            {"start": 3.1, "end": 6.1, "speaker": "SPEAKER_01"},
            {"start": 6.1, "end": 9.1, "speaker": "SPEAKER_00"},
        ]
        aligned = diarization_service.align_speakers(segments, turns)
        self.assertEqual([s["speaker"] for s in aligned], ["Aryan", "Speaker 1", "Aryan"])

        # Pure unknown fallback maps clusters to Speaker 1, Speaker 2
        unknown_only = [{**s, "speaker": "unknown"} for s in segments]
        aligned_unknown = diarization_service.align_speakers(unknown_only, turns)
        self.assertEqual([s["speaker"] for s in aligned_unknown], ["Speaker 1", "Speaker 2", "Speaker 1"])

        # 2. Waveform loader reads 16kHz PCM WAV without torchcodec
        wav_file = Path(self.tmpdir.name) / "sample.wav"
        with wave.open(str(wav_file), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(struct.pack("<" + "h" * 16000, *([100] * 16000)))
        loaded = diarization_service._load_wav_as_waveform(str(wav_file))
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["sample_rate"], 16000)
        self.assertEqual(tuple(loaded["waveform"].shape), (1, 16000))

        # 3. WS post-call refinement runs when diarization_service is configured and cleans session WAV
        fake_whisper = MagicMock()
        fake_whisper.transcribe_webm.return_value = {
            "language": "en",
            "language_probability": 0.99,
            "duration": 6.0,
            "segments": [
                {"start": 0.0, "end": 2.5, "text": "Hello team.", "language": "en", "language_probability": 0.99},
                {"start": 3.0, "end": 5.5, "text": "Hi Aryan!", "language": "en", "language_probability": 0.99},
            ],
        }
        ai_payload = {
            "summary": "Brief greeting.",
            "decisions": [],
            "action_items": [],
            "sentiment_score": 80,
        }
        b64_dummy = base64.b64encode(b"FAKE_WEBM").decode("ascii")
        ws = FakeWS([
            json.dumps({"type": "meeting_start", "meetingId": "echo-diar-1", "tabUrl": "https://meet.google.com/aaa-bbbb-ccc", "userId": "u-diar"}),
            json.dumps({"type": "audio_chunk", "meetingId": "echo-diar-1", "timestamp": "2026-12-28T10:00:06+00:00", "durationSec": 6.0, "speaker": "unknown", "audio": b64_dummy, "mimeType": "audio/webm"}),
            json.dumps({"type": "meeting_end", "meetingId": "echo-diar-1"}),
        ])

        async def run_diar_ws():
            with patch.object(extension_ws, "get_whisper", return_value=fake_whisper), \
                 patch.object(extension_ws, "TEMP_DIR", Path(self.tmpdir.name)), \
                 patch.object(extension_ws, "analyse_meeting", return_value=ai_payload), \
                 patch.object(diarization_service, "is_configured", return_value=True), \
                 patch.object(diarization_service, "diarize_audio", return_value=[
                     {"start": 0.0, "end": 2.8, "speaker": "SPEAKER_00"},
                     {"start": 2.9, "end": 5.8, "speaker": "SPEAKER_01"},
                 ]):
                await extension_ws.handle_connection(ws)

        asyncio.run(run_diar_ws())
        saved = meeting_service.get_meeting("echo-diar-1", user_id="u-diar")
        self.assertEqual([s["speaker"] for s in saved["transcript"]], ["Speaker 1", "Speaker 2"])
        self.assertFalse((Path(self.tmpdir.name) / "echo-diar-1_session.wav").exists())

    def test_calendar_oauth_matching_and_action_export(self):
        tok_path = Path(self.tmpdir.name) / "tokens.json"
        with patch.object(calendar_service, "TOKENS_FALLBACK_PATH", tok_path), \
             patch.dict("os.environ", {"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "sec"}, clear=False):
            # Disconnected initially
            st = self.client.get("/api/calendar/status", headers={"x-user-id": "cal-user"}).json()
            self.assertTrue(st["oauth_configured"])
            self.assertFalse(st["connected"])

            # OAuth state + token exchange
            auth_res = self.client.get("/api/calendar/auth-url", headers={"x-user-id": "cal-user"})
            self.assertEqual(auth_res.status_code, 200)
            auth_url = auth_res.json()["auth_url"]
            state = auth_url.split("state=")[1].split("&")[0]

            fake_tok_resp = MagicMock()
            fake_tok_resp.json.return_value = {
                "access_token": "ya29.fake",
                "refresh_token": "1//fake-refresh",
                "expires_in": 3600,
            }
            fake_tok_resp.raise_for_status = MagicMock()
            with patch("httpx.post", return_value=fake_tok_resp):
                uid = calendar_service.exchange_code("auth-code", state)
            self.assertEqual(uid, "cal-user")
            self.assertTrue(calendar_service.is_connected("cal-user"))

            # Meet room code matching + attendee extraction
            sample_events = [{
                "id": "ev-1",
                "title": "Capstone Architecture Review",
                "start": "2026-12-28T10:00:00+00:00",
                "end": "2026-12-28T11:00:00+00:00",
                "meet_url": "https://meet.google.com/abc-defg-hij",
                "attendees": ["Aryan Kumar", "Riddhima Sinha"],
            }]
            with patch.object(calendar_service, "get_upcoming_events", return_value=sample_events):
                matched = calendar_service.match_meeting_metadata(
                    "cal-user",
                    tab_url="https://meet.google.com/abc-defg-hij?authuser=0",
                    started_at_iso="2026-12-28T10:05:00+00:00",
                )
            self.assertEqual(matched["title"], "Capstone Architecture Review")
            self.assertEqual(matched["attendees"], ["Aryan Kumar", "Riddhima Sinha"])

            # Deadline parsing & push action item endpoint
            self.assertEqual(str(calendar_service.parse_deadline_date("2026-12-30")), "2026-12-30")

            # meetings_only filters out all-day non-meeting events (e.g. birthdays) and past events
            fake_list_gcal = MagicMock()
            fake_list_gcal.events.return_value.list.return_value.execute.return_value = {
                "items": [
                    {"id": "bday", "summary": "Happy birthday!", "start": {"date": "2027-07-31"}, "end": {"date": "2027-08-01"}},
                    {"id": "past", "summary": "Yesterday Sync", "start": {"dateTime": "2020-01-01T10:00:00Z"}, "end": {"dateTime": "2020-01-01T11:00:00Z"}},
                    {"id": "soon", "summary": "Sprint Planning", "start": {"dateTime": "2099-01-01T10:00:00Z"}, "end": {"dateTime": "2099-01-01T11:00:00Z"}, "hangoutLink": "https://meet.google.com/abc-defg-hij"},
                ]
            }
            with patch.object(calendar_service, "_get_service", return_value=fake_list_gcal):
                up_res = self.client.get("/api/calendar/upcoming", headers={"x-user-id": "cal-user"}).json()
            self.assertEqual([ev["id"] for ev in up_res["events"]], ["soon"])
            meeting_service.create_meeting_with_id("cal-m1", user_id="cal-user")
            meeting_service.update_meeting_metadata("cal-m1", title="Capstone Architecture Review")
            meeting_service.save_ai_results(
                "cal-m1",
                summary="Done.",
                decisions=[],
                action_items=[{"task": "Submit report", "owner": "Aryan", "deadline": "2026-12-30"}],
            )

            fake_gcal = MagicMock()
            fake_gcal.events.return_value.insert.return_value.execute.return_value = {
                "id": "gcal-ev-99",
                "htmlLink": "https://calendar.google.com/event?eid=99",
            }
            with patch.object(calendar_service, "_get_service", return_value=fake_gcal):
                r_push = self.client.post(
                    "/api/meeting/cal-m1/actions/1/calendar",
                    headers={"x-user-id": "cal-user"},
                )
            self.assertEqual(r_push.status_code, 200)
            self.assertEqual(r_push.json()["event_id"], "gcal-ev-99")

            # Disconnect cleans up tokens
            r_disc = self.client.post("/api/calendar/disconnect", headers={"x-user-id": "cal-user"})
            self.assertFalse(r_disc.json()["connected"])
            self.assertFalse(calendar_service.is_connected("cal-user"))

    def test_multimodal_screen_ocr_dedup_ws_and_rag(self):
        # 1. Deduplication skips near-identical consecutive slides
        existing = [{"timestamp": "00:05", "title": "System Architecture", "extracted_text": "Client MV3 -> FastAPI -> Supabase pgvector"}]
        self.assertTrue(vision_service.is_duplicate_note(existing, "client mv3 -> fastapi -> supabase pgvector"))
        self.assertFalse(vision_service.is_duplicate_note(existing, "Pricing Table: Free $0 / Pro $29 per seat"))

        # 2. Screen frames arriving over WebSocket extract OCR via Vision, store in DB, and feed RAG + summary
        img_b64 = base64.b64encode(b"FAKE_JPEG_FRAME").decode("ascii")
        now_ts = extension_ws.time.time()
        from datetime import datetime, timezone
        t1 = datetime.fromtimestamp(now_ts + 10, tz=timezone.utc).isoformat()
        t2 = datetime.fromtimestamp(now_ts + 28, tz=timezone.utc).isoformat()
        ws = FakeWS([
            json.dumps({"type": "meeting_start", "meetingId": "echo-ocr-1", "tabUrl": "https://meet.google.com/abc-defg-hij", "userId": "u-ocr"}),
            json.dumps({"type": "screen_frame", "meetingId": "echo-ocr-1", "timestamp": t1, "image": img_b64, "mimeType": "image/jpeg"}),
            json.dumps({"type": "screen_frame", "meetingId": "echo-ocr-1", "timestamp": t2, "image": img_b64, "mimeType": "image/jpeg"}),
            json.dumps({"type": "meeting_end", "meetingId": "echo-ocr-1"}),
        ])

        ai_payload = {
            "summary": "Reviewed deployment architecture slide.",
            "decisions": ["Use Railway + Supabase"],
            "action_items": [],
            "sentiment_score": 90,
        }

        async def run_ocr_ws():
            with patch.object(extension_ws, "TEMP_DIR", Path(self.tmpdir.name)), \
                 patch.object(vision_service, "extract_screen_context", return_value={
                     "title": "Deployment Architecture",
                     "extracted_text": "Next.js 16 on Vercel, FastAPI on Railway, Postgres on Supabase",
                 }), \
                 patch.object(extension_ws, "analyse_meeting", return_value=ai_payload):
                await extension_ws.handle_connection(ws)

        asyncio.run(run_ocr_ws())

        # Second identical frame should have been deduplicated -> only 1 screen_note stored
        saved = meeting_service.get_meeting("echo-ocr-1", user_id="u-ocr")
        self.assertEqual(len(saved["screen_notes"]), 1)
        self.assertEqual(saved["screen_notes"][0]["title"], "Deployment Architecture")
        screen_updates = [m for m in ws.sent if m.get("type") == "screen_update"]
        self.assertEqual(len(screen_updates), 1)

        # Exposed on REST API and searchable via cross-meeting RAG
        r_get = self.client.get("/api/meeting/echo-ocr-1", headers={"x-user-id": "u-ocr"})
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(len(r_get.json()["screen_notes"]), 1)

        with patch("services.llm_service._call_gemini", return_value='{"answer": "FastAPI deploys on Railway per the slide.", "used_indices": [1]}'):
            r_rag = self.client.post(
                "/api/meetings/question",
                headers={"x-user-id": "u-ocr"},
                json={"question": "Where are Vercel FastAPI Railway Postgres deployed?"},
            )
        self.assertEqual(r_rag.status_code, 200)
        self.assertEqual(r_rag.json()["sources"][0]["meeting_id"], "echo-ocr-1")
        self.assertEqual(r_rag.json()["sources"][0]["speaker"], "Screen Share")


if __name__ == "__main__":
    unittest.main()
