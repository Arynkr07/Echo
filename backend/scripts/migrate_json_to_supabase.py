"""
One-time migration script to copy existing meetings from backend/meetings_db.json
into Supabase PostgreSQL (safe to re-run; upserts meetings/action_items cleanly).

Run from backend/:
    venv\\Scripts\\python.exe scripts/migrate_json_to_supabase.py
"""

import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import services.meeting_service as meeting_service


def migrate():
    db_path = BACKEND_DIR / "meetings_db.json"
    if not db_path.exists():
        print(f"No JSON database found at {db_path}")
        return

    client = meeting_service.get_supabase_client()
    if client is None:
        print("ERROR: SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set in backend/.env")
        sys.exit(1)

    with open(db_path, "r", encoding="utf-8") as f:
        meetings = json.load(f)

    print(f"Found {len(meetings)} meeting(s) in meetings_db.json. Migrating...")
    migrated = 0

    for mid, m in meetings.items():
        meeting_row = {
            "id":              m["id"],
            "user_id":         m.get("user_id", "anonymous"),
            "status":          m.get("status", "ended"),
            "started_at":      m["started_at"],
            "ended_at":        m.get("ended_at"),
            "tab_url":         m.get("tab_url", ""),
            "title":           m.get("title"),
            "summary":         m.get("summary"),
            "decisions":       m.get("decisions") or [],
            "sentiment_score": m.get("sentiment_score"),
        }
        client.table("meetings").upsert(meeting_row, on_conflict="id").execute()

        # Replace transcript segments idempotently for this meeting
        client.table("transcript_segments").delete().eq("meeting_id", mid).execute()
        segs = m.get("transcript") or []
        if segs:
            seg_rows = [
                {
                    "meeting_id":           mid,
                    "speaker":              seg.get("speaker", "unknown"),
                    "start_sec":            float(seg.get("start", 0.0)),
                    "end_sec":              float(seg.get("end", 0.0)),
                    "text":                 seg.get("text", ""),
                    "language":             seg.get("language"),
                    "language_probability": seg.get("language_probability"),
                }
                for seg in segs
            ]
            client.table("transcript_segments").insert(seg_rows).execute()

        # Replace action items idempotently for this meeting
        client.table("action_items").delete().eq("meeting_id", mid).execute()
        actions = m.get("action_items") or []
        if actions:
            action_rows = [
                {
                    "meeting_id": mid,
                    "position":   idx,
                    "task":       item.get("task", ""),
                    "owner":      item.get("owner", ""),
                    "deadline":   item.get("deadline"),
                    "done":       bool(item.get("done", False)),
                }
                for idx, item in enumerate(actions)
            ]
            client.table("action_items").insert(action_rows).execute()

        migrated += 1
        print(f"  [OK] {mid} ({len(segs)} segments, {len(actions)} actions)")

    print(f"\nMigration complete: {migrated}/{len(meetings)} meetings synced to Supabase.")


if __name__ == "__main__":
    migrate()
