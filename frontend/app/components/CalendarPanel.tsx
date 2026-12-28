"use client";

import React, { useEffect, useState } from "react";
import { api, CalendarEvent, CalendarStatus } from "@/lib/api";

interface CalendarPanelProps {
  onStatusChange?: (connected: boolean) => void;
}

export default function CalendarPanel({ onStatusChange }: CalendarPanelProps) {
  const [status, setStatus] = useState<CalendarStatus | null>(null);
  const [events, setEvents] = useState<CalendarEvent[]>([]);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const init = async () => {
      const st = await api.getCalendarStatus();
      if (cancelled) return;
      setStatus(st);
      onStatusChange?.(st.connected);

      const param = new URLSearchParams(window.location.search).get("calendar");
      if (param === "connected") {
        setNotice("Google Calendar connected.");
      } else if (param === "error") {
        setNotice("Google Calendar connection failed. Check backend OAuth credentials.");
      }

      if (st.connected) {
        const up = await api.getUpcomingCalendarEvents();
        if (!cancelled) {
          setEvents(up.events || []);
        }
      }
    };
    init();
    return () => {
      cancelled = true;
    };
  }, [onStatusChange]);

  const connect = async () => {
    setBusy(true);
    setNotice(null);
    const res = await api.getCalendarAuthUrl();
    if (res.auth_url) {
      window.location.href = res.auth_url;
      return;
    }
    setNotice(res.error || "Could not start Google Calendar sign-in.");
    setBusy(false);
  };

  const disconnect = async () => {
    setBusy(true);
    await api.disconnectCalendar();
    setStatus((prev) => (prev ? { ...prev, connected: false } : prev));
    setEvents([]);
    setNotice("Google Calendar disconnected.");
    onStatusChange?.(false);
    setBusy(false);
  };

  return (
    <section className="ec-card" style={{ marginTop: 16 }}>
      <div className="ec-title">
        <span>Google Calendar</span>
        {status?.connected ? (
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <span className="ec-saved">Connected</span>
            <button
              type="button"
              className="ec-btn o"
              style={{ padding: "5px 14px", fontSize: ".8rem" }}
              onClick={disconnect}
              disabled={busy}
            >
              Disconnect
            </button>
          </div>
        ) : (
          <span className="ec-pill">
            {status === null ? "Checking…" : status.oauth_configured ? "Not connected" : "Setup needed"}
          </span>
        )}
      </div>

      {notice && (
        <div
          className={`ec-msg ${notice.includes("failed") || notice.includes("not configured") ? "error" : "success"}`}
        >
          {notice}
        </div>
      )}

      {status === null ? (
        <p className="ec-empty" style={{ padding: "10px 0" }}>Checking calendar connection…</p>
      ) : !status.oauth_configured && !status.connected ? (
        <p style={{ margin: 0, color: "var(--mute)", fontSize: ".9rem" }}>
          Add <code className="ec-code">GOOGLE_CLIENT_ID</code> and{" "}
          <code className="ec-code">GOOGLE_CLIENT_SECRET</code> to <code className="ec-code">backend/.env</code> to
          auto-title calls and push action items to Google Calendar.
        </p>
      ) : !status.connected ? (
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
          <p style={{ margin: 0, color: "var(--mute)", fontSize: ".92rem" }}>
            Sync upcoming Google Meet titles, attendees, and export action-item reminders directly to your calendar.
          </p>
          <button type="button" className="ec-btn" onClick={connect} disabled={busy}>
            {busy ? "Opening Google…" : "Connect Calendar"}
          </button>
        </div>
      ) : events.length === 0 ? (
        <p className="ec-empty" style={{ padding: "10px 0" }}>No upcoming events found on your primary calendar.</p>
      ) : (
        <div className="ec-cal-list">
          {events.map((ev) => (
            <div className="ec-cal-item" key={ev.id}>
              <div>
                <b>{ev.title}</b>
                <small>
                  {ev.start ? new Date(ev.start).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "All day"}
                  {ev.attendees.length > 0 ? ` · ${ev.attendees.slice(0, 3).join(", ")}${ev.attendees.length > 3 ? ` +${ev.attendees.length - 3}` : ""}` : ""}
                </small>
              </div>
              {ev.meet_url && (
                <a
                  className="ec-btn o"
                  style={{ padding: "6px 14px", fontSize: ".8rem" }}
                  href={ev.meet_url}
                  target="_blank"
                  rel="noreferrer"
                >
                  Join Meet
                </a>
              )}
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
