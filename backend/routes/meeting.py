"""
routes/meeting.py
──────────────────
REST API for meeting management.

Endpoints:
  POST /api/meeting/start                    → create a new meeting
  POST /api/meeting/end/{meeting_id}         → end a meeting
  GET  /api/meeting                          → list all meetings
  GET  /api/meeting/{meeting_id}             → get meeting info
  GET  /api/meeting/{meeting_id}/transcript  → get transcript segments
  GET  /api/meeting/{meeting_id}/summary     → get AI summary
  GET  /api/metrics                          → dashboard aggregate stats
"""

from datetime import datetime
from fastapi import APIRouter, HTTPException, BackgroundTasks, Header
from pydantic import BaseModel
from typing import Optional
import services.meeting_service as meeting_service
import services.llm_service as llm_service
import services.rag_service as rag_service

router = APIRouter(tags=["meeting"])


class ActionToggleRequest(BaseModel):
    done: Optional[bool] = None


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _format_time(seconds: float) -> str:
    """Convert float seconds to a relative 'MM:SS' string."""
    mins = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{mins:02d}:{secs:02d}"


# ─── Start / End ──────────────────────────────────────────────────────────────

@router.post("/api/meeting/start")
async def start_meeting(x_user_id: Optional[str] = Header(None)):
    """Create a new meeting and return its ID."""
    meeting = meeting_service.create_meeting(user_id=x_user_id or "anonymous")
    return {
        "meeting_id": meeting["id"],
        "status":     meeting["status"],
        "started_at": meeting["started_at"]
    }


@router.post("/api/meeting/end/{meeting_id}")
async def end_meeting(meeting_id: str, background_tasks: BackgroundTasks, x_user_id: Optional[str] = Header(None)):
    """End a meeting. Triggers AI analysis in the background."""
    meeting = meeting_service.end_meeting(meeting_id, user_id=x_user_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found or unauthorized")

    transcript = meeting_service.get_transcript(meeting_id)
    if transcript:
        background_tasks.add_task(_run_ai_analysis, meeting_id, transcript)

    return {
        "meeting_id": meeting_id,
        "status":     "ended",
        "ended_at":   meeting["ended_at"],
        "message":    "Meeting ended. AI analysis is running in the background."
    }


# ─── List / Get ───────────────────────────────────────────────────────────────

@router.get("/api/meeting")
async def list_meetings(x_user_id: Optional[str] = Header(None)):
    """List all meetings (lightweight — includes content flags for smart selection)."""
    meetings = meeting_service.list_meetings(user_id=x_user_id)
    return meetings


@router.get("/api/meeting/{meeting_id}")
async def get_meeting(meeting_id: str, x_user_id: Optional[str] = Header(None)):
    """Get full meeting info including AI results (if ready)."""
    meeting = meeting_service.get_meeting(meeting_id, user_id=x_user_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found or unauthorized")
    return {
        "id":                  meeting["id"],
        "title":               meeting.get("title"),
        "status":              meeting["status"],
        "started_at":          meeting["started_at"],
        "ended_at":            meeting["ended_at"],
        "summary":             meeting["summary"],
        "decisions":           meeting["decisions"],
        "screen_notes":        meeting.get("screen_notes") or [],
        "action_items":        meeting["action_items"],
        "transcript_segments": len(meeting.get("transcript", []))
    }


@router.get("/api/meeting/{meeting_id}/transcript")
async def get_transcript(meeting_id: str, x_user_id: Optional[str] = Header(None)):
    """Return all transcript segments with formatted timestamps."""
    meeting = meeting_service.get_meeting(meeting_id, user_id=x_user_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found or unauthorized")
    
    transcript = meeting.get("transcript", [])
    first = meeting.get("transcript", [{}])[0] if meeting.get("transcript") else {}

    # Map backend segment shape → frontend TranscriptItem shape
    segments = [
        {
            "speaker":              seg.get("speaker", "unknown"),
            "time":                 _format_time(seg.get("start", 0)),
            "text":                 seg.get("text", ""),
            # keep raw fields for developer use
            "start":                seg.get("start"),
            "end":                  seg.get("end"),
            "language":             seg.get("language"),
            "language_probability": seg.get("language_probability"),
        }
        for seg in transcript
    ]

    return {
        "meeting_id":           meeting_id,
        "detected_language":    first.get("language"),
        "language_probability": first.get("language_probability"),
        "segment_count":        len(transcript),
        "segments":             segments,
        "screen_notes":         meeting.get("screen_notes") or [],
    }


@router.get("/api/meeting/{meeting_id}/summary")
async def get_summary(meeting_id: str, x_user_id: Optional[str] = Header(None)):
    """Return AI-generated summary, decisions, and action items."""
    meeting = meeting_service.get_meeting(meeting_id, user_id=x_user_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found or unauthorized")

    # Return cached result if available
    if meeting.get("summary"):
        action_items = meeting["action_items"] or []
        return {
            "meeting_id": meeting_id,
            "summary":    meeting["summary"],
            "decisions":  meeting["decisions"],
            # frontend calls this key "actions"
            "actions":    [
                {
                    "id":    idx + 1,
                    "title": item.get("task", ""),
                    "owner": item.get("owner", ""),
                    "due":   item.get("deadline") or "TBD",
                    "done":  bool(item.get("done", False)),
                }
                for idx, item in enumerate(action_items)
            ],
        }

    # While recording is active, avoid calling Gemini prematurely on partial chunks
    if meeting.get("status") == "active":
        return {
            "meeting_id": meeting_id,
            "status":     "active",
            "summary":    None,
            "decisions":  [],
            "actions":    [],
        }

    # Run analysis now (synchronously — user is waiting)
    transcript = meeting_service.get_transcript(meeting_id)
    screen_notes = meeting.get("screen_notes") or []
    if not transcript and not screen_notes:
        raise HTTPException(
            status_code=400,
            detail="No transcript available yet. Wait for audio to be transcribed."
        )

    result = llm_service.analyse_meeting(transcript or [], screen_notes=screen_notes)
    meeting_service.save_ai_results(
        meeting_id,
        result["summary"],
        result["decisions"],
        result["action_items"],
        result.get("sentiment_score", 50)
    )
    try:
        rag_service.index_meeting(
            meeting_id,
            user_id=meeting.get("user_id", "anonymous"),
            transcript=transcript or [],
            summary=result["summary"],
            decisions=result["decisions"],
            screen_notes=screen_notes,
        )
    except Exception as e:
        print(f"[Meeting] RAG indexing warning for {meeting_id}: {e}")

    return {
        "meeting_id": meeting_id,
        "summary":    result["summary"],
        "decisions":  result["decisions"],
        "actions":    [
            {
                "id":    idx + 1,
                "title": item.get("task", ""),
                "owner": item.get("owner", ""),
                "due":   item.get("deadline") or "TBD",
                "done":  False,
            }
            for idx, item in enumerate(result["action_items"])
        ],
    }


@router.patch("/api/meeting/{meeting_id}/actions/{action_id}")
async def update_action_item(
    meeting_id: str,
    action_id: int,
    body: ActionToggleRequest,
    x_user_id: Optional[str] = Header(None),
):
    """Toggle or set the completion state of an action item (1-indexed id)."""
    updated = meeting_service.toggle_action_item(
        meeting_id,
        action_index=action_id - 1,
        done=body.done,
        user_id=x_user_id,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Meeting or action item not found")
    return {
        "meeting_id": meeting_id,
        "id":         action_id,
        "done":       bool(updated.get("done", False)),
    }


# ─── Metrics ──────────────────────────────────────────────────────────────────

@router.get("/api/metrics")
async def get_metrics(x_user_id: Optional[str] = Header(None)):
    """Compute real aggregate stats for the current user's meetings."""
    all_full = meeting_service.list_meetings_full(user_id=x_user_id)

    total_meetings = len(all_full)

    # Count meetings that have at least one transcript segment
    transcribed = sum(1 for m in all_full if m and m.get("transcript"))
    transcribed_pct = round((transcribed / total_meetings * 100) if total_meetings else 0)

    # Flatten all action items and compute real completion percentage
    all_actions = [
        item
        for m in all_full if m
        for item in (m.get("action_items") or [])
    ]
    total_actions = len(all_actions)
    completed_actions = sum(1 for item in all_actions if item.get("done"))
    completed_pct = round((completed_actions / total_actions * 100) if total_actions else 0)

    # Average meeting length in minutes (normalize naive/aware ISO timestamps before diffing)
    durations = []
    for m in all_full:
        if m and m.get("started_at") and m.get("ended_at"):
            try:
                start = datetime.fromisoformat(m["started_at"].replace("Z", "+00:00")).replace(tzinfo=None)
                end   = datetime.fromisoformat(m["ended_at"].replace("Z", "+00:00")).replace(tzinfo=None)
                durations.append(max(0.0, (end - start).total_seconds() / 60))
            except Exception:
                pass
    avg_length_min = round(sum(durations) / len(durations)) if durations else 0

    # Hours saved: assume ~30 min saved per transcribed meeting (no manual note-taking)
    hours_saved = round(transcribed * 0.5, 1)

    # Average Sentiment Score (0 if no meetings yet)
    sentiments = [m.get("sentiment_score") for m in all_full if m and m.get("sentiment_score") is not None]
    avg_sentiment = round(sum(sentiments) / len(sentiments)) if sentiments else 0

    # Real team engagement based on speaker diversity and turn balance per transcribed meeting
    engagement_scores = []
    for m in all_full:
        segs = (m or {}).get("transcript") or []
        if not segs:
            continue
        counts: dict[str, int] = {}
        for seg in segs:
            spk = (seg.get("speaker") or "unknown").strip()
            if spk.lower() != "unknown":
                counts[spk] = counts.get(spk, 0) + 1
        if len(counts) >= 2:
            total_named = sum(counts.values())
            max_share = max(counts.values()) / total_named
            engagement_scores.append(min(100, round(50 + (1.0 - max_share) * 100)))
        else:
            engagement_scores.append(min(45, len(segs) * 15))
    team_engagement_pct = round(sum(engagement_scores) / len(engagement_scores)) if engagement_scores else 0

    return {
        "totalMeetings":          total_meetings,
        "transcribedPercent":     transcribed_pct,
        "totalActions":           total_actions,
        "completedPercent":       completed_pct,
        "avgLengthMin":           avg_length_min,
        "hoursSaved":             hours_saved,
        "sentimentPercent":       avg_sentiment,
        "teamEngagementPercent":  team_engagement_pct,
    }


# ─── Background helpers ───────────────────────────────────────────────────────

def _run_ai_analysis(meeting_id: str, transcript: list):
    """Background task — run Gemini analysis after meeting ends."""
    print(f"[Meeting] Running AI analysis for {meeting_id}...")
    try:
        result = llm_service.analyse_meeting(transcript)
        meeting_service.save_ai_results(
            meeting_id,
            result["summary"],
            result["decisions"],
            result["action_items"],
            result.get("sentiment_score", 50)
        )
        try:
            rag_service.index_meeting(
                meeting_id,
                transcript=transcript,
                summary=result["summary"],
                decisions=result["decisions"],
            )
        except Exception as e:
            print(f"[Meeting] RAG indexing warning for {meeting_id}: {e}")
        print(f"[Meeting] AI analysis done for {meeting_id}")
    except Exception as e:
        print(f"[Meeting] AI analysis failed for {meeting_id}: {e}")

@router.delete('/api/meeting/{meeting_id}')
async def delete_meeting_route(meeting_id: str, x_user_id: Optional[str] = Header(None)):
    """Delete a meeting and all its data."""
    success = meeting_service.delete_meeting(meeting_id, user_id=x_user_id)
    if not success:
        raise HTTPException(status_code=404, detail="Meeting not found or unauthorized")
    return {"message": f"Meeting {meeting_id} deleted"}

