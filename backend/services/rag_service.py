"""
services/rag_service.py
────────────────────────
Cross-meeting semantic search & RAG over transcripts stored in Supabase pgvector.
Uses Gemini `models/gemini-embedding-001` (768-dim) + `match_meeting_chunks` RPC,
and falls back to lightweight keyword retrieval if running in local JSON mode.
"""

import json
import re
from google.genai import types

from config import GEMINI_EMBED_DIMS, GEMINI_EMBED_MODEL
import services.llm_service as llm_service
import services.meeting_service as meeting_service


def _format_timestamp(seconds: float) -> str:
    secs_int = max(0, int(seconds or 0))
    return f"{secs_int // 60:02d}:{secs_int % 60:02d}"


def _build_chunks(
    transcript: list[dict] | None,
    summary: str | None = None,
    decisions: list[str] | None = None,
    screen_notes: list[dict] | None = None,
    window_size: int = 5,
    overlap: int = 1,
) -> list[dict]:
    """Group transcript segments, summary, and screen-share OCR notes into RAG chunks."""
    chunks: list[dict] = []

    clean_summary = (summary or "").strip()
    if clean_summary and clean_summary != meeting_service.FAILED_SUMMARY_SENTINEL:
        parts = [f"Meeting Summary: {clean_summary}"]
        if decisions:
            parts.append("Decisions: " + "; ".join(d for d in decisions if d))
        chunks.append({
            "speaker":   "Summary",
            "start_sec": 0.0,
            "content":   "\n".join(parts),
        })

    for note in (screen_notes or []):
        text = (note.get("extracted_text") or "").strip()
        if not text:
            continue
        ts = note.get("timestamp") or _format_timestamp(float(note.get("time_sec", 0.0)))
        title = (note.get("title") or "Shared Screen").strip()
        chunks.append({
            "speaker":   "Screen Share",
            "start_sec": float(note.get("time_sec", 0.0)),
            "content":   f"Screen Share [{ts}] ({title}): {text}",
        })

    segs = [s for s in (transcript or []) if (s.get("text") or "").strip()]
    if not segs:
        return chunks

    step = max(1, window_size - overlap)
    for i in range(0, len(segs), step):
        window = segs[i : i + window_size]
        lines = []
        speakers: list[str] = []
        for seg in window:
            spk = (seg.get("speaker") or "unknown").strip() or "unknown"
            ts = _format_timestamp(float(seg.get("start", 0.0)))
            lines.append(f"{spk} [{ts}]: {seg['text'].strip()}")
            if spk.lower() != "unknown" and spk not in speakers:
                speakers.append(spk)

        chunks.append({
            "speaker":   ", ".join(speakers) if speakers else "unknown",
            "start_sec": float(window[0].get("start", 0.0)),
            "content":   "\n".join(lines),
        })
        if i + window_size >= len(segs):
            break

    return chunks


def _embed_texts(texts: list[str], task_type: str) -> list[list[float]]:
    """Generate normalized 768-dim Gemini embeddings in batches."""
    if llm_service._client is None:
        raise RuntimeError("Gemini not configured -- set GEMINI_API_KEY in .env")

    vectors: list[list[float]] = []
    batch_size = 50
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        res = llm_service._client.models.embed_content(
            model=GEMINI_EMBED_MODEL,
            contents=batch,
            config=types.EmbedContentConfig(
                output_dimensionality=GEMINI_EMBED_DIMS,
                task_type=task_type,
            ),
        )
        for emb in res.embeddings:
            vectors.append(list(emb.values))
    return vectors


def index_meeting(
    meeting_id: str,
    user_id: str | None = None,
    transcript: list[dict] | None = None,
    summary: str | None = None,
    decisions: list[str] | None = None,
    screen_notes: list[dict] | None = None,
) -> int:
    """
    Chunk, embed, and upsert a meeting's dialogue, screen OCR & summary into `meeting_chunks`.
    Returns the number of indexed chunks (0 if Supabase/Gemini is unavailable or empty).
    """
    client = meeting_service.get_supabase_client()
    if client is None or llm_service._client is None:
        return 0

    if transcript is None or user_id is None or screen_notes is None:
        meeting = meeting_service.get_meeting(meeting_id)
        if not meeting:
            return 0
        user_id = user_id or meeting.get("user_id", "anonymous")
        if transcript is None:
            transcript = meeting.get("transcript", [])
        if summary is None:
            summary = meeting.get("summary")
        if decisions is None:
            decisions = meeting.get("decisions", [])
        if screen_notes is None:
            screen_notes = meeting.get("screen_notes", [])

    chunks = _build_chunks(transcript, summary=summary, decisions=decisions, screen_notes=screen_notes)
    client.table("meeting_chunks").delete().eq("meeting_id", meeting_id).execute()

    if not chunks:
        return 0

    vectors = _embed_texts([c["content"] for c in chunks], task_type="RETRIEVAL_DOCUMENT")
    rows = [
        {
            "meeting_id": meeting_id,
            "user_id":    user_id or "anonymous",
            "speaker":    chunk["speaker"],
            "start_sec":  chunk["start_sec"],
            "content":    chunk["content"],
            "embedding":  vec,
        }
        for chunk, vec in zip(chunks, vectors)
    ]
    client.table("meeting_chunks").insert(rows).execute()
    print(f"[RAG] Indexed {len(rows)} chunks for {meeting_id}")
    return len(rows)


def _attach_meeting_metadata(hits: list[dict], user_id: str | None = None) -> list[dict]:
    """Enrich chunk hits with `started_at` and `meeting_title`."""
    meeting_ids = list({h["meeting_id"] for h in hits if h.get("meeting_id")})
    meta_by_id: dict[str, dict] = {}
    client = meeting_service.get_supabase_client()

    if client is not None and meeting_ids:
        rows = (
            client.table("meetings")
            .select("id, started_at, title")
            .in_("id", meeting_ids)
            .execute()
            .data
            or []
        )
        meta_by_id = {r["id"]: r for r in rows}
    else:
        for m in meeting_service.list_meetings(user_id=user_id):
            if m["id"] in meeting_ids:
                meta_by_id[m["id"]] = m

    enriched: list[dict] = []
    for h in hits:
        meta = meta_by_id.get(h["meeting_id"], {})
        start_sec = float(h.get("start_sec", 0.0))
        enriched.append({
            "meeting_id":    h["meeting_id"],
            "meeting_title": meta.get("title"),
            "started_at":    meta.get("started_at"),
            "speaker":       h.get("speaker", "unknown"),
            "start_sec":     start_sec,
            "timestamp":     _format_timestamp(start_sec),
            "content":       h.get("content", ""),
            "similarity":    round(float(h.get("similarity", 0.0)), 4),
        })
    return enriched


def _fallback_keyword_search(query: str, user_id: str | None, top_k: int) -> list[dict]:
    """Simple keyword overlap search when running without Supabase pgvector."""
    tokens = {t for t in re.findall(r"\w+", query.lower()) if len(t) > 2}
    meetings = meeting_service.list_meetings_full(user_id=user_id)
    scored: list[dict] = []

    for m in meetings:
        chunks = _build_chunks(
            m.get("transcript"),
            summary=m.get("summary"),
            decisions=m.get("decisions"),
            screen_notes=m.get("screen_notes"),
        )
        for ch in chunks:
            words = set(re.findall(r"\w+", ch["content"].lower()))
            overlap = len(tokens & words) if tokens else 1
            if overlap > 0:
                scored.append({
                    "meeting_id": m["id"],
                    "speaker":    ch["speaker"],
                    "start_sec":  ch["start_sec"],
                    "content":    ch["content"],
                    "similarity": round(overlap / max(1, len(tokens)), 4),
                })

    scored.sort(key=lambda r: r["similarity"], reverse=True)
    return _attach_meeting_metadata(scored[:top_k], user_id=user_id)


def search_meetings(query: str, user_id: str | None = None, top_k: int = 6) -> list[dict]:
    """Semantic search across all meetings accessible to `user_id`."""
    clean_query = (query or "").strip()
    if not clean_query:
        return []

    client = meeting_service.get_supabase_client()
    if client is not None and llm_service._client is not None:
        query_vec = _embed_texts([clean_query], task_type="RETRIEVAL_QUERY")[0]
        res = client.rpc(
            "match_meeting_chunks",
            {
                "query_embedding": query_vec,
                "match_user_id":   user_id or "anonymous",
                "match_count":     max(1, min(top_k, 20)),
            },
        ).execute()
        return _attach_meeting_metadata(res.data or [], user_id=user_id)

    return _fallback_keyword_search(clean_query, user_id=user_id, top_k=top_k)


def reindex_user_meetings(user_id: str | None = None) -> dict:
    """Index all ended/transcribed meetings belonging to `user_id`."""
    meetings = meeting_service.list_meetings_full(user_id=user_id)
    indexed_meetings = 0
    indexed_chunks = 0
    for m in meetings:
        if not m.get("transcript") and not m.get("summary") and not m.get("screen_notes"):
            continue
        count = index_meeting(
            m["id"],
            user_id=m.get("user_id", "anonymous"),
            transcript=m.get("transcript"),
            summary=m.get("summary"),
            decisions=m.get("decisions"),
            screen_notes=m.get("screen_notes"),
        )
        if count > 0:
            indexed_meetings += 1
            indexed_chunks += count
    return {"meetings_indexed": indexed_meetings, "chunks_indexed": indexed_chunks}


def answer_all_meetings(question: str, user_id: str | None = None, top_k: int = 6) -> dict:
    """Retrieve matching chunks across all meetings and synthesize a cited answer via Gemini."""
    clean_q = (question or "").strip()
    if not clean_q:
        return {"answer": "Question cannot be empty.", "sources": []}

    hits = search_meetings(clean_q, user_id=user_id, top_k=top_k)
    if not hits:
        return {
            "answer": "No matching meeting records were found. Record or index a meeting first.",
            "sources": [],
        }

    if llm_service._client is None:
        return {
            "answer": "[MOCK] Gemini API key not set. Add GEMINI_API_KEY to backend/.env",
            "sources": hits[:2],
        }

    context_blocks = []
    for idx, h in enumerate(hits, 1):
        label = h.get("meeting_title") or h["meeting_id"]
        date_str = (h.get("started_at") or "")[:10]
        context_blocks.append(
            f"[{idx}] Meeting: {label} ({h['meeting_id']}) | Date: {date_str} | "
            f"Time: {h['timestamp']} | Speaker(s): {h['speaker']}\n{h['content']}"
        )

    prompt = f"""You are Echo, an expert cross-meeting AI assistant.
Answer the user's question using ONLY the retrieved meeting excerpts below.

RETRIEVED EXCERPTS:
{chr(10).join(context_blocks)}

QUESTION: {clean_q}

Return ONLY a valid JSON object with exactly these keys:
{{
  "answer": "concise, factual answer citing which meeting/speaker said what",
  "used_indices": [1, 2]
}}

Rules:
- Only cite excerpt numbers in "used_indices" that directly support your answer.
- If the excerpts do not contain the answer, set "answer" to "This was not discussed in your recorded meetings." and "used_indices" to [].
- Return valid JSON only, no markdown fences."""

    try:
        raw = llm_service._call_gemini(prompt).strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        parsed = json.loads(raw)
        used = parsed.get("used_indices") or []
        sources = []
        seen = set()
        for idx in used:
            if isinstance(idx, int) and 1 <= idx <= len(hits) and idx not in seen:
                seen.add(idx)
                sources.append(hits[idx - 1])
        return {
            "answer":  parsed.get("answer") or "No answer returned.",
            "sources": sources,
        }
    except Exception as e:
        print(f"[RAG] answer_all_meetings error: {e}")
        return {
            "answer": "Failed to generate cross-meeting answer — see server logs.",
            "sources": [],
        }
