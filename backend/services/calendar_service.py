"""
services/calendar_service.py
─────────────────────────────
Google Calendar integration:
  - OAuth2 authorization URL & code exchange (persisted in `user_integrations`)
  - Fetch upcoming Google Calendar events & Meet links
  - Match recorded Meet URL/time to Calendar title + attendees
  - Push extracted action items to Google Calendar as reminder events
"""

import json
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

from config import (
    GOOGLE_CALENDAR_REDIRECT_URI,
    GOOGLE_CLIENT_ID,
    GOOGLE_CLIENT_SECRET,
)
import services.meeting_service as meeting_service

PROVIDER = "google_calendar"
SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
TOKENS_FALLBACK_PATH = Path(__file__).parent.parent / "calendar_tokens.json"

_pending_states: dict[str, dict] = {}
_MEET_CODE_RE = re.compile(r"meet\.google\.com/([a-z0-9]{3,4}-[a-z0-9]{3,4}-[a-z0-9]{3,4})", re.I)


def is_oauth_configured() -> bool:
    cid = (os.getenv("GOOGLE_CLIENT_ID") or GOOGLE_CLIENT_ID or "").strip()
    sec = (os.getenv("GOOGLE_CLIENT_SECRET") or GOOGLE_CLIENT_SECRET or "").strip()
    return bool(cid and sec)


def _client_config() -> tuple[str, str, str]:
    cid = (os.getenv("GOOGLE_CLIENT_ID") or GOOGLE_CLIENT_ID or "").strip()
    sec = (os.getenv("GOOGLE_CLIENT_SECRET") or GOOGLE_CLIENT_SECRET or "").strip()
    redir = (os.getenv("GOOGLE_CALENDAR_REDIRECT_URI") or GOOGLE_CALENDAR_REDIRECT_URI).strip()
    return cid, sec, redir


# ─── Token Persistence (Supabase user_integrations + JSON fallback) ───────────

def _load_fallback_tokens() -> dict:
    if TOKENS_FALLBACK_PATH.exists():
        try:
            with open(TOKENS_FALLBACK_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _save_fallback_tokens(data: dict):
    with open(TOKENS_FALLBACK_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def save_tokens(
    user_id: str,
    access_token: str,
    refresh_token: str | None = None,
    expires_in: int | None = None,
):
    uid = user_id or "anonymous"
    expires_at = (
        (datetime.now(timezone.utc) + timedelta(seconds=int(expires_in))).isoformat()
        if expires_in
        else None
    )
    client = meeting_service.get_supabase_client()

    if client is not None:
        existing = get_tokens(uid) or {}
        row = {
            "user_id":       uid,
            "provider":      PROVIDER,
            "access_token":  access_token,
            "refresh_token": refresh_token or existing.get("refresh_token"),
            "expires_at":    expires_at,
            "updated_at":    datetime.now(timezone.utc).isoformat(),
        }
        client.table("user_integrations").upsert(row, on_conflict="user_id,provider").execute()
        return

    store = _load_fallback_tokens()
    existing = store.get(uid, {})
    store[uid] = {
        "access_token":  access_token,
        "refresh_token": refresh_token or existing.get("refresh_token"),
        "expires_at":    expires_at,
    }
    _save_fallback_tokens(store)


def get_tokens(user_id: str) -> dict | None:
    uid = user_id or "anonymous"
    client = meeting_service.get_supabase_client()

    if client is not None:
        res = (
            client.table("user_integrations")
            .select("*")
            .eq("user_id", uid)
            .eq("provider", PROVIDER)
            .execute()
        )
        rows = res.data or []
        return rows[0] if rows else None

    return _load_fallback_tokens().get(uid)


def delete_tokens(user_id: str) -> bool:
    uid = user_id or "anonymous"
    client = meeting_service.get_supabase_client()

    if client is not None:
        client.table("user_integrations").delete().eq("user_id", uid).eq("provider", PROVIDER).execute()
        return True

    store = _load_fallback_tokens()
    if uid in store:
        del store[uid]
        _save_fallback_tokens(store)
        return True
    return False


def is_connected(user_id: str) -> bool:
    tokens = get_tokens(user_id)
    return bool(tokens and (tokens.get("access_token") or tokens.get("refresh_token")))


# ─── OAuth2 Handshake ─────────────────────────────────────────────────────────

def create_auth_url(user_id: str) -> str:
    cid, _sec, redirect_uri = _client_config()
    if not cid:
        raise RuntimeError("GOOGLE_CLIENT_ID not configured")

    now = time.time()
    for stale in [k for k, v in _pending_states.items() if v["expires"] < now]:
        del _pending_states[stale]

    state = secrets.token_urlsafe(24)
    _pending_states[state] = {
        "user_id": user_id or "anonymous",
        "expires": now + 600,
    }

    params = {
        "client_id":     cid,
        "redirect_uri":  redirect_uri,
        "response_type": "code",
        "scope":         " ".join(SCOPES),
        "access_type":   "offline",
        "prompt":        "consent",
        "state":         state,
    }
    return f"{GOOGLE_AUTH_URI}?{urlencode(params)}"


def exchange_code(code: str, state: str) -> str:
    entry = _pending_states.pop(state, None)
    if not entry or entry["expires"] < time.time():
        raise ValueError("Invalid or expired OAuth state token")

    cid, sec, redirect_uri = _client_config()
    if not cid or not sec:
        raise RuntimeError("Google OAuth client credentials missing")

    resp = httpx.post(
        GOOGLE_TOKEN_URI,
        data={
            "code":          code,
            "client_id":     cid,
            "client_secret": sec,
            "redirect_uri":  redirect_uri,
            "grant_type":    "authorization_code",
        },
        timeout=15.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    save_tokens(
        user_id=entry["user_id"],
        access_token=payload["access_token"],
        refresh_token=payload.get("refresh_token"),
        expires_in=payload.get("expires_in"),
    )
    return entry["user_id"]


# ─── Google Calendar API Helpers ──────────────────────────────────────────────

def _get_service(user_id: str):
    tokens = get_tokens(user_id)
    if not tokens:
        return None

    cid, sec, _redir = _client_config()
    expiry = None
    if tokens.get("expires_at"):
        try:
            expiry = datetime.fromisoformat(str(tokens["expires_at"]).replace("Z", "+00:00")).replace(tzinfo=None)
        except Exception:
            expiry = None

    creds = Credentials(
        token=tokens.get("access_token"),
        refresh_token=tokens.get("refresh_token"),
        token_uri=GOOGLE_TOKEN_URI,
        client_id=cid or None,
        client_secret=sec or None,
        scopes=SCOPES,
        expiry=expiry,
    )

    if creds.expired and creds.refresh_token and cid and sec:
        creds.refresh(Request())
        save_tokens(
            user_id=user_id,
            access_token=creds.token,
            refresh_token=creds.refresh_token,
            expires_in=3500,
        )

    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _extract_meet_url(raw_event: dict) -> str:
    if raw_event.get("hangoutLink"):
        return raw_event["hangoutLink"]
    for ep in raw_event.get("conferenceData", {}).get("entryPoints", []):
        if ep.get("entryPointType") == "video" and ep.get("uri"):
            return ep["uri"]
    return ""


def _parse_event(raw_event: dict) -> dict:
    start_obj = raw_event.get("start") or {}
    end_obj = raw_event.get("end") or {}
    attendees = [
        (a.get("displayName") or a.get("email") or "").strip()
        for a in (raw_event.get("attendees") or [])
        if not a.get("resource") and (a.get("displayName") or a.get("email"))
    ]
    return {
        "id":        raw_event.get("id"),
        "title":     raw_event.get("summary") or "Untitled Meeting",
        "start":     start_obj.get("dateTime") or start_obj.get("date"),
        "end":       end_obj.get("dateTime") or end_obj.get("date"),
        "meet_url":  _extract_meet_url(raw_event),
        "attendees": attendees,
        "html_link": raw_event.get("htmlLink"),
    }


def get_upcoming_events(
    user_id: str,
    max_results: int = 8,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    meetings_only: bool = False,
) -> list[dict]:
    service = _get_service(user_id)
    if service is None:
        return []

    now = datetime.now(timezone.utc)
    t_min = window_start or now
    t_max = window_end or (t_min + timedelta(days=14))
    params: dict = {
        "calendarId":   "primary",
        "timeMin":      t_min.isoformat(),
        "timeMax":      t_max.isoformat(),
        "singleEvents": True,
        "orderBy":      "startTime",
        "maxResults":   max(max_results, 20) if meetings_only else max_results,
    }

    res = service.events().list(**params).execute()
    events = [_parse_event(ev) for ev in res.get("items", [])]

    if meetings_only:
        filtered: list[dict] = []
        for ev in events:
            start_val = ev.get("start") or ""
            # Skip all-day calendar clutter (birthdays/holidays) unless it carries a Meet link
            if "T" not in start_val and not ev.get("meet_url"):
                continue
            # Skip events that have already ended
            if ev.get("end") and "T" in str(ev["end"]):
                try:
                    ev_end = datetime.fromisoformat(str(ev["end"]).replace("Z", "+00:00"))
                    if ev_end.tzinfo is None:
                        ev_end = ev_end.replace(tzinfo=timezone.utc)
                    if ev_end < now:
                        continue
                except Exception:
                    pass
            filtered.append(ev)
            if len(filtered) >= max_results:
                break
        return filtered

    return events[:max_results]


def _extract_meet_code(url: str) -> str:
    m = _MEET_CODE_RE.search(url or "")
    return m.group(1).lower() if m else ""


def match_meeting_metadata(user_id: str, tab_url: str = "", started_at_iso: str | None = None) -> dict | None:
    """
    Find the Google Calendar event matching `tab_url` (by Meet room code) or
    overlapping `started_at_iso`, returning {title, attendees, event_id}.
    """
    if not is_connected(user_id):
        return None

    try:
        ref_dt = (
            datetime.fromisoformat(started_at_iso.replace("Z", "+00:00"))
            if started_at_iso
            else datetime.now(timezone.utc)
        )
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
    except Exception:
        ref_dt = datetime.now(timezone.utc)

    events = get_upcoming_events(
        user_id,
        max_results=10,
        window_start=ref_dt - timedelta(minutes=60),
        window_end=ref_dt + timedelta(minutes=60),
    )
    if not events:
        return None

    target_code = _extract_meet_code(tab_url)
    if target_code:
        for ev in events:
            if _extract_meet_code(ev.get("meet_url", "")) == target_code:
                return {"event_id": ev["id"], "title": ev["title"], "attendees": ev["attendees"]}

    # Fallback: event currently in progress around ref_dt
    for ev in events:
        try:
            ev_s = datetime.fromisoformat(str(ev["start"]).replace("Z", "+00:00"))
            ev_e = datetime.fromisoformat(str(ev["end"]).replace("Z", "+00:00"))
            if ev_s.tzinfo is None:
                ev_s = ev_s.replace(tzinfo=timezone.utc)
            if ev_e.tzinfo is None:
                ev_e = ev_e.replace(tzinfo=timezone.utc)
            if (ev_s - timedelta(minutes=10)) <= ref_dt <= ev_e:
                return {"event_id": ev["id"], "title": ev["title"], "attendees": ev["attendees"]}
        except Exception:
            continue
    return None


def parse_deadline_date(deadline: str | None) -> date:
    """Resolve deadline strings ('2026-12-30', 'Oct 5', 'Friday', 'TBD') to an upcoming date."""
    today = datetime.now(timezone.utc).date()
    default_date = today + timedelta(days=1)
    text = (deadline or "").strip()
    if not text or text.lower() in {"tbd", "none", "null", "n/a", "no date"}:
        return default_date

    lower = text.lower()
    if "today" in lower:
        return today
    if "tomorrow" in lower:
        return today + timedelta(days=1)

    weekdays = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
    for idx, day_name in enumerate(weekdays):
        if day_name in lower:
            days_ahead = (idx - today.weekday()) % 7
            if days_ahead == 0:
                days_ahead = 7
            return today + timedelta(days=days_ahead)

    for fmt in ("%Y-%m-%d", "%b %d", "%B %d", "%b %d, %Y", "%B %d, %Y", "%d %b", "%d %B"):
        try:
            parsed = datetime.strptime(text, fmt).date()
            if "%Y" not in fmt:
                candidate = parsed.replace(year=today.year)
                if candidate < today:
                    candidate = parsed.replace(year=today.year + 1)
                return candidate
            return parsed
        except ValueError:
            continue

    return default_date


def create_action_event(
    user_id: str,
    task: str,
    owner: str = "",
    deadline: str | None = None,
    meeting_title: str | None = None,
) -> dict:
    """Create a 30-minute reminder event in primary Google Calendar for an action item."""
    service = _get_service(user_id)
    if service is None:
        raise RuntimeError("Google Calendar is not connected for this user.")

    due_date = parse_deadline_date(deadline)
    start_dt = datetime(due_date.year, due_date.month, due_date.day, 9, 0, tzinfo=timezone.utc)
    end_dt = start_dt + timedelta(minutes=30)

    desc_lines = [f"Action item: {task}"]
    if owner:
        desc_lines.append(f"Assigned to: {owner}")
    if meeting_title:
        desc_lines.append(f"From Echo meeting: {meeting_title}")
    if deadline:
        desc_lines.append(f"Mentioned deadline: {deadline}")

    body = {
        "summary":     f"[Echo] {task}",
        "description": "\n".join(desc_lines),
        "start":       {"dateTime": start_dt.isoformat()},
        "end":         {"dateTime": end_dt.isoformat()},
    }
    created = service.events().insert(calendarId="primary", body=body).execute()
    return {
        "event_id":  created.get("id"),
        "html_link": created.get("htmlLink"),
        "start":     start_dt.isoformat(),
    }
