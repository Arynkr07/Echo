const BACKEND_URL = process.env.NEXT_PUBLIC_BACKEND_URL || "http://localhost:8000";

export interface TranscriptItem {
  speaker: string;
  time: string;
  text: string;
}

export interface TaskItem {
  id: number;
  title: string;
  owner: string;
  due: string;
  done: boolean;
}

export interface MeetingSummary {
  summary: string;
  decisions: string[];
  actions: TaskItem[];
}

export interface ScreenNote {
  timestamp: string;
  time_sec?: number;
  title?: string;
  extracted_text: string;
}

export interface DashboardMetrics {
  totalMeetings: number;
  transcribedPercent: number;
  totalActions: number;
  completedPercent: number;
  avgLengthMin: number;
  hoursSaved: number;
  sentimentPercent: number;
  teamEngagementPercent: number;
}

export interface QuestionSource {
  speaker: string;
  timestamp: string;
}

export interface QuestionResponse {
  answer: string;
  source: QuestionSource | null;
  error?: boolean;
}

export interface CrossMeetingSource {
  meeting_id: string;
  meeting_title?: string | null;
  started_at?: string | null;
  speaker: string;
  timestamp: string;
  content: string;
  similarity: number;
}

export interface CrossMeetingResponse {
  answer: string;
  sources: CrossMeetingSource[];
  error?: boolean;
}

export interface Meeting {
  id: string;
  title?: string | null;
  status: string;
  started_at: string;
  ended_at: string | null;
}

export interface CalendarStatus {
  oauth_configured: boolean;
  connected: boolean;
}

export interface CalendarEvent {
  id: string;
  title: string;
  start: string | null;
  end: string | null;
  meet_url: string;
  attendees: string[];
  html_link?: string;
}

export interface CalendarPushResult {
  event_id?: string;
  html_link?: string;
  start?: string;
  error?: string;
}

let currentUserId =
  typeof window !== "undefined"
    ? localStorage.getItem("echo_user_id") || "anonymous"
    : "anonymous";

export const setApiUser = (uid: string) => {
  currentUserId = uid;
  // Also save to localStorage so the Chrome Extension content script can read it
  if (typeof window !== "undefined") {
    localStorage.setItem("echo_user_id", uid);
  }
};

const getHeaders = () => {
  const uid =
    currentUserId !== "anonymous"
      ? currentUserId
      : typeof window !== "undefined"
      ? localStorage.getItem("echo_user_id") || "anonymous"
      : "anonymous";
  return {
    "Content-Type": "application/json",
    "x-user-id": uid,
  };
};

export const api = {
  /** Get all meetings from the backend, sorted newest first. */
  async getAllMeetings(): Promise<Meeting[]> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/meeting`, {
        headers: getHeaders(),
        cache: "no-store",
      });
      if (!res.ok) return [];
      const meetings: Meeting[] = await res.json();
      return meetings.sort(
        (a, b) => new Date(b.started_at).getTime() - new Date(a.started_at).getTime()
      );
    } catch {
      return [];
    }
  },

  /** Get the most recently recorded meeting ID from the backend. */
  async getLatestMeeting(): Promise<Meeting | null> {
    const meetings = await this.getAllMeetings();
    return meetings.length > 0 ? meetings[0] : null;
  },

  /** Fetch transcript segments for a given meeting. */
  async getLiveTranscript(meetingId: string): Promise<TranscriptItem[]> {
    try {
      const res = await fetch(
        `${BACKEND_URL}/api/meeting/${meetingId}/transcript`,
        { headers: getHeaders(), cache: "no-store" }
      );
      if (!res.ok) throw new Error("Failed to fetch transcript");
      const data = await res.json();
      return (data.segments || []) as TranscriptItem[];
    } catch {
      return [];
    }
  },

  /** Fetch extracted Screen-Share OCR notes for a given meeting. */
  async getScreenNotes(meetingId: string): Promise<ScreenNote[]> {
    try {
      const res = await fetch(
        `${BACKEND_URL}/api/meeting/${meetingId}`,
        { headers: getHeaders(), cache: "no-store" }
      );
      if (!res.ok) return [];
      const data = await res.json();
      return (data.screen_notes || []) as ScreenNote[];
    } catch {
      return [];
    }
  },

  /** Fetch AI summary, decisions, and action items for a given meeting. */
  async getMeetingIntelligence(meetingId: string): Promise<MeetingSummary | null> {
    try {
      const res = await fetch(
        `${BACKEND_URL}/api/meeting/${meetingId}/summary`,
        { headers: getHeaders(), cache: "no-store" }
      );
      if (!res.ok) throw new Error("Failed to fetch meeting intelligence");
      return await res.json();
    } catch {
      return null;
    }
  },

  /** Fetch aggregate dashboard metrics. */
  async getDashboardMetrics(): Promise<DashboardMetrics> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/metrics`, { headers: getHeaders(), cache: "no-store" });
      if (!res.ok) throw new Error("Failed to fetch metrics");
      return await res.json();
    } catch {
      return {
        totalMeetings: 0,
        transcribedPercent: 0,
        totalActions: 0,
        completedPercent: 0,
        avgLengthMin: 0,
        hoursSaved: 0,
        sentimentPercent: 0,
        teamEngagementPercent: 0,
      };
    }
  },

  /** Ask a question about a specific meeting. */
  async askQuestion(meetingId: string, question: string): Promise<QuestionResponse> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/meeting/${meetingId}/question`, {
        method: "POST",
        headers: getHeaders(),
        body: JSON.stringify({ question }),
      });
      const data = await res.json().catch(() => null);
      if (!res.ok) {
        return {
          answer: data?.detail || "Failed to ask question.",
          source: null,
          error: true,
        };
      }
      return {
        answer: data?.answer || "No answer returned.",
        source: data?.source || null,
      };
    } catch {
      return {
        answer: "Could not reach backend.",
        source: null,
        error: true,
      };
    }
  },

  /** Ask a question across all meetings using pgvector RAG. */
  async askAllMeetings(question: string): Promise<CrossMeetingResponse> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/meetings/question`, {
        method: "POST",
        headers: getHeaders(),
        body: JSON.stringify({ question }),
      });
      const data = await res.json().catch(() => null);
      if (!res.ok) {
        return {
          answer: data?.detail || "Failed to search meetings.",
          sources: [],
          error: true,
        };
      }
      return {
        answer: data?.answer || "No answer returned.",
        sources: data?.sources || [],
      };
    } catch {
      return {
        answer: "Could not reach backend.",
        sources: [],
        error: true,
      };
    }
  },

  /** Delete a meeting. */
  async deleteMeeting(meetingId: string): Promise<boolean> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/meeting/${meetingId}`, {
        method: "DELETE",
        headers: getHeaders(),
      });
      return res.ok;
    } catch {
      return false;
    }
  },

  /** Persist a task's done status to the backend. */
  async updateTaskStatus(meetingId: string, taskId: number, done: boolean): Promise<boolean> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/meeting/${meetingId}/actions/${taskId}`, {
        method: "PATCH",
        headers: getHeaders(),
        body: JSON.stringify({ done }),
      });
      return res.ok;
    } catch {
      return false;
    }
  },

  /** Toggle a task's done status locally in state. */
  toggleTaskStatus(tasks: TaskItem[], taskId: number): TaskItem[] {
    return tasks.map((t) => (t.id === taskId ? { ...t, done: !t.done } : t));
  },

  /** Fetch Google Calendar OAuth connection status. */
  async getCalendarStatus(): Promise<CalendarStatus> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/calendar/status`, {
        headers: getHeaders(),
        cache: "no-store",
      });
      if (!res.ok) return { oauth_configured: false, connected: false };
      return await res.json();
    } catch {
      return { oauth_configured: false, connected: false };
    }
  },

  /** Start Google Calendar OAuth flow. */
  async getCalendarAuthUrl(): Promise<{ auth_url?: string; error?: string }> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/calendar/auth-url`, {
        headers: getHeaders(),
        cache: "no-store",
      });
      const data = await res.json().catch(() => null);
      if (!res.ok) {
        return { error: data?.detail || "Could not start Google Calendar OAuth." };
      }
      return { auth_url: data?.auth_url };
    } catch {
      return { error: "Could not reach backend." };
    }
  },

  /** Disconnect Google Calendar for current user. */
  async disconnectCalendar(): Promise<boolean> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/calendar/disconnect`, {
        method: "POST",
        headers: getHeaders(),
      });
      return res.ok;
    } catch {
      return false;
    }
  },

  /** Fetch upcoming Google Calendar events. */
  async getUpcomingCalendarEvents(): Promise<{ connected: boolean; events: CalendarEvent[] }> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/calendar/upcoming`, {
        headers: getHeaders(),
        cache: "no-store",
      });
      if (!res.ok) return { connected: false, events: [] };
      return await res.json();
    } catch {
      return { connected: false, events: [] };
    }
  },

  /** Push an action item to Google Calendar. */
  async pushActionToCalendar(meetingId: string, actionId: number): Promise<CalendarPushResult> {
    try {
      const res = await fetch(`${BACKEND_URL}/api/meeting/${meetingId}/actions/${actionId}/calendar`, {
        method: "POST",
        headers: getHeaders(),
      });
      const data = await res.json().catch(() => null);
      if (!res.ok) {
        return { error: data?.detail || "Failed to add event to Google Calendar." };
      }
      return data;
    } catch {
      return { error: "Could not reach backend." };
    }
  },
};
