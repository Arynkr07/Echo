import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# ─── Paths ────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
TEMP_AUDIO_DIR = BASE_DIR / "temp_audio"
TEMP_AUDIO_DIR.mkdir(exist_ok=True)

# ─── Whisper ──────────────────────────────────────────────────────────────────
WHISPER_MODEL_SIZE = "small"   # tiny / base / small / medium / large
WHISPER_DEVICE     = "cpu"
WHISPER_COMPUTE    = "int8"

# ─── Gemini ───────────────────────────────────────────────────────────────────
GEMINI_API_KEY     = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL       = "gemini-2.5-flash"          # Fast, highly accurate Google model
GEMINI_EMBED_MODEL = "models/gemini-embedding-001"
GEMINI_EMBED_DIMS  = 768

# ─── Supabase ─────────────────────────────────────────────────────────────────
SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = (
    os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    or os.getenv("SUPABASE_KEY")
    or ""
).strip()

# ─── Acoustic Diarization (PyAnnote) ──────────────────────────────────────────
HF_TOKEN          = os.getenv("HF_TOKEN", "").strip()
DIARIZATION_MODEL = os.getenv("DIARIZATION_MODEL", "pyannote/speaker-diarization-3.1").strip()

# ─── Google Calendar OAuth2 ──────────────────────────────────────────────────
GOOGLE_CLIENT_ID             = os.getenv("GOOGLE_CLIENT_ID", "").strip()
GOOGLE_CLIENT_SECRET         = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
GOOGLE_CALENDAR_REDIRECT_URI = os.getenv(
    "GOOGLE_CALENDAR_REDIRECT_URI",
    "http://localhost:8000/api/calendar/callback",
).strip()
FRONTEND_URL                 = os.getenv("FRONTEND_URL", "http://localhost:3000").strip()
