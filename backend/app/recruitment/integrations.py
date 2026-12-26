"""Status and connection test for the optional Phase 5 integrations."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from app.recruitment import calendar_sync, resume_parser
from app.recruitment.common import recruitment_manager, recruitment_reader

router = APIRouter()


def integration_status() -> dict:
    return {
        "resume_parsing": {"enabled": resume_parser.parsing_enabled(), "model": resume_parser.parsing_model()},
        "calendar": calendar_sync.status(),
    }


@router.get("/integrations/status")
def get_integration_status(_user: dict = Depends(recruitment_reader)):
    return integration_status()


@router.post("/integrations/calendar/test")
def test_calendar(_user: dict = Depends(recruitment_manager)):
    """Check the calendar credentials without creating anything."""
    try:
        return calendar_sync.test_connection()
    except calendar_sync.CalendarSyncError as error:
        raise HTTPException(502, str(error)) from error
