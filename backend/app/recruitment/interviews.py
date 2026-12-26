"""Interview rounds: scheduling, conflicts, panel feedback, results and reminders.

Access model
* HR Admin (recruiter): everything.
* The job's HOD: schedule / reschedule / cancel / record results for their jobs.
* Panelists (any active employee on the panel): see their own interviews, the
  candidate's resume and non-salary profile, and submit one scorecard.

Feedback is blind: a panelist who has not yet submitted their own scorecard for
an interview cannot see anyone else's feedback for that candidate.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any, Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.recruitment import calendar_sync, mailer
from app.recruitment.common import (
    FEEDBACK_ESCALATE_AFTER, FEEDBACK_REMINDER_AFTER, INTERVIEWABLE_STAGES, INTERVIEW_MODES, INTERVIEW_RESULTS,
    INTERVIEW_STATUSES, RECOMMENDATIONS, STAGE_LABELS, _aware, applications_collection, as_utc,
    candidates_collection, clean_text, current_user, feedback_collection, followups_collection, interviews_collection,
    is_hod, is_recruiter, job_rounds, jobs_collection, org_day_bounds, parse_oid, serialize, user_brief, user_id_of,
    users_collection, utc_now, visible_job_ids,
)
from app.timezone import ORG_TIMEZONE

router = APIRouter()
logger = logging.getLogger(__name__)

SCHEDULE_PAST_GRACE = timedelta(minutes=10)
SCHEDULE_MAX_AHEAD = timedelta(days=180)
NOTIFICATION_VALIDITY = timedelta(days=7)


# ---------------------------------------------------------------------------
# Payloads
# ---------------------------------------------------------------------------
class InterviewSlot(BaseModel):
    scheduled_at: datetime
    duration_minutes: int = Field(default=60, ge=15, le=480)
    mode: Literal["in_person", "video", "phone"] = "video"
    location: str | None = Field(default=None, max_length=300)
    meeting_link: str | None = Field(default=None, max_length=500)
    panel_ids: list[str] = Field(min_length=1, max_length=10)
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("meeting_link")
    @classmethod
    def _https_link(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if value and not value.lower().startswith("https://"):
            raise ValueError("Meeting link must start with https://")
        return value or None


class SchedulePayload(InterviewSlot):
    round_key: str = Field(min_length=1, max_length=40)
    ignore_conflicts: bool = False
    notify_candidate: bool = True


class ConflictCheckPayload(BaseModel):
    application_id: str
    scheduled_at: datetime
    duration_minutes: int = Field(default=60, ge=15, le=480)
    panel_ids: list[str] = Field(default_factory=list, max_length=10)
    exclude_interview_id: str | None = None


class ReschedulePayload(InterviewSlot):
    reason: str = Field(min_length=2, max_length=500)
    ignore_conflicts: bool = False
    notify_candidate: bool = True


class ReasonPayload(BaseModel):
    reason: str = Field(min_length=2, max_length=500)
    notify_candidate: bool = True


class ResultPayload(BaseModel):
    result: Literal["pass", "hold", "fail"]
    remark: str | None = Field(default=None, max_length=2000)


class FeedbackPayload(BaseModel):
    scores: dict[str, int]
    recommendation: Literal["strong_hire", "hire", "hold", "no_hire"]
    strengths: str | None = Field(default=None, max_length=3000)
    concerns: str | None = Field(default=None, max_length=3000)
    comments: str | None = Field(default=None, max_length=3000)

    @field_validator("scores")
    @classmethod
    def _score_range(cls, value: dict[str, int]) -> dict[str, int]:
        if any(not isinstance(score, int) or not 1 <= score <= 5 for score in value.values()):
            raise ValueError("Each score must be between 1 and 5.")
        return value


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _load_users(user_ids: list[str]) -> dict[str, dict]:
    valid = [ObjectId(value) for value in user_ids if ObjectId.is_valid(str(value))]
    return {
        str(record["_id"]): record
        for record in users_collection.find({"_id": {"$in": valid}, "is_active": True})
    }


def _validate_panel(panel_ids: list[str]) -> list[str]:
    panel = list(dict.fromkeys(str(value) for value in panel_ids))
    users = _load_users(panel)
    missing = [value for value in panel if value not in users]
    if missing:
        raise HTTPException(422, "Every panel member must be an active employee.")
    return panel


def _validate_slot(slot: InterviewSlot) -> tuple[datetime, datetime]:
    start = as_utc(slot.scheduled_at)
    now = utc_now()
    if start < now - SCHEDULE_PAST_GRACE:
        raise HTTPException(422, "Interview time must be in the future.")
    if start > now + SCHEDULE_MAX_AHEAD:
        raise HTTPException(422, "Interviews can be scheduled up to 6 months ahead.")
    if slot.mode == "in_person" and not clean_text(slot.location):
        raise HTTPException(422, "Enter the venue for an in-person interview.")
    if slot.mode == "video" and not slot.meeting_link and not calendar_sync.auto_meeting_link():
        raise HTTPException(422, "Enter the meeting link for a video interview.")
    return start, start + timedelta(minutes=slot.duration_minutes)


def _job_hod(job: dict, user: dict) -> bool:
    return is_hod(user) and job.get("hod_id") == user_id_of(user)


def _can_coordinate(job: dict, user: dict) -> bool:
    """Schedule, reschedule, cancel and record results."""
    return is_recruiter(user) or _job_hod(job, user)


def _panel_ids(interview: dict) -> list[str]:
    return [member["user_id"] for member in interview.get("panel", [])]


def _is_panelist(interview: dict, user: dict) -> bool:
    return user_id_of(user) in _panel_ids(interview)


def _org_local(value: datetime) -> datetime:
    return _aware(value).astimezone(ORG_TIMEZONE)


def _when_text(start: datetime, end: datetime) -> str:
    local_start, local_end = _org_local(start), _org_local(end)
    return f"{local_start.strftime('%a, %d %b %Y %I:%M %p')} – {local_end.strftime('%I:%M %p')} ({ORG_TIMEZONE.key})"


def _get_application_and_job(application_id: str) -> tuple[dict, dict]:
    app = applications_collection.find_one({"_id": parse_oid(application_id, "Application")})
    if not app:
        raise HTTPException(404, "Application not found")
    job = jobs_collection.find_one({"_id": app["job_id"]})
    if not job:
        raise HTTPException(404, "Application not found")
    return app, job


def _get_interview(interview_id: str, user: dict, *, allow_panelist: bool = True) -> tuple[dict, dict]:
    interview = interviews_collection.find_one({"_id": parse_oid(interview_id, "Interview")})
    if not interview:
        raise HTTPException(404, "Interview not found")
    job = jobs_collection.find_one({"_id": interview["job_id"]}) or {}
    visible = visible_job_ids(user) if (is_recruiter(user) or is_hod(user)) else []
    allowed = (
        is_recruiter(user)
        or (visible is not None and interview["job_id"] in visible)
        or (allow_panelist and _is_panelist(interview, user))
    )
    if not allowed:
        raise HTTPException(404, "Interview not found")
    return interview, job


def _timeline(app_id: ObjectId, user: dict, remark: str, **values) -> None:
    entry = {"type": "interview", "by": user_id_of(user), "at": utc_now(), "remark": remark,
             **{key: value for key, value in values.items() if value is not None}}
    applications_collection.update_one(
        {"_id": app_id}, {"$push": {"timeline": entry}, "$set": {"last_activity_at": utc_now()}},
    )


def _notify(user_ids: list[str], title: str, message: str, event_key: str) -> None:
    if not user_ids:
        return
    try:
        from app.notifications import create_system_notification

        create_system_notification(
            title=title, message=message, validity=NOTIFICATION_VALIDITY,
            event_key=event_key, user_ids=list(dict.fromkeys(user_ids)), action_url="/my-interviews",
        )
    except Exception:  # noqa: BLE001 - notifications must never block interview actions
        logger.exception("Interview notification failed: %s", title)


def _emails_for(user_ids: list[str]) -> list[str]:
    users = _load_users(user_ids)
    return [str(record.get("work_email") or record.get("email") or "").strip() for record in users.values()]


def _sync_calendar(interview: dict, job: dict, candidate: dict, *, cancel_reason: str | None = None) -> dict:
    """Mirror the interview on the organizer's Google/Microsoft calendar (no-op unless configured).

    Never raises: a failure is stored on the interview and the HRMS email invites
    are used instead.
    """
    if not calendar_sync.sync_enabled():
        return interview
    current = interview.get("calendar_event") or {}
    now = utc_now()
    update: dict[str, Any] = {}
    try:
        if cancel_reason is not None:
            if not current.get("event_id"):
                return interview
            calendar_sync.cancel_event(current["event_id"], cancel_reason)
            update["calendar_event"] = {**current, "cancelled_at": now, "error": None}
        else:
            start, end = _aware(interview["scheduled_start"]), _aware(interview["scheduled_end"])
            create_meeting = interview.get("mode") == "video" and not interview.get("meeting_link") and calendar_sync.auto_meeting_link()
            result = calendar_sync.upsert_event({
                "title": f"Interview: {candidate.get('name')} — {interview.get('round_name')} ({job.get('title')})",
                "description": (f"{interview.get('round_name')} for {job.get('title')} ({job.get('job_code')}).\n"
                                f"Candidate: {candidate.get('name')}\nMode: {INTERVIEW_MODES.get(interview.get('mode'))}\n"
                                "Open 'My Interviews' in HRMS for the resume and the feedback form."),
                "start": start, "end": end, "attendees": [email for email in _emails_for(_panel_ids(interview)) if email],
                "location": interview.get("location") or interview.get("meeting_link"),
            }, current.get("event_id") if current.get("provider") == calendar_sync.provider_name() else None,
                create_meeting=create_meeting)
            update["calendar_event"] = {"provider": calendar_sync.provider_name(), "event_id": result["event_id"],
                                        "join_url": result.get("join_url"), "synced_at": now, "error": None}
            if create_meeting and result.get("join_url"):
                update["meeting_link"] = result["join_url"]
                update["meeting_link_auto"] = True
    except calendar_sync.CalendarSyncError as error:
        logger.warning("Calendar sync failed for interview %s: %s", interview["_id"], error)
        update["calendar_event"] = {**current, "provider": calendar_sync.provider_name(), "error": str(error), "failed_at": now}
    except Exception:  # noqa: BLE001 - a calendar outage must never break scheduling
        logger.exception("Calendar sync crashed for interview %s", interview["_id"])
        update["calendar_event"] = {**current, "provider": calendar_sync.provider_name(), "error": "Unexpected calendar error", "failed_at": now}
    interviews_collection.update_one({"_id": interview["_id"]}, {"$set": update})
    return {**interview, **update}


def _send_invites(interview: dict, job: dict, candidate: dict, *, event: str, reason: str | None = None,
                  notify_candidate: bool = True) -> None:
    start, end = _aware(interview["scheduled_start"]), _aware(interview["scheduled_end"])
    cancelled = event == "cancelled"
    where = interview.get("meeting_link") or interview.get("location") or INTERVIEW_MODES.get(interview.get("mode"), "")
    verb = {"scheduled": "Interview scheduled", "rescheduled": "Interview rescheduled", "cancelled": "Interview cancelled"}[event]
    when = _when_text(start, end)
    uid = f"interview-{interview['_id']}@hrms"
    sequence = int(interview.get("sequence") or 0)
    panel_names = ", ".join(member.get("name") or "" for member in interview.get("panel", []))
    panel_body = (
        f"{verb}: {candidate.get('name')} for {job.get('title')} ({job.get('job_code')}) — {interview.get('round_name')}\n\n"
        f"When: {when}\nMode: {INTERVIEW_MODES.get(interview.get('mode'))}\nWhere: {where}\nPanel: {panel_names}\n"
        + (f"Reason: {reason}\n" if reason else "")
        + ("\nOpen 'My Interviews' in HRMS for the resume and the feedback form.\n" if not cancelled else "")
    )
    ics_panel = mailer.build_ics(
        uid=uid, sequence=sequence, start=start, end=end, cancelled=cancelled,
        summary=f"Interview: {candidate.get('name')} — {interview.get('round_name')}", description=panel_body, location=where,
    )
    synced = interview.get("calendar_event") or {}
    if not (synced.get("event_id") and not synced.get("error")):
        # Without calendar sync (or if it failed) the HRMS emails the panel its own invite.
        mailer.send_in_background(_emails_for(_panel_ids(interview)), f"{verb}: {candidate.get('name')} ({job.get('title')})", panel_body, ics_panel)
    if notify_candidate and candidate.get("email"):
        candidate_body = (
            f"Dear {candidate.get('name')},\n\n"
            + (f"Your interview for the {job.get('title')} position has been cancelled."
               if cancelled else f"Your {interview.get('round_name')} for the {job.get('title')} position is confirmed.")
            + f"\n\nWhen: {when}\nMode: {INTERVIEW_MODES.get(interview.get('mode'))}\n"
            + (f"Where: {where}\n" if not cancelled else "")
            + (f"\n{interview.get('notes')}\n" if interview.get("notes") and not cancelled else "")
            + "\nRegards,\nHR Team\n"
        )
        ics_candidate = mailer.build_ics(
            uid=uid, sequence=sequence, start=start, end=end, cancelled=cancelled,
            summary=f"Interview — {job.get('title')}", description=candidate_body, location=where,
        )
        mailer.send_in_background([candidate["email"]], f"{verb} — {job.get('title')}", candidate_body, ics_candidate)


# ---------------------------------------------------------------------------
# Conflicts
# ---------------------------------------------------------------------------
def find_conflicts(*, panel_ids: list[str], candidate_id: ObjectId, start: datetime, end: datetime,
                   exclude_interview_id: ObjectId | None = None) -> list[dict]:
    """Warnings HR should see before booking a slot. Never blocks on its own."""
    conflicts: list[dict] = []
    users = _load_users(panel_ids)
    local_start = _org_local(start)
    day: date = local_start.date()
    day_iso = day.isoformat()
    half = "first_half" if local_start.hour < 13 else "second_half"
    overlap = {"status": "scheduled", "scheduled_start": {"$lt": end}, "scheduled_end": {"$gt": start}}
    if exclude_interview_id:
        overlap["_id"] = {"$ne": exclude_interview_id}

    try:
        from app.attendance import company_weekly_off_weekdays
        weekly_offs = company_weekly_off_weekdays()
    except Exception:  # noqa: BLE001
        weekly_offs = set()
    try:
        from app.leave import PENDING_STATUSES as LEAVE_PENDING_STATUSES
    except Exception:  # noqa: BLE001
        LEAVE_PENDING_STATUSES = ("pending", "pending_hr_admin")
    # Every stage of a live leave request, so new approval stages are covered too.
    leave_statuses = ["approved", "partially_approved", *LEAVE_PENDING_STATUSES]

    for user_id in panel_ids:
        user = users.get(user_id)
        if not user:
            continue
        name = user.get("name") or "Panelist"
        for leave in applications_collection.database["leave_requests"].find({
            "user_id": user_id, "status": {"$in": leave_statuses},
            "from_date": {"$lte": day_iso}, "to_date": {"$gte": day_iso},
        }, {"status": 1, "day_part": 1, "leave_type_name": 1, "leave_type": 1}):
            part = leave.get("day_part") or "full_day"
            if part in {"first_half", "second_half"} and part != half:
                continue
            state = "approved" if leave.get("status") == "approved" else "pending approval"
            conflicts.append({"type": "leave", "user_id": user_id, "name": name,
                              "message": f"{name} has leave ({state}) on {day.strftime('%d %b')}" + (" for this half of the day" if part != "full_day" else "") + "."})
        try:
            from app.leave import _holiday_names
            holiday = _holiday_names(user, day, day).get(day)
        except Exception:  # noqa: BLE001
            holiday = None
        if holiday:
            conflicts.append({"type": "holiday", "user_id": user_id, "name": name, "message": f"{day.strftime('%d %b')} is a holiday for {name} ({holiday})."})
        elif day.weekday() in weekly_offs:
            conflicts.append({"type": "weekly_off", "user_id": user_id, "name": name, "message": f"{day.strftime('%A')} is a weekly off."})
        for other in interviews_collection.find({**overlap, "panel.user_id": user_id}, {"scheduled_start": 1, "round_name": 1}).limit(3):
            conflicts.append({"type": "panel_busy", "user_id": user_id, "name": name,
                              "message": f"{name} already has an interview at {_org_local(other['scheduled_start']).strftime('%I:%M %p')}."})
    for other in interviews_collection.find({**overlap, "candidate_id": candidate_id}, {"scheduled_start": 1, "round_name": 1}).limit(3):
        conflicts.append({"type": "candidate_busy", "message": f"The candidate already has an interview at {_org_local(other['scheduled_start']).strftime('%I:%M %p')} ({other.get('round_name')})."})
    # A weekly-off message is per day, not per person.
    unique: list[dict] = []
    seen: set[str] = set()
    for item in conflicts:
        if item["message"] not in seen:
            seen.add(item["message"])
            unique.append(item)
    return unique


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------
def _candidate_view(candidate: dict, include_salary: bool) -> dict:
    fields = ["name", "mobile", "email", "current_company", "current_designation", "total_experience",
              "relevant_experience", "notice_period_days", "current_location", "skills", "source"]
    if include_salary:
        fields += ["current_ctc", "expected_ctc"]
    data = {field: serialize(candidate.get(field)) for field in fields}
    data["id"] = str(candidate["_id"])
    data["has_resume"] = bool(candidate.get("resume"))
    return data


def _feedback_visible_to(user: dict, interviews: list[dict], job: dict) -> bool:
    """Blind feedback: a panelist with an unsubmitted scorecard sees no one else's (HR included)."""
    my_id = user_id_of(user)
    for interview in interviews:
        if interview.get("status") in {"cancelled", "no_show"}:
            continue
        for member in interview.get("panel", []):
            if member["user_id"] == my_id and member.get("feedback_status") != "submitted":
                return False
    if is_recruiter(user) or _job_hod(job, user):
        return True
    # Other panelists only see feedback once they have submitted their own.
    return any(member["user_id"] == my_id and member.get("feedback_status") == "submitted"
               for interview in interviews for member in interview.get("panel", []))


def public_feedback(record: dict, cache: dict | None = None) -> dict:
    data = serialize(record)
    data["panelist"] = user_brief(record.get("panelist_id"), cache)
    data["recommendation_label"] = RECOMMENDATIONS.get(record.get("recommendation"))
    return data


def public_interview(interview: dict, *, user: dict, job: dict | None = None, candidate: dict | None = None,
                     cache: dict | None = None, feedback: list[dict] | None = None, show_feedback: bool = False) -> dict:
    job = job or jobs_collection.find_one({"_id": interview["job_id"]}) or {}
    data = serialize({key: value for key, value in interview.items() if key not in {"history"}})
    data["status_label"] = INTERVIEW_STATUSES.get(interview.get("status"))
    data["mode_label"] = INTERVIEW_MODES.get(interview.get("mode"))
    data["result_label"] = INTERVIEW_RESULTS.get(interview.get("result")) if interview.get("result") else None
    data["result_by_user"] = user_brief(interview.get("result_by"), cache)
    data["job"] = {"id": str(job.get("_id")), "title": job.get("title"), "job_code": job.get("job_code"), "hod_id": job.get("hod_id")}
    data["history"] = [{**serialize(entry), "by_user": user_brief(entry.get("by"), cache)} for entry in interview.get("history", [])]
    if candidate is not None:
        data["candidate"] = _candidate_view(candidate, include_salary=is_recruiter(user) or _job_hod(job, user))
    my_id = user_id_of(user)
    me = next((member for member in interview.get("panel", []) if member["user_id"] == my_id), None)
    start = _aware(interview["scheduled_start"])
    data["is_panelist"] = me is not None
    data["my_feedback_status"] = me.get("feedback_status") if me else None
    data["can_coordinate"] = _can_coordinate(job, user)
    data["can_submit_feedback"] = bool(
        me and me.get("feedback_status") != "submitted"
        and interview.get("status") in {"scheduled", "completed"} and start <= utc_now()
    )
    data["feedback_pending_count"] = sum(1 for member in interview.get("panel", []) if member.get("feedback_status") != "submitted")
    if show_feedback and feedback is not None:
        data["feedback"] = [public_feedback(record, cache) for record in feedback]
    else:
        data["feedback"] = None  # hidden (blind) or not requested
    return data


def _interview_document(app: dict, job: dict, round_info: dict, slot: InterviewSlot, start: datetime,
                        end: datetime, panel: list[str], user: dict) -> dict:
    users = _load_users(panel)
    return {
        "application_id": app["_id"],
        "candidate_id": app["candidate_id"],
        "job_id": job["_id"],
        "round_key": round_info["key"],
        "round_name": round_info["name"],
        "round_index": next(index for index, item in enumerate(job_rounds(job)) if item["key"] == round_info["key"]),
        "criteria": list(round_info.get("criteria") or []),
        "mode": slot.mode,
        "location": clean_text(slot.location, 300) or None,
        "meeting_link": slot.meeting_link,
        "notes": (slot.notes or "").strip() or None,
        "scheduled_start": start,
        "scheduled_end": end,
        "duration_minutes": slot.duration_minutes,
        "panel": [{"user_id": value, "name": users[value].get("name"), "feedback_status": "pending", "submitted_at": None} for value in panel],
        "status": "scheduled",
        "result": None,
        "result_by": None,
        "result_at": None,
        "result_remark": None,
        "sequence": 0,
        "reminders": _reminder_flags(start),
        "created_by": user_id_of(user),
        "created_at": utc_now(),
        "updated_at": utc_now(),
        "history": [{"action": "scheduled", "by": user_id_of(user), "at": utc_now(), "start": start}],
    }


def _reminder_flags(start: datetime) -> dict:
    """Skip reminders whose moment has already passed when (re)scheduling."""
    now = utc_now()
    return {
        "day_before_at": now if start - now <= timedelta(hours=24) else None,
        "hour_before_at": now if start - now <= timedelta(hours=1) else None,
        "feedback_reminder_at": None,
        "feedback_escalated_at": None,
    }


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------
@router.post("/interviews/conflicts")
def check_conflicts(payload: ConflictCheckPayload, user: dict = Depends(current_user)):
    app, job = _get_application_and_job(payload.application_id)
    if not _can_coordinate(job, user):
        raise HTTPException(403, "You cannot schedule interviews for this job.")
    start = as_utc(payload.scheduled_at)
    exclude = ObjectId(payload.exclude_interview_id) if payload.exclude_interview_id and ObjectId.is_valid(payload.exclude_interview_id) else None
    panel = [value for value in payload.panel_ids if ObjectId.is_valid(str(value))]
    return {"conflicts": find_conflicts(panel_ids=panel, candidate_id=app["candidate_id"], start=start,
                                        end=start + timedelta(minutes=payload.duration_minutes), exclude_interview_id=exclude)}


def _round_gate(app: dict, job: dict, round_key: str) -> dict:
    rounds = job_rounds(job)
    index = next((position for position, item in enumerate(rounds) if item["key"] == round_key), None)
    if index is None:
        raise HTTPException(422, "Unknown interview round for this job.")
    if interviews_collection.find_one({"application_id": app["_id"], "round_key": round_key, "status": "scheduled"}, {"_id": 1}):
        raise HTTPException(409, f"{rounds[index]['name']} is already scheduled. Reschedule it instead.")
    if interviews_collection.find_one({"application_id": app["_id"], "round_key": round_key, "result": "pass"}, {"_id": 1}):
        raise HTTPException(409, f"The candidate has already passed {rounds[index]['name']}.")
    if index > 0:
        previous = rounds[index - 1]
        if not interviews_collection.find_one({"application_id": app["_id"], "round_key": previous["key"], "result": "pass"}, {"_id": 1}):
            raise HTTPException(409, f"The candidate must pass {previous['name']} first.")
    return rounds[index]


@router.post("/applications/{application_id}/interviews", status_code=201)
def schedule_interview(application_id: str, payload: SchedulePayload, user: dict = Depends(current_user)):
    app, job = _get_application_and_job(application_id)
    if not _can_coordinate(job, user):
        raise HTTPException(403, "You cannot schedule interviews for this job.")
    if app.get("status") != "active":
        raise HTTPException(409, "Only an active application can be interviewed.")
    if app.get("stage") not in INTERVIEWABLE_STAGES:
        raise HTTPException(409, "Shortlist the candidate before scheduling an interview.")
    round_info = _round_gate(app, job, payload.round_key)
    start, end = _validate_slot(payload)
    panel = _validate_panel(payload.panel_ids)
    conflicts = find_conflicts(panel_ids=panel, candidate_id=app["candidate_id"], start=start, end=end)
    if conflicts and not payload.ignore_conflicts:
        raise HTTPException(409, {"message": "This slot has conflicts. Review them or schedule anyway.", "conflicts": conflicts})

    document = _interview_document(app, job, round_info, payload, start, end, panel, user)
    document["_id"] = interviews_collection.insert_one(document).inserted_id

    if app.get("stage") != "interview":
        # Scheduling a round puts the candidate in the Interview stage.
        applications_collection.update_one({"_id": app["_id"]}, {"$set": {"stage": "interview", "updated_at": utc_now()},
                                                                 "$push": {"timeline": {
                                                                     "type": "move", "by": user_id_of(user), "at": utc_now(),
                                                                     "from_stage": app.get("stage"), "to_stage": "interview",
                                                                     "from_status": "active", "to_status": "active",
                                                                     "remark": f"{round_info['name']} scheduled",
                                                                 }}})
    _timeline(app["_id"], user, f"{round_info['name']} scheduled for {_when_text(start, end)}", interview_id=document["_id"])
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]}) or {}
    _notify(panel, f"Interview: {candidate.get('name')}",
            f"You are on the panel for {round_info['name']} — {job.get('title')} on {_when_text(start, end)}.",
            f"recruitment:interview:{document['_id']}:scheduled")
    document = _sync_calendar(document, job, candidate)
    _send_invites(document, job, candidate, event="scheduled", notify_candidate=payload.notify_candidate)
    return public_interview(document, user=user, job=job, candidate=candidate)


@router.post("/interviews/{interview_id}/reschedule")
def reschedule_interview(interview_id: str, payload: ReschedulePayload, user: dict = Depends(current_user)):
    interview, job = _get_interview(interview_id, user)
    if not _can_coordinate(job, user):
        raise HTTPException(403, "You cannot reschedule this interview.")
    if interview.get("status") != "scheduled":
        raise HTTPException(409, "Only a scheduled interview can be rescheduled.")
    if any(member.get("feedback_status") == "submitted" for member in interview.get("panel", [])):
        raise HTTPException(409, "Feedback has already been submitted for this interview; schedule a new round instead.")
    start, end = _validate_slot(payload)
    panel = _validate_panel(payload.panel_ids)
    conflicts = find_conflicts(panel_ids=panel, candidate_id=interview["candidate_id"], start=start, end=end,
                               exclude_interview_id=interview["_id"])
    if conflicts and not payload.ignore_conflicts:
        raise HTTPException(409, {"message": "This slot has conflicts. Review them or schedule anyway.", "conflicts": conflicts})
    users = _load_users(panel)
    previous_panel = set(_panel_ids(interview))
    reason = clean_text(payload.reason, 500)
    updated = interviews_collection.find_one_and_update(
        {"_id": interview["_id"], "status": "scheduled"},
        {"$set": {
            "scheduled_start": start, "scheduled_end": end, "duration_minutes": payload.duration_minutes,
            "mode": payload.mode, "location": clean_text(payload.location, 300) or None, "meeting_link": payload.meeting_link,
            "notes": (payload.notes or "").strip() or None,
            "panel": [{"user_id": value, "name": users[value].get("name"), "feedback_status": "pending", "submitted_at": None} for value in panel],
            "reminders": _reminder_flags(start), "updated_at": utc_now(),
        }, "$inc": {"sequence": 1},
            "$push": {"history": {"action": "rescheduled", "by": user_id_of(user), "at": utc_now(), "from": interview["scheduled_start"], "start": start, "reason": reason}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This interview was changed by someone else. Refresh and try again.")
    _timeline(interview["application_id"], user, f"{interview['round_name']} rescheduled to {_when_text(start, end)}", reason=reason)
    candidate = candidates_collection.find_one({"_id": interview["candidate_id"]}) or {}
    stamp = utc_now().strftime("%Y%m%d%H%M%S")
    _notify(panel, f"Interview rescheduled: {candidate.get('name')}",
            f"{interview['round_name']} — {job.get('title')} moved to {_when_text(start, end)}. Reason: {reason}",
            f"recruitment:interview:{interview['_id']}:rescheduled:{stamp}")
    updated = _sync_calendar(updated, job, candidate)
    removed = list(previous_panel - set(panel))
    if removed:
        # Panelists taken off the panel get a cancellation for their calendar.
        _notify(removed, f"Removed from interview panel: {candidate.get('name')}",
                f"You are no longer on the panel for {interview['round_name']} — {job.get('title')}.",
                f"recruitment:interview:{interview['_id']}:removed:{stamp}")
        removed_view = {**updated, "panel": [member for member in interview.get("panel", []) if member["user_id"] in removed]}
        _send_invites(removed_view, job, candidate, event="cancelled", reason="You were removed from the panel.", notify_candidate=False)
    _send_invites(updated, job, candidate, event="rescheduled", reason=reason, notify_candidate=payload.notify_candidate)
    return public_interview(updated, user=user, job=job, candidate=candidate)


def _close_without_result(interview_id: str, payload: ReasonPayload, user: dict, status: Literal["cancelled", "no_show"]) -> dict:
    interview, job = _get_interview(interview_id, user)
    if not _can_coordinate(job, user):
        raise HTTPException(403, "You cannot change this interview.")
    if interview.get("status") != "scheduled":
        raise HTTPException(409, "Only a scheduled interview can be changed.")
    if status == "no_show" and _aware(interview["scheduled_start"]) > utc_now():
        raise HTTPException(409, "A no-show can only be recorded after the interview start time.")
    reason = clean_text(payload.reason, 500)
    updated = interviews_collection.find_one_and_update(
        {"_id": interview["_id"], "status": "scheduled"},
        {"$set": {"status": status, "status_reason": reason, "updated_at": utc_now()}, "$inc": {"sequence": 1},
         "$push": {"history": {"action": status, "by": user_id_of(user), "at": utc_now(), "reason": reason}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This interview was changed by someone else. Refresh and try again.")
    label = "cancelled" if status == "cancelled" else "marked as no-show"
    _timeline(interview["application_id"], user, f"{interview['round_name']} {label}", reason=reason)
    candidate = candidates_collection.find_one({"_id": interview["candidate_id"]}) or {}
    _notify(_panel_ids(interview), f"Interview {label}: {candidate.get('name')}",
            f"{interview['round_name']} — {job.get('title')} on {_when_text(interview['scheduled_start'], interview['scheduled_end'])} was {label}. Reason: {reason}",
            f"recruitment:interview:{interview['_id']}:{status}")
    if status == "cancelled":
        updated = _sync_calendar(updated, job, candidate, cancel_reason=reason)
        _send_invites(updated, job, candidate, event="cancelled", reason=reason, notify_candidate=payload.notify_candidate)
    return public_interview(updated, user=user, job=job, candidate=candidate)


@router.post("/interviews/{interview_id}/cancel")
def cancel_interview(interview_id: str, payload: ReasonPayload, user: dict = Depends(current_user)):
    return _close_without_result(interview_id, payload, user, "cancelled")


@router.post("/interviews/{interview_id}/no-show")
def mark_no_show(interview_id: str, payload: ReasonPayload, user: dict = Depends(current_user)):
    return _close_without_result(interview_id, payload, user, "no_show")


def cancel_open_interviews(application_id: ObjectId, user: dict, reason: str) -> int:
    """Cancel every scheduled round of an application that left the pipeline."""
    cancelled = 0
    job_cache: dict = {}
    for interview in interviews_collection.find({"application_id": application_id, "status": "scheduled"}):
        updated = interviews_collection.find_one_and_update(
            {"_id": interview["_id"], "status": "scheduled"},
            {"$set": {"status": "cancelled", "status_reason": reason, "updated_at": utc_now()}, "$inc": {"sequence": 1},
             "$push": {"history": {"action": "cancelled", "by": user_id_of(user), "at": utc_now(), "reason": reason}}},
            return_document=ReturnDocument.AFTER,
        )
        if not updated:
            continue
        cancelled += 1
        job = job_cache.setdefault(interview["job_id"], jobs_collection.find_one({"_id": interview["job_id"]}) or {})
        candidate = candidates_collection.find_one({"_id": interview["candidate_id"]}) or {}
        _notify(_panel_ids(interview), f"Interview cancelled: {candidate.get('name')}",
                f"{interview['round_name']} — {job.get('title')} was cancelled. Reason: {reason}",
                f"recruitment:interview:{interview['_id']}:auto-cancelled")
        updated = _sync_calendar(updated, job, candidate, cancel_reason=reason)
        _send_invites(updated, job, candidate, event="cancelled", reason=reason, notify_candidate=False)
    return cancelled


# ---------------------------------------------------------------------------
# Feedback & results
# ---------------------------------------------------------------------------
@router.post("/interviews/{interview_id}/feedback", status_code=201)
def submit_feedback(interview_id: str, payload: FeedbackPayload, user: dict = Depends(current_user)):
    interview, job = _get_interview(interview_id, user)
    if not _is_panelist(interview, user):
        raise HTTPException(403, "Only panel members can submit feedback for this interview.")
    if interview.get("status") not in {"scheduled", "completed"}:
        raise HTTPException(409, "Feedback cannot be submitted for a cancelled or no-show interview.")
    if _aware(interview["scheduled_start"]) > utc_now():
        raise HTTPException(409, "Feedback opens when the interview starts.")
    criteria = interview.get("criteria") or []
    missing = [name for name in criteria if name not in payload.scores]
    unknown = [name for name in payload.scores if name not in criteria]
    if missing or unknown:
        raise HTTPException(422, "Score every criterion: " + ", ".join(criteria))
    scores = {name: payload.scores[name] for name in criteria}
    record = {
        "interview_id": interview["_id"],
        "application_id": interview["application_id"],
        "candidate_id": interview["candidate_id"],
        "job_id": interview["job_id"],
        "round_key": interview["round_key"],
        "round_name": interview["round_name"],
        "panelist_id": user_id_of(user),
        "scores": scores,
        "average_score": round(sum(scores.values()) / len(scores), 2) if scores else None,
        "recommendation": payload.recommendation,
        "strengths": (payload.strengths or "").strip() or None,
        "concerns": (payload.concerns or "").strip() or None,
        "comments": (payload.comments or "").strip() or None,
        "submitted_at": utc_now(),
    }
    try:
        record["_id"] = feedback_collection.insert_one(record).inserted_id
    except DuplicateKeyError as error:
        raise HTTPException(409, "You have already submitted feedback for this interview.") from error
    updated = interviews_collection.find_one_and_update(
        {"_id": interview["_id"], "panel.user_id": user_id_of(user)},
        {"$set": {"panel.$.feedback_status": "submitted", "panel.$.submitted_at": record["submitted_at"], "updated_at": utc_now()}},
        return_document=ReturnDocument.AFTER,
    )
    _timeline(interview["application_id"], user,
              f"Feedback for {interview['round_name']}: {RECOMMENDATIONS[payload.recommendation]} ({record['average_score']}/5)")
    if all(member.get("feedback_status") == "submitted" for member in updated.get("panel", [])):
        app = applications_collection.find_one({"_id": interview["application_id"]}, {"owner_id": 1}) or {}
        candidate = candidates_collection.find_one({"_id": interview["candidate_id"]}, {"name": 1}) or {}
        recipients = [value for value in [app.get("owner_id"), job.get("hod_id")] if value]
        _notify(recipients, f"All feedback in: {candidate.get('name')}",
                f"Every panelist has submitted feedback for {interview['round_name']} — {job.get('title')}. Record the round result.",
                f"recruitment:interview:{interview['_id']}:feedback-complete")
    return public_feedback(record)


@router.post("/interviews/{interview_id}/result")
def record_result(interview_id: str, payload: ResultPayload, user: dict = Depends(current_user)):
    from app.recruitment.applications import _notify_hod_for_decision, _sync_job_filled

    interview, job = _get_interview(interview_id, user)
    if not _can_coordinate(job, user):
        raise HTTPException(403, "You cannot record the result of this interview.")
    if interview.get("status") != "scheduled":
        raise HTTPException(409, "A result can only be recorded for a scheduled interview.")
    if _aware(interview["scheduled_start"]) > utc_now():
        raise HTTPException(409, "Record the result after the interview has taken place.")
    submitted = [member for member in interview.get("panel", []) if member.get("feedback_status") == "submitted"]
    remark = clean_text(payload.remark, 2000) or None
    if not submitted:
        raise HTTPException(409, "At least one panelist must submit feedback before the result is recorded.")
    if len(submitted) < len(interview.get("panel", [])) and not remark:
        raise HTTPException(422, "Some panelists have not submitted feedback. Enter a remark to record the result anyway.")
    app = applications_collection.find_one({"_id": interview["application_id"]})
    if not app or app.get("status") != "active":
        raise HTTPException(409, "The application is not active.")

    now = utc_now()
    updated = interviews_collection.find_one_and_update(
        {"_id": interview["_id"], "status": "scheduled"},
        {"$set": {"status": "completed", "result": payload.result, "result_by": user_id_of(user), "result_at": now,
                  "result_remark": remark, "updated_at": now},
         "$push": {"history": {"action": "result", "by": user_id_of(user), "at": now, "result": payload.result, "reason": remark}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This interview was changed by someone else. Refresh and try again.")
    _timeline(app["_id"], user, f"{interview['round_name']}: {INTERVIEW_RESULTS[payload.result]}", reason=remark)

    rounds = job_rounds(job)
    is_last_round = bool(rounds) and rounds[-1]["key"] == interview["round_key"]
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]})
    if payload.result == "pass" and is_last_round and app.get("stage") in {"interview", "shortlisted"}:
        moved = applications_collection.find_one_and_update(
            {"_id": app["_id"], "status": "active"},
            {"$set": {"stage": "hr_round", "updated_at": now, "last_activity_at": now},
             "$push": {"timeline": {"type": "move", "by": user_id_of(user), "at": now, "from_stage": app.get("stage"),
                                    "to_stage": "hr_round", "from_status": "active", "to_status": "active",
                                    "remark": "All interview rounds passed"}}},
            return_document=ReturnDocument.AFTER,
        )
        if moved:
            _notify_hod_for_decision(moved, job, candidate)
    elif payload.result == "fail":
        applications_collection.update_one(
            {"_id": app["_id"], "status": "active"},
            {"$set": {"status": "rejected", "status_reason": "Failed interview", "updated_at": now, "next_followup_at": None},
             "$push": {"timeline": {"type": "move", "by": user_id_of(user), "at": now, "from_stage": app.get("stage"),
                                    "to_stage": app.get("stage"), "from_status": "active", "to_status": "rejected",
                                    "reason": "Failed interview", "remark": f"Not selected in {interview['round_name']}"}}},
        )
        followups_collection.update_many(
            {"application_id": app["_id"], "status": "pending"},
            {"$set": {"status": "cancelled", "closed_at": now, "closed_by": user_id_of(user), "close_note": "Not selected in interview"}},
        )
        cancel_open_interviews(app["_id"], user, "Candidate not selected")
        _sync_job_filled(job)
    return public_interview(updated, user=user, job=job, candidate=candidate)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def _with_feedback(interviews: list[dict], user: dict, job: dict, cache: dict) -> list[dict]:
    if not interviews:
        return []
    show = _feedback_visible_to(user, interviews, job)
    feedback_by_interview: dict[ObjectId, list[dict]] = {}
    if show:
        for record in feedback_collection.find({"interview_id": {"$in": [item["_id"] for item in interviews]}}).sort("submitted_at", ASCENDING):
            feedback_by_interview.setdefault(record["interview_id"], []).append(record)
    return [
        public_interview(item, user=user, job=job, cache=cache, feedback=feedback_by_interview.get(item["_id"], []), show_feedback=show)
        for item in interviews
    ]


@router.get("/applications/{application_id}/interviews")
def application_interviews(application_id: str, user: dict = Depends(current_user)):
    app, job = _get_application_and_job(application_id)
    interviews = list(interviews_collection.find({"application_id": app["_id"]}).sort([("round_index", ASCENDING), ("scheduled_start", ASCENDING)]))
    visible = visible_job_ids(user) if (is_recruiter(user) or is_hod(user)) else []
    if not (is_recruiter(user) or (visible is not None and job["_id"] in visible)
            or any(_is_panelist(item, user) for item in interviews)):
        raise HTTPException(404, "Application not found")
    cache: dict = {}
    rounds = job_rounds(job)
    passed = {item["round_key"] for item in interviews if item.get("result") == "pass"}
    scheduled = {item["round_key"] for item in interviews if item.get("status") == "scheduled"}
    next_round = None
    for index, item in enumerate(rounds):
        if item["key"] in passed:
            continue
        if item["key"] not in scheduled and (index == 0 or rounds[index - 1]["key"] in passed):
            next_round = item["key"]
        break
    return {
        "rounds": [{**item, "default_panel": [user_brief(value, cache) for value in item.get("default_panel_ids", [])]} for item in rounds],
        "interviews": _with_feedback(interviews, user, job, cache),
        "next_round_key": next_round,
        "can_coordinate": _can_coordinate(job, user),
        "can_schedule": _can_coordinate(job, user) and app.get("status") == "active" and app.get("stage") in INTERVIEWABLE_STAGES and next_round is not None,
    }


@router.get("/interviews/mine")
def my_interviews(
    bucket: Literal["upcoming", "feedback_due", "past", "all"] = Query(default="upcoming"),
    user: dict = Depends(current_user),
):
    me = user_id_of(user)
    now = utc_now()
    query: dict[str, Any] = {"panel.user_id": me}
    sort = [("scheduled_start", ASCENDING)]
    if bucket == "upcoming":
        query.update({"status": "scheduled", "scheduled_end": {"$gte": now}})
    elif bucket == "feedback_due":
        query.update({"status": {"$in": ["scheduled", "completed"]}, "scheduled_start": {"$lte": now},
                      "panel": {"$elemMatch": {"user_id": me, "feedback_status": "pending"}}})
    elif bucket == "past":
        query["scheduled_end"] = {"$lt": now}
        sort = [("scheduled_start", DESCENDING)]
    records = list(interviews_collection.find(query).sort(sort).limit(200))
    return {"items": _decorate_list(records, user)}


@router.get("/interviews/mine/summary")
def my_interview_summary(user: dict = Depends(current_user)):
    me = user_id_of(user)
    now = utc_now()
    return {
        "upcoming": interviews_collection.count_documents({"panel.user_id": me, "status": "scheduled", "scheduled_end": {"$gte": now}}),
        "feedback_due": interviews_collection.count_documents({
            "status": {"$in": ["scheduled", "completed"]}, "scheduled_start": {"$lte": now},
            "panel": {"$elemMatch": {"user_id": me, "feedback_status": "pending"}},
        }),
        "total": interviews_collection.count_documents({"panel.user_id": me}),
    }


def _decorate_list(records: list[dict], user: dict) -> list[dict]:
    jobs = {record["_id"]: record for record in jobs_collection.find({"_id": {"$in": list({item["job_id"] for item in records})}})}
    candidates = {record["_id"]: record for record in candidates_collection.find({"_id": {"$in": list({item["candidate_id"] for item in records})}})}
    apps = {record["_id"]: record for record in applications_collection.find(
        {"_id": {"$in": list({item["application_id"] for item in records})}}, {"stage": 1, "status": 1})}
    cache: dict = {}
    items = []
    for record in records:
        job = jobs.get(record["job_id"], {})
        item = public_interview(record, user=user, job=job, candidate=candidates.get(record["candidate_id"], {"_id": record["candidate_id"]}), cache=cache)
        app = apps.get(record["application_id"], {})
        item["application"] = {"id": str(record["application_id"]), "stage": app.get("stage"), "stage_label": STAGE_LABELS.get(app.get("stage")), "status": app.get("status")}
        items.append(item)
    return items


@router.get("/interviews")
def list_interviews(
    start: date = Query(...),
    end: date = Query(...),
    panelist_id: str | None = Query(default=None),
    job_id: str | None = Query(default=None),
    include_closed: bool = Query(default=False),
    user: dict = Depends(current_user),
):
    """Calendar list for HR (all jobs) and HODs (their jobs and their own panels)."""
    if not (is_recruiter(user) or is_hod(user)):
        raise HTTPException(403, "Use My Interviews to see your interviews.")
    if end < start or (end - start).days > 62:
        raise HTTPException(422, "Choose a range of up to 2 months.")
    range_start, _ = org_day_bounds(start)
    _, range_end = org_day_bounds(end)
    query: dict[str, Any] = {"scheduled_start": {"$gte": range_start, "$lt": range_end}}
    if not include_closed:
        query["status"] = {"$in": ["scheduled", "completed"]}
    visible = visible_job_ids(user)
    if visible is not None:
        query["$or"] = [{"job_id": {"$in": visible}}, {"panel.user_id": user_id_of(user)}]
    if panelist_id:
        query["panel.user_id"] = panelist_id
    if job_id:
        query["job_id"] = parse_oid(job_id, "Job")
    records = list(interviews_collection.find(query).sort("scheduled_start", ASCENDING).limit(1000))
    return {"items": _decorate_list(records, user)}


@router.get("/interviews/{interview_id}")
def get_interview(interview_id: str, user: dict = Depends(current_user)):
    interview, job = _get_interview(interview_id, user)
    candidate = candidates_collection.find_one({"_id": interview["candidate_id"]}) or {"_id": interview["candidate_id"]}
    siblings = list(interviews_collection.find({"application_id": interview["application_id"]}).sort("round_index", ASCENDING))
    cache: dict = {}
    show = _feedback_visible_to(user, siblings, job)
    feedback = list(feedback_collection.find({"interview_id": interview["_id"]})) if show else None
    data = public_interview(interview, user=user, job=job, candidate=candidate, cache=cache, feedback=feedback, show_feedback=show)
    # Earlier rounds give the panel context — subject to the same blind rule.
    data["other_rounds"] = [item for item in _with_feedback(siblings, user, job, cache) if item["id"] != str(interview["_id"])]
    data["feedback_hidden"] = not show
    return data


@router.get("/interviews/{interview_id}/resume")
def interview_resume(interview_id: str, user: dict = Depends(current_user)):
    from app.recruitment.common import candidate_files_collection

    interview, _job = _get_interview(interview_id, user)
    candidate = candidates_collection.find_one({"_id": interview["candidate_id"]}) or {}
    file_id = (candidate.get("resume") or {}).get("file_id")
    record = candidate_files_collection.find_one({"_id": file_id, "candidate_id": candidate.get("_id")}) if file_id else None
    if not record:
        raise HTTPException(404, "No resume uploaded for this candidate.")
    from urllib.parse import quote

    return Response(
        content=bytes(record["data"]), media_type=record.get("content_type") or "application/octet-stream",
        headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(record.get('file_name') or 'resume')}",
                 "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


# ---------------------------------------------------------------------------
# Reminder sweep
# ---------------------------------------------------------------------------
def _claim(interview_id: ObjectId, flag: str) -> bool:
    now = utc_now()
    result = interviews_collection.update_one({"_id": interview_id, f"reminders.{flag}": None}, {"$set": {f"reminders.{flag}": now}})
    return bool(result.modified_count)


def process_interview_reminders(limit: int = 200) -> dict:
    now = utc_now()
    summary = {"day_before": 0, "hour_before": 0, "feedback_reminders": 0, "escalations": 0}
    names: dict[ObjectId, str] = {}

    def candidate_name(candidate_id: ObjectId) -> str:
        if candidate_id not in names:
            names[candidate_id] = (candidates_collection.find_one({"_id": candidate_id}, {"name": 1}) or {}).get("name") or "Candidate"
        return names[candidate_id]

    for interview in interviews_collection.find({
        "status": "scheduled", "reminders.day_before_at": None,
        "scheduled_start": {"$lte": now + timedelta(hours=24), "$gt": now},
    }).limit(limit):
        if _claim(interview["_id"], "day_before_at"):
            _notify(_panel_ids(interview), f"Interview tomorrow: {candidate_name(interview['candidate_id'])}",
                    f"{interview['round_name']} on {_when_text(interview['scheduled_start'], interview['scheduled_end'])}.",
                    f"recruitment:interview:{interview['_id']}:day-before:{int(interview.get('sequence') or 0)}")
            summary["day_before"] += 1

    for interview in interviews_collection.find({
        "status": "scheduled", "reminders.hour_before_at": None,
        "scheduled_start": {"$lte": now + timedelta(hours=1), "$gt": now},
    }).limit(limit):
        if _claim(interview["_id"], "hour_before_at"):
            _notify(_panel_ids(interview), f"Interview in 1 hour: {candidate_name(interview['candidate_id'])}",
                    f"{interview['round_name']} at {_org_local(interview['scheduled_start']).strftime('%I:%M %p')}"
                    + (f" — {interview.get('meeting_link') or interview.get('location')}" if interview.get("meeting_link") or interview.get("location") else ""),
                    f"recruitment:interview:{interview['_id']}:hour-before:{int(interview.get('sequence') or 0)}")
            summary["hour_before"] += 1

    pending_panel = {"status": {"$in": ["scheduled", "completed"]}, "panel.feedback_status": "pending"}
    for interview in interviews_collection.find({
        **pending_panel, "reminders.feedback_reminder_at": None, "scheduled_end": {"$lte": now - FEEDBACK_REMINDER_AFTER},
    }).limit(limit):
        pending = [member["user_id"] for member in interview.get("panel", []) if member.get("feedback_status") != "submitted"]
        if pending and _claim(interview["_id"], "feedback_reminder_at"):
            _notify(pending, f"Feedback pending: {candidate_name(interview['candidate_id'])}",
                    f"Please submit your scorecard for {interview['round_name']} held on {_org_local(interview['scheduled_start']).strftime('%d %b')}.",
                    f"recruitment:interview:{interview['_id']}:feedback-reminder")
            summary["feedback_reminders"] += 1

    for interview in interviews_collection.find({
        **pending_panel, "reminders.feedback_escalated_at": None, "scheduled_end": {"$lte": now - FEEDBACK_ESCALATE_AFTER},
    }).limit(limit):
        pending = [member for member in interview.get("panel", []) if member.get("feedback_status") != "submitted"]
        if not pending or not _claim(interview["_id"], "feedback_escalated_at"):
            continue
        job = jobs_collection.find_one({"_id": interview["job_id"]}, {"hod_id": 1, "title": 1}) or {}
        app = applications_collection.find_one({"_id": interview["application_id"]}, {"owner_id": 1}) or {}
        recipients = [value for value in (job.get("hod_id"), app.get("owner_id")) if value]
        _notify(recipients, f"Overdue interview feedback: {candidate_name(interview['candidate_id'])}",
                f"{', '.join(member.get('name') or 'A panelist' for member in pending)} has not submitted feedback for "
                f"{interview['round_name']} — {job.get('title')} (over 48 hours).",
                f"recruitment:interview:{interview['_id']}:feedback-escalation")
        summary["escalations"] += 1
    return summary
