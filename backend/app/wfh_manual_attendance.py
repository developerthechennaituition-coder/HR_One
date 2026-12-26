"""Manual WFH check-in / check-out after repeated face verification failures.

When an employee has failed face verification 3 times in a row today for an
action, they may check in (or out) manually instead of being stuck:

* The punch is saved straight away ("check in now, confirm later"), through
  the same code as a face-verified punch, so GPS tracking, breaks and
  check-out work as normal. A live location inside an approved WFH area is
  still required: only the face step is replaced.
* The time recorded is the start of the employee's first failed attempt (if
  within the last hour), so slow verification never makes anyone late.
* A request goes to the same approval chain as WFH Late Permission
  (Reporting Manager -> Line Manager / HOD -> HR Admin fallback), with the
  employee's reason, an optional photo from the failed capture, the location
  result and the failed attempts.
* Approved: the session is confirmed. Rejected: the session is removed and,
  if it was the only one, the day is marked Absent. The employee and HR Admin
  are told.
* At most 3 manual requests per employee per month.

Decisions agreed with the product owner on 2026-12-24.
"""

from __future__ import annotations

import base64
import binascii
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from pymongo import ReturnDocument

from app import attendance
from app.attendance import (
    COMPANY_TZ,
    WfhAttemptFields,
    WfhLocationPayload,
    attendance_collection,
    company_now,
    users_collection,
)
from app.db.mongodb import db
from app.wfh_biometrics import MAX_FRAME_BYTES, decrypt_face_photo, encrypt_face_photo
from app.wfh_face_attempts import wfh_face_attempts_collection

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/attendance/wfh/manual", tags=["WFH Manual Attendance"])

wfh_manual_requests_collection = db["wfh_manual_attendance_requests"]
leave_notifications_collection = db["leave_notifications"]
notification_sequences_collection = db["notification_sequences"]

REQUIRED_FAILED_ATTEMPTS = 3
MONTHLY_LIMIT = 3
# The recorded time goes back to the first failed attempt only this far.
BACKDATE_LIMIT = timedelta(minutes=60)
# Failures that do not count towards a manual request:
# - "eligibility": not allowed now, not registered, ... (a manual request
#   must not get around those);
# - "gps" / "location": the employee was not (shown to be) in the approved
#   area. A manual request replaces only the face step, and these attempts
#   must not set the recorded time either: someone who failed at 9:00
#   because they were not home could otherwise check in "from 9:00" later.
# - "save": the face check passed; the punch failed for another reason.
NOT_COUNTED_STAGES = {"eligibility", "gps", "location", "save"}
COUNTED_STATUSES = ("pending", "approved", "rejected")
STAGE_LABELS = {"reporting_manager": "Reporting Manager", "line_manager": "Line Manager", "hod": "HOD", "hr_admin": "HR Admin"}
PURPOSE_LABELS = {"check_in": "Check-In", "check_out": "Check-Out"}


class WfhManualAttendancePayload(WfhLocationPayload, WfhAttemptFields):
    reason: str = Field(min_length=5, max_length=500)
    # A JPEG data URL from the last failed capture, if the camera worked.
    photo: str | None = Field(default=None, max_length=260_000)
    finish_day: bool = False


class WfhManualDecisionPayload(BaseModel):
    action: Literal["approve", "reject"]
    remarks: str | None = Field(default=None, max_length=500)


def ensure_wfh_manual_attendance_indexes() -> None:
    wfh_manual_requests_collection.create_index([("user_id", 1), ("attendance_date", -1)])
    wfh_manual_requests_collection.create_index([("status", 1), ("approver_id", 1)])
    wfh_manual_requests_collection.create_index([("user_id", 1), ("attendance_date", 1), ("session_id", 1)])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: Any) -> str | None:
    value = _aware(value)
    return value.isoformat() if value else None


def _month_bounds(day_iso: str) -> tuple[str, str]:
    return f"{day_iso[:7]}-01", f"{day_iso[:7]}-31"


def month_usage(user_id: str, day_iso: str) -> int:
    start, end = _month_bounds(day_iso)
    return wfh_manual_requests_collection.count_documents({
        "user_id": user_id,
        "attendance_date": {"$gte": start, "$lte": end},
        "status": {"$in": list(COUNTED_STATUSES)},
    })


def failure_streak(user_id: str, purpose: str, day_iso: str) -> list[dict[str, Any]]:
    """Today's failed attempts for this action since the last success (or
    the last manual request), oldest first."""
    last_manual = wfh_manual_requests_collection.find_one(
        {"user_id": user_id, "purpose": purpose, "attendance_date": day_iso},
        sort=[("created_at", -1)],
    )
    cutoff = _aware((last_manual or {}).get("created_at"))
    streak: list[dict[str, Any]] = []
    for attempt in wfh_face_attempts_collection.find(
        {"user_id": user_id, "purpose": purpose, "attendance_date": day_iso},
        {"result": 1, "failed_stage": 1, "reason": 1, "started_at": 1, "client_platform": 1, "capture_mode": 1, "face_metrics": 1},
    ).sort("started_at", 1):
        started = _aware(attempt.get("started_at"))
        if cutoff and started and started <= cutoff:
            continue
        if attempt.get("result") == "success":
            streak = []
            continue
        if attempt.get("failed_stage") in NOT_COUNTED_STAGES:
            continue
        streak.append(attempt)
    return streak


def _eligibility(user: dict[str, Any], purpose: str) -> dict[str, Any]:
    user_id = str(user["_id"])
    today = company_now().date().isoformat()
    streak = failure_streak(user_id, purpose, today)
    used = month_usage(user_id, today)
    result = {
        "purpose": purpose,
        "failed_attempts": len(streak),
        "required_failed_attempts": REQUIRED_FAILED_ATTEMPTS,
        "used_this_month": used,
        "monthly_limit": MONTHLY_LIMIT,
        "eligible": False,
        "reason": None,
    }
    if used >= MONTHLY_LIMIT:
        result["reason"] = (
            f"You have used all {MONTHLY_LIMIT} manual {PURPOSE_LABELS[purpose].lower()} requests for this month. "
            "Please use face verification, try another way (QR code or email link), or contact HR Admin."
        )
    elif len(streak) < REQUIRED_FAILED_ATTEMPTS:
        remaining = REQUIRED_FAILED_ATTEMPTS - len(streak)
        result["reason"] = (
            f"Manual {PURPOSE_LABELS[purpose].lower()} becomes available after {REQUIRED_FAILED_ATTEMPTS} unsuccessful "
            f"face verification attempts today ({remaining} more)."
        )
    else:
        result["eligible"] = True
    return result


def _event_time(user_id: str, purpose: str, streak: list[dict[str, Any]], now_local: datetime) -> datetime:
    """The time to record: the first failed attempt within the last hour,
    never before the previous punch of today."""
    candidates = [
        _aware(item.get("started_at")).astimezone(COMPANY_TZ)
        for item in streak
        if _aware(item.get("started_at")) and now_local - _aware(item.get("started_at")) <= BACKDATE_LIMIT
    ]
    event = min(candidates) if candidates else now_local
    record = attendance._today_wfh_attendance(user_id)
    sessions = [item for item in (record or {}).get("wfh_sessions") or [] if isinstance(item, dict)]
    floor = None
    if purpose == "check_in" and sessions:
        floor = _aware(sessions[-1].get("check_out_at"))
        if floor:
            floor += timedelta(seconds=1)
    elif purpose == "check_out" and sessions:
        floor = _aware(sessions[-1].get("check_in_at"))
        if floor:
            floor += timedelta(minutes=1)
    if floor and event < floor.astimezone(COMPANY_TZ):
        event = floor.astimezone(COMPANY_TZ)
    if event > now_local:
        event = now_local
    # Whole seconds, like the face-verified punches.
    return event.replace(microsecond=0)


def _decode_photo(value: str | None) -> bytes | None:
    if not value:
        return None
    raw = value.split(",", 1)[-1]
    try:
        photo = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The photo could not be read.") from exc
    if not photo or len(photo) > MAX_FRAME_BYTES or not photo.startswith(b"\xff\xd8"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The photo must be a JPEG camera frame.")
    return photo


def _notify(recipient_id: str, title: str, message: str, request_id: str) -> None:
    """Same Leave notification collection and UI as WFH Late Permission."""
    try:
        if not ObjectId.is_valid(recipient_id):
            return
        recipient = users_collection.find_one({"_id": ObjectId(recipient_id)}, {"name": 1, "employee_id": 1})
        if not recipient:
            return
        sequence = notification_sequences_collection.find_one_and_update(
            {"_id": "leave_notification"}, {"$inc": {"value": 1}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        leave_notifications_collection.insert_one({
            "leave_notification_id": f"L{int(sequence['value']):03d}",
            "recipient_user_id": recipient_id,
            "employee_name": recipient.get("name"),
            "employee_id": recipient.get("employee_id"),
            "leave_request_id": None,
            "permission_request_id": None,
            "wfh_manual_request_id": request_id,
            "related_user_id": recipient_id,
            "related_user_name": recipient.get("name"),
            "notification_type": "wfh_manual_attendance", "title": title, "message": message,
            "is_read": False, "is_starred": False, "is_deleted": False,
            "created_at": datetime.now(timezone.utc), "expires_at": None,
            "read_at": None, "deleted_at": None,
        })
    except Exception:  # noqa: BLE001 - the saved request stays authoritative
        logger.exception("Could not notify %s about WFH manual request %s", recipient_id, request_id)


def _hr_admin_ids(user: dict[str, Any]) -> list[str]:
    """The employee's assigned HR Admin, or every active HR Admin."""
    from app import leave

    try:
        return [str(leave._resolve_stage_approver(user, "hr_admin", "WFH manual attendance")["_id"])]
    except HTTPException:
        return [
            str(item["_id"])
            for item in users_collection.find(
                {"is_active": True, "role": {"$regex": "^hr[ _]admin$", "$options": "i"}}, {"_id": 1}
            )
        ]


def _audit(actor: dict[str, Any], action: str, request_id: str, details: dict[str, Any] | None = None) -> None:
    try:
        db["audit_logs"].insert_one({
            "user_id": str(actor["_id"]), "action": action, "entity": "wfh_manual_attendance",
            "entity_id": request_id, "details": details or {}, "timestamp": datetime.now(timezone.utc), "created_at": datetime.now(timezone.utc),
        })
    except Exception:  # noqa: BLE001
        logger.exception("Could not write the audit log for WFH manual request %s", request_id)


def _label(record: dict[str, Any]) -> str:
    day = datetime.strptime(record["attendance_date"], "%Y-%m-%d").strftime("%a %d %b %Y")
    return f"manual WFH {PURPOSE_LABELS[record['purpose']]} on {day} at {record['event_time']}"


# ---------------------------------------------------------------------------
# Employee: eligibility and the manual punch
# ---------------------------------------------------------------------------

@router.get("/eligibility")
def get_manual_attendance_eligibility(
    purpose: Literal["check_in", "check_out"] = Query(...),
    authorization: str | None = Header(default=None),
):
    user = attendance._require_wfh_employee(authorization)
    attendance._assert_wfh_email_scope(authorization, purpose)
    return _eligibility(user, purpose)


def _submit(purpose: str, payload: WfhManualAttendancePayload, request: Request, authorization: str | None) -> dict[str, Any]:
    from app import leave

    attendance._ensure_wfh_attendance_enabled()
    user = attendance._require_wfh_employee(authorization)
    attendance._assert_wfh_email_scope(authorization, purpose)
    attendance.assert_on_or_after_joining(user, attendance.company_today())
    user_id = str(user["_id"])

    eligibility = _eligibility(user, purpose)
    if not eligibility["eligible"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, eligibility["reason"])
    now_local = company_now()
    today = now_local.date().isoformat()
    streak = failure_streak(user_id, purpose, today)
    event_local = _event_time(user_id, purpose, streak, now_local)
    # Judge the check-in window at the first failed attempt, not now.
    attendance._assert_wfh_action_allowed(user, purpose, at_local=event_local)
    location = attendance._validate_wfh_location(user, payload)
    photo = _decode_photo(payload.photo)

    try:
        chain = leave.resolve_wfh_late_check_in_approval_chain(user)
    except HTTPException as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Your manual request cannot be routed for approval: {exc.detail}") from exc
    if not chain:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Your manual request needs an active Reporting Manager. Please contact HR Admin.")
    first = chain[0]

    request_id = ObjectId()
    rid = str(request_id)
    now = datetime.now(timezone.utc)
    distance, radius, location_name, *_ = location
    record = {
        "_id": request_id,
        "user_id": user_id,
        "employee_id": user.get("employee_id", ""),
        "purpose": purpose,
        "attendance_date": today,
        "event_at": event_local.astimezone(timezone.utc),
        "event_time": event_local.strftime("%H:%M"),
        "finish_day": bool(payload.finish_day) if purpose == "check_out" else None,
        "session_id": None,
        # "submitting" until the punch is saved, so a failed punch leaves no request.
        "status": "submitting",
        "reason": payload.reason.strip(),
        "location": {
            "distance_meters": round(distance, 1),
            "allowed_radius": radius,
            "location_name": location_name,
            "accuracy_meters": payload.accuracy_m,
            "latitude": payload.latitude,
            "longitude": payload.longitude,
        },
        "photo_encrypted": encrypt_face_photo(photo) if photo else None,
        "failed_attempts": [
            {
                "started_at": item.get("started_at"),
                "failed_stage": item.get("failed_stage"),
                "reason": item.get("reason"),
                "client_platform": item.get("client_platform"),
                "capture_mode": item.get("capture_mode"),
            }
            for item in streak[-10:]
        ],
        "attempt_id": payload.attempt_id,
        "client_platform": payload.client_platform,
        "approval_chain": chain,
        "approval_stage": first["stage"],
        "approver_id": first["approver_id"],
        "approval_history": [{
            "stage": first["stage"], "approver_id": first["approver_id"],
            "approver_name": first.get("approver_name"), "action": "assigned", "at": now,
        }],
        "created_at": now,
        "updated_at": now,
    }
    wfh_manual_requests_collection.insert_one(record)

    kind = "check_in" if purpose == "check_in" else "check_out"
    verification = {
        "record": {
            "face_verification_status": "manual_pending",
            f"{kind}_face_verified": False,
            f"{kind}_liveness_verified": False,
            f"{kind}_verification_method": "manual",
            f"{kind}_manual_request_id": rid,
        },
        "session": {
            f"{kind}_verification": "manual",
            f"{kind}_manual_request_id": rid,
            f"{kind}_manual_status": "pending",
        },
    }
    try:
        if purpose == "check_in":
            saved, session_id = attendance._apply_wfh_check_in(user, payload, request, event_local, location, verification)
        else:
            saved, session_id = attendance._apply_wfh_check_out(user, payload, request, event_local, location, verification)
    except Exception:
        wfh_manual_requests_collection.delete_one({"_id": request_id, "status": "submitting"})
        raise
    attendance_collection.update_one({"_id": saved["_id"]}, {"$set": {"wfh_manual_pending": True}})
    wfh_manual_requests_collection.update_one(
        {"_id": request_id},
        {"$set": {"status": "pending", "session_id": session_id, "attendance_record_id": str(saved["_id"])}},
    )
    attendance._consume_wfh_email_scope(authorization, purpose)

    name = f"{user.get('name') or 'Employee'} ({user.get('employee_id') or 'no employee ID'})"
    stored = {**record, "status": "pending"}
    _notify(
        first["approver_id"],
        "WFH Manual Attendance Approval Required",
        f"{name} could not pass face verification after {len(streak)} attempts and recorded a {_label(stored)}. "
        f"Reason: {record['reason']}. Location: {record['location']['distance_meters']} m from the approved WFH place. "
        "Please review it in Approvals.",
        rid,
    )
    _audit(user, "WFH_MANUAL_ATTENDANCE_SUBMITTED", rid, {"purpose": purpose, "event_time": record["event_time"]})
    refreshed = attendance_collection.find_one({"_id": saved["_id"]}) or saved
    return {
        "attendance": attendance._to_response(refreshed, user),
        "request": _public(stored),
    }


@router.post("/check-in")
def manual_wfh_check_in(payload: WfhManualAttendancePayload, request: Request, authorization: str | None = Header(default=None)):
    return _submit("check_in", payload, request, authorization)


@router.post("/check-out")
def manual_wfh_check_out(payload: WfhManualAttendancePayload, request: Request, authorization: str | None = Header(default=None)):
    return _submit("check_out", payload, request, authorization)


@router.get("/my")
def my_manual_requests(authorization: str | None = Header(default=None)):
    """The employee's manual requests this month, newest first."""
    user = attendance._require_wfh_employee(authorization, require_wfh_enabled=False)
    user_id = str(user["_id"])
    today = company_now().date().isoformat()
    start, end = _month_bounds(today)
    items = wfh_manual_requests_collection.find(
        {"user_id": user_id, "attendance_date": {"$gte": start, "$lte": end}, "status": {"$ne": "submitting"}},
        {"photo_encrypted": 0},
    ).sort("created_at", -1)
    return {
        "used_this_month": month_usage(user_id, today),
        "monthly_limit": MONTHLY_LIMIT,
        "requests": [_public(item) for item in items],
    }


# ---------------------------------------------------------------------------
# Approvers
# ---------------------------------------------------------------------------

def _public(record: dict[str, Any], employee: dict[str, Any] | None = None) -> dict[str, Any]:
    stage = record.get("approval_stage")
    return {
        "id": str(record["_id"]),
        "user_id": record.get("user_id"),
        "employee_name": (employee or {}).get("name") or record.get("employee_name") or "",
        "employee_id": (employee or {}).get("employee_id") or record.get("employee_id") or "",
        "purpose": record.get("purpose"),
        "purpose_label": PURPOSE_LABELS.get(record.get("purpose"), record.get("purpose")),
        "attendance_date": record.get("attendance_date"),
        "event_time": record.get("event_time"),
        "finish_day": record.get("finish_day"),
        "status": record.get("status"),
        "reason": record.get("reason"),
        "location": record.get("location"),
        "has_photo": bool(record.get("photo_encrypted")),
        "failed_attempts": [
            {**item, "started_at": _iso(item.get("started_at"))} for item in record.get("failed_attempts") or []
        ],
        "client_platform": record.get("client_platform"),
        "approval_stage": stage,
        "approval_level": STAGE_LABELS.get(stage, stage),
        "approver_id": record.get("approver_id"),
        "approval_chain": record.get("approval_chain") or [],
        "approval_history": [
            {**item, "at": _iso(item.get("at"))} for item in record.get("approval_history") or []
        ],
        "routing_problem": record.get("routing_problem"),
        "decision_remarks": record.get("decision_remarks"),
        "decided_at": _iso(record.get("decided_at")),
        "created_at": _iso(record.get("created_at")),
        "updated_at": _iso(record.get("updated_at")),
    }


def pending_for(user: dict[str, Any]) -> list[dict[str, Any]]:
    me = str(user["_id"])
    records = list(wfh_manual_requests_collection.find(
        {"status": "pending", "approver_id": me, "user_id": {"$ne": me}}, {"photo_encrypted": 0},
    ).sort("created_at", 1))
    ids = [ObjectId(item["user_id"]) for item in records if ObjectId.is_valid(item.get("user_id"))]
    people = {str(item["_id"]): item for item in users_collection.find({"_id": {"$in": ids}}, {"name": 1, "employee_id": 1, "department": 1})}
    results = []
    for record in records:
        person = people.get(record["user_id"]) or {}
        item = _public(record, person)
        item["department"] = person.get("department") or ""
        item["month_usage"] = {"used": month_usage(record["user_id"], record["attendance_date"]), "limit": MONTHLY_LIMIT}
        results.append(item)
    return results


@router.get("/approvals")
def list_manual_approvals(authorization: str | None = Header(default=None)):
    user = attendance._current_user(authorization)
    return {"requests": pending_for(user)}


def _load(request_id: str) -> dict[str, Any]:
    if not ObjectId.is_valid(request_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Manual attendance request not found.")
    record = wfh_manual_requests_collection.find_one({"_id": ObjectId(request_id)})
    if not record or record.get("status") == "submitting":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Manual attendance request not found.")
    return record


def _may_view(record: dict[str, Any], viewer: dict[str, Any]) -> bool:
    viewer_id = str(viewer["_id"])
    role = str(viewer.get("role") or "").strip().lower()
    return (
        viewer_id == record.get("user_id")
        or viewer_id == record.get("approver_id")
        or any(str(step.get("approver_id")) == viewer_id for step in record.get("approval_chain") or [])
        or role in {"hr admin", "hr_admin", "administrator"}
    )


@router.get("/{request_id}")
def get_manual_request(request_id: str, authorization: str | None = Header(default=None)):
    viewer = attendance._current_user(authorization)
    record = _load(request_id)
    if not _may_view(record, viewer):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot view this request.")
    person = users_collection.find_one({"_id": ObjectId(record["user_id"])}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(record["user_id"]) else None
    return _public(record, person)


@router.get("/{request_id}/photo")
def get_manual_request_photo(request_id: str, authorization: str | None = Header(default=None)):
    viewer = attendance._current_user(authorization)
    record = _load(request_id)
    if not _may_view(record, viewer):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot view this photo.")
    if not record.get("photo_encrypted"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No photo was attached to this request.")
    photo = decrypt_face_photo(record["photo_encrypted"])
    return {"photograph_data_url": "data:image/jpeg;base64," + base64.b64encode(photo).decode("ascii")}


def _set_session_status(record: dict[str, Any], value: str) -> None:
    """Mark the punch approved on its session; clear the record's pending flag
    once nothing of that day is pending any more."""
    kind = "check_in" if record["purpose"] == "check_in" else "check_out"
    attendance_collection.update_one(
        {"user_id": record["user_id"], "attendance_date": record["attendance_date"], "wfh_sessions.session_id": record["session_id"]},
        {"$set": {f"wfh_sessions.$.{kind}_manual_status": value}},
    )
    still_pending = wfh_manual_requests_collection.count_documents({
        "user_id": record["user_id"], "attendance_date": record["attendance_date"], "status": "pending",
    })
    if not still_pending:
        changes: dict[str, Any] = {"wfh_manual_pending": False}
        day = attendance_collection.find_one({"user_id": record["user_id"], "attendance_date": record["attendance_date"]}, {"face_verification_status": 1})
        if (day or {}).get("face_verification_status") == "manual_pending":
            changes["face_verification_status"] = "manual_approved"
        attendance_collection.update_one({"user_id": record["user_id"], "attendance_date": record["attendance_date"]}, {"$set": changes})


def _payroll_locked(record: dict[str, Any]) -> bool:
    """Payroll for the request's month is approved or later (attendance frozen)."""
    employee = users_collection.find_one({"_id": ObjectId(record["user_id"])}, {"employee_id": 1}) if ObjectId.is_valid(record.get("user_id")) else None
    employee_id = str((employee or {}).get("employee_id") or record.get("employee_id") or "")
    if not employee_id:
        return False
    payroll = db["monthly_payroll_records"].find_one(
        {"employee_id": employee_id, "period": str(record.get("attendance_date") or "")[:7]}, {"status": 1},
    )
    return (payroll or {}).get("status") in {"Approved", "Processed", "Paid"}


def _hhmm(value: Any) -> str | None:
    return str(value)[:5] if value else None


def remove_rejected_session(record: dict[str, Any], now: datetime) -> str:
    """Remove the session of a rejected manual punch.

    Returns "absent" when no session is left (the day becomes Absent),
    "removed" when other sessions remain, or "missing" if it was gone.
    """
    user_id, day, session_id = record["user_id"], record["attendance_date"], record.get("session_id")
    attendance_record = attendance_collection.find_one({"user_id": user_id, "attendance_date": day, "attendance_source": "WFH_FACE_GPS"})
    sessions = [item for item in (attendance_record or {}).get("wfh_sessions") or [] if isinstance(item, dict)]
    removed = next((item for item in sessions if item.get("session_id") == session_id), None)
    if not attendance_record or not removed:
        return "missing"
    remaining = [item for item in sessions if item.get("session_id") != session_id]

    # Stop GPS tracking of that session.
    attendance.wfh_tracking_collection.update_one(
        {"user_id": user_id, "attendance_date": day, "session_id": session_id},
        {"$set": {"tracking_status": "stopped", "stopped_at": now, "stop_reason": "manual_attendance_rejected"}},
    )
    attendance._release_wfh_tracking_device_lock(user_id, session_id, now)
    attendance.wfh_location_incidents_collection.update_many(
        {"user_id": user_id, "session_id": session_id, "status": "active"},
        {"$set": {"status": "ended_manual_rejected", "ended_at": now}},
    )

    # Breaks between sessions are rebuilt from the sessions that remain; breaks
    # taken inside the removed session go with it.
    removed_from = _aware(removed.get("check_in_at"))
    removed_to = _aware(removed.get("check_out_at"))

    def inside_removed(item: dict[str, Any]) -> bool:
        started = _aware(item.get("started_at"))
        return bool(started and removed_from and started >= removed_from and (removed_to is None or started < removed_to))

    kept_breaks = [
        item for item in attendance_record.get("wfh_breaks") or []
        if isinstance(item, dict) and item.get("source") != "automatic_session_gap" and not inside_removed(item)
    ]
    for previous, following in zip(remaining, remaining[1:]):
        ended, started = _aware(previous.get("check_out_at")), _aware(following.get("check_in_at"))
        if ended and started:
            kept_breaks.append({
                "started_at": ended, "ended_at": started,
                "start_time": previous.get("check_out_time"), "end_time": following.get("check_in_time"),
                "duration_minutes": max(0, int((started - ended).total_seconds() // 60)),
                "source": "automatic_session_gap",
            })

    audit = {"session_id": session_id, "request_id": str(record["_id"]), "removed_at": now,
             "check_in_time": removed.get("check_in_time"), "check_out_time": removed.get("check_out_time")}
    if remaining:
        first, last = remaining[0], remaining[-1]
        active = last.get("check_out_at") is None
        removed_was_last = sessions[-1].get("session_id") == session_id
        day_completed = bool(attendance_record.get("wfh_day_completed")) and not removed_was_last
        changes = {
            "wfh_sessions": remaining,
            "wfh_breaks": kept_breaks,
            "check_in_time": _hhmm(first.get("check_in_time")),
            "check_in_at": first.get("check_in_at"),
            "check_out_time": None if active else _hhmm(last.get("check_out_time")),
            "check_out_at": None if active else last.get("check_out_at"),
            "wfh_day_completed": day_completed,
            "wfh_attendance_state": "Working" if active else ("Completed" if day_completed else "Break"),
            "updated_at": now,
        }
        outcome = "removed"
    else:
        changes = {
            "status": "Absent",
            "wfh_sessions": [],
            "wfh_breaks": [],
            "check_in_time": None, "check_in_at": None,
            "check_out_time": None, "check_out_at": None,
            # Closed for the day: a rejected manual check-in counts as not attended.
            "wfh_day_completed": True,
            "wfh_attendance_state": "Absent",
            "wfh_manual_rejected": True,
            "updated_at": now,
        }
        outcome = "absent"
    attendance_collection.update_one(
        {"_id": attendance_record["_id"]},
        {"$set": changes, "$push": {"wfh_removed_sessions": audit}},
    )
    # The other punch of the same session (if manual and pending) is moot now.
    wfh_manual_requests_collection.update_many(
        {"user_id": user_id, "attendance_date": day, "session_id": session_id, "status": "pending", "_id": {"$ne": record["_id"]}},
        {"$set": {"status": "superseded", "approver_id": None, "updated_at": now,
                  "decision_remarks": "The session was removed when another manual punch of it was rejected."}},
    )
    _set_session_status_after_removal(record)
    return outcome


def _set_session_status_after_removal(record: dict[str, Any]) -> None:
    still_pending = wfh_manual_requests_collection.count_documents({
        "user_id": record["user_id"], "attendance_date": record["attendance_date"], "status": "pending",
    })
    if not still_pending:
        attendance_collection.update_one(
            {"user_id": record["user_id"], "attendance_date": record["attendance_date"]},
            {"$set": {"wfh_manual_pending": False}},
        )


@router.post("/{request_id}/decision")
def decide_manual_request(request_id: str, payload: WfhManualDecisionPayload, authorization: str | None = Header(default=None)):
    approver = attendance._current_user(authorization)
    record = _load(request_id)
    return decide(record, approver, payload.action == "approve", (payload.remarks or "").strip() or None)


def decide(record: dict[str, Any], approver: dict[str, Any], approved: bool, remarks: str | None) -> dict[str, Any]:
    approver_id = str(approver["_id"])
    rid = str(record["_id"])
    if record.get("status") != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, "This request has already been decided.")
    if record.get("user_id") == approver_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot decide your own request.")
    if record.get("approver_id") != approver_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the currently assigned approver can decide this request.")
    if not approved and not remarks:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Please give a reason for rejecting this request.")
    now = datetime.now(timezone.utc)
    chain = record.get("approval_chain") or []
    index = next((i for i, step in enumerate(chain) if step.get("stage") == record.get("approval_stage") and step.get("approver_id") == approver_id), -1)
    if index < 0:
        # The assigned approver is not in the stored chain: never treat that
        # as the final decision.
        raise HTTPException(status.HTTP_409_CONFLICT, "This request's approval chain has changed. Refresh and try again, or contact HR Admin.")
    match = {"_id": record["_id"], "status": "pending", "approver_id": approver_id}

    # Same rules as WFH Late Permission: an approval moves on to the next
    # step; an intermediate rejection goes to the final approver to decide.
    if 0 <= index < len(chain) - 1:
        next_step = chain[index + 1] if approved else chain[-1]
        action = "forwarded" if approved else "rejected_forwarded"
        changed = wfh_manual_requests_collection.update_one(match, {
            "$set": {"approval_stage": next_step["stage"], "approver_id": next_step["approver_id"], "updated_at": now,
                     **({} if approved else {"intermediate_rejection": {"approver_id": approver_id, "approver_name": approver.get("name"), "remarks": remarks, "at": now}})},
            "$push": {"approval_history": {"stage": record.get("approval_stage"), "approver_id": approver_id,
                                           "approver_name": approver.get("name"), "action": action, "remarks": remarks,
                                           "at": now, "next_stage": next_step["stage"], "next_approver_id": next_step["approver_id"]}},
        })
        if changed.modified_count != 1:
            raise HTTPException(status.HTTP_409_CONFLICT, "This request was already processed.")
        stage_label = STAGE_LABELS.get(next_step["stage"], "the next approver")
        _notify(next_step["approver_id"], "WFH Manual Attendance Approval Required",
                f"A {_label(record)} was {'approved' if approved else 'not supported'} by {approver.get('name', 'the previous approver')} "
                f"and needs your {stage_label} decision. Remarks: {remarks or 'Not provided'}.", rid)
        _audit(approver, "WFH_MANUAL_ATTENDANCE_FORWARDED", rid, {"approved": approved, "next_approver_id": next_step["approver_id"]})
        return _public(wfh_manual_requests_collection.find_one({"_id": record["_id"]}, {"photo_encrypted": 0}))

    new_status = "approved" if approved else "rejected"
    changed = wfh_manual_requests_collection.update_one(match, {
        "$set": {"status": new_status, "decided_by": approver_id, "decided_at": now, "decision_remarks": remarks, "updated_at": now},
        "$push": {"approval_history": {"stage": record.get("approval_stage"), "approver_id": approver_id,
                                       "approver_name": approver.get("name"), "action": new_status, "remarks": remarks, "at": now}},
    })
    if changed.modified_count != 1:
        raise HTTPException(status.HTTP_409_CONFLICT, "This request was already processed.")
    employee = users_collection.find_one({"_id": ObjectId(record["user_id"])}) if ObjectId.is_valid(record["user_id"]) else None
    if approved:
        _set_session_status(record, "approved")
        _notify(record["user_id"], "Manual WFH attendance approved", f"Your {_label(record)} was approved.", rid)
    else:
        if _payroll_locked(record):
            # Payroll for that month is already approved: attendance is frozen.
            # The rejection is recorded; HR Admin corrects the attendance.
            outcome = "payroll_locked"
            wfh_manual_requests_collection.update_one({"_id": record["_id"]}, {"$set": {"attendance_unchanged_reason": "payroll_locked"}})
        else:
            outcome = remove_rejected_session(record, now)
        effect = (
            "The day is marked Absent." if outcome == "absent"
            else "That working session was removed from your attendance." if outcome == "removed"
            else "Payroll for that month is already approved, so attendance was not changed; HR Admin will review it."
            if outcome == "payroll_locked"
            else "The session was no longer in your attendance."
        )
        _notify(record["user_id"], "Manual WFH attendance rejected",
                f"Your {_label(record)} was rejected by {approver.get('name', 'your approver')}. {effect} Remarks: {remarks}.", rid)
        if employee:
            for admin_id in _hr_admin_ids(employee):
                if admin_id != approver_id:
                    _notify(admin_id, "Manual WFH attendance rejected",
                            f"{employee.get('name', 'An employee')}'s {_label(record)} was rejected by {approver.get('name', 'the approver')}. {effect} Remarks: {remarks}.", rid)
    _audit(approver, "WFH_MANUAL_ATTENDANCE_APPROVED" if approved else "WFH_MANUAL_ATTENDANCE_REJECTED", rid, {"remarks": remarks})
    return _public(wfh_manual_requests_collection.find_one({"_id": record["_id"]}, {"photo_encrypted": 0}))


# ---------------------------------------------------------------------------
# Re-routing when the hierarchy changes
# ---------------------------------------------------------------------------

def reroute_pending_manual_requests(user_ids: list[str] | set[str]) -> int:
    """Re-resolve the approver of pending requests of (or assigned to) these
    users, like the other workflows on this hierarchy."""
    from app import leave

    ids = sorted({str(value) for value in user_ids if value})
    if not ids:
        return 0
    changed = 0
    now = datetime.now(timezone.utc)
    for record in list(wfh_manual_requests_collection.find({
        "status": "pending", "$or": [{"user_id": {"$in": ids}}, {"approver_id": {"$in": ids}}],
    })):
        match = {"_id": record["_id"], "status": "pending", "approver_id": record.get("approver_id")}
        employee = users_collection.find_one({"_id": ObjectId(record["user_id"])}) if ObjectId.is_valid(record.get("user_id")) else None
        try:
            if not employee:
                raise HTTPException(400, "The applicant account is missing.")
            new_chain = leave.resolve_wfh_late_check_in_approval_chain(employee)
            selected = leave.rerouted_approval_step(new_chain, record.get("approval_stage"))
            chain, _ = leave.merge_rerouted_chain(
                record.get("approval_chain") or [],
                leave.current_step_index(record.get("approval_chain") or [], record.get("approval_stage"), record.get("approver_id")),
                new_chain, selected,
            )
        except HTTPException as exc:
            if record.get("approver_id") or record.get("routing_problem") != exc.detail:
                wfh_manual_requests_collection.update_one(match, {
                    "$set": {"approver_id": None, "routing_problem": exc.detail, "updated_at": now},
                    "$push": {"approval_history": {"action": "unassigned", "reason": exc.detail, "at": now}},
                })
            continue
        if record.get("approver_id") == selected["approver_id"] and record.get("approval_stage") == selected["stage"]:
            if record.get("approval_chain") != chain or record.get("routing_problem"):
                wfh_manual_requests_collection.update_one(match, {"$set": {"approval_chain": chain}, "$unset": {"routing_problem": ""}})
            continue
        result = wfh_manual_requests_collection.update_one(match, {
            "$set": {"approval_stage": selected["stage"], "approver_id": selected["approver_id"], "approval_chain": chain, "updated_at": now},
            "$unset": {"routing_problem": ""},
            "$push": {"approval_history": {"action": "reassigned", "stage": selected["stage"], "approver_id": selected["approver_id"],
                                           "previous_approver_id": record.get("approver_id"), "at": now}},
        })
        if result.modified_count:
            changed += 1
            _notify(selected["approver_id"], "WFH Manual Attendance Approval Required",
                    f"A {_label(record)} is now assigned to you for approval.", str(record["_id"]))
    return changed
