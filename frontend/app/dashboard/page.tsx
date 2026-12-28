"use client";

import React, { useState, useEffect, useCallback } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import { auth } from "@/lib/firebase";
import { onAuthStateChanged, signOut, User } from "firebase/auth";
import {
  api,
  Meeting,
  TranscriptItem,
  TaskItem,
  DashboardMetrics,
  MeetingSummary,
  ScreenNote,
  setApiUser,
} from "@/lib/api";
import AppShell from "../components/AppShell";
import AskMeeting from "../components/AskMeeting";
import CalendarPanel from "../components/CalendarPanel";

type Tab = "summary" | "decisions" | "actions" | "screen";

export default function EchoDashboard() {
  const router = useRouter();
  const [user, setUser] = useState<User | null>(null);
  const [tab, setTab] = useState<Tab>("summary");
  const [metrics, setMetrics] = useState<DashboardMetrics | null>(null);
  // The meeting on screen: the live one, or the last one once it has ended.
  const [displayed, setDisplayed] = useState<Meeting | null>(null);
  const [transcript, setTranscript] = useState<TranscriptItem[]>([]);
  const [intelligence, setIntelligence] = useState<MeetingSummary | null>(null);
  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const [screenNotes, setScreenNotes] = useState<ScreenNote[]>([]);
  const [customName, setCustomName] = useState("");
  const [calendarConnected, setCalendarConnected] = useState(false);
  const [pushedTaskIds, setPushedTaskIds] = useState<Record<number, string>>({});

  const refresh = useCallback(async () => {
    const latest = await api.getLatestMeeting();
    if (!latest) return; // keep whatever is on screen, never blank out
    setDisplayed(latest);
    if (latest.status === "active") {
      const [t, sn] = await Promise.all([
        api.getLiveTranscript(latest.id),
        api.getScreenNotes(latest.id),
      ]);
      setTranscript(t || []);
      setScreenNotes(sn || []);
      setIntelligence(null);
      setTasks([]);
    } else {
      const [t, s, sn] = await Promise.all([
        api.getLiveTranscript(latest.id),
        api.getMeetingIntelligence(latest.id),
        api.getScreenNotes(latest.id),
      ]);
      setTranscript(t || []);
      setIntelligence(s || null);
      setTasks(s?.actions || []);
      setScreenNotes(sn || []);
    }
  }, []);

  useEffect(() => {
    const updateName = () => {
      const savedName = localStorage.getItem("echo_username");
      if (savedName) setCustomName(savedName);
    };
    updateName();
    window.addEventListener("echo_name_changed", updateName);

    const unsubscribe = onAuthStateChanged(auth, (u) => {
      if (!u) {
        router.push("/login");
      } else {
        setUser(u);
        setApiUser(u.uid);
      }
    });

    api.getDashboardMetrics().then(setMetrics);
    // eslint-disable-next-line react-hooks/set-state-in-effect
    refresh();
    const interval = setInterval(() => {
      api.getDashboardMetrics().then(setMetrics);
      refresh();
    }, 4000);
    
    return () => {
      window.removeEventListener("echo_name_changed", updateName);
      unsubscribe();
      clearInterval(interval);
    };
  }, [router, refresh]);

  const handleSignOut = async () => {
    await signOut(auth);
    router.push("/login");
  };

  const handleToggleTask = async (task: TaskItem) => {
    if (!displayed) return;
    const nextDone = !task.done;
    setTasks((p) => api.toggleTaskStatus(p, task.id));
    const ok = await api.updateTaskStatus(displayed.id, task.id, nextDone);
    if (!ok) {
      setTasks((p) => api.toggleTaskStatus(p, task.id));
    } else {
      api.getDashboardMetrics().then(setMetrics);
    }
  };

  const handlePushCalendar = async (e: React.MouseEvent, task: TaskItem) => {
    e.stopPropagation();
    if (!displayed) return;
    const res = await api.pushActionToCalendar(displayed.id, task.id);
    if (res.error) {
      alert(res.error);
    } else {
      setPushedTaskIds((prev) => ({ ...prev, [task.id]: res.html_link || "added" }));
    }
  };

  const name = customName || user?.displayName || user?.email?.split("@")[0] || "Member";
  const isLive = displayed?.status === "active";

  return (
    <AppShell active="dashboard" onSignOut={handleSignOut}>
      <main className="ec-wrap">
        <header className="ec-head">
          <h1>
            Hello, <span className="ec-g">{name}</span>.
          </h1>
          <p>Every call Echo listened to, with the transcript, the notes and what needs doing.</p>
        </header>

        <dl className="ec-stats" style={{ margin: "0 0 24px" }}>
          <div className="ec-card ec-stat">
            <strong>{metrics?.totalMeetings ?? 0}</strong>
            <span>meetings kept</span>
          </div>
          <div className="ec-card ec-stat">
            <strong>{metrics?.transcribedPercent ?? 0}%</strong>
            <span>transcribed</span>
          </div>
          <div className="ec-card ec-stat">
            <strong>{metrics?.totalActions ?? 0}</strong>
            <span>action items</span>
          </div>
          <div className="ec-card ec-stat">
            <strong>{metrics?.avgLengthMin ?? 0}m</strong>
            <span>average length</span>
          </div>
        </dl>

        <div className="ec-two">
          <section className="ec-card">
            <div className="ec-title">
              <span>Transcript</span>
              {displayed &&
                (isLive ? (
                  <span className="ec-live">LIVE MEETING</span>
                ) : (
                  <span className="ec-saved">LAST MEETING · SAVED</span>
                ))}
            </div>
            {displayed && (
              <p style={{ color: "var(--mute)", fontSize: ".85rem", margin: "0 0 10px" }}>
                {displayed.title || displayed.id} · {new Date(displayed.started_at).toLocaleString()}
              </p>
            )}
            <div className="ec-scroll">
              {transcript.length === 0 ? (
                <p className="ec-empty">
                  {displayed
                    ? "The transcript appears here once the audio is processed."
                    : "No meetings yet. Start recording from the Echo extension."}
                </p>
              ) : (
                transcript.map((l, i) => (
                  <div className="ec-line" key={i}>
                    <b>{l.speaker || "Participant"}</b>
                    <small>{l.time}</small>
                    <div>{l.text}</div>
                  </div>
                ))
              )}
            </div>
            <div style={{ marginTop: 14 }}>
              <Link className="ec-btn o" href="/dashboard/history">Open full history</Link>
            </div>
          </section>

          <section className="ec-card">
            <div className="ec-title">
              <span>Meeting notes</span>
            </div>
            <div className="ec-tabs">
              {(["summary", "decisions", "actions", "screen"] as Tab[]).map((t) => (
                <button key={t} type="button" className={`ec-tab ${tab === t ? "on" : ""}`} onClick={() => setTab(t)}>
                  {t === "summary"
                    ? "Summary"
                    : t === "decisions"
                    ? "Decisions"
                    : t === "actions"
                    ? "Actions"
                    : `Screen OCR (${screenNotes.length})`}
                </button>
              ))}
            </div>
            {tab === "summary" && (
              <div className="ec-out">
                {intelligence?.summary ||
                  (displayed
                    ? "The summary is being written. Check back shortly after recording ends."
                    : "Record a meeting to see your summary here.")}
              </div>
            )}
            {tab === "decisions" &&
              (intelligence?.decisions?.length ? (
                intelligence.decisions.map((d, i) => (
                  <div className="ec-out b" key={i}>{d}</div>
                ))
              ) : (
                <p className="ec-empty">No decisions recorded for this meeting.</p>
              ))}
            {tab === "actions" &&
              (tasks.length ? (
                tasks.map((t) => (
                  <div
                    key={t.id}
                    className={`ec-task ${t.done ? "done" : ""}`}
                    onClick={() => handleToggleTask(t)}
                  >
                    <span className="ec-box">{t.done ? "✓" : ""}</span>
                    <div style={{ flex: 1 }}>
                      <p>{t.title}</p>
                      <small>{t.owner || "Unassigned"} · {t.due || "No date"}</small>
                    </div>
                    {calendarConnected && (
                      pushedTaskIds[t.id] ? (
                        <a
                          href={pushedTaskIds[t.id] === "added" ? undefined : pushedTaskIds[t.id]}
                          target="_blank"
                          rel="noreferrer"
                          className="ec-src-pill"
                          onClick={(e) => e.stopPropagation()}
                        >
                          Added ✓
                        </a>
                      ) : (
                        <button
                          type="button"
                          className="ec-src-pill"
                          onClick={(e) => handlePushCalendar(e, t)}
                        >
                          + Cal
                        </button>
                      )
                    )}
                  </div>
                ))
              ) : (
                <p className="ec-empty">No action items extracted yet.</p>
              ))}
            {tab === "screen" &&
              (screenNotes.length ? (
                <div className="ec-scroll">
                  {screenNotes.map((n, i) => (
                    <div className="ec-out b" key={i}>
                      <b>{n.title || "Shared Screen"}</b> · <small>{n.timestamp}</small>
                      <div style={{ marginTop: 4, whiteSpace: "pre-wrap" }}>{n.extracted_text}</div>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="ec-empty">No shared slides, code, or documents captured on screen yet.</p>
              ))}
          </section>
        </div>

        <AskMeeting
          meetingId={displayed?.id ?? null}
          hasTranscript={transcript.length > 0 || screenNotes.length > 0}
        />

        <CalendarPanel onStatusChange={setCalendarConnected} />
      </main>
    </AppShell>
  );
}
