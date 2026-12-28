"""
routes/question.py
───────────────────
"Ask Your Meeting" (single meeting) and Cross-Meeting RAG endpoints.

POST /api/meeting/{meeting_id}/question
POST /api/meetings/question
POST /api/meetings/reindex
"""

from fastapi import APIRouter, HTTPException, Header
from pydantic import BaseModel
from typing import Optional

import services.meeting_service as meeting_service
import services.llm_service as llm_service
import services.rag_service as rag_service

router = APIRouter(tags=["question"])


class QuestionRequest(BaseModel):
    question: str
    top_k: int = 6


@router.post("/api/meeting/{meeting_id}/question")
async def ask_question(
    meeting_id: str,
    body: QuestionRequest,
    x_user_id: Optional[str] = Header(None),
):
    """
    Answer a user's natural-language question about a specific meeting.
    Uses Gemini to search the transcript and generate a sourced answer.
    """
    if not body.question.strip():
        raise HTTPException(status_code=400, detail="Question cannot be empty.")

    meeting = meeting_service.get_meeting(meeting_id, user_id=x_user_id)
    if meeting is None:
        raise HTTPException(status_code=404, detail="Meeting not found or unauthorized.")

    transcript = meeting.get("transcript", [])
    screen_notes = meeting.get("screen_notes") or []
    if not transcript and not screen_notes:
        raise HTTPException(status_code=400, detail="No transcript available yet for this meeting.")

    result = llm_service.answer_question(transcript, body.question, screen_notes=screen_notes)

    return {
        "meeting_id": meeting_id,
        "question":   body.question,
        "answer":     result.get("answer"),
        "source":     result.get("source"),
    }


@router.post("/api/meetings/question")
async def ask_all_meetings(
    body: QuestionRequest,
    x_user_id: Optional[str] = Header(None),
):
    """Search across all meetings for the user via pgvector RAG and return a cited answer."""
    if not body.question.strip():
        raise HTTPException(status_code=400, detail="Question cannot be empty.")

    result = rag_service.answer_all_meetings(
        body.question,
        user_id=x_user_id,
        top_k=body.top_k,
    )
    return {
        "question": body.question,
        "answer":   result.get("answer"),
        "sources":  result.get("sources", []),
    }


@router.post("/api/meetings/reindex")
async def reindex_meetings(x_user_id: Optional[str] = Header(None)):
    """Backfill pgvector embeddings for existing meetings belonging to the user."""
    stats = rag_service.reindex_user_meetings(user_id=x_user_id)
    return stats
