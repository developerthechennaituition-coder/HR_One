"""Shared collections, permissions, constants and helpers for Recruitment (ATS)."""
from __future__ import annotations

import re
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from typing import Any

from bson import ObjectId
from fastapi import Header, HTTPException, status
from pymongo import ASCENDING, DESCENDING, ReturnDocument

from app.db.mongodb import db
from app.session import authenticate_token
from app.timezone import ORG_TIMEZONE

jobs_collection = db["recruitment_jobs"]
candidates_collection = db["candidates"]
candidate_files_collection = db["candidate_files"]
applications_collection = db["candidate_applications"]
calls_collection = db["candidate_calls"]
followups_collection = db["candidate_followups"]
counters_collection = db["recruitment_counters"]
interviews_collection = db["interviews"]
feedback_collection = db["interview_feedback"]
offers_collection = db["offers"]
preboarding_collection = db["preboarding"]
requisitions_collection = db["recruitment_requisitions"]
# Careers applications / referrals that match an existing candidate wait here for
# HR review instead of touching that candidate's profile.
submissions_collection = db["recruitment_submissions"]
users_collection = db["users"]
departments_collection = db["departments"]
designations_collection = db["designations"]

# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------
# HR Admin / Administrator run recruitment end to end. HOD (stored role
# "HR Manager") sees the jobs where they are the approving HOD and gives the
# final selection decision. Every other role has no access.
RECRUITER_ROLES = {"hr admin", "administrator"}
HOD_ROLES = {"hr manager", "hod", "head of department"}

# ---------------------------------------------------------------------------
# Pipeline vocabulary
# ---------------------------------------------------------------------------
STAGES: list[tuple[str, str]] = [
    ("applied", "Applied"),
    ("screening", "Screening Call"),
    ("shortlisted", "Shortlisted"),
    ("interview", "Interview"),
    ("hr_round", "HR Round"),
    ("selected", "Selected"),
    ("offered", "Offer Released"),
    ("offer_accepted", "Offer Accepted"),
    ("joined", "Joined"),
]
STAGE_KEYS = [key for key, _ in STAGES]
STAGE_LABELS = dict(STAGES)
# Stages that are only reachable after the HOD has selected the candidate.
POST_SELECTION_STAGES = {"offered", "offer_accepted", "joined"}

APPLICATION_STATUSES = {
    "active": "Active",
    "on_hold": "On Hold",
    "rejected": "Rejected",
    "withdrawn": "Withdrawn",
}
# Leaving the active pipeline always needs a reason so reports stay meaningful.
STATUSES_REQUIRING_REASON = {"on_hold", "rejected", "withdrawn"}

REJECTION_REASONS = [
    "Not reachable",
    "Not interested",
    "Skills mismatch",
    "Experience mismatch",
    "CTC expectation too high",
    "Notice period too long",
    "Location constraint",
    "Failed interview",
    "Communication",
    "Position filled",
    "Duplicate profile",
    "Other",
]

CALL_OUTCOMES: dict[str, dict[str, Any]] = {
    "connected_interested": {"label": "Connected - Interested", "connected": True},
    "connected_not_interested": {"label": "Connected - Not interested", "connected": True},
    "call_back": {"label": "Call back requested", "connected": True},
    "no_answer": {"label": "No answer", "connected": False},
    "busy": {"label": "Busy", "connected": False},
    "switched_off": {"label": "Switched off", "connected": False},
    "not_reachable": {"label": "Not reachable", "connected": False},
    "wrong_number": {"label": "Wrong number", "connected": False},
}
# After this many consecutive unanswered calls the application is flagged so
# HR can decide whether to put it on hold.
UNANSWERED_CALL_FLAG_THRESHOLD = 3

FOLLOWUP_TYPES = {"call": "Call", "whatsapp": "WhatsApp", "email": "Email", "other": "Other"}

CANDIDATE_SOURCES = [
    "Naukri", "LinkedIn", "Indeed", "Referral", "Walk-in", "Consultant",
    "Company Website", "Campus", "Social Media", "Other",
]

JOB_STATUSES = {"draft": "Draft", "open": "Open", "on_hold": "On Hold", "closed": "Closed", "filled": "Filled"}
WORK_MODES = ["Work From Office", "Work From Home", "Hybrid"]
EMPLOYMENT_TYPES = ["Full Time", "Part Time", "Contract", "Internship"]
PRIORITIES = ["Low", "Medium", "High", "Critical"]

RESUME_MAX_BYTES = 5 * 1024 * 1024

# ---------------------------------------------------------------------------
# Interviews (Phase 2)
# ---------------------------------------------------------------------------
INTERVIEW_MODES = {"in_person": "In person", "video": "Video call", "phone": "Phone"}
INTERVIEW_STATUSES = {
    "scheduled": "Scheduled",
    "completed": "Completed",
    "cancelled": "Cancelled",
    "no_show": "No-show",
}
INTERVIEW_RESULTS = {"pass": "Passed", "hold": "On hold", "fail": "Not selected"}
RECOMMENDATIONS = {
    "strong_hire": "Strong hire",
    "hire": "Hire",
    "hold": "Hold",
    "no_hire": "No hire",
}
DEFAULT_CRITERIA = ["Technical skills", "Problem solving", "Communication", "Attitude", "Culture fit"]
DEFAULT_ROUNDS = [
    {"key": "technical", "name": "Technical Round", "mode": "video", "duration_minutes": 60, "default_panel_ids": [], "criteria": DEFAULT_CRITERIA},
    {"key": "manager", "name": "Manager Round", "mode": "in_person", "duration_minutes": 45, "default_panel_ids": [], "criteria": DEFAULT_CRITERIA},
]
# Stages from which a candidate may be interviewed (shortlist first).
INTERVIEWABLE_STAGES = {"shortlisted", "interview", "hr_round"}
FEEDBACK_REMINDER_AFTER = timedelta(hours=24)
FEEDBACK_ESCALATE_AFTER = timedelta(hours=48)


# ---------------------------------------------------------------------------
# Offers & pre-boarding (Phase 3)
# ---------------------------------------------------------------------------
OFFER_STATUSES = {
    "pending_approval": "Awaiting HOD approval",
    "approved": "Ready to send",
    "rejected": "Rejected by HOD",
    "sent": "Sent to candidate",
    "accepted": "Accepted",
    "declined": "Declined",
    "expired": "Expired",
    "withdrawn": "Withdrawn",
    "superseded": "Replaced by a revised offer",
}
# Offers that still count as "the" live offer for an application.
LIVE_OFFER_STATUSES = {"pending_approval", "approved", "sent", "accepted"}
OFFER_DECLINE_REASONS = [
    "Accepted another offer", "Compensation", "Counter-offer from current employer", "Location",
    "Role or responsibilities", "Joining date", "Personal reasons", "Other",
]
PREBOARDING_DOCUMENTS = [
    {"key": "photo", "label": "Passport-size photograph", "required": True},
    {"key": "aadhaar", "label": "Aadhaar card", "required": True},
    {"key": "pan", "label": "PAN card", "required": True},
    {"key": "education", "label": "Highest education certificate", "required": True},
    {"key": "bank_proof", "label": "Bank proof (cancelled cheque / passbook)", "required": True},
    {"key": "experience", "label": "Experience / relieving letter", "required": False},
    {"key": "payslips", "label": "Last 3 months payslips", "required": False},
    {"key": "address_proof", "label": "Address proof", "required": False},
]
DOCUMENT_STATUSES = {"missing": "Not uploaded", "uploaded": "Awaiting verification", "verified": "Verified", "rejected": "Re-upload requested"}
PREBOARDING_STATUSES = {
    "not_started": "Not started", "in_progress": "In progress", "submitted": "Submitted for verification",
    "verified": "Verified", "changes_requested": "Changes requested",
}
PREBOARDING_MAX_BYTES = 5 * 1024 * 1024
PORTAL_VALID_AFTER_JOINING = timedelta(days=30)


def job_rounds(job: dict) -> list[dict]:
    """A job's interview rounds; jobs created before Phase 2 use the defaults."""
    rounds = job.get("rounds")
    return [dict(item) for item in (rounds if rounds else DEFAULT_ROUNDS)]


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def org_today() -> date:
    return datetime.now(ORG_TIMEZONE).date()


def org_day_bounds(day: date) -> tuple[datetime, datetime]:
    """Return the UTC start/end instants of an organization-local calendar day."""
    start = datetime.combine(day, datetime_time.min, tzinfo=ORG_TIMEZONE)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """Treat naive datetimes as organization-local time and normalize to UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=ORG_TIMEZONE)
    return value.astimezone(timezone.utc)


def _aware(value: Any) -> Any:
    # PyMongo returns naive UTC datetimes unless tz_aware is configured.
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
def role_of(user: dict | None) -> str:
    return str((user or {}).get("role", "")).strip().casefold()


def is_recruiter(user: dict | None) -> bool:
    return role_of(user) in RECRUITER_ROLES


def is_hod(user: dict | None) -> bool:
    return role_of(user) in HOD_ROLES


def current_user(authorization: str | None = Header(default=None)) -> dict:
    if not isinstance(authorization, str) or not authorization:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
    scheme, _, token = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not token.strip():
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")
    user = authenticate_token(token.strip())
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired. Please login again.")
    return user


def recruitment_reader(authorization: str | None = Header(default=None)) -> dict:
    user = current_user(authorization)
    if not (is_recruiter(user) or is_hod(user)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have access to Recruitment.")
    return user


def recruitment_manager(authorization: str | None = Header(default=None)) -> dict:
    user = current_user(authorization)
    if not is_recruiter(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only HR Admin can manage recruitment.")
    return user


def user_id_of(user: dict) -> str:
    return str(user["_id"])


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------
def parse_oid(value: str | None, label: str) -> ObjectId:
    if not value or not ObjectId.is_valid(str(value)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{label} not found")
    return ObjectId(str(value))


def clean_text(value: Any, max_length: int = 500) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:max_length]


def normalize_mobile(value: str | None) -> str:
    """Return a comparable mobile number: digits only, Indian +91/0 prefix removed."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def validate_mobile(value: str | None, *, required: bool = True) -> str | None:
    digits = normalize_mobile(value)
    if not digits:
        if required:
            raise HTTPException(422, "Mobile number is required.")
        return None
    if not 10 <= len(digits) <= 15:
        raise HTTPException(422, "Enter a valid mobile number (10 to 15 digits).")
    return digits


def normalize_email(value: str | None) -> str | None:
    email = str(value or "").strip().lower()
    if not email:
        return None
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(422, "Enter a valid email address.")
    return email


def serialize(value: Any) -> Any:
    """Recursively convert Mongo values into JSON-safe values."""
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return _aware(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {("id" if key == "_id" else key): serialize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [serialize(item) for item in value]
    return value


def next_sequence(name: str) -> int:
    record = counters_collection.find_one_and_update(
        {"_id": name},
        {"$inc": {"value": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(record["value"])


def user_brief(user_id: str | None, cache: dict[str, dict | None] | None = None) -> dict | None:
    if not user_id:
        return None
    key = str(user_id)
    if cache is not None and key in cache:
        return cache[key]
    record = None
    if ObjectId.is_valid(key):
        record = users_collection.find_one({"_id": ObjectId(key)}, {"name": 1, "employee_id": 1, "role": 1})
    brief = {"id": key, "name": record.get("name"), "employee_id": record.get("employee_id")} if record else None
    if cache is not None:
        cache[key] = brief
    return brief


def users_by_role(roles: set[str]) -> list[dict]:
    pattern = "^(" + "|".join(re.escape(role) for role in roles) + ")$"
    records = users_collection.find(
        {"is_active": True, "role": {"$regex": pattern, "$options": "i"}},
        {"name": 1, "employee_id": 1, "role": 1},
    ).sort("name", ASCENDING)
    return [{"id": str(record["_id"]), "name": record.get("name"), "employee_id": record.get("employee_id"), "role": record.get("role")} for record in records]


def active_user_ids_with_roles(user_ids: list[str], roles: set[str]) -> set[str]:
    valid = [ObjectId(value) for value in user_ids if ObjectId.is_valid(str(value))]
    if not valid:
        return set()
    return {
        str(record["_id"])
        for record in users_collection.find({"_id": {"$in": valid}, "is_active": True}, {"role": 1})
        if role_of(record) in roles
    }


def job_scope_query(user: dict) -> dict:
    """Jobs visible to a user: all for recruiters, only their own for an HOD."""
    if is_recruiter(user):
        return {}
    return {"hod_id": user_id_of(user)}


def visible_job_ids(user: dict) -> list[ObjectId] | None:
    """None means unrestricted."""
    if is_recruiter(user):
        return None
    return [record["_id"] for record in jobs_collection.find(job_scope_query(user), {"_id": 1})]


def ensure_recruitment_indexes() -> None:
    candidates_collection.create_index(
        [("mobile", ASCENDING)], unique=True,
        partialFilterExpression={"mobile": {"$type": "string"}}, name="candidate_mobile_unique",
    )
    candidates_collection.create_index(
        [("email", ASCENDING)], unique=True,
        partialFilterExpression={"email": {"$type": "string"}}, name="candidate_email_unique",
    )
    candidates_collection.create_index([("created_at", DESCENDING)])
    applications_collection.create_index(
        [("candidate_id", ASCENDING), ("job_id", ASCENDING)], unique=True, name="application_candidate_job_unique",
    )
    applications_collection.create_index([("job_id", ASCENDING), ("stage", ASCENDING), ("status", ASCENDING)])
    calls_collection.create_index([("application_id", ASCENDING), ("called_at", DESCENDING)])
    calls_collection.create_index([("called_by", ASCENDING), ("called_at", DESCENDING)])
    followups_collection.create_index([("assigned_to", ASCENDING), ("status", ASCENDING), ("due_at", ASCENDING)])
    followups_collection.create_index([("application_id", ASCENDING), ("status", ASCENDING)])
    followups_collection.create_index([("status", ASCENDING), ("reminded_at", ASCENDING), ("due_at", ASCENDING)])
    candidate_files_collection.create_index([("candidate_id", ASCENDING)])
    jobs_collection.create_index([("status", ASCENDING), ("created_at", DESCENDING)])
    jobs_collection.create_index([("hod_id", ASCENDING)])
    jobs_collection.create_index([("job_code", ASCENDING)], unique=True)
    interviews_collection.create_index([("application_id", ASCENDING), ("round_key", ASCENDING), ("status", ASCENDING)])
    interviews_collection.create_index([("panel.user_id", ASCENDING), ("scheduled_start", ASCENDING)])
    interviews_collection.create_index([("job_id", ASCENDING), ("scheduled_start", ASCENDING)])
    interviews_collection.create_index([("status", ASCENDING), ("scheduled_start", ASCENDING)])
    interviews_collection.create_index([("candidate_id", ASCENDING), ("status", ASCENDING)])
    feedback_collection.create_index([("interview_id", ASCENDING), ("panelist_id", ASCENDING)], unique=True)
    feedback_collection.create_index([("application_id", ASCENDING)])
    offers_collection.create_index([("application_id", ASCENDING), ("version", DESCENDING)])
    offers_collection.create_index([("portal_token_hash", ASCENDING)], unique=True,
                                   partialFilterExpression={"portal_token_hash": {"$type": "string"}}, name="offer_portal_token_unique")
    offers_collection.create_index([("status", ASCENDING), ("expires_at", ASCENDING)])
    preboarding_collection.create_index([("application_id", ASCENDING)], unique=True)
    requisitions_collection.create_index([("status", ASCENDING), ("created_at", DESCENDING)])
    requisitions_collection.create_index([("requested_by", ASCENDING), ("created_at", DESCENDING)])
    requisitions_collection.create_index([("hod_id", ASCENDING), ("status", ASCENDING)])
    candidates_collection.create_index([("referrer_user_id", ASCENDING), ("created_at", DESCENDING)])
    submissions_collection.create_index([("status", ASCENDING), ("created_at", DESCENDING)])
    submissions_collection.create_index([("referrer_user_id", ASCENDING), ("created_at", DESCENDING)])
