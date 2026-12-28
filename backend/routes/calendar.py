"""
routes/calendar.py
───────────────────
Google Calendar OAuth2 & sync endpoints.

Endpoints:
  GET  /api/calendar/status
  GET  /api/calendar/auth-url
  GET  /api/calendar/callback
  POST /api/calendar/disconnect
  GET  /api/calendar/upcoming
  POST /api/meeting/{meeting_id}/actions/{action_id}/calendar
"""

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import RedirectResponse
from typing import Optional

from config import FRONTEND_URL
import services.calendar_service as calendar_service
import services.meeting_service as meeting_service

router = APIRouter(tags=["calendar"])


@router.get("/api/calendar/status")
async def calendar_status(x_user_id: Optional[str] = Header(None)):
    uid = x_user_id or "anonymous"
    return {
        "oauth_configured": calendar_service.is_oauth_configured(),
        "connected":        calendar_service.is_connected(uid),
    }


@router.get("/api/calendar/auth-url")
async def calendar_auth_url(x_user_id: Optional[str] = Header(None)):
    if not calendar_service.is_oauth_configured():
        raise HTTPException(
            status_code=503,
            detail="Google Calendar OAuth is not configured on the backend (set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET).",
        )
    uid = x_user_id or "anonymous"
    return {"auth_url": calendar_service.create_auth_url(uid)}


@router.get("/api/calendar/callback")
async def calendar_callback(code: Optional[str] = None, state: Optional[str] = None, error: Optional[str] = None):
    base = FRONTEND_URL.rstrip("/")
    if error or not code or not state:
        return RedirectResponse(url=f"{base}/dashboard?calendar=error")

    try:
        calendar_service.exchange_code(code, state)
        return RedirectResponse(url=f"{base}/dashboard?calendar=connected")
    except Exception as e:
        print(f"[Calendar] OAuth callback failed: {e}")
        return RedirectResponse(url=f"{base}/dashboard?calendar=error")


@router.post("/api/calendar/disconnect")
async def calendar_disconnect(x_user_id: Optional[str] = Header(None)):
    uid = x_user_id or "anonymous"
    calendar_service.delete_tokens(uid)
    return {"connected": False}


@router.get("/api/calendar/upcoming")
async def calendar_upcoming(x_user_id: Optional[str] = Header(None)):
    uid = x_user_id or "anonymous"
    if not calendar_service.is_connected(uid):
        return {"connected": False, "events": []}
    try:
        events = calendar_service.get_upcoming_events(uid, max_results=6, meetings_only=True)
        return {"connected": True, "events": events}
    except Exception as e:
        print(f"[Calendar] Upcoming fetch error: {e}")
        return {"connected": True, "events": [], "error": "Could not refresh Google Calendar events."}


@router.post("/api/meeting/{meeting_id}/actions/{action_id}/calendar")
async def push_action_to_calendar(
    meeting_id: str,
    action_id: int,
    x_user_id: Optional[str] = Header(None),
):
    uid = x_user_id or "anonymous"
    if not calendar_service.is_connected(uid):
        raise HTTPException(status_code=400, detail="Google Calendar is not connected. Connect Calendar first.")

    meeting = meeting_service.get_meeting(meeting_id, user_id=x_user_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found or unauthorized")

    items = meeting.get("action_items") or []
    idx = action_id - 1
    if idx < 0 or idx >= len(items):
        raise HTTPException(status_code=404, detail="Action item not found")

    item = items[idx]
    try:
        created = calendar_service.create_action_event(
            user_id=uid,
            task=item.get("task", "Follow-up task"),
            owner=item.get("owner", ""),
            deadline=item.get("deadline"),
            meeting_title=meeting.get("title") or meeting_id,
        )
        return created
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to create calendar event: {e}")
