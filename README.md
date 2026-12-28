# Echo — Real-Time Meeting Intelligence Platform

> **Echo** is a lightweight, bot-free meeting intelligence platform that silently captures Google Meet audio and shared screens via a Chrome Extension (Manifest V3) to deliver live speaker-attributed transcripts, structured AI summaries, persistent action items, Google Calendar sync, and cross-meeting RAG search.

---

## Core Capabilities

### 1. Bot-Free Live Capture & Real-Time Transcription
- **Zero Roster Footprint**: Uses `chrome.tabCapture` + an Offscreen Document (`extension/offscreen/offscreen.js`) with `AudioContext` passthrough (so you still hear the call cleanly) and Echo Cancellation disabled on the tab stream so remote WebRTC voices are captured clearly.
- **Live Streaming Pipeline**: Streams self-contained 6-second WebM/Opus chunks over WebSocket (`ws://localhost:3001`) into a per-session FIFO worker in `backend/extension_ws.py`, transcribing live via **Groq Cloud Whisper** (`whisper-large-v3-turbo`, with `faster-whisper` local fallback) while tracking exact decoded audio offsets.
- **No On-Page Meet Clutter**: Keeps Google Meet clean with zero injected floating widgets (`extension/content/content.js`).

### 2. Hybrid Speaker Attribution (DOM + Acoustic Diarization)
- **Live Google Meet DOM Telemetry**: Samples active speaker tiles in Google Meet and timestamps speaker transitions across each chunk (`speaker_update` + `audio_chunk.speaker`).
- **Post-Call PyAnnote Refinement (`backend/services/diarization_service.py`)**: Optionally runs `pyannote/speaker-diarization-3.1` (`pyannote.audio 4.2.0`) over assembled 16kHz session PCM WAV audio when `HF_TOKEN` is configured, propagating real DOM speaker names onto `"unknown"` clusters and labeling unrecognized speakers (`Speaker 1`, `Speaker 2`, ...).

### 3. Multimodal Screen-Share OCR
- **Privacy-Guarded Frame Capture (`extension/background/background.js`)**: Periodically captures visible frames via `chrome.tabs.captureVisibleTab` **only while the active Google Meet tab is in focus**, skipping unchanged frames via lightweight signatures.
- **Gemini Vision Extraction (`backend/services/vision_service.py`)**: Sends frames to `gemini-2.5-flash` to extract slide titles, code, diagrams, and metrics while filtering out empty webcam tiles and Meet UI chrome. Extracted `screen_notes` feed into summaries, Q&A, RAG indexing, and dedicated **Screen OCR** tabs on Dashboard and History.

### 4. Supabase PostgreSQL + Cross-Meeting `pgvector` RAG
- **Multi-Tenant Persistence (`backend/services/meeting_service.py` & `backend/supabase/schema.sql`)**: Stores meetings, transcript segments, persisted action-item completion states, `screen_notes`, vector chunks, and OAuth integrations in Supabase PostgreSQL (with automatic `backend/meetings_db.json` fallback when Supabase credentials are unset), isolated by Firebase UID (`x-user-id`).
- **Single-Meeting & Cross-Meeting Q&A (`backend/services/rag_service.py`)**:
  - **Ask Your Meeting**: Query any single recording from Dashboard or History with speaker + timestamp citations.
  - **Ask Across All Meetings**: Automatically embeds dialogue windows, `screen_notes`, and summaries into `public.meeting_chunks` (`vector(768)` via `models/gemini-embedding-001`) and searches across all your past meetings using `match_meeting_chunks` cosine similarity with clickable meeting citations.

### 5. Google Calendar Sync & Executive Dashboard
- **Google Calendar Integration (`backend/services/calendar_service.py` & `backend/routes/calendar.py`)**: OAuth2 connect/disconnect, upcoming Meet schedule view, automatic resolution of meeting titles and attendee rosters from matching Google Meet links, and one-click **`+ Cal`** action-item export to Google Calendar.
- **Next.js 16 Dashboard (`frontend/`)**:
  - Silent Firebase UID sync from `localhost:3000` to the extension (`extension/content/dashboard-sync.js`).
  - Live transcript monitor, **Summary / Decisions / Actions / Screen OCR** tabs, persistent task checkboxes, dark/light themes, profile rename/sign-out menu (`AppShell.tsx`), and full **History** archive (`/dashboard/history`) with meeting deletion.

---

## System Architecture

```text
┌──────────────────────────────────────┐          WebSocket (Port 3001)         ┌────────────────────────────────────────┐
│       Chrome Extension (MV3)         │  ───────────────────────────────────►  │         extension_ws.py (WS)           │
│ - Tab Audio Capture (6s Offscreen)   │  meeting_start / audio_chunk /         │ - Per-Session FIFO Live Transcription  │
│ - DOM Active Speaker Watcher         │  speaker_update / screen_frame         │ - Groq Whisper + PyAnnote Diarization  │
│ - captureVisibleTab Screen OCR       │                                        │ - Gemini Vision OCR & 2.5 Flash Notes  │
│ - Silent Firebase UID Sync           │  ◄───────────────────────────────────  │ - pgvector Indexing & Calendar Match   │
└──────────────────────────────────────┘   status / transcript_update / ai /    └───────────────────┬────────────────────┘
                                                       screen_update                                │
                                                                                                    ▼
┌──────────────────────────────────────┐           REST API (Port 8000)         ┌────────────────────────────────────────┐
│       Next.js 16 Dashboard           │  ───────────────────────────────────►  │          FastAPI (main.py)             │
│ - Firebase Auth & Profile Menu       │       Headers: { x-user-id: uid }      │ - User-Isolated CRUD, Tasks & Delete   │
│ - Live Transcript & Screen OCR Tabs  │                                        │ - Single & Cross-Meeting RAG Q&A       │
│ - Ask Meeting & Cross-Meeting Search │  ◄───────────────────────────────────  │ - Google Calendar OAuth & Event Push   │
│ - History Archive & Calendar Panel   │   Transcripts / Notes / Metrics / RAG  │ - Supabase PostgreSQL (+ JSON Fallback)│
└──────────────────────────────────────┘                                        └────────────────────────────────────────┘
```

---

## Tech Stack

| Layer | Technologies |
| :--- | :--- |
| **Frontend** | Next.js 16 (App Router), React 19, TypeScript, Tailwind CSS, Firebase Auth |
| **Chrome Extension** | Manifest V3, Web Audio API, `tabCapture`, `captureVisibleTab`, Offscreen Documents, WebSockets |
| **Backend Services** | FastAPI, Python 3.12, Uvicorn, WebSockets, `google-api-python-client` |
| **Database & Vectors** | Supabase PostgreSQL 17 + `pgvector` (`vector(768)` HNSW cosine index), local JSON fallback |
| **AI / ML Pipeline** | Groq Cloud Whisper (`whisper-large-v3-turbo` / local `faster-whisper`), Google Gemini (`gemini-2.5-flash` text & vision, `models/gemini-embedding-001`), PyAnnote (`pyannote/speaker-diarization-3.1`) |

---

## Environment Configuration

### 1. Supabase Schema Setup
Run [`backend/supabase/schema.sql`](backend/supabase/schema.sql) inside your Supabase SQL Editor to enable `pgvector` (`extensions.vector`) and create `meetings`, `transcript_segments`, `action_items`, `meeting_chunks`, `match_meeting_chunks`, and `user_integrations`.

*(Optional)* If migrating old local JSON recordings:
```powershell
cd backend
.\venv\Scripts\python.exe scripts/migrate_json_to_supabase.py
```

### 2. Backend (`backend/.env`)
Copy [`backend/.env.example`](backend/.env.example) to `backend/.env`:
```ini
# Required for summaries, Q&A, embeddings, and Vision screen OCR
GEMINI_API_KEY=your_gemini_api_key_here

# Required for ultra-fast Groq Whisper STT (falls back to local faster-whisper if omitted)
GROQ_API_KEY=your_groq_api_key_here

# Supabase PostgreSQL + pgvector (falls back to backend/meetings_db.json if omitted)
SUPABASE_URL=https://your-project-ref.supabase.co
SUPABASE_SERVICE_ROLE_KEY=your_supabase_service_role_key_here

# Optional: Hugging Face token for PyAnnote post-call acoustic diarization
# Accept terms at https://huggingface.co/pyannote/speaker-diarization-3.1
HF_TOKEN=your_huggingface_token_here

# Optional: Google Cloud OAuth2 Web App credentials for Google Calendar Sync
GOOGLE_CLIENT_ID=your_google_oauth_client_id
GOOGLE_CLIENT_SECRET=your_google_oauth_client_secret
GOOGLE_CALENDAR_REDIRECT_URI=http://localhost:8000/api/calendar/callback
FRONTEND_URL=http://localhost:3000
```

### 3. Frontend (`frontend/.env.local`)
Copy [`frontend/.env.example`](frontend/.env.example) to `frontend/.env.local`:
```ini
NEXT_PUBLIC_FIREBASE_API_KEY="your_firebase_api_key"
NEXT_PUBLIC_FIREBASE_AUTH_DOMAIN="your_project.firebaseapp.com"
NEXT_PUBLIC_FIREBASE_PROJECT_ID="your_project_id"
NEXT_PUBLIC_FIREBASE_STORAGE_BUCKET="your_project.firebasestorage.app"
NEXT_PUBLIC_FIREBASE_MESSAGING_SENDER_ID="your_sender_id"
NEXT_PUBLIC_FIREBASE_APP_ID="your_app_id"
NEXT_PUBLIC_BACKEND_URL="http://localhost:8000"
```

---

## Getting Started

### 1. Install Backend Dependencies & Start WebSocket Server (Port 3001)
```powershell
cd backend
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
python extension_ws.py
```

### 2. Start the FastAPI REST Server (Port 8000)
In a new terminal:
```powershell
cd backend
.\venv\Scripts\activate
uvicorn main:app --port 8000 --reload
```
Interactive API docs: `http://localhost:8000/docs`

### 3. Start the Next.js Frontend (Port 3000)
In a new terminal:
```powershell
cd frontend
npm install
npm run dev
```

### 4. Load the Chrome Extension
1. Open Chrome and go to `chrome://extensions/`.
2. Enable **Developer mode** (top right).
3. Click **Load unpacked** and select `Echo/extension`.
4. Sign into `http://localhost:3000` (your Firebase UID syncs automatically).
5. Join a Google Meet call (`https://meet.google.com/...`) and click the Echo icon to start recording.

---

## API & Protocol Reference

### WebSocket Protocol (`ws://localhost:3001`)
- `meeting_start`: `{ type, meetingId, tabUrl, userId }`
- `speaker_update`: `{ type, meetingId, speaker, timestamp }`
- `audio_chunk`: `{ type, meetingId, timestamp, durationSec, speaker, audio, mimeType }`
- `screen_frame`: `{ type, meetingId, timestamp, image, mimeType }`
- `meeting_end`: `{ type, meetingId }`

Server broadcasts `status`, `transcript_update`, `screen_update`, and `ai_update`.

### REST Endpoints (`http://localhost:8000`)
All user-scoped endpoints accept the `x-user-id` header:
- `POST /api/meeting/start` / `POST /api/meeting/end/{meeting_id}`
- `GET /api/meeting` / `GET /api/meeting/{meeting_id}` / `DELETE /api/meeting/{meeting_id}`
- `GET /api/meeting/{meeting_id}/transcript`
- `GET /api/meeting/{meeting_id}/summary`
- `PATCH /api/meeting/{meeting_id}/actions/{action_id}`
- `POST /api/meeting/{meeting_id}/question` (single-meeting Q&A)
- `POST /api/meetings/question` / `POST /api/meetings/reindex` (cross-meeting `pgvector` RAG)
- `GET /api/metrics`
- `GET /api/calendar/status`, `/auth-url`, `/callback`, `POST /disconnect`, `GET /upcoming`, `POST /api/meeting/{meeting_id}/actions/{action_id}/calendar`

---

## Testing & Verification

Run the offline backend test suite (uses an isolated temporary DB with mocked Whisper, PyAnnote, Calendar, and Gemini calls):
```powershell
cd backend
.\venv\Scripts\python.exe -m unittest tests/test_api_and_ws.py -v
```

Run frontend linting:
```powershell
cd frontend
npm run lint
```

---

## Privacy & Security
- **No Meeting Bots**: Captures audio and visible Meet tabs strictly on the user's client via native Chrome APIs (screen capture pauses automatically whenever the Meet tab is not active).
- **Server-Side Supabase Access**: Tables have Row Level Security (RLS) enabled with `anon`/`authenticated` privileges revoked; only FastAPI accesses Supabase via `SUPABASE_SERVICE_ROLE_KEY`, enforcing per-user isolation on every route.
