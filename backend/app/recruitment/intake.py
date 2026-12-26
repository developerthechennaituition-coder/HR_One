"""Shared candidate intake for channels outside HR: employee referrals, the careers page and bulk import."""
from __future__ import annotations

import re
from datetime import timedelta

from bson import Binary
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from app.recruitment.common import (
    RESUME_MAX_BYTES, applications_collection, candidate_files_collection, candidates_collection, clean_text,
    utc_now,
)


def detect_resume(content: bytes, filename: str) -> tuple[str, str]:
    if not content:
        raise HTTPException(422, "The resume file is empty.")
    if len(content) > RESUME_MAX_BYTES:
        raise HTTPException(413, "Resume must be smaller than 5 MB.")
    from app.recruitment.candidates import _detect_resume_type

    safe_name = clean_text(re.sub(r"[\\/\r\n\"]", "_", filename or "resume"), 150) or "resume"
    return safe_name, _detect_resume_type(content, safe_name)


def store_resume(candidate: dict, content: bytes, filename: str, mime: str, uploaded_by: str | None) -> None:
    now = utc_now()
    file_id = candidate_files_collection.insert_one({
        "candidate_id": candidate["_id"], "kind": "resume", "file_name": filename, "content_type": mime,
        "size": len(content), "data": Binary(content), "uploaded_by": uploaded_by, "uploaded_at": now,
    }).inserted_id
    previous = (candidate.get("resume") or {}).get("file_id")
    candidates_collection.update_one({"_id": candidate["_id"]}, {"$set": {
        "resume": {"file_id": file_id, "file_name": filename, "content_type": mime, "size": len(content), "uploaded_at": now},
        "updated_at": now,
    }})
    if previous:
        candidate_files_collection.delete_one({"_id": previous})


def find_existing(mobile: str | None, email: str | None) -> dict | None:
    from app.recruitment.candidates import find_duplicates

    matches = find_duplicates(mobile, email)
    return matches[0] if matches else None


def insert_candidate(document: dict) -> dict:
    now = utc_now()
    document = {"resume": None, "created_at": now, "updated_at": now, **document}
    try:
        document["_id"] = candidates_collection.insert_one(document).inserted_id
    except DuplicateKeyError as error:
        raise HTTPException(409, "A candidate with this mobile number or email already exists.") from error
    return document


def add_application(candidate: dict, job: dict, owner_id: str | None, created_by: str | None, remark: str) -> dict | None:
    """Add the candidate to a job's pipeline; returns None if they are already in it."""
    now = utc_now()
    document = {
        "candidate_id": candidate["_id"], "job_id": job["_id"], "stage": "applied", "status": "active",
        "owner_id": owner_id, "rating": None, "unanswered_calls": 0, "call_count": 0, "last_call_at": None,
        "last_call_outcome": None, "next_followup_at": None, "selected_at": None, "selected_by": None,
        "status_reason": None, "created_by": created_by, "created_at": now, "updated_at": now, "last_activity_at": now,
        "timeline": [{"type": "created", "by": created_by, "at": now, "to": "applied", "remark": remark}],
    }
    try:
        document["_id"] = applications_collection.insert_one(document).inserted_id
    except DuplicateKeyError:
        return None
    return document


def default_owner(job: dict) -> str | None:
    recruiters = job.get("recruiter_ids") or []
    return recruiters[0] if recruiters else None


def notify_recruiters(job: dict, title: str, message: str, event_key: str) -> None:
    recipients = list(dict.fromkeys(job.get("recruiter_ids") or []))
    if not recipients:
        return
    try:
        from app.notifications import create_system_notification

        create_system_notification(title=title, message=message, validity=timedelta(days=14), event_key=event_key,
                                   user_ids=recipients, action_url="/recruitment/candidates")
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).exception("Recruitment intake notification failed.")
