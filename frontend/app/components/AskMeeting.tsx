"use client";

import React, { useEffect, useRef, useState } from "react";
import { api, CrossMeetingSource, QuestionSource } from "@/lib/api";

interface QAEntry {
  id: string;
  question: string;
  answer?: string;
  source?: QuestionSource | null;
  sources?: CrossMeetingSource[];
  error?: boolean;
  pending?: boolean;
}

interface AskMeetingProps {
  meetingId?: string | null;
  hasTranscript: boolean;
  /** "single" queries one meetingId; "all" runs cross-meeting pgvector RAG. */
  scope?: "single" | "all";
  /** Render directly inside an existing card (such as a History tab). */
  embedded?: boolean;
  /** Called when a user clicks a cited meeting in cross-meeting RAG mode. */
  onSelectMeeting?: (meetingId: string) => void;
}

const SINGLE_SUGGESTIONS = [
  "What were the main decisions?",
  "Who has action items?",
  "Summarize the key takeaways",
];

const ALL_SUGGESTIONS = [
  "What decisions were made across recent calls?",
  "Who owes follow-ups or action items?",
  "Where did we discuss Supabase or API architecture?",
];

function formatSource(source: QuestionSource | null | undefined): string | null {
  if (!source) return null;
  const speaker = source.speaker?.trim();
  const timestamp = source.timestamp?.trim();
  const hasNamedSpeaker = Boolean(speaker && speaker.toLowerCase() !== "unknown");

  if (hasNamedSpeaker && timestamp) {
    return `From transcript · ${speaker} at ${timestamp}`;
  }
  if (hasNamedSpeaker) {
    return `From transcript · ${speaker}`;
  }
  if (timestamp) {
    return `From transcript at ${timestamp}`;
  }
  return null;
}

export default function AskMeeting({
  meetingId = null,
  hasTranscript,
  scope = "single",
  embedded = false,
  onSelectMeeting,
}: AskMeetingProps) {
  const [question, setQuestion] = useState("");
  const [historyByKey, setHistoryByKey] = useState<Record<string, QAEntry[]>>({});
  const [askingKey, setAskingKey] = useState<string | null>(null);
  const feedRef = useRef<HTMLDivElement>(null);
  const nextIdRef = useRef(0);

  const isAll = scope === "all";
  const threadKey = isAll ? "__all__" : meetingId;
  const entries = threadKey ? historyByKey[threadKey] ?? [] : [];
  const isAsking = Boolean(threadKey && askingKey === threadKey);
  const canAsk = isAll ? hasTranscript : Boolean(meetingId && hasTranscript);
  const suggestions = isAll ? ALL_SUGGESTIONS : SINGLE_SUGGESTIONS;

  useEffect(() => {
    const el = feedRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [entries.length, isAsking]);

  const submitQuestion = async (rawText: string) => {
    const trimmed = rawText.trim();
    if (!trimmed || !threadKey || !canAsk || askingKey === threadKey) {
      return;
    }

    const targetKey = threadKey;
    nextIdRef.current += 1;
    const entryId = `qa-${nextIdRef.current}`;

    setQuestion("");
    setAskingKey(targetKey);
    setHistoryByKey((prev) => ({
      ...prev,
      [targetKey]: [
        ...(prev[targetKey] ?? []),
        { id: entryId, question: trimmed, pending: true },
      ],
    }));

    if (isAll) {
      const res = await api.askAllMeetings(trimmed);
      setHistoryByKey((prev) => ({
        ...prev,
        [targetKey]: (prev[targetKey] ?? []).map((item) =>
          item.id === entryId
            ? {
                ...item,
                answer: res.answer,
                sources: res.sources,
                error: res.error,
                pending: false,
              }
            : item
        ),
      }));
    } else if (meetingId) {
      const res = await api.askQuestion(meetingId, trimmed);
      setHistoryByKey((prev) => ({
        ...prev,
        [targetKey]: (prev[targetKey] ?? []).map((item) =>
          item.id === entryId
            ? {
                ...item,
                answer: res.answer,
                source: res.source,
                error: res.error,
                pending: false,
              }
            : item
        ),
      }));
    }

    setAskingKey((curr) => (curr === targetKey ? null : curr));
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    submitQuestion(question);
  };

  const clearHistory = () => {
    if (!threadKey) return;
    setHistoryByKey((prev) => {
      const next = { ...prev };
      delete next[threadKey];
      return next;
    });
  };

  const content = (
    <>
      {!embedded ? (
        <div className="ec-title">
          <span>{isAll ? "Ask across all meetings" : "Ask your meeting"}</span>
          {entries.length > 0 ? (
            <button
              type="button"
              className="ec-btn o"
              style={{ padding: "5px 14px", fontSize: ".8rem" }}
              onClick={clearHistory}
              disabled={isAsking}
            >
              Clear
            </button>
          ) : (
            <span className="ec-pill">{isAll ? "Cross-Meeting RAG" : "Transcript Q&A"}</span>
          )}
        </div>
      ) : (
        entries.length > 0 && (
          <div style={{ display: "flex", justifyContent: "flex-end", marginBottom: 10 }}>
            <button
              type="button"
              className="ec-btn o"
              style={{ padding: "5px 14px", fontSize: ".8rem" }}
              onClick={clearHistory}
              disabled={isAsking}
            >
              Clear Q&amp;A
            </button>
          </div>
        )
      )}

      {!isAll && !meetingId ? (
        <p className="ec-empty">Record a meeting first to ask questions about it.</p>
      ) : !hasTranscript ? (
        <p className="ec-empty">
          {isAll
            ? "Record and finish at least one meeting to search across your archive."
            : "Waiting for transcript — once audio is processed, you can ask questions here."}
        </p>
      ) : entries.length === 0 ? (
        <div className="ec-qa-intro">
          <p>
            {isAll
              ? "Search by meaning across every recorded call. Click any cited meeting below to open it."
              : "Ask anything in plain words. Answers cite the exact speaker and timestamp when available."}
          </p>
          <div className="ec-chips">
            {suggestions.map((prompt) => (
              <button
                key={prompt}
                type="button"
                className="ec-chip"
                onClick={() => submitQuestion(prompt)}
                disabled={isAsking}
              >
                {prompt}
              </button>
            ))}
          </div>
        </div>
      ) : (
        <div className="ec-qa-feed" ref={feedRef}>
          {entries.map((entry) => {
            const sourceLabel = formatSource(entry.source);
            const crossSources = entry.sources || [];
            return (
              <div className="ec-qa-turn" key={entry.id}>
                <div className="ec-q">{entry.question}</div>
                {entry.pending ? (
                  <div className="ec-a pending">
                    {isAll ? "Searching all meetings…" : "Thinking…"}
                  </div>
                ) : (
                  <div className={`ec-a ${entry.error ? "err" : ""}`}>
                    <div>{entry.answer}</div>
                    {sourceLabel && <small>{sourceLabel}</small>}
                    {crossSources.length > 0 && (
                      <div className="ec-sources">
                        {crossSources.map((src, idx) => {
                          const dateText = src.started_at
                            ? new Date(src.started_at).toLocaleDateString([], {
                                month: "short",
                                day: "numeric",
                              })
                            : "";
                          const label = `${src.meeting_title || src.meeting_id}${
                            dateText ? ` (${dateText})` : ""
                          } · ${src.speaker} ${src.timestamp}`;
                          return onSelectMeeting ? (
                            <button
                              key={`${src.meeting_id}-${idx}`}
                              type="button"
                              className="ec-src-pill"
                              onClick={() => onSelectMeeting(src.meeting_id)}
                            >
                              {label}
                            </button>
                          ) : (
                            <span key={`${src.meeting_id}-${idx}`} className="ec-src-pill">
                              {label}
                            </span>
                          );
                        })}
                      </div>
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      <form className="ec-qa-form" onSubmit={handleSubmit}>
        <input
          className="ec-in"
          type="text"
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          placeholder={
            canAsk
              ? isAll
                ? "Ask across all past meetings…"
                : "Ask a question about this meeting…"
              : "Transcript needed before asking"
          }
          disabled={!canAsk || isAsking}
          aria-label={isAll ? "Ask across all meetings" : "Ask a question about this meeting"}
        />
        <button
          className="ec-btn"
          type="submit"
          disabled={!canAsk || isAsking || !question.trim()}
        >
          {isAsking ? "Asking…" : "Ask"}
        </button>
      </form>
    </>
  );

  if (embedded) return content;
  return <section className="ec-card">{content}</section>;
}
