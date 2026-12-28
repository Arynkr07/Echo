"""
services/meeting_service.py
────────────────────────────
Meeting persistence layer backed by Supabase PostgreSQL when SUPABASE_URL and
SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_KEY) are configured, with automatic
fallback to local backend/meetings_db.json when unconfigured.

Each meeting entry exposes:
{
    "id":              str,
    "user_id":         str,
    "status":          "active" | "ended",
    "started_at":      ISO-8601 string,
    "ended_at":        ISO-8601 string | None,
    "tab_url":         str,
    "title":           str | None,
    "transcript":      [ { start, end, text, speaker, language, language_probability } ],
    "summary":         str | None,
    "decisions":       [ str ],
    "action_items":    [ { task, owner, deadline, done } ],
    "sentiment_score": int | None,
}
"""

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

from config import SUPABASE_KEY, SUPABASE_URL

DB_PATH = Path(__file__).parent.parent / "meetings_db.json"
FAILED_SUMMARY_SENTINEL = "Analysis failed — see server logs."

_supabase_client = None


def get_supabase_client():
    """Return a cached Supabase client when credentials are configured, else None."""
    global _supabase_client
    if _supabase_client is not None:
        return _supabase_client

    url = (os.getenv("SUPABASE_URL") or SUPABASE_URL or "").strip()
    key = (
        os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        or os.getenv("SUPABASE_KEY")
        or SUPABASE_KEY
        or ""
    ).strip()
    if not url or not key:
        return None

    from supabase import create_client
    _supabase_client = create_client(url, key)
    return _supabase_client


# ─── Shared Helpers ───────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_authorized(meeting_user: str | None, user_id: str | None) -> bool:
    m_user = meeting_user or "anonymous"
    if user_id and user_id != "anonymous" and m_user != "anonymous" and m_user != user_id:
        return False
    return True


def _normalize_action_items(action_items: list | None) -> list[dict]:
    return [
        {
            "task":     item.get("task", ""),
            "owner":    item.get("owner", ""),
            "deadline": item.get("deadline"),
            "done":     bool(item.get("done", False)),
        }
        for item in (action_items or [])
    ]


def _row_to_segment(row: dict) -> dict:
    return {
        "meeting_id":           row.get("meeting_id"),
        "speaker":              row.get("speaker", "unknown"),
        "start":                row.get("start_sec", row.get("start", 0)),
        "end":                  row.get("end_sec", row.get("end", 0)),
        "text":                 row.get("text", ""),
        "language":             row.get("language"),
        "language_probability": row.get("language_probability"),
    }


def _row_to_action(row: dict) -> dict:
    return {
        "task":     row.get("task", ""),
        "owner":    row.get("owner", ""),
        "deadline": row.get("deadline"),
        "done":     bool(row.get("done", False)),
    }


def _assemble_meeting(row: dict, segments: list[dict], actions: list[dict]) -> dict:
    return {
        "id":              row["id"],
        "user_id":         row.get("user_id", "anonymous"),
        "status":          row.get("status", "active"),
        "started_at":      row.get("started_at"),
        "ended_at":        row.get("ended_at"),
        "tab_url":         row.get("tab_url", ""),
        "title":           row.get("title"),
        "transcript":      segments,
        "summary":         row.get("summary"),
        "decisions":       row.get("decisions") or [],
        "screen_notes":    row.get("screen_notes") or [],
        "action_items":    actions,
        "sentiment_score": row.get("sentiment_score"),
    }


def _load_db() -> dict:
    if DB_PATH.exists():
        try:
            with open(DB_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _save_db(meetings: dict):
    with open(DB_PATH, "w", encoding="utf-8") as f:
        json.dump(meetings, f, indent=2)


# ─────────────────────────────────────────────────────────────────────────────
# CRUD
# ─────────────────────────────────────────────────────────────────────────────

def create_meeting(user_id: str = "anonymous") -> dict:
    meeting_id = str(uuid.uuid4())
    return create_meeting_with_id(meeting_id, tab_url="", user_id=user_id or "anonymous")


def create_meeting_with_id(meeting_id: str, tab_url: str = "", user_id: str = "anonymous") -> dict:
    """Create a meeting entry (used by REST /start and WebSocket meeting_start)."""
    uid = user_id or "anonymous"
    now = _now_iso()
    client = get_supabase_client()

    if client is not None:
        row = {
            "id":           meeting_id,
            "user_id":      uid,
            "status":       "active",
            "started_at":   now,
            "ended_at":     None,
            "tab_url":      tab_url,
            "summary":      None,
            "decisions":    [],
            "screen_notes": [],
        }
        client.table("meetings").upsert(row, on_conflict="id").execute()
        print(f"[MeetingService] Created meeting in Supabase: {meeting_id} for user: {uid}")
        return _assemble_meeting(row, [], [])

    _meetings = _load_db()
    _meetings[meeting_id] = {
        "id":           meeting_id,
        "user_id":      uid,
        "status":       "active",
        "started_at":   now,
        "ended_at":     None,
        "tab_url":      tab_url,
        "title":        None,
        "transcript":   [],
        "summary":      None,
        "decisions":    [],
        "screen_notes": [],
        "action_items": [],
    }
    _save_db(_meetings)
    print(f"[MeetingService] Created meeting: {meeting_id} for user: {uid}")
    return _meetings[meeting_id]


def get_meeting(meeting_id: str, user_id: str = None) -> dict | None:
    client = get_supabase_client()

    if client is not None:
        res = client.table("meetings").select("*").eq("id", meeting_id).execute()
        rows = res.data or []
        if not rows:
            return None
        row = rows[0]
        if not _is_authorized(row.get("user_id"), user_id):
            return None

        seg_res = (
            client.table("transcript_segments")
            .select("*")
            .eq("meeting_id", meeting_id)
            .order("start_sec")
            .order("id")
            .execute()
        )
        act_res = (
            client.table("action_items")
            .select("*")
            .eq("meeting_id", meeting_id)
            .order("position")
            .execute()
        )
        segments = [_row_to_segment(s) for s in (seg_res.data or [])]
        actions = [_row_to_action(a) for a in (act_res.data or [])]
        return _assemble_meeting(row, segments, actions)

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting or not _is_authorized(meeting.get("user_id"), user_id):
        return None
    return meeting


def delete_meeting(meeting_id: str, user_id: str = None) -> bool:
    client = get_supabase_client()

    if client is not None:
        res = client.table("meetings").select("id, user_id").eq("id", meeting_id).execute()
        rows = res.data or []
        if not rows or not _is_authorized(rows[0].get("user_id"), user_id):
            return False
        client.table("meetings").delete().eq("id", meeting_id).execute()
        print(f"[MeetingService] Deleted meeting from Supabase: {meeting_id}")
        return True

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting or not _is_authorized(meeting.get("user_id"), user_id):
        return False
    del _meetings[meeting_id]
    _save_db(_meetings)
    print(f"[MeetingService] Deleted meeting: {meeting_id}")
    return True


def end_meeting(meeting_id: str, user_id: str = None) -> dict | None:
    now = _now_iso()
    client = get_supabase_client()

    if client is not None:
        res = client.table("meetings").select("id, user_id").eq("id", meeting_id).execute()
        rows = res.data or []
        if not rows or not _is_authorized(rows[0].get("user_id"), user_id):
            return None
        client.table("meetings").update({"status": "ended", "ended_at": now}).eq("id", meeting_id).execute()
        print(f"[MeetingService] Ended meeting in Supabase: {meeting_id}")
        return get_meeting(meeting_id, user_id=user_id)

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting or not _is_authorized(meeting.get("user_id"), user_id):
        return None
    meeting["status"] = "ended"
    meeting["ended_at"] = now
    _save_db(_meetings)
    print(f"[MeetingService] Ended meeting: {meeting_id}")
    return meeting


def list_meetings(user_id: str = None) -> list:
    """Return lightweight meeting summaries for the current user."""
    client = get_supabase_client()

    if client is not None:
        query = client.table("meetings").select("id, user_id, status, started_at, ended_at, summary")
        if user_id and user_id != "anonymous":
            query = query.in_("user_id", [user_id, "anonymous"])
        rows = query.order("started_at", desc=True).execute().data or []

        ids = [r["id"] for r in rows]
        has_transcript_ids: set[str] = set()
        if ids:
            seg_rows = (
                client.table("transcript_segments")
                .select("meeting_id")
                .in_("meeting_id", ids)
                .execute()
                .data
                or []
            )
            has_transcript_ids = {s["meeting_id"] for s in seg_rows}

        return [
            {
            "id":             r["id"],
            "status":         r["status"],
            "started_at":     r["started_at"],
            "ended_at":       r["ended_at"],
            "title":          r.get("title"),
            "has_transcript": r["id"] in has_transcript_ids,
            "has_summary":    bool(r.get("summary") and r["summary"] != FAILED_SUMMARY_SENTINEL),
        }
        for r in rows
    ]

    _meetings = _load_db()
    meetings_list = []
    for m in _meetings.values():
        if not _is_authorized(m.get("user_id"), user_id):
            continue
        meetings_list.append({
            "id":             m["id"],
            "status":         m["status"],
            "started_at":     m["started_at"],
            "ended_at":       m["ended_at"],
            "title":          m.get("title"),
            "has_transcript": len(m.get("transcript", [])) > 0,
            "has_summary":    bool(m.get("summary") and m["summary"] != FAILED_SUMMARY_SENTINEL),
        })
    return meetings_list


def list_meetings_full(user_id: str = None) -> list[dict]:
    """Return full meetings (with transcripts and action items) for aggregate metrics."""
    client = get_supabase_client()

    if client is not None:
        query = client.table("meetings").select("*")
        if user_id and user_id != "anonymous":
            query = query.in_("user_id", [user_id, "anonymous"])
        rows = query.order("started_at", desc=True).execute().data or []
        if not rows:
            return []

        ids = [r["id"] for r in rows]
        seg_rows = (
            client.table("transcript_segments")
            .select("*")
            .in_("meeting_id", ids)
            .order("start_sec")
            .order("id")
            .execute()
            .data
            or []
        )
        act_rows = (
            client.table("action_items")
            .select("*")
            .in_("meeting_id", ids)
            .order("position")
            .execute()
            .data
            or []
        )

        segs_by_meeting: dict[str, list[dict]] = {}
        for s in seg_rows:
            segs_by_meeting.setdefault(s["meeting_id"], []).append(_row_to_segment(s))

        acts_by_meeting: dict[str, list[dict]] = {}
        for a in act_rows:
            acts_by_meeting.setdefault(a["meeting_id"], []).append(_row_to_action(a))

        return [
            _assemble_meeting(
                r,
                segs_by_meeting.get(r["id"], []),
                acts_by_meeting.get(r["id"], []),
            )
            for r in rows
        ]

    _meetings = _load_db()
    return [m for m in _meetings.values() if _is_authorized(m.get("user_id"), user_id)]


# ─────────────────────────────────────────────────────────────────────────────
# Transcript
# ─────────────────────────────────────────────────────────────────────────────

def add_transcript(meeting_id: str, transcript_result: dict, speaker: str = "unknown") -> bool:
    """Store transcription segments with per-segment speaker attribution."""
    segments = transcript_result.get("segments", [])
    client = get_supabase_client()

    if client is not None:
        exists = client.table("meetings").select("id").eq("id", meeting_id).execute().data or []
        if not exists:
            return False
        if segments:
            rows = [
                {
                    "meeting_id":           meeting_id,
                    "speaker":              seg.get("speaker") or speaker,
                    "start_sec":            float(seg["start"]),
                    "end_sec":              float(seg["end"]),
                    "text":                 seg["text"],
                    "language":             seg.get("language", transcript_result.get("language")),
                    "language_probability": seg.get("language_probability", transcript_result.get("language_probability")),
                }
                for seg in segments
            ]
            client.table("transcript_segments").insert(rows).execute()
        print(f"[MeetingService] Added {len(segments)} segments to {meeting_id} (Supabase)")
        return True

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting:
        return False

    for seg in segments:
        seg_speaker = seg.get("speaker") or speaker
        meeting["transcript"].append({
            "meeting_id":           meeting_id,
            "speaker":              seg_speaker,
            "start":                seg["start"],
            "end":                  seg["end"],
            "text":                 seg["text"],
            "language":             seg.get("language", transcript_result.get("language")),
            "language_probability": seg.get("language_probability", transcript_result.get("language_probability")),
        })

    _save_db(_meetings)
    print(f"[MeetingService] Added {len(segments)} segments to {meeting_id}")
    return True


def get_transcript(meeting_id: str) -> list | None:
    client = get_supabase_client()

    if client is not None:
        exists = client.table("meetings").select("id").eq("id", meeting_id).execute().data or []
        if not exists:
            return None
        seg_res = (
            client.table("transcript_segments")
            .select("*")
            .eq("meeting_id", meeting_id)
            .order("start_sec")
            .order("id")
            .execute()
        )
        return [_row_to_segment(s) for s in (seg_res.data or [])]

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting:
        return None
    return meeting["transcript"]


def replace_transcript(meeting_id: str, segments: list[dict]) -> bool:
    """Replace all stored transcript segments (used after post-call speaker diarization)."""
    client = get_supabase_client()

    if client is not None:
        exists = client.table("meetings").select("id").eq("id", meeting_id).execute().data or []
        if not exists:
            return False
        client.table("transcript_segments").delete().eq("meeting_id", meeting_id).execute()
        if segments:
            rows = [
                {
                    "meeting_id":           meeting_id,
                    "speaker":              seg.get("speaker") or "unknown",
                    "start_sec":            float(seg.get("start", 0.0)),
                    "end_sec":              float(seg.get("end", 0.0)),
                    "text":                 seg.get("text", ""),
                    "language":             seg.get("language"),
                    "language_probability": seg.get("language_probability"),
                }
                for seg in segments
            ]
            client.table("transcript_segments").insert(rows).execute()
        return True

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting:
        return False
    meeting["transcript"] = [
        {
            "meeting_id":           meeting_id,
            "speaker":              seg.get("speaker") or "unknown",
            "start":                seg.get("start", 0.0),
            "end":                  seg.get("end", 0.0),
            "text":                 seg.get("text", ""),
            "language":             seg.get("language"),
            "language_probability": seg.get("language_probability"),
        }
        for seg in segments
    ]
    _save_db(_meetings)
    return True


# ─────────────────────────────────────────────────────────────────────────────
# AI Results & Action Items
# ─────────────────────────────────────────────────────────────────────────────

def save_ai_results(meeting_id: str, summary: str, decisions: list, action_items: list, sentiment_score: int = 50) -> bool:
    normalized_actions = _normalize_action_items(action_items)
    client = get_supabase_client()

    if client is not None:
        exists = client.table("meetings").select("id").eq("id", meeting_id).execute().data or []
        if not exists:
            return False

        client.table("meetings").update({
            "summary":         summary,
            "decisions":       decisions or [],
            "sentiment_score": sentiment_score,
        }).eq("id", meeting_id).execute()

        client.table("action_items").delete().eq("meeting_id", meeting_id).execute()
        if normalized_actions:
            rows = [
                {
                    "meeting_id": meeting_id,
                    "position":   idx,
                    "task":       item["task"],
                    "owner":      item["owner"],
                    "deadline":   item["deadline"],
                    "done":       item["done"],
                }
                for idx, item in enumerate(normalized_actions)
            ]
            client.table("action_items").insert(rows).execute()
        return True

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting:
        return False
    meeting["summary"] = summary
    meeting["decisions"] = decisions
    meeting["action_items"] = normalized_actions
    meeting["sentiment_score"] = sentiment_score
    _save_db(_meetings)
    return True


def toggle_action_item(meeting_id: str, action_index: int, done: bool | None = None, user_id: str = None) -> dict | None:
    """Persist completion state for a single action item (0-indexed)."""
    client = get_supabase_client()

    if client is not None:
        res = client.table("meetings").select("id, user_id").eq("id", meeting_id).execute()
        rows = res.data or []
        if not rows or not _is_authorized(rows[0].get("user_id"), user_id):
            return None

        act_res = (
            client.table("action_items")
            .select("*")
            .eq("meeting_id", meeting_id)
            .eq("position", action_index)
            .execute()
        )
        act_rows = act_res.data or []
        if not act_rows:
            return None

        current = bool(act_rows[0].get("done", False))
        next_done = (not current) if done is None else bool(done)
        client.table("action_items").update({"done": next_done}).eq("id", act_rows[0]["id"]).execute()
        updated = _row_to_action(act_rows[0])
        updated["done"] = next_done
        return updated

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting or not _is_authorized(meeting.get("user_id"), user_id):
        return None
    items = meeting.get("action_items") or []
    if action_index < 0 or action_index >= len(items):
        return None
    current = bool(items[action_index].get("done", False))
    items[action_index]["done"] = (not current) if done is None else bool(done)
    _save_db(_meetings)
    return items[action_index]


def update_meeting_metadata(meeting_id: str, title: str | None = None) -> bool:
    """Update optional metadata such as Google Calendar meeting title."""
    if not title:
        return False
    client = get_supabase_client()

    if client is not None:
        res = client.table("meetings").update({"title": title}).eq("id", meeting_id).execute()
        return bool(res.data)

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting:
        return False
    meeting["title"] = title
    _save_db(_meetings)
    return True


def add_screen_note(meeting_id: str, note: dict) -> bool:
    """Append an extracted screen-share OCR note to a meeting."""
    client = get_supabase_client()

    if client is not None:
        res = client.table("meetings").select("id, screen_notes").eq("id", meeting_id).execute()
        rows = res.data or []
        if not rows:
            return False
        notes = list(rows[0].get("screen_notes") or [])
        notes.append(note)
        client.table("meetings").update({"screen_notes": notes}).eq("id", meeting_id).execute()
        return True

    _meetings = _load_db()
    meeting = _meetings.get(meeting_id)
    if not meeting:
        return False
    meeting.setdefault("screen_notes", []).append(note)
    _save_db(_meetings)
    return True
