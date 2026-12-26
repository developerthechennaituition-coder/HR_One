"""Employee attendance correction requests with per-date HR Admin decisions.

Employees request a status (and, for Present, check-in/check-out times) for
their own past dates and for today's elapsed attendance after the scheduled shift ends. The Reporting Manager, Line Manager and HOD provide
sequential responses; any intermediate rejection is escalated to HR Admin.
Only the final HR Admin decision applies approved changes to ``attendance``.
Monthly Weekly Off and Medical Leave limits are enforced on every step.
"""

from __future__ import annotations

import logging
import re
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app import leave
from app.attendance import (
    CALENDAR_FORWARD_DAYS,
    COMPANY_TZ,
    WEEKDAY_NAMES,
    company_weekly_off_weekdays,
    _approved_leaves_for_date,
    _current_user,
    _get_leave_type_code,
    _leave_covers,
    _require_attendance_viewer,
    _require_hr_admin,
    _sync_leave_for_user_range,
    attendance_collection,
    audit_logs_collection,
    company_today,
    users_collection,
    validate_calendar_month,
    _calculate_daily_attendance,
    _going_by_minutes,
    _format_duration,
    _attendance_clock_hhmm,
    _is_automatic_attendance_record,
    is_wfh_auto_absent,
    record_effective_status,
    wfh_manual_summary,
    company_now,
)
from app.db.mongodb import db
from app.bulk_actions import BULK_APPROVE_DEFAULT_REMARKS, BulkDecisionPayload, run_bulk
from app.weekly_off_planner import monthly_weekly_off_entitlement
from app.attendance_calculations import (
    ATTENDANCE_ISSUE_STATUS,
    calculate_half_day_portions,
    classify_half_day,
    combine_half_day_statuses,
    effective_working_minutes,
    attendance_issue,
    half_day_status_override,
    union_interval_minutes,
    permission_minutes_outside_total_duration,
    duration_minutes,
)

router = APIRouter(prefix="/api/attendance-requests", tags=["Attendance Requests"])
logger = logging.getLogger(__name__)

attendance_requests_collection = db["attendance_requests"]
# One active (pending/processing) claim per employee and date; prevents
# duplicate or conflicting requests even under concurrent submissions.
attendance_request_date_claims_collection = db["attendance_request_date_claims"]
payroll_collection = db["monthly_payroll_records"]
leave_notifications_collection = db["leave_notifications"]
notification_sequences_collection = db["notification_sequences"]

RequestStatus = Literal["Present", "Half-Day Present", "Absent", "Holiday", "Weekly Off", "Casual Leave", "Medical Leave", "Permission"]
# HR Admin may also finalize a requested date as Not Applicable (counted as LOP).
FinalStatus = Literal["Present", "Half-Day Present", "Absent", "Holiday", "Weekly Off", "Casual Leave", "Medical Leave", "Permission", "Not Applicable"]
NOT_APPLICABLE = "Not Applicable"
BEFORE_JOINING = "Before Joining"
ATTENDANCE_ISSUE = ATTENDANCE_ISSUE_STATUS
# Stored markers removed when an approved correction cancels an Attendance Issue.
ISSUE_FIELDS = (
    "attendance_issue", "attendance_issue_original_status",
    "attendance_issue_reason", "attendance_issue_marked_at",
)
# Permitted corrections by the date's current attendance status. Leave dates
# are owned by the Leave module and future/pre-joining dates are not eligible.
STATUS_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "Not Marked": ("Present", "Half-Day Present", "Absent", "Holiday", "Weekly Off", "Casual Leave", "Medical Leave", "Permission"),
    NOT_APPLICABLE: ("Present", "Half-Day Present", "Absent", "Holiday", "Weekly Off", "Casual Leave", "Medical Leave", "Permission"),
    "Absent": ("Present", "Half-Day Present", "Holiday", "Weekly Off", "Casual Leave", "Medical Leave"),
    "Weekly Off": ("Present", "Casual Leave", "Medical Leave", "Absent"),
    "Present": ("Present", "Half-Day Present", "Absent", "Casual Leave", "Medical Leave", "Weekly Off", "Permission"),
    "Half-Day Present": ("Present", "Half-Day Present", "Absent", "Casual Leave", "Medical Leave", "Weekly Off", "Permission"),
    "Holiday": ("Present",),
    # Check-in without check-out. HR enters the missing Check-Out when approving Present.
    ATTENDANCE_ISSUE: ("Present", "Half-Day Present", "Absent", "Casual Leave", "Medical Leave"),
}
MEDICAL_LEAVE_MONTHLY_LIMIT = leave.MEDICAL_LEAVE_DAYS_PER_MONTH
MEDICAL_LEAVE_CODE = leave.MEDICAL_LEAVE_CODE
DEFAULT_WEEKLY_OFF_MONTHLY_LIMIT = 4  # Used only if the company policy has no value.
REQUEST_STATUSES = ("pending", "processing", "approved", "partially_approved", "rejected", "cancelled")
ACTIVE_REQUEST_STATUSES = ("pending", "processing")
# Payroll statuses from app.payroll: Calculated is a draft that HR can
# disapprove; Approved/Processed/Paid are finalized.
PAYROLL_FINALIZED_STATUSES = {"Approved", "Processed", "Paid"}
PAYROLL_DRAFT_STATUSES = {"Calculated"}
PROCESSING_TIMEOUT = timedelta(minutes=5)
MAX_DATES_PER_REQUEST = 31
TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
HALF_DAY_STATUSES = {"Present", "Absent", "Leave", "Medical Leave", "Holiday", "Weekly Off"}


def ensure_attendance_request_indexes() -> None:
    attendance_request_date_claims_collection.create_index(
        [("user_id", 1), ("attendance_date", 1)], unique=True,
    )
    attendance_request_date_claims_collection.create_index("request_id")
    attendance_requests_collection.create_index("request_number", unique=True)
    attendance_requests_collection.create_index([("user_id", 1), ("submitted_at", -1)])
    attendance_requests_collection.create_index([("status", 1), ("submitted_at", -1)])
    attendance_requests_collection.create_index([("employee_id", 1), ("status", 1), ("periods", 1)])
    attendance_requests_collection.create_index([("user_id", 1), ("status", 1), ("periods", 1)])
    # Weekly Off workflow notifications use a separate idempotency key so a
    # concurrent retry cannot create duplicate approver/employee alerts.
    leave_notifications_collection.create_index(
        "weekly_off_event_key", unique=True, sparse=True,
        name="weekly_off_event_key_unique",
    )


@router.on_event("startup")
def startup_attendance_requests() -> None:
    ensure_attendance_request_indexes()


@router.on_event("startup")
def startup_sync_previous_month_leave_records() -> None:
    """Synchronize leave-owned attendance records for the previous month.

    Weekly Off attendance is never generated as a startup or month-view side effect.
    """
    today = company_today()
    previous_month_end = today.replace(day=1) - timedelta(days=1)
    year, month = previous_month_end.year, previous_month_end.month
    start = date(year, month, 1).isoformat()
    end = (previous_month_end + timedelta(days=1)).isoformat()
    for employee in users_collection.find({"is_active": {"$ne": False}}):
        user_id = str(employee.get("_id") or "")
        if not user_id:
            continue
        try:
            _sync_leave_for_user_range(user_id, start, previous_month_end.isoformat())
        except Exception:
            logger.exception("Previous-month leave synchronization failed for employee %s", user_id)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

def _clean_time(value: str | None) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    if not TIME_PATTERN.match(value):
        raise ValueError("Time must use 24-hour HH:MM format.")
    return value


def _clean_text(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


class AttendanceRequestDateIn(BaseModel):
    attendance_date: date
    requested_status: RequestStatus
    requested_leave_day_part: Literal["full_day", "first_half", "second_half"] = "full_day"
    requested_check_in_time: str | None = None
    requested_check_out_time: str | None = None
    requested_first_half_status: str | None = None
    requested_second_half_status: str | None = None
    requested_first_half_check_in_time: str | None = None
    requested_first_half_check_out_time: str | None = None
    requested_second_half_check_in_time: str | None = None
    requested_second_half_check_out_time: str | None = None
    requested_permission_start_time: str | None = None
    requested_permission_end_time: str | None = None
    requested_permission_reason: str | None = Field(default=None, max_length=1000)

    _times = field_validator(
        "requested_check_in_time", "requested_check_out_time",
        "requested_first_half_check_in_time", "requested_first_half_check_out_time",
        "requested_second_half_check_in_time", "requested_second_half_check_out_time",
        "requested_permission_start_time", "requested_permission_end_time",
    )(classmethod(lambda cls, value: _clean_time(value)))


class AttendanceRequestCreate(BaseModel):
    dates: list[AttendanceRequestDateIn] = Field(min_length=1, max_length=MAX_DATES_PER_REQUEST)
    remarks: str | None = Field(default=None, max_length=1000)

    _remarks = field_validator("remarks")(classmethod(lambda cls, value: _clean_text(value)))


class AttendanceDecisionIn(BaseModel):
    attendance_date: date
    action: Literal["approve", "reject"] = "approve"
    final_status: FinalStatus | None = None
    final_check_in_time: str | None = None
    final_check_out_time: str | None = None
    final_first_half_status: str | None = None
    final_second_half_status: str | None = None
    final_first_half_check_in_time: str | None = None
    final_first_half_check_out_time: str | None = None
    final_second_half_check_in_time: str | None = None
    final_second_half_check_out_time: str | None = None
    final_permission_start_time: str | None = None
    final_permission_end_time: str | None = None
    final_permission_reason: str | None = Field(default=None, max_length=1000)

    _times = field_validator(
        "final_check_in_time", "final_check_out_time",
        "final_first_half_check_in_time", "final_first_half_check_out_time",
        "final_second_half_check_in_time", "final_second_half_check_out_time",
        "final_permission_start_time", "final_permission_end_time",
    )(classmethod(lambda cls, value: _clean_time(value)))


class AttendanceRequestResponsePayload(BaseModel):
    decisions: list[AttendanceDecisionIn] = Field(min_length=1, max_length=MAX_DATES_PER_REQUEST)
    review_comments: str | None = Field(default=None, max_length=1000)

    _comments = field_validator("review_comments")(classmethod(lambda cls, value: _clean_text(value)))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _manager_id(user: dict[str, Any]) -> str | None:
    value = user.get("reporting_manager_id")
    if not value:
        details = db["employee_details"].find_one({"user_id": str(user.get("_id"))}, {"reporting_manager_id": 1})
        value = details.get("reporting_manager_id") if details else None
    return str(value) if value else None


def _active_user(user_id: str | None) -> dict[str, Any] | None:
    if not user_id or not ObjectId.is_valid(str(user_id)):
        return None
    return users_collection.find_one({"_id": ObjectId(str(user_id)), "is_active": {"$ne": False}})


def _attendance_approval_chain(applicant: dict[str, Any]) -> list[dict[str, str]]:
    """Reporting Manager -> manager's manager -> assigned HOD -> HR Admin.

    Duplicate people are collapsed; an assigned person who is already HOD/HR
    Admin does not receive the same request twice.
    """
    chain: list[dict[str, str]] = []
    seen = {str(applicant["_id"])}
    def add(user: dict[str, Any] | None, stage: str, label: str) -> None:
        if not user:
            return
        uid = str(user.get("_id") or "")
        if not uid or uid in seen:
            return
        seen.add(uid)
        chain.append({"user_id": uid, "employee_id": str(user.get("employee_id") or ""), "name": str(user.get("name") or label), "stage": stage, "label": label})

    manager = _active_user(_manager_id(applicant))
    if not manager or str(manager.get("_id")) == str(applicant.get("_id")):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
            "A valid active Reporting Manager must be assigned before an attendance request can be submitted.")
    add(manager, "reporting_manager", "Reporting Manager")
    line_manager = _active_user(_manager_id(manager)) if manager else None
    add(line_manager, "line_manager", "Line Manager")

    # The existing Reporting Manager setup stores explicit HOD and HR Admin
    # assignments on the employee's user record.
    hod_id = applicant.get("hod_id")
    if not hod_id and manager:
        hod_id = manager.get("hod_id")
    if not hod_id and line_manager:
        hod_id = line_manager.get("hod_id")
    hod = _active_user(str(hod_id) if hod_id else None)
    if not hod:
        if manager and str(manager.get("role", "")).strip().lower() == "hr manager":
            hod = manager
        elif line_manager and str(line_manager.get("role", "")).strip().lower() == "hr manager":
            hod = line_manager
        else:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                "A valid HOD must be assigned in Reporting Manager settings before an attendance request can be submitted.")
    add(hod, "hod", "HOD")

    hr_id = applicant.get("hr_admin_id")
    if not hr_id and manager:
        hr_id = manager.get("hr_admin_id")
    if not hr_id and line_manager:
        hr_id = line_manager.get("hr_admin_id")
    hr_admin = _active_user(str(hr_id) if hr_id else None)
    if not hr_admin:
        if manager and str(manager.get("role", "")).strip().lower() in {"hr admin", "administrator"}:
            hr_admin = manager
        elif line_manager and str(line_manager.get("role", "")).strip().lower() in {"hr admin", "administrator"}:
            hr_admin = line_manager
        else:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                "A valid HR Admin must be assigned as the final approver in Reporting Manager settings.")

    # If the same account occupies an earlier management role and HR Admin,
    # keep one approval only and place it at the final HR Admin stage.
    hr_admin_id = str(hr_admin["_id"])
    chain = [entry for entry in chain if entry["user_id"] != hr_admin_id]
    chain.append({"user_id": hr_admin_id, "name": str(hr_admin.get("name") or "HR Admin"),
                  "stage": "hr_admin", "label": "HR Admin"})
    return chain


def _notify_current_attendance_approver(request: dict[str, Any], approver: dict[str, str], stage_index: int) -> None:
    try:
        _notify(
            approver["user_id"],
            f"Attendance Request Awaiting {approver['label']} Approval",
            f"{request.get('employee_name', 'An employee')} ({request.get('employee_id', '')}) submitted attendance request "
            f"{request.get('request_number')} for {', '.join(_date_label(value) for value in request.get('attendance_dates', []))}. "
            f"Please review the request and submit your {approver['label']} decision in Attendance > Attendance Requests. "
            f"Approval stage {stage_index + 1} of {len(request.get('approval_chain', []))}.",
            request,
            f"stage_{stage_index}_assigned",
        )
    except Exception:
        logger.exception("Unable to notify attendance request approver %s", approver.get("user_id"))


def reroute_pending_attendance_requests(user_ids: list[str] | set[str]) -> int:
    """Move pending requests away from intermediate approvers who are no longer active.

    The approval chain is fixed at submission. When an assigned Reporting
    Manager, Line Manager or HOD is deactivated or deleted, the request would
    otherwise stay with that account. Advance it to the next active approver in
    its own chain; the final HR Admin stage is role-authorized, so it is always
    reachable.
    """
    ids = [str(value) for value in (user_ids or []) if str(value or "").strip()]
    if not ids:
        return 0
    moved = 0
    for request in attendance_requests_collection.find({
        "current_approver_id": {"$in": ids},
        "status": {"$in": list(ACTIVE_REQUEST_STATUSES)},
    }):
        chain = request.get("approval_chain") or []
        current_index = int(request.get("approval_stage_index") or 0)
        if not chain or current_index >= len(chain) - 1:
            continue  # Final HR Admin stage: any HR Admin can decide.
        if _active_user(request.get("current_approver_id")):
            continue  # Still active (for example, only the role changed).
        next_index = len(chain) - 1
        for index in range(current_index + 1, len(chain) - 1):
            if _active_user(chain[index].get("user_id")):
                next_index = index
                break
        next_approver = chain[next_index]
        skipped = chain[current_index]
        now = datetime.now(timezone.utc)
        history_entry = {
            "stage": skipped.get("stage"), "label": skipped.get("label"),
            "approver_id": skipped.get("user_id"), "approver_name": skipped.get("name"),
            "decision": "skipped", "comments": "The assigned approver is no longer active. The request moved to the next approver.",
            "at": now,
        }
        updated = attendance_requests_collection.find_one_and_update(
            {"_id": request["_id"], "current_approver_id": request.get("current_approver_id"),
             "status": {"$in": list(ACTIVE_REQUEST_STATUSES)}},
            {"$set": {"approval_stage_index": next_index, "current_approver_id": next_approver["user_id"],
                      "current_approver_stage": next_approver["stage"], "updated_at": now},
             "$push": {"approval_history": history_entry}},
            return_document=ReturnDocument.AFTER,
        )
        if updated:
            moved += 1
            _notify_current_attendance_approver(updated, next_approver, next_index)
    return moved


def _department(user: dict[str, Any]) -> str:
    employee_master = db["employees"].find_one({"employee_id": str(user.get("employee_id") or "")}) or {}
    employee_details = db["employee_details"].find_one({"user_id": str(user["_id"])}) or {}
    return user.get("department") or employee_master.get("department") or employee_details.get("department") or ""


def _payroll_status(employee_id: str, period: str, cache: dict[str, str | None] | None = None) -> str | None:
    if cache is not None and period in cache:
        return cache[period]
    row = payroll_collection.find_one({"employee_id": employee_id, "period": period}, {"status": 1}) if employee_id else None
    value = row.get("status") if row else None
    if cache is not None:
        cache[period] = value
    return value


def _payroll_lock_reason(period: str, payroll_status: str | None) -> str | None:
    if payroll_status in PAYROLL_FINALIZED_STATUSES:
        return f"Payroll for {period} is {payroll_status}; attendance for this month is locked."
    return None


def _payroll_draft_note(period: str, payroll_status: str | None) -> str | None:
    if payroll_status in PAYROLL_DRAFT_STATUSES:
        return (
            f"Payroll for {period} is already calculated (draft). Saving this decision marks that payroll as "
            "outdated; disapprove and recalculate it before payroll approval."
        )
    return None


def _attendance_category(record: dict[str, Any] | None) -> str | None:
    if not record:
        return None
    if record.get("attendance_type") == "WFH" or record.get("attendance_source") == "WFH_FACE_GPS":
        return "Work From Home"
    if record.get("attendance_type") == "OFFICE" or record.get("attendance_source") in {"ESSL", "MANUAL"}:
        return "Office"
    if record.get("attendance_source") == "ATTENDANCE_REQUEST":
        # Records approved before the category was preserved: use the source
        # of the punch record the approved request replaced.
        previous = record.get("correction_previous") or {}
        if previous.get("attendance_source") == "WFH_FACE_GPS":
            return "Work From Home"
        if previous.get("attendance_source") in {"ESSL", "MANUAL"}:
            return "Office"
    return None


def _validate_month(year: int, month: int, joining: date | None = None) -> tuple[date, date]:
    return validate_calendar_month(year, month, joining, company_today())


def _upcoming_leave(user_id: str, start: date, end: date, today: date) -> dict[date, dict[str, Any]]:
    """Approved leave on future dates of the range (not yet synced to attendance)."""
    first = max(start, today + timedelta(days=1))
    if first > end:
        return {}
    result: dict[date, dict[str, Any]] = {}
    for request in db["leave_requests"].find({
        "user_id": user_id, "status": "approved",
        "from_date": {"$lte": end.isoformat()}, "to_date": {"$gte": first.isoformat()},
    }):
        leave_type_id = str(request.get("leave_type_id") or "")
        leave_type = db["leave_types"].find_one({"_id": ObjectId(leave_type_id)}, {"name": 1}) if ObjectId.is_valid(leave_type_id) else None
        details = {
            "leave_type_code": _get_leave_type_code(request),
            "leave_type_name": (leave_type or {}).get("name"),
            "day_part": request.get("day_part") or "full_day",
            "from_date": str(request["from_date"])[:10],
            "to_date": str(request["to_date"])[:10],
        }
        current = max(first, date.fromisoformat(details["from_date"]))
        stop = min(end, date.fromisoformat(details["to_date"]))
        while current <= stop:
            if _leave_covers(request, current.isoformat()):
                result[current] = details
            current += timedelta(days=1)
    return result


def _permissions_by_date(user_id: str, start: date, end: date) -> dict[date, list[dict[str, Any]]]:
    """Pending and approved permission requests in the range, per date."""
    if start > end:
        return {}
    result: dict[date, list[dict[str, Any]]] = {}
    for item in db["permission_requests"].find({
        "user_id": user_id, "status": {"$in": ["pending", "approved"]},
        "permission_date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
    }).sort("start_time", 1):
        # A WFH Late Permission is labelled separately; its interval is used
        # exactly as before by the attendance calculations.
        is_late = item.get("request_type") == leave.WFH_LATE_PERMISSION_REQUEST_TYPE
        result.setdefault(date.fromisoformat(str(item["permission_date"])[:10]), []).append({
            "start_time": item.get("start_time"),
            "end_time": item.get("end_time"),
            "status": item.get("status"),
            "reason": item.get("reason"),
            "permission_type": "late_permission" if is_late else "permission",
            "label": "Late Permission" if is_late else "Permission",
        })
    return result


def _ensure_monthly_auto_weekly_offs(user: dict[str, Any], year: int, month: int) -> int:
    """Deprecated compatibility shim: Weekly Off records are manual-only."""
    return 0

def _month_context(user: dict[str, Any], year: int, month: int) -> dict[str, Any]:
    """Attendance data shared by the calendar, request creation and HR review."""
    start = date(year, month, 1)
    end = date(year, month, monthrange(year, month)[1])
    user_id = str(user["_id"])
    today = company_today()
    _sync_leave_for_user_range(user_id, start.isoformat(), end.isoformat())
    window_end = today + timedelta(days=CALENDAR_FORWARD_DAYS)
    records = {
        str(record.get("attendance_date"))[:10]: record
        for record in attendance_collection.find(
            {"user_id": user_id, "attendance_date": {"$gte": start.isoformat(), "$lte": end.isoformat()}}
        )
    }
    holidays = leave._holiday_names(user, start, end)
    joining = leave._joining_date(user)
    upcoming_leave = _upcoming_leave(user_id, start, min(end, window_end), today)
    configured_weekdays = company_weekly_off_weekdays()
    # Weekly Off dates are displayed only when a record exists. The employee
    # schedule remains available for validation in the manual generation API.
    return {
        "start": start,
        "end": end,
        "records": records,
        "holidays": holidays,
        "weekly_offs": configured_weekdays,
        "joining": joining,
        "today": today,
        "month_completed": end < today,
        "window_end": window_end,
        "upcoming_leave": upcoming_leave,
        "permissions": _permissions_by_date(user_id, start, min(end, window_end)),
    }


def _day_status(current: date, record: dict[str, Any] | None, ctx: dict[str, Any]) -> str:
    if record:
        # Present with a Check-In but no Check-Out (day over) is an Attendance Issue.
        return str(record_effective_status(record) or "Not Marked")
    if current > ctx["today"]:
        # Future dates show known holidays, approved leave and weekly offs.
        if ctx["joining"] and current < ctx["joining"]:
            return BEFORE_JOINING
        if current > ctx.get("window_end", date.max):
            return "Upcoming"
        if current in ctx["holidays"]:
            return "Holiday"
        if current in ctx.get("upcoming_leave", {}):
            return "Leave"
        return "Upcoming"
    if current in ctx["holidays"]:
        return "Holiday"
    if ctx["joining"] and current < ctx["joining"]:
        return BEFORE_JOINING
    return "Not Marked"


def _weekly_off_limit(user: dict[str, Any] | None = None, year: int | None = None, month: int | None = None) -> int:
    """Return the same joining-month prorated entitlement used by Weekly Off selection."""
    if user is not None and year is not None and month is not None:
        return monthly_weekly_off_entitlement(leave._joining_date(user), year, month)
    try:
        return min(4, int(leave._company_policy().get("weekly_offs_per_month") or DEFAULT_WEEKLY_OFF_MONTHLY_LIMIT))
    except (TypeError, ValueError):
        return DEFAULT_WEEKLY_OFF_MONTHLY_LIMIT


def _pending_items(user_id: str, period: str, exclude_request_id: str | None = None) -> list[dict[str, Any]]:
    """Requested dates of other active requests; reserved against monthly limits."""
    items = []
    for request in attendance_requests_collection.find(
        {"user_id": user_id, "status": {"$in": list(ACTIVE_REQUEST_STATUSES)}, "periods": period},
        {"dates": 1},
    ):
        if str(request["_id"]) == exclude_request_id:
            continue
        items.extend(item for item in request.get("dates", []) if str(item.get("attendance_date", "")).startswith(period))
    return items


def _medical_leave_types() -> dict[str, str]:
    """Leave-module Medical Leave types as {leave_type_id: code}."""
    return {
        str(item["_id"]): str(item.get("code") or "").upper()
        for item in db["leave_types"].find({}, {"code": 1, "name": 1})
        if leave._is_medical_leave_type(item)
    }


def _month_usage(user: dict[str, Any], ctx: dict[str, Any], exclude_request_id: str | None = None) -> dict[str, float]:
    """Weekly Off and Medical Leave days already used or reserved in a month.

    Weekly Off counts every day of the month whose effective status is Weekly
    Off (a recorded Weekly Off, or an unrecorded configured weekly-off day) plus
    pending requests for Weekly Off. Medical Leave is shared with the Leave
    module: approved Medical Leave in attendance, pending Medical Leave
    applications and pending Medical Leave attendance requests. Rejected and
    cancelled requests never count.
    """
    weekly_off = 0
    medical = 0.0
    medical_types = _medical_leave_types()
    medical_codes = set(medical_types.values())
    whole_month = {**ctx, "today": date.max}
    current = ctx["start"]
    while current <= ctx["end"]:
        record = ctx["records"].get(current.isoformat())
        # The joining-month entitlement is prorated and dates before joining
        # must never consume the employee's Weekly Off allowance.
        if (not ctx.get("joining") or current >= ctx["joining"]) and _day_status(current, record, whole_month) == "Weekly Off":
            weekly_off += 1
        if record and (record.get("medical_leave") or (
            str(record.get("status") or "").casefold() == "leave"
            and str(record.get("leave_type_code") or "").upper() in medical_codes
        )):
            medical += 0.5 if "half" in str(record.get("leave_day_part") or "") else 1
        current += timedelta(days=1)
    period = ctx["start"].isoformat()[:7]
    for item in _pending_items(str(user["_id"]), period, exclude_request_id):
        weekly_off += item.get("requested_status") == "Weekly Off"
        medical += item.get("requested_status") == "Medical Leave"
    if medical_types:
        for application in db["leave_requests"].find({
            "user_id": str(user["_id"]), "leave_type_id": {"$in": list(medical_types)},
            "status": {"$in": ["pending", "pending_hr_admin", "approved"]},
        }, {"leave_dates": 1, "from_date": 1, "day_part": 1, "status": 1}):
            per_day = 0.5 if "half" in str(application.get("day_part") or "") else 1
            dates = application.get("leave_dates") or [application.get("from_date")]
            for value in dates:
                iso = str(value or "")[:10]
                if not iso.startswith(period):
                    continue
                # Approved leave is normally represented in attendance. Count
                # approved future dates here until their lazy attendance sync
                # creates the canonical Medical Leave attendance record.
                recorded = ctx["records"].get(iso)
                already_recorded = bool(recorded and (
                    recorded.get("medical_leave")
                    or str(recorded.get("leave_type_code") or "").upper() in medical_codes
                ))
                if application.get("status") == "approved" and already_recorded:
                    continue
                medical += per_day
    return {"weekly_off_used": weekly_off, "medical_leave_used": medical}


def leave_module_medical_problem(user: dict[str, Any], leave_dates: list[date], day_part: str) -> str | None:
    """Monthly Medical Leave rule for Leave module applications (None if allowed)."""
    weekly_limit = _weekly_off_limit()
    per_day = 0.5 if day_part != "full_day" else 1
    by_month: dict[tuple[int, int], int] = {}
    for value in leave_dates:
        by_month[(value.year, value.month)] = by_month.get((value.year, value.month), 0) + 1
    for (year, month), count in sorted(by_month.items()):
        label = date(year, month, 1).strftime("%B %Y")
        usage = _month_usage(user, _month_context(user, year, month))
        if usage["medical_leave_used"] + per_day * count > MEDICAL_LEAVE_MONTHLY_LIMIT:
            return (
                f"Medical Leave is limited to {MEDICAL_LEAVE_MONTHLY_LIMIT} day per month per employee; "
                f"{usage['medical_leave_used']:g} day(s) of {label} are already used or pending."
            )
    return None


def _medical_leave_availability(usage: dict[str, int], weekly_limit: int, extra_weekly_offs: int = 0) -> tuple[bool, str | None]:
    """One Medical Leave day is available per calendar month.

    Weekly Off usage is independent. Unused monthly entitlement never carries
    into another month; this helper is called with month-scoped usage only.
    """
    if usage["medical_leave_used"] + 1 > MEDICAL_LEAVE_MONTHLY_LIMIT:
        return False, f"the monthly limit of {MEDICAL_LEAVE_MONTHLY_LIMIT} medical leave has been reached."
    return True, None


def _leave_correction_balance(user: dict[str, Any], selected: date | str, code: str, exclude_request_id: str | None = None) -> float:
    """Use Leave Management's CL monthly entitlement and ML six-month ledger."""
    if isinstance(selected, str):
        selected = date.fromisoformat(selected)
    user_id = str(user["_id"])
    leave_type = db["leave_types"].find_one({"code": code, "is_active": True})
    if not leave_type:
        return 0.0
    if code == "CL":
        policy = leave._get_policy(str(leave_type["_id"])) or {}
        entitlement = min(float(policy.get("monthly_entitlement", 0) or 0), 1.0)
        used, pending = leave._monthly_leave_usage(
            user_id, str(leave_type["_id"]), selected.year, selected.month, exclude_request_id,
        )
        return round(max(entitlement - used - pending, 0.0), 2)
    ml = leave._ml_cycle_balance(user, company_today(), exclude_request_id=exclude_request_id)
    return round(max(float(ml.get("available", 0) or 0), 0.0), 2)


def _leave_correction_availability(
    user: dict[str, Any], selected: date | str, code: str,
    exclude_request_id: str | None = None, requested_days: float = 1.0,
) -> tuple[bool, str]:
    available = _leave_correction_balance(user, selected, code, exclude_request_id)
    if available + 1e-9 >= requested_days:
        return True, ""
    if code == "CL":
        selected_date = date.fromisoformat(selected) if isinstance(selected, str) else selected
        return False, f"CL monthly entitlement is exhausted for {selected_date.strftime('%B %Y')}."
    ml = leave._ml_cycle_balance(user, company_today(), exclude_request_id=exclude_request_id)
    return False, f"ML balance is insufficient in the current six-month cycle ({ml['cycle_start']} to {ml['cycle_end']})."


def _status_options(base_status: str, usage: dict[str, int], weekly_limit: int, user: dict[str, Any] | None = None, selected: date | None = None) -> tuple[list[str], list[str]]:
    """Permitted statuses for a date plus explanations for limit-blocked ones."""
    options: list[str] = []
    notes: list[str] = []
    medical = _medical_leave_availability(usage, weekly_limit)
    for option in STATUS_TRANSITIONS.get(base_status, ()):
        if option == "Weekly Off" and usage["weekly_off_used"] >= weekly_limit:
            notes.append(
                f"Weekly Off is unavailable: the monthly limit of {weekly_limit} weekly off day(s) has been reached "
                f"({usage['weekly_off_used']} recorded or requested)."
            )
            continue
        if option in {"Casual Leave", "Medical Leave"}:
            continue
        options.append(option)
    if user and selected:
        for label, code in (("Casual Leave", "CL"), ("Medical Leave", "ML")):
            if label not in STATUS_TRANSITIONS.get(base_status, ()):
                continue
            minimum = 0.5 if code == "CL" else 1.0
            available, reason = _leave_correction_availability(user, selected, code, requested_days=minimum)
            if available:
                options.append(label)
            else:
                notes.append(f"{label} unavailable: {reason}")
    return options, notes


def _build_calendar(user: dict[str, Any], year: int, month: int) -> dict[str, Any]:
    """Authoritative per-date status, request eligibility and options for one month."""
    _validate_month(year, month, leave._joining_date(user))
    ctx = _month_context(user, year, month)
    user_id = str(user["_id"])
    employee_id = str(user.get("employee_id") or "")
    from app.working_details import applicable_schedule
    employee_working_details = db["employee_details"].find_one({"user_id": user_id}) or {}
    today = ctx["today"]
    period = f"{year:04d}-{month:02d}"
    claims = {
        claim["attendance_date"]: claim["request_id"]
        for claim in attendance_request_date_claims_collection.find(
            {"user_id": user_id, "attendance_date": {"$gte": ctx["start"].isoformat(), "$lte": ctx["end"].isoformat()}}
        )
    }
    requests_by_id = {
        str(item["_id"]): item
        for item in attendance_requests_collection.find(
            {"_id": {"$in": [ObjectId(value) for value in set(claims.values()) if ObjectId.is_valid(value)]}},
            {"request_number": 1, "status": 1, "dates": 1},
        )
    } if claims else {}
    payroll_status = _payroll_status(employee_id, period)
    payroll_lock = payroll_status in PAYROLL_FINALIZED_STATUSES
    usage = _month_usage(user, ctx)
    weekly_limit = _weekly_off_limit(user, year, month)
    medical = _medical_leave_availability(usage, weekly_limit)

    days: list[dict[str, Any]] = []
    current = ctx["start"]
    while current <= ctx["end"]:
        iso = current.isoformat()
        record = ctx["records"].get(iso)
        day_status = _day_status(current, record, ctx)
        in_window = current <= ctx["window_end"]
        upcoming_leave = ctx["upcoming_leave"].get(current)
        permissions = ctx["permissions"].get(current, [])

        claim_request = requests_by_id.get(claims.get(iso, ""))
        request_info = None
        if claim_request:
            requested = next((item for item in claim_request.get("dates", []) if item.get("attendance_date") == iso), {})
            request_info = {
                "request_id": str(claim_request["_id"]),
                "request_number": claim_request.get("request_number"),
                "status": claim_request.get("status"),
                "requested_status": requested.get("requested_status"),
            }

        approved_day_leaves = _approved_leaves_for_date(iso, user_id)
        approved_half_leaves = [
            item for item in approved_day_leaves
            if str(item.get("day_part") or "").casefold() in {"first_half", "second_half"}
        ]
        approved_half_parts = {str(item.get("day_part") or "").casefold() for item in approved_half_leaves}
        approved_half_leave = approved_half_leaves[0] if len(approved_half_parts) == 1 else None
        approved_full_day_leave = (
            any(str(item.get("day_part") or "full_day").casefold() == "full_day" for item in approved_day_leaves)
            or {"first_half", "second_half"}.issubset(approved_half_parts)
        )
        leave_part = (
            str(approved_half_leave.get("day_part"))
            if approved_half_leave else
            (record or {}).get("leave_day_part") or (upcoming_leave or {}).get("day_part")
        )
        leave_type_code = (
            _get_leave_type_code(approved_half_leave) if approved_half_leave
            else (record or {}).get("leave_type_code") or (upcoming_leave or {}).get("leave_type_code")
        )
        request_base_status = "Half-Day Present" if approved_half_leave and not approved_full_day_leave else day_status
        options, option_notes = _status_options(request_base_status, usage, weekly_limit, user, current)
        if request_base_status == "Half-Day Present" and approved_half_leave:
            # A half-day leave date can only be corrected for the other half.
            # The approved leave half is preserved by the request validator.
            options = ["Half-Day Present"]
        schedule = applicable_schedule(user_id, current, details=employee_working_details)
        daily_metrics = _calculate_daily_attendance(user_id, current, user)
        day_check_in = daily_metrics.get("first_check_in") or (record or {}).get("check_in_time")
        day_check_out = daily_metrics.get("last_check_out") or (record or {}).get("check_out_time")
        if day_status == ATTENDANCE_ISSUE:
            day_check_in = (record or {}).get("check_in_time")
            day_check_out = (record or {}).get("check_out_time")
        day_total_minutes = int(daily_metrics.get("working_minutes") or 0)
        approved_permission_intervals = [
            (item.get("start_time"), item.get("end_time"))
            for item in permissions if str(item.get("status") or "").casefold() == "approved"
        ]
        permission_minutes = union_interval_minutes(approved_permission_intervals)
        permission_additional_minutes = permission_minutes_outside_total_duration(approved_permission_intervals, day_check_in, day_check_out)
        effective_minutes = effective_working_minutes(day_total_minutes, permission_additional_minutes)
        day_completed = bool(current < today or (current == today and day_check_out and daily_metrics.get("attendance_state") != "In Progress"))
        half_day = classify_half_day(
            total_duration_minutes=int(daily_metrics.get("elapsed_minutes") or daily_metrics.get("total_duration_minutes") or 0),
            permission_intervals=approved_permission_intervals,
            recalculated_base=_is_automatic_attendance_record(record),
            half_day_threshold_minutes=int(schedule.get("half_day_working_duration") or 0),
            scheduled_start=schedule.get("scheduled_work_start_time"),
            scheduled_end=schedule.get("scheduled_work_end_time"),
            check_in=day_check_in,
            check_out=day_check_out,
            day_completed=day_completed,
            base_status=day_status,
            leave_day_part=leave_part,
            leave_is_full_day=bool(approved_full_day_leave or (day_status in {"Leave", "Medical Leave"} and (not leave_part or leave_part == "full_day"))),
            working_intervals=daily_metrics.get("working_intervals") or [],
        )
        if record and record.get("first_half_status") and record.get("second_half_status") and (record.get("hr_admin_modified") or str(record.get("attendance_source") or "").upper() in {"MANUAL", "ADMIN", "ATTENDANCE_REQUEST"}):
            half_day.update(combine_half_day_statuses(record["first_half_status"], record["second_half_status"]))
            half_day["half_day_eligibility"] = record.get("half_day_eligibility")
            half_day["actual_working_minutes"] = record.get("actual_working_minutes", effective_minutes)
        issue = attendance_issue(
            day_check_in, day_check_out, daily_metrics.get("working_intervals") or [],
            attendance_date=current, now=company_now(),
            scheduled_start=schedule.get("scheduled_work_start_time"),
            scheduled_end=schedule.get("scheduled_work_end_time"),
        )
        is_issue_date = day_status == ATTENDANCE_ISSUE
        if is_issue_date:
            # An Attendance Issue is neither Present nor Absent in any half-day count.
            half_day.update(
                first_half_status=ATTENDANCE_ISSUE, second_half_status=ATTENDANCE_ISSUE,
                half_day_present="No", half_day_present_side=None,
            )
        early_minutes, late_minutes = _going_by_minutes(day_check_out, schedule.get("scheduled_work_end_time"))
        # A persisted Absent status is an explicit attendance result, even when
        # there are no punches. Only a date with no attendance record is Not Marked.
        # Do not erase an authoritative Absent record merely because its punch pair is empty.
        resolved_day_status = day_status
        # Keep the WFH automatic-absence marker available to the calendar response.
        # This must be computed for each date before it is serialized below.
        auto_absent = is_wfh_auto_absent(record)
        if day_status not in {"Holiday", "Weekly Off", "Leave", "Medical Leave", BEFORE_JOINING}:
            # Missing both punches is Not Marked. Do not infer Absent solely
            # because a scheduled date has passed without an attendance record.
            if not issue["has_attendance_issue"] and day_completed:
                _status_override = half_day_status_override(
                    half_day,
                    total_duration_minutes=int(daily_metrics.get("elapsed_minutes") or daily_metrics.get("total_duration_minutes") or 0),
                    half_day_threshold_minutes=int(schedule.get("half_day_working_duration") or 0),
                    check_in=day_check_in, check_out=day_check_out, day_completed=day_completed,
                    current_status=day_status,
                    recalculated=_is_automatic_attendance_record(record),
                )
                if _status_override:
                    resolved_day_status = _status_override
        reason = None
        # Today becomes requestable only after the employee's scheduled shift
        # has ended. This prevents requests against an attendance day that is
        # still in progress while allowing corrections for today's elapsed time.
        today_request_window_open = False
        if current == today:
            scheduled_end = str(schedule.get("scheduled_work_end_time") or "").strip()[:5]
            now_clock = company_now().astimezone(COMPANY_TZ).strftime("%H:%M")
            today_request_window_open = bool(scheduled_end and now_clock >= scheduled_end)
        if current > today or (current == today and not today_request_window_open):
            reason = (
                "Today's Attendance Request is available only after your scheduled end time "
                f"({schedule.get('scheduled_work_end_time') or 'not configured'})."
                if current == today else "Future dates cannot be requested. Attendance Requests are available for past dates only."
            )
        elif day_status == BEFORE_JOINING or (ctx["joining"] and current < ctx["joining"]):
            # Includes pre-joining weekly offs and holidays.
            reason = "This date is before your joining date."
        elif day_status in {"Leave", "Medical Leave"} and not (approved_half_leave and not approved_full_day_leave):
            reason = "Leave dates are managed in the Leave module."
        elif request_base_status not in STATUS_TRANSITIONS:
            reason = f"{day_status} dates cannot be corrected through an attendance request."
        elif request_info:
            reason = f"Request {request_info['request_number']} is already {request_info['status']} for this date."
        elif payroll_lock:
            reason = _payroll_lock_reason(period, payroll_status)
        elif not options:
            reason = "No attendance status can be requested for this date. " + " ".join(option_notes)

        days.append({
            "attendance_date": iso,
            "status": resolved_day_status,
            "status_label": (
                "Casual Leave (CL)" if record and record.get("leave_type_code") == "CL"
                else "Medical Leave (ML)" if record and record.get("leave_type_code") == "ML"
                else resolved_day_status
            ),
            "attendance_category": _attendance_category(record),
            # Expose the source/type and persisted modification timestamp to
            # read-only calendar consumers (including Team Member Details).
            # The calendar previously returned only the category/source, so
            # the detail panel rendered '-' for fields it expected on the row.
            "attendance_type": (record or {}).get("attendance_type") or _attendance_category(record),
            "attendance_source": record.get("attendance_source") if record else None,
            "wfh_manual": wfh_manual_summary(record),
            "updated_at": (record or {}).get("updated_at") or (record or {}).get("attendance_calculation_updated_at") or (record or {}).get("created_at"),
            "check_in_time": _attendance_clock_hhmm(day_check_in),
            "check_out_time": _attendance_clock_hhmm(day_check_out),
            "working_duration": daily_metrics.get("working_duration") or "0h 00m",
            "working_minutes": int(daily_metrics.get("working_minutes") or 0),
             "total_duration": _format_duration(int(daily_metrics.get("elapsed_minutes") or 0)),
            "total_duration_minutes": int(daily_metrics.get("elapsed_minutes") or 0),
            "effective_working_minutes": effective_minutes,
            "actual_elapsed_minutes": int(daily_metrics.get("elapsed_minutes") or 0),
            "break_duration": daily_metrics.get("break_duration") or "0h 00m",
            "break_minutes": int(daily_metrics.get("break_minutes", daily_metrics.get("visible_break_minutes", 0)) or 0),
            "working_type": schedule.get("working_type") or "",
            "scheduled_work_start_time": schedule.get("scheduled_work_start_time") or "",
            "scheduled_work_end_time": schedule.get("scheduled_work_end_time") or "",
            "scheduled_work_duration": int(schedule.get("scheduled_work_duration") or 0),
            "half_day_working_duration": int(schedule.get("half_day_working_duration") or 0),
            "half_day_working_duration_text": schedule.get("half_day_working_duration_text") or "",
            "half_day_threshold_met": bool(schedule.get("half_day_working_duration") and int(daily_metrics.get("elapsed_minutes") or daily_metrics.get("total_duration_minutes") or 0) >= int(schedule.get("half_day_working_duration") or 0)),
            "effective_working_minutes": effective_minutes,
            "first_half_check_in_time": _attendance_clock_hhmm((record or {}).get("first_half_check_in_time")),
            "first_half_check_out_time": _attendance_clock_hhmm((record or {}).get("first_half_check_out_time")),
            "second_half_check_in_time": _attendance_clock_hhmm((record or {}).get("second_half_check_in_time")),
            "second_half_check_out_time": _attendance_clock_hhmm((record or {}).get("second_half_check_out_time")),
            "permission_total_minutes": permission_minutes,
            "working_intervals": daily_metrics.get("working_intervals") or [],
            "early_going_by_minutes": early_minutes,
            "late_going_by_minutes": late_minutes,
            "early_going_by": _format_duration(early_minutes) if early_minutes is not None else "—",
            "late_going_by": _format_duration(late_minutes) if late_minutes is not None else "—",
            **issue,
            **half_day,
            "is_attendance_issue": is_issue_date,
            "attendance_issue_details": ["Missing check-out time"] if is_issue_date else issue.get("attendance_issue_details", []),
            "is_wfh_auto_absent": auto_absent,
            "leave_type_code": leave_type_code,
            "leave_day_part": leave_part,
            "approved_half_leave": bool(approved_half_leave and not approved_full_day_leave),
            "upcoming_leave": upcoming_leave if day_status == "Leave" else None,
            "permissions": permissions,
            "is_holiday": current in ctx["holidays"] and in_window,
            "holiday_name": ctx["holidays"].get(current) if day_status == "Holiday" else None,
            "is_weekly_off": day_status == "Weekly Off",
            "is_today": current == today,
            "is_future": current > today,
            "is_after_window": not in_window,
            # Upcoming holiday / leave / permission dates open a read-only detail view.
            "has_upcoming_details": current > today and in_window and (
                day_status in {"Holiday", "Leave"} or bool(permissions)
            ),
            "is_before_joining": bool(ctx["joining"] and current < ctx["joining"]),
            "has_record": record is not None,
            "request": request_info,
            "eligible_for_request": reason is None,
            "ineligible_reason": reason,
            "request_options": options if reason is None else [],
            "option_notes": option_notes if reason is None else [],
            "casual_leave_available": (
                _leave_correction_balance(user, current, "CL")
                if user and current else 0.0
            ),
        })
        current += timedelta(days=1)

    return {
        "year": year,
        "month": month,
        "period": period,
        "payroll_status": payroll_status,
        "payroll_locked": payroll_lock,
        "today": today.isoformat(),
        "joining_date": ctx["joining"].isoformat() if ctx["joining"] else None,
        "calendar_end": (today + timedelta(days=CALENDAR_FORWARD_DAYS)).isoformat(),
        "weekly_off_weekdays": [WEEKDAY_NAMES[index] for index in sorted(ctx["weekly_offs"])],
        "weekly_off_configured": bool(ctx["weekly_offs"]),
        "limits": {
            "weekly_off_limit": weekly_limit,
            "weekly_off_used": usage["weekly_off_used"],
            "medical_leave_limit": MEDICAL_LEAVE_MONTHLY_LIMIT,
            "medical_leave_used": usage["medical_leave_used"],
            "medical_leave_available": medical[0],
            "medical_leave_note": f"Medical Leave is unavailable: {medical[1]}" if medical[1] else None,
        },
        "days": days,
    }


def _next_request_number() -> str:
    sequence = notification_sequences_collection.find_one_and_update(
        {"_id": "attendance_request"}, {"$inc": {"value": 1}},
        upsert=True, return_document=ReturnDocument.AFTER,
    )
    return f"AR{int(sequence['value']):04d}"


def _notify(recipient_id: str, title: str, message: str, request: dict[str, Any], key: str) -> None:
    """Create one in-app notification in the existing Leave notification feed."""
    request_id = str(request["_id"])
    notification_key = f"attendance_request:{request_id}:{key}:{recipient_id}"
    if leave_notifications_collection.find_one({"notification_key": notification_key}):
        return  # Retried operation: never notify twice.
    recipient = users_collection.find_one({"_id": ObjectId(recipient_id)}) if ObjectId.is_valid(recipient_id) else None
    if not recipient:
        return
    sequence = notification_sequences_collection.find_one_and_update(
        {"_id": "leave_notification"}, {"$inc": {"value": 1}},
        upsert=True, return_document=ReturnDocument.AFTER,
    )
    leave_notifications_collection.insert_one({
        "leave_notification_id": f"L{int(sequence['value']):03d}",
        "notification_key": notification_key,
        "recipient_user_id": recipient_id,
        "employee_name": request.get("employee_name"),
        "employee_id": request.get("employee_id"),
        "leave_request_id": None,
        "attendance_request_id": request_id,
        "related_user_id": request.get("user_id"),
        "related_user_name": request.get("employee_name"),
        "notification_type": "attendance_request",
        "title": title,
        "message": message,
        "is_read": False, "is_starred": False, "is_deleted": False,
        "created_at": datetime.now(timezone.utc), "expires_at": None,
        "read_at": None, "deleted_at": None,
    })


def _audit(actor: dict[str, Any], action: str, request: dict[str, Any], details: dict[str, Any] | None = None) -> None:
    # audit_logs has a $jsonSchema validator (user_id, action, timestamp). An
    # audit failure must not turn an already-saved operation into an error.
    try:
        audit_logs_collection.insert_one({
            "user_id": str(actor["_id"]),
            "action": action,
            "entity": "attendance_request",
            "entity_id": str(request["_id"]),
            "new_value": {"request_number": request.get("request_number"), **(details or {})},
            "timestamp": datetime.now(timezone.utc),
        })
    except Exception:
        logger.exception("Unable to write audit log %s for attendance request %s", action, request.get("request_number"))


def _serialize(request: dict[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in request.items() if key not in {"_id", "processing_token"}}
    result["id"] = str(request["_id"])
    return result


def _load_request(request_id: str) -> dict[str, Any]:
    if not ObjectId.is_valid(request_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid attendance request ID.")
    request = attendance_requests_collection.find_one({"_id": ObjectId(request_id)})
    if not request:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attendance request not found.")
    return request


def _is_hr_admin(user: dict[str, Any]) -> bool:
    return str(user.get("role", "")).strip().lower() in {"hr admin", "administrator"}


def _release_claims(request_id: str) -> None:
    attendance_request_date_claims_collection.delete_many({"request_id": request_id})


def _reserve_final_casual_leave_claims(request: dict[str, Any], decisions: dict[str, Any]) -> None:
    selected_dates = [
        date.fromisoformat(iso)
        for iso, decision in decisions.items()
        if decision.action == "approve" and decision.final_status == "Casual Leave"
    ]
    if not selected_dates:
        return
    request_id = str(request["_id"])
    claims = leave.leave_cl_monthly_claims_collection
    claimed_months = {
        item["month"] for item in claims.find({"request_id": request_id}, {"month": 1})
    }
    missing_dates = [item for item in selected_dates if item.strftime("%Y-%m") not in claimed_months]
    if missing_dates:
        cl_type = leave.leave_types_collection.find_one({"code": "CL", "is_active": True})
        if not cl_type:
            raise HTTPException(status.HTTP_409_CONFLICT, "Casual Leave is not configured in Leave Management.")
        leave._reserve_cl_monthly_claims(
            str(request["user_id"]), str(cl_type["_id"]), missing_dates, request_id,
        )


def _finalize_casual_leave_claims(request_id: str, results: list[dict[str, Any]]) -> None:
    applied_months = {
        item["attendance_date"][:7]
        for item in results
        if item.get("applied") and item.get("final_status") == "Casual Leave"
    }
    claims = leave.leave_cl_monthly_claims_collection
    for claim in claims.find({"request_id": request_id}, {"month": 1}):
        if claim.get("month") in applied_months:
            claims.update_one(
                {"_id": claim["_id"]},
                {"$set": {"status": "approved", "approved_at": datetime.now(timezone.utc)}},
            )
        else:
            claims.delete_one({"_id": claim["_id"]})


def _local_text(value: datetime) -> str:
    if value.tzinfo is None:  # PyMongo returns naive UTC datetimes.
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(COMPANY_TZ).strftime("%d %b %Y %I:%M %p")


def _date_label(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%a, %d %b %Y")


# ---------------------------------------------------------------------------
# Employee endpoints
# ---------------------------------------------------------------------------

@router.get("/calendar")
def my_attendance_calendar(
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(default=None),
):
    """Monthly calendar for the authenticated employee, including request eligibility."""
    return _build_calendar(_current_user(authorization), year, month)


@router.get("/calendar/user/{user_id}")
def employee_attendance_calendar(
    user_id: str,
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(default=None),
):
    """The same monthly calendar for one employee; read-only for HR Admin and the allocated HOD."""
    _require_attendance_viewer(authorization, user_id, "Only HR Admin, Administrator or HOD can view employee attendance")
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid user ID.")
    employee = users_collection.find_one({"_id": ObjectId(user_id)})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Employee not found.")
    return _build_calendar(employee, year, month)


@router.get("/calendar/team-member/{user_id}")
def team_member_attendance_calendar(
    user_id: str,
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(default=None),
):
    """The same monthly calendar for a direct team member; read-only for the Reporting Manager."""
    manager = _current_user(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid user ID.")
    member = users_collection.find_one({"_id": ObjectId(user_id), "is_active": True})
    manager_id = str(manager["_id"])
    direct_report = bool(member and _manager_id(member) == manager_id)
    line_manager_view = False
    if member and not direct_report:
        member_reporting_manager = _active_user(_manager_id(member))
        line_manager_view = bool(member_reporting_manager and _manager_id(member_reporting_manager) == manager_id)
    if not member or not (direct_report or line_manager_view):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Employee is not a member of your team")
    return _build_calendar(member, year, month)


@router.get("/eligible-dates")
def my_eligible_dates(
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(default=None),
):
    calendar = _build_calendar(_current_user(authorization), year, month)
    return {
        "year": year, "month": month, "period": calendar["period"],
        "payroll_status": calendar["payroll_status"],
        "dates": [day["attendance_date"] for day in calendar["days"] if day["eligible_for_request"]],
    }


def _times_text(check_in: str | None, check_out: str | None) -> str:
    if not check_in and not check_out:
        return ""
    return f" ({check_in or 'no check-in'} – {check_out or 'no check-out'})"


def _time_problem(
    status_value: str | None,
    check_in: str | None,
    check_out: str | None,
    original: dict[str, Any] | None = None,
) -> str | None:
    if status_value != "Present":
        return "Check-in/check-out times apply only to Present." if check_in or check_out else None
    if check_in and check_out and check_out <= check_in:
        return "Check-out time must be later than check-in time."
    # A correction may change recorded times but never erase them.
    if original and original.get("status") in {"Present", ATTENDANCE_ISSUE}:
        if original.get("check_in_time") and not check_in:
            return "Enter a check-in time; an existing check-in cannot be removed."
        if original.get("check_out_time") and not check_out:
            return "Enter a check-out time; an existing check-out cannot be removed."
    return None


def _issue_checkout_problem(original_status: str | None, final_status: str | None, check_out: str | None) -> str | None:
    """An Attendance Issue is cancelled only once HR enters the missing Check-Out."""
    if original_status == ATTENDANCE_ISSUE and final_status == "Present" and not check_out:
        return "Enter the missing check-out time to resolve this Attendance Issue."
    return None


def _half_day_request_fields(user: dict[str, Any], selected: date, values: dict[str, Any]) -> dict[str, Any]:
    from app.working_details import applicable_schedule

    user_id = str(user["_id"])
    schedule = applicable_schedule(user_id, selected)
    try:
        portions = calculate_half_day_portions(
            first_half_status=values.get("first_half_status"),
            second_half_status=values.get("second_half_status"),
            first_half_check_in_time=values.get("first_half_check_in_time"),
            first_half_check_out_time=values.get("first_half_check_out_time"),
            second_half_check_in_time=values.get("second_half_check_in_time"),
            second_half_check_out_time=values.get("second_half_check_out_time"),
            half_day_threshold_minutes=int(schedule.get("half_day_working_duration") or 0),
            scheduled_start=schedule.get("scheduled_work_start_time"),
            scheduled_end=schedule.get("scheduled_work_end_time"),
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    approved_leaves = _approved_leaves_for_date(selected.isoformat(), user_id)
    if any(str(item.get("day_part") or "full_day").casefold() == "full_day" for item in approved_leaves):
        raise HTTPException(status.HTTP_409_CONFLICT, "An approved full-day leave covers this date.")
    for side in ("first", "second"):
        expected_part = f"{side}_half"
        leave_record = next(
            (item for item in approved_leaves if str(item.get("day_part") or "").casefold() == expected_part),
            None,
        )
        half_status = portions[f"{side}_half_status"]
        if leave_record:
            leave_code = str(_get_leave_type_code(leave_record) or "").upper()
            expected_status = "Medical Leave" if leave_code == MEDICAL_LEAVE_CODE else "Leave"
            if half_status != expected_status:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    f"The approved {side}-half leave must remain marked as {expected_status}. Only the other half can be corrected.",
                )
            portions.update({
                "leave_request_id": str(leave_record.get("_id")),
                "leave_day_part": expected_part,
                "leave_type_code": leave_code or None,
                "medical_leave": leave_code == MEDICAL_LEAVE_CODE,
            })
        elif half_status in {"Leave", "Medical Leave"}:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Approved {side}-half leave is required for this request.")
    return portions


@router.post("", status_code=status.HTTP_201_CREATED)
def create_attendance_request(
    payload: AttendanceRequestCreate,
    authorization: str | None = Header(default=None),
):
    # Identity always comes from the session; the payload has no employee field.
    user = _current_user(authorization)
    user_id = str(user["_id"])
    approval_chain = _attendance_approval_chain(user)
    requested = sorted(payload.dates, key=lambda item: item.attendance_date)
    isos = [item.attendance_date.isoformat() for item in requested]
    if len(set(isos)) != len(isos):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Each date can be included only once in a request.")

    calendars: dict[tuple[int, int], dict[str, Any]] = {}
    added: dict[tuple[int, int], dict[str, float]] = {}
    problems: list[str] = []
    items: list[dict[str, Any]] = []
    for item in requested:
        iso = item.attendance_date.isoformat()
        key = (item.attendance_date.year, item.attendance_date.month)
        if key not in calendars:
            try:
                calendar = _build_calendar(user, *key)
                calendars[key] = {"limits": calendar["limits"], "days": {day["attendance_date"]: day for day in calendar["days"]}}
            except HTTPException as exc:
                calendars[key] = {"limits": None, "days": {}, "error": exc.detail}
            added[key] = {"Weekly Off": 0, "Medical Leave": 0, "Casual Leave": 0}
        calendar = calendars[key]
        day = calendar["days"].get(iso)
        if not day:
            problems.append(f"{iso}: {calendar.get('error', 'Invalid date.')}")
            continue
        if not day["eligible_for_request"]:
            problems.append(f"{iso}: {day['ineligible_reason']}")
            continue
        if item.requested_status not in day["request_options"]:
            notes = " ".join(day["option_notes"])
            problems.append(f"{iso}: {item.requested_status} cannot be requested for a {day['status']} date. {notes}".strip())
            continue
        if item.requested_status != "Casual Leave" and item.requested_leave_day_part != "full_day":
            problems.append(f"{iso}: a leave day part can only be selected for a Casual Leave request.")
            continue
        if item.attendance_date == company_today():
            now_clock = company_now().astimezone(COMPANY_TZ).strftime("%H:%M")
            requested_clocks = [
                item.requested_check_in_time, item.requested_check_out_time,
                item.requested_first_half_check_in_time, item.requested_first_half_check_out_time,
                item.requested_second_half_check_in_time, item.requested_second_half_check_out_time,
                item.requested_permission_start_time, item.requested_permission_end_time,
            ]
            future_clocks = sorted({clock for clock in requested_clocks if clock and clock > now_clock})
            if future_clocks:
                problems.append(f"{iso}: Today's Attendance Request can include past times only. Selected time(s) must not be later than {now_clock} IST.")
                continue
        time_problem = _time_problem(
            item.requested_status, item.requested_check_in_time, item.requested_check_out_time,
            {"status": day["status"], "check_in_time": day["check_in_time"], "check_out_time": day["check_out_time"]},
        )
        if time_problem:
            problems.append(f"{iso}: {time_problem}")
            continue
        half_day_fields = None
        if item.requested_status == "Half-Day Present":
            try:
                half_day_fields = _half_day_request_fields(user, item.attendance_date, {
                    "first_half_status": item.requested_first_half_status,
                    "second_half_status": item.requested_second_half_status,
                    "first_half_check_in_time": item.requested_first_half_check_in_time,
                    "first_half_check_out_time": item.requested_first_half_check_out_time,
                    "second_half_check_in_time": item.requested_second_half_check_in_time,
                    "second_half_check_out_time": item.requested_second_half_check_out_time,
                })
            except HTTPException as exc:
                problems.append(f"{iso}: {exc.detail}")
                continue
        if item.requested_status == "Permission":
            if not item.requested_permission_start_time or not item.requested_permission_end_time:
                problems.append(f"{iso}: Permission start and end times are required.")
                continue
            if item.requested_permission_end_time <= item.requested_permission_start_time:
                problems.append(f"{iso}: Permission end time must be later than start time.")
                continue
            if not (item.requested_permission_reason or "").strip():
                problems.append(f"{iso}: Permission reason is required.")
                continue
            try:
                leave._permission_eligibility(
                    user, item.attendance_date,
                    item.requested_permission_start_time, item.requested_permission_end_time,
                    validate_window=False,
                )
            except HTTPException as exc:
                problems.append(f"{iso}: {exc.detail}")
                continue
        if (
            item.requested_status == "Present" and day["status"] == "Present"
            and (item.requested_check_in_time, item.requested_check_out_time) == (day["check_in_time"], day["check_out_time"])
        ):
            problems.append(f"{iso}: Change the check-in or check-out time to request a Present correction.")
            continue
        if any(leave_item.get("day_part", "full_day") == "full_day" for leave_item in _approved_leaves_for_date(iso, user_id)):
            problems.append(f"{iso}: An approved full-day leave covers this date.")
            continue
        # Several Weekly Off / Medical Leave dates in one request count together.
        limits = calendar["limits"]
        if item.requested_status == "Weekly Off":
            if limits["weekly_off_used"] + added[key]["Weekly Off"] >= limits["weekly_off_limit"]:
                problems.append(f"{iso}: Weekly Off would exceed the monthly limit of {limits['weekly_off_limit']}.")
                continue
            added[key]["Weekly Off"] += 1
        if item.requested_status in {"Casual Leave", "Medical Leave"}:
            leave_code = "CL" if item.requested_status == "Casual Leave" else "ML"
            requested_days = (
                0.5 if leave_code == "CL" and item.requested_leave_day_part != "full_day" else 1.0
            )
            available, reason = _leave_correction_availability(
                user, item.attendance_date, leave_code, requested_days=requested_days,
            )
            already_requested = float(added[key].get(item.requested_status, 0))
            if not available or already_requested + requested_days > _leave_correction_balance(
                user, item.attendance_date, leave_code,
            ) + 1e-9:
                problems.append(f"{iso}: {reason or f'{item.requested_status} is already reserved for this request month/cycle.'}")
                continue
            added[key][item.requested_status] = already_requested + requested_days
        if item.requested_status == "Medical Leave":
            pass  # ML is validated against the existing six-month Leave Management balance.
        items.append({
            "attendance_date": iso,
            # Original attendance is kept separately; the record is unchanged until approval.
            "original_status": day["status"],
            "original_check_in_time": day["check_in_time"],
            "original_check_out_time": day["check_out_time"],
            "original_first_half_status": day.get("first_half_status"),
            "original_second_half_status": day.get("second_half_status"),
            "original_first_half_check_in_time": day.get("first_half_check_in_time"),
            "original_first_half_check_out_time": day.get("first_half_check_out_time"),
            "original_second_half_check_in_time": day.get("second_half_check_in_time"),
            "original_second_half_check_out_time": day.get("second_half_check_out_time"),
            "original_attendance_category": day["attendance_category"],
            "original_has_record": day["has_record"],
            "requested_status": item.requested_status,
            "requested_leave_day_part": (
                item.requested_leave_day_part if item.requested_status == "Casual Leave" else None
            ),
            "requested_check_in_time": item.requested_check_in_time if item.requested_status == "Present" else None,
            "requested_check_out_time": item.requested_check_out_time if item.requested_status == "Present" else None,
            "requested_first_half_status": half_day_fields.get("first_half_status") if half_day_fields else None,
            "requested_second_half_status": half_day_fields.get("second_half_status") if half_day_fields else None,
            "requested_first_half_check_in_time": half_day_fields.get("first_half_check_in_time") if half_day_fields else None,
            "requested_first_half_check_out_time": half_day_fields.get("first_half_check_out_time") if half_day_fields else None,
            "requested_second_half_check_in_time": half_day_fields.get("second_half_check_in_time") if half_day_fields else None,
            "requested_second_half_check_out_time": half_day_fields.get("second_half_check_out_time") if half_day_fields else None,
            "requested_first_half_working_intervals": half_day_fields.get("first_half_working_intervals") if half_day_fields else None,
            "requested_second_half_working_intervals": half_day_fields.get("second_half_working_intervals") if half_day_fields else None,
            "requested_actual_working_minutes": half_day_fields.get("actual_working_minutes") if half_day_fields else None,
            "requested_total_duration_minutes": (
                duration_minutes(
                    min([v for v in (
                        half_day_fields.get("first_half_check_in_time"),
                        half_day_fields.get("second_half_check_in_time"),
                    ) if v]),
                    max([v for v in (
                        half_day_fields.get("first_half_check_out_time"),
                        half_day_fields.get("second_half_check_out_time"),
                    ) if v]),
                ) if half_day_fields else None
            ),
            "requested_total_duration": (
                _format_duration(duration_minutes(
                    min([v for v in (half_day_fields.get("first_half_check_in_time"), half_day_fields.get("second_half_check_in_time")) if v]),
                    max([v for v in (half_day_fields.get("first_half_check_out_time"), half_day_fields.get("second_half_check_out_time")) if v]),
                ) or 0) if half_day_fields else None
            ),
            "requested_half_day_eligibility": half_day_fields.get("half_day_eligibility") if half_day_fields else None,
            "requested_permission_start_time": item.requested_permission_start_time if item.requested_status == "Permission" else None,
            "requested_permission_end_time": item.requested_permission_end_time if item.requested_status == "Permission" else None,
            "requested_permission_reason": item.requested_permission_reason if item.requested_status == "Permission" else None,
            "decision": None,
            "final_status": None,
            "final_check_in_time": None,
            "final_check_out_time": None,
            "outcome": None,
            "applied": False,
            "message": None,
        })
    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "These dates cannot be requested: " + "; ".join(problems))

    request_id = ObjectId()
    casual_leave_dates = [
        item.attendance_date for item in requested
        if item.requested_status == "Casual Leave"
    ]
    try:
        for iso in isos:
            attendance_request_date_claims_collection.insert_one(
                {"user_id": user_id, "attendance_date": iso, "request_id": str(request_id), "created_at": datetime.now(timezone.utc)}
            )
        if casual_leave_dates:
            cl_type = leave.leave_types_collection.find_one({"code": "CL", "is_active": True})
            if not cl_type:
                raise HTTPException(status.HTTP_409_CONFLICT, "Casual Leave is not configured in Leave Management.")
            leave._reserve_cl_monthly_claims(
                user_id, str(cl_type["_id"]), casual_leave_dates, str(request_id),
            )
    except DuplicateKeyError as exc:
        attendance_request_date_claims_collection.delete_many({"request_id": str(request_id)})
        raise HTTPException(status.HTTP_409_CONFLICT, "Another attendance request already covers one of these dates. Refresh and try again.") from exc
    except HTTPException:
        attendance_request_date_claims_collection.delete_many({"request_id": str(request_id)})
        raise
    except Exception:
        attendance_request_date_claims_collection.delete_many({"request_id": str(request_id)})
        leave._release_cl_monthly_claims(str(request_id))
        raise

    now = datetime.now(timezone.utc)
    record = {
        "_id": request_id,
        "user_id": user_id,
        "employee_id": user.get("employee_id", ""),
        "employee_name": user.get("name", ""),
        "department": _department(user),
        "dates": items,
        "attendance_dates": isos,
        "periods": sorted({iso[:7] for iso in isos}),
        "employee_remarks": payload.remarks,
        "status": "pending",
        "approval_chain": approval_chain,
        "approval_stage_index": 0,
        "approval_history": [],
        "current_approver_id": None,
        "current_approver_stage": None,
        "submitted_at": now,
        "reviewed_by": None,
        "reviewed_by_name": None,
        "reviewed_at": None,
        "review_comments": None,
        "created_at": now,
        "updated_at": now,
    }
    try:
        record["request_number"] = _next_request_number()
        attendance_requests_collection.insert_one(record)
    except Exception as exc:
        _release_claims(str(request_id))
        leave._release_cl_monthly_claims(str(request_id))
        logger.exception("Unable to save attendance request for user %s", user_id)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Your attendance request could not be saved. Please try again.") from exc

    first_approver = record["approval_chain"][0]
    attendance_requests_collection.update_one(
        {"_id": request_id},
        {"$set": {"current_approver_id": first_approver["user_id"], "current_approver_stage": first_approver["stage"]}},
    )
    record["current_approver_id"] = first_approver["user_id"]
    record["current_approver_stage"] = first_approver["stage"]

    # Concurrent requests for different dates could both pass the limit check;
    # recheck with this request's reservations included and roll back if over.
    for year, month in {(item.attendance_date.year, item.attendance_date.month) for item in requested
                        if item.requested_status in {"Weekly Off", "Medical Leave"}}:
        weekly_limit = _weekly_off_limit(user, year, month)
        usage = _month_usage(user, _month_context(user, year, month))
        if usage["weekly_off_used"] > weekly_limit or usage["medical_leave_used"] > MEDICAL_LEAVE_MONTHLY_LIMIT:
            attendance_requests_collection.delete_one({"_id": request_id, "status": "pending"})
            _release_claims(str(request_id))
            leave._release_cl_monthly_claims(str(request_id))
            raise HTTPException(status.HTTP_409_CONFLICT, "Another request used the remaining Weekly Off / Medical Leave allowance for this month. Refresh and try again.")

    _notify_current_attendance_approver(record, first_approver, 0)
    _audit(user, "ATTENDANCE_REQUEST_SUBMITTED", record, {"dates": isos})
    summary = ", ".join(
        f"{_date_label(item['attendance_date'])} ({item['original_status']} → {item['requested_status']}"
        f"{_times_text(item['requested_check_in_time'], item['requested_check_out_time'])}"
        f"{(' ' + item.get('requested_permission_start_time', '') + '–' + item.get('requested_permission_end_time', '')) if item.get('requested_status') == 'Permission' else ''})"
        for item in items
    )
    # The first assigned approver was notified above; later stages are notified sequentially.
    return _serialize(record)


@router.get("/my")
def my_attendance_requests(authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    return [_serialize(item) for item in attendance_requests_collection.find({
        "user_id": str(user["_id"]), "request_type": {"$ne": "weekly_off_selection"},
    }).sort("submitted_at", -1)]


@router.post("/{request_id}/cancel")
def cancel_attendance_request(request_id: str, authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    request = _load_request(request_id)
    if request.get("request_type") == "weekly_off_selection":
        raise HTTPException(status.HTTP_409_CONFLICT, "Use the Weekly Off page to cancel this selection.")
    if request.get("user_id") != str(user["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can cancel only your own attendance requests.")
    now = datetime.now(timezone.utc)
    updated = attendance_requests_collection.find_one_and_update(
        {"_id": request["_id"], "user_id": str(user["_id"]), "status": "pending"},
        {"$set": {"status": "cancelled", "cancelled_at": now, "updated_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only pending requests can be cancelled. This request has already been processed.")
    _release_claims(str(request["_id"]))
    leave._release_cl_monthly_claims(str(request["_id"]))
    _audit(user, "ATTENDANCE_REQUEST_CANCELLED", updated)
    return _serialize(updated)


@router.get("/departments")
def attendance_request_departments(authorization: str | None = Header(default=None)):
    """Department choices for authenticated approval inbox filters."""
    _current_user(authorization)
    values = {_department(user).strip() for user in users_collection.find({}, {"department": 1, "employee_master": 1, "employee_details": 1})}
    return sorted((value for value in values if value), key=str.casefold)


# ---------------------------------------------------------------------------
# HR Admin endpoints
# ---------------------------------------------------------------------------

@router.get("")
def list_attendance_requests(
    request_status: str | None = Query(default=None, alias="status"),
    employee: str | None = Query(default=None, max_length=100),
    department: str | None = Query(default=None, max_length=100),
    period: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    attendance_date: date | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    viewer = _current_user(authorization)
    is_admin_viewer = _is_hr_admin(viewer)
    query: dict[str, Any] = {"request_type": {"$ne": "weekly_off_selection"}}
    if not is_admin_viewer:
        query["current_approver_id"] = str(viewer["_id"])
    if request_status and request_status != "all":
        if request_status not in REQUEST_STATUSES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid request status filter.")
        query["status"] = request_status
    if employee and employee.strip():
        pattern = re.escape(employee.strip())
        query["$or"] = [
            {"employee_name": {"$regex": pattern, "$options": "i"}},
            {"employee_id": {"$regex": pattern, "$options": "i"}},
        ]
    if department and department.strip():
        query["department"] = {"$regex": f"^{re.escape(department.strip())}$", "$options": "i"}
    if period:
        query["periods"] = period
    if attendance_date:
        query["attendance_dates"] = attendance_date.isoformat()
    records = attendance_requests_collection.find(query).sort("submitted_at", -1).limit(500)
    return [_serialize(item) for item in records]


def _employee_for_request(request: dict[str, Any]) -> dict[str, Any]:
    user_id = request.get("user_id", "")
    employee = users_collection.find_one({"_id": ObjectId(user_id)}) if ObjectId.is_valid(user_id) else None
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The employee for this request no longer exists.")
    return employee


def _record_matches_original(item: dict[str, Any], record: dict[str, Any] | None, current_status: str) -> bool:
    """True when the date still has the attendance the employee saw at submission.

    A no-punch Absent generated by the automatic ESSL/WFH attendance pipeline is
    a permitted system transition from the employee's original Not Marked state.
    It must not block an otherwise valid HR correction. Explicit/manual changes
    remain conflicts and are never overwritten.
    """
    original_status = item.get("original_status", "Not Marked")
    automatic_absent_transition = bool(
        original_status == "Not Marked"
        and current_status == "Absent"
        and record
        and not record.get("hr_admin_modified")
        and not record.get("check_in_time")
        and not record.get("check_out_time")
        and _is_automatic_attendance_record(record)
    )
    if current_status != original_status and not automatic_absent_transition and not (
        original_status == "Half-Day Present"
        and record and record.get("status") == "Present"
    ):
        return False
    if not record:
        return True
    if (_attendance_clock_hhmm(record.get("check_in_time")), _attendance_clock_hhmm(record.get("check_out_time"))) != (
        _attendance_clock_hhmm(item.get("original_check_in_time")), _attendance_clock_hhmm(item.get("original_check_out_time")),
    ):
        return False
    if automatic_absent_transition:
        return True
    half_fields = (
        "first_half_status", "second_half_status",
        "first_half_check_in_time", "first_half_check_out_time",
        "second_half_check_in_time", "second_half_check_out_time",
    )
    if not any(field in record for field in half_fields):
        return True
    return all(
        _attendance_clock_hhmm(record.get(field)) == _attendance_clock_hhmm(item.get(f"original_{field}"))
        if field.endswith("_time")
        else record.get(field) == item.get(f"original_{field}")
        for field in half_fields
    )


@router.get("/history")
def attendance_approval_history(
    request_status: str | None = Query(default=None, alias="status"),
    employee: str | None = Query(default=None, max_length=100),
    department: str | None = Query(default=None, max_length=100),
    period: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
    attendance_date: date | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    """Read-only request history for employees who belong to its approval chain.

    Access is based on immutable user IDs in the approval chain/history, not
    the viewer's current role, so a former approver retains historical access
    after their role or designation changes.
    """
    viewer = _current_user(authorization)
    viewer_id = str(viewer["_id"])
    query: dict[str, Any] = {
        "request_type": {"$ne": "weekly_off_selection"},
        "$or": [
            {"current_approver_id": viewer_id},
            {"approval_history.approver_id": viewer_id},
        ],
    }
    if request_status and request_status != "all":
        if request_status not in REQUEST_STATUSES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid attendance request status filter.")
        query["status"] = request_status
    if employee and employee.strip():
        pattern = re.escape(employee.strip())
        query["$and"] = [{"$or": [
            {"employee_name": {"$regex": pattern, "$options": "i"}},
            {"employee_id": {"$regex": pattern, "$options": "i"}},
        ]}]
    if department and department.strip():
        query["department"] = {"$regex": f"^{re.escape(department.strip())}$", "$options": "i"}
    if period:
        query["periods"] = period
    if attendance_date:
        query["attendance_dates"] = attendance_date.isoformat()
    records = attendance_requests_collection.find(query).sort("submitted_at", -1).limit(500)
    return [_serialize(item) for item in records]


@router.get("/{request_id}")
def get_attendance_request(request_id: str, authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    request = _load_request(request_id)
    if request.get("request_type") == "weekly_off_selection":
        raise HTTPException(status.HTTP_409_CONFLICT, "View this request from the Weekly Off page.")
    is_admin = _is_hr_admin(user)
    viewer_id = str(user["_id"])
    is_assigned_approver = request.get("current_approver_id") == viewer_id
    is_historical_approver = any(str(step.get("approver_id")) == viewer_id for step in request.get("approval_history", []))
    is_request_employee = request.get("user_id") == viewer_id
    if not is_admin and not is_assigned_approver and not is_request_employee and not is_historical_approver:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not authorized to view this attendance request.")
    result = _serialize(request)
    chain = request.get("approval_chain") or []
    stage_index = int(request.get("approval_stage_index") or 0)
    current_stage = request.get("current_approver_stage") or (
        chain[stage_index].get("stage") if 0 <= stage_index < len(chain) else None
    )
    # Any HR Admin may make the final decision once the request reaches the
    # HR Admin stage. Earlier manager stages remain read-only for HR Admin.
    is_final_hr_stage = is_admin and current_stage == "hr_admin"
    can_respond = (is_assigned_approver or is_final_hr_stage) and request.get("status") in ACTIVE_REQUEST_STATUSES
    employee = _employee_for_request(request) if can_respond else None
    payroll_cache: dict[str, str | None] = {}
    month_cache: dict[tuple[int, int], tuple[dict[str, Any], dict[str, int]]] = {}
    weekly_limit = _weekly_off_limit()
    for item in result["dates"]:
        item.setdefault("original_status", "Not Marked")
        record = attendance_collection.find_one({"user_id": request["user_id"], "attendance_date": item["attendance_date"]})
        payroll_status = _payroll_status(request.get("employee_id", ""), item["attendance_date"][:7], payroll_cache)
        lock_reason = _payroll_lock_reason(item["attendance_date"][:7], payroll_status)
        item["current_status"] = str(record_effective_status(record)) if record else None
        item["current_check_in_time"] = _attendance_clock_hhmm(record.get("check_in_time")) if record else None
        item["current_check_out_time"] = _attendance_clock_hhmm(record.get("check_out_time")) if record else None
        for field in (
            "first_half_status", "second_half_status",
            "first_half_check_in_time", "first_half_check_out_time",
            "second_half_check_in_time", "second_half_check_out_time",
        ):
            item[f"current_{field}"] = (
                _attendance_clock_hhmm(record.get(field)) if field.endswith("_time") else record.get(field)
            ) if record else None
        item["current_attendance_category"] = _attendance_category(record)
        if can_respond and employee:
            selected = date.fromisoformat(item["attendance_date"])
            daily = _calculate_daily_attendance(request["user_id"], selected, employee)
            item["current_working_intervals"] = daily.get("working_intervals") or []
            item["current_break_intervals"] = daily.get("break_intervals") or []
            item["current_working_duration"] = daily.get("working_duration") or "0h 00m"
            item["current_break_duration"] = daily.get("break_duration") or "0h 00m"
            item["current_actual_working_minutes"] = int(daily.get("working_minutes") or 0)
        item["payroll_status"] = payroll_status
        item["payroll_locked"] = lock_reason is not None
        item["payroll_note"] = _payroll_draft_note(item["attendance_date"][:7], payroll_status)
        item["eligibility_message"] = lock_reason
        if not can_respond:
            continue
        day = date.fromisoformat(item["attendance_date"])
        weekly_limit = _weekly_off_limit(employee, day.year, day.month)
        key = (day.year, day.month)
        if key not in month_cache:
            ctx = _month_context(employee, *key)
            month_cache[key] = (ctx, _month_usage(employee, ctx, exclude_request_id=result["id"]))
        ctx, usage = month_cache[key]
        current_status = _day_status(day, record, ctx)
        item["current_status"] = current_status
        if not lock_reason and not _record_matches_original(item, record, current_status):
            item["eligibility_message"] = (
                f"Attendance for this date changed after the request was submitted (now {current_status}); "
                "approving will not overwrite it."
            )
        selected_date = date.fromisoformat(item["attendance_date"])
        options, notes = _status_options(item["original_status"], usage, weekly_limit, employee, selected_date)
        # A single approved half-day leave is a special correction case: HR Admin
        # may mark the remaining working half as present without changing the
        # already-approved leave half. The underlying day status is "Leave", so
        # the ordinary full-day transition table does not expose this option.
        approved_day_leaves = _approved_leaves_for_date(item["attendance_date"], request["user_id"])
        approved_parts = {
            str(leave_item.get("day_part") or "").casefold()
            for leave_item in approved_day_leaves
        }
        for leave_item in approved_day_leaves:
            part = str(leave_item.get("day_part") or "").casefold()
            if part in {"first_half", "second_half"}:
                side = "first" if part == "first_half" else "second"
                leave_code = str(_get_leave_type_code(leave_item) or "").upper()
                item.setdefault(
                    f"original_{side}_half_status",
                    "Medical Leave" if leave_code == MEDICAL_LEAVE_CODE else "Leave",
                )
        if len(approved_parts) == 1 and approved_parts.issubset({"first_half", "second_half"}):
            item["approved_half_leave_part"] = next(iter(approved_parts))
        else:
            item["approved_half_leave_part"] = None
        has_single_half_leave = (
            len(approved_parts) == 1
            and approved_parts.issubset({"first_half", "second_half"})
            and not any(str(leave_item.get("day_part") or "full_day").casefold() == "full_day"
                        for leave_item in approved_day_leaves)
        )
        if has_single_half_leave and not lock_reason:
            options = ["Half-Day Present"]
            notes = [note for note in notes if "payroll" not in note.casefold()]
        if item["original_status"] != NOT_APPLICABLE:
            options.append(NOT_APPLICABLE)
        item["allowed_final_statuses"] = options
        item["option_notes"] = notes
    result["can_respond"] = can_respond
    result["limits"] = {"weekly_off_limit": weekly_limit, "medical_leave_limit": MEDICAL_LEAVE_MONTHLY_LIMIT}
    return result


ESSL_FIELDS = ("first_punch", "last_punch", "last_essl_sync_at", "last_essl_sync_id")
LEAVE_FIELDS = ("leave_request_id", "leave_day_part", "leave_type_code", "medical_leave")


def _approved_attendance_type(existing: dict[str, Any] | None, item: dict[str, Any], user_id: str, attendance_date: str) -> str | None:
    """Keep the Office / WFH category when a request approves attendance for a date.

    An issue-date request replaces a WFH or ESSL record (or an ESSL punch with no
    record yet); the corrected date must stay in the same category.
    """
    existing = existing or {}
    if existing.get("attendance_type"):
        return existing["attendance_type"]
    if existing.get("attendance_source") == "WFH_FACE_GPS":
        return "WFH"
    if existing.get("attendance_source") in {"ESSL", "MANUAL"}:
        return "OFFICE"
    category = str(item.get("original_attendance_category") or "").strip().casefold()
    if category == "work from home":
        return "WFH"
    if category == "office":
        return "OFFICE"
    try:
        day = date.fromisoformat(attendance_date)
        start = datetime.combine(day, datetime.min.time(), tzinfo=COMPANY_TZ).astimezone(timezone.utc)
        if db["essl_raw_punches"].find_one({"user_id": user_id, "punch_at": {"$gte": start, "$lt": start + timedelta(days=1)}}, {"_id": 1}):
            return "OFFICE"
    except Exception:
        logger.exception("Unable to infer attendance type for %s on %s", user_id, attendance_date)
    return None


def _apply_date_decision(
    request: dict[str, Any],
    item: dict[str, Any],
    decision: AttendanceDecisionIn,
    admin: dict[str, Any],
    employee: dict[str, Any],
    payroll_cache: dict[str, str | None],
) -> tuple[bool, str, str]:
    """Apply one approved decision. Returns (applied, final_status, message)."""
    request_id = str(request["_id"])
    user_id = request["user_id"]
    attendance_date = item["attendance_date"]
    final_status = decision.final_status or ""
    half_day_fields = None
    if final_status == "Half-Day Present":
        try:
            half_day_fields = _half_day_request_fields(employee, date.fromisoformat(attendance_date), {
                "first_half_status": decision.final_first_half_status,
                "second_half_status": decision.final_second_half_status,
                "first_half_check_in_time": decision.final_first_half_check_in_time,
                "first_half_check_out_time": decision.final_first_half_check_out_time,
                "second_half_check_in_time": decision.final_second_half_check_in_time,
                "second_half_check_out_time": decision.final_second_half_check_out_time,
            })
        except HTTPException as exc:
            return False, final_status, str(exc.detail)
        final_status = half_day_fields["status"]
        present_times = [
            (half_day_fields.get(f"{side}_half_check_in_time"), half_day_fields.get(f"{side}_half_check_out_time"))
            for side in ("first", "second")
            if half_day_fields.get(f"{side}_half_check_in_time") and half_day_fields.get(f"{side}_half_check_out_time")
        ]
        check_in = min((pair[0] for pair in present_times), default=None)
        check_out = max((pair[1] for pair in present_times), default=None)
    else:
        check_in = decision.final_check_in_time if final_status == "Present" else None
        check_out = decision.final_check_out_time if final_status == "Present" else None
    period = attendance_date[:7]
    lock_reason = _payroll_lock_reason(period, _payroll_status(request.get("employee_id", ""), period, payroll_cache))
    if lock_reason:
        return False, final_status, lock_reason
    key = {"user_id": user_id, "attendance_date": attendance_date}
    existing = attendance_collection.find_one(key)
    if final_status == "Permission":
        if not existing:
            return False, final_status, "Permission correction requires an existing attendance record for this date."
        day = date.fromisoformat(attendance_date)
        ctx = _month_context(employee, day.year, day.month)
        current_status = _day_status(day, existing, ctx)
        if not _record_matches_original(item, existing, current_status):
            return False, final_status, f"Attendance for this date changed after the request was submitted (now {current_status}); the existing record was preserved."
        if any(leave_item.get("day_part", "full_day") == "full_day" for leave_item in _approved_leaves_for_date(attendance_date, user_id)):
            return False, final_status, "An approved full-day leave covers this date; Permission was not changed."
        before = existing.get("approved_permission")
        if before and before.get("attendance_request_id") == request_id:
            return True, final_status, "Permission was already recorded."
        permission = {
            "start_time": decision.final_permission_start_time,
            "end_time": decision.final_permission_end_time,
            "reason": (decision.final_permission_reason or item.get("requested_permission_reason") or "Permission correction").strip(),
            "approved_by": str(admin["_id"]), "approved_at": datetime.now(timezone.utc),
            "source": "ATTENDANCE_REQUEST", "attendance_request_id": request_id,
        }
        now = datetime.now(timezone.utc)
        attendance_collection.update_one({"_id": existing["_id"]}, {"$set": {"approved_permission": permission, "updated_at": now, "marked_by": str(admin["_id"])}})
        try:
            audit_logs_collection.insert_one({"user_id": str(admin["_id"]), "action": "attendance.permission_request_decision", "old_value": {"user_id": user_id, "attendance_date": attendance_date, "permission": before}, "new_value": {"user_id": user_id, "attendance_date": attendance_date, "permission": permission}, "timestamp": now})
        except Exception:
            logger.exception("Unable to audit permission attendance correction")
        payroll_collection.update_one(
            {"employee_id": request.get("employee_id", ""), "period": period, "status": {"$in": list(PAYROLL_DRAFT_STATUSES)}},
            {"$set": {"attendance_outdated": True, "attendance_outdated_at": now, "attendance_outdated_reason": f"Permission attendance correction {request.get('request_number')} changed attendance after payroll was calculated."}, "$addToSet": {"attendance_outdated_dates": attendance_date}},
        )
        return True, final_status, f"Permission recorded from {permission['start_time']} to {permission['end_time']}."
    if existing and existing.get("attendance_request_id") == request_id:
        # Applied by an earlier, interrupted attempt of this same response.
        return True, final_status, "Recorded."
    day = date.fromisoformat(attendance_date)
    ctx = _month_context(employee, day.year, day.month)
    if ctx["joining"] and day < ctx["joining"]:
        return False, final_status, f"This date is before the employee's joining date ({ctx['joining'].isoformat()}); attendance was not changed."
    current_status = _day_status(day, existing, ctx)
    if not _record_matches_original(item, existing, current_status):
        return False, final_status, f"Attendance for this date changed after the request was submitted (now {current_status}); the existing record was preserved."
    if any(leave_item.get("day_part", "full_day") == "full_day" for leave_item in _approved_leaves_for_date(attendance_date, user_id)):
        return False, final_status, "An approved full-day leave covers this date; attendance was not changed."

    # Revalidate monthly limits immediately before writing.
    if final_status in {"Weekly Off", "Casual Leave", "Medical Leave"}:
        usage = _month_usage(employee, ctx, exclude_request_id=request_id)
        weekly_limit = _weekly_off_limit(employee, day.year, day.month)
        if final_status == "Weekly Off" and usage["weekly_off_used"] >= weekly_limit:
            return False, final_status, f"Weekly Off would exceed the monthly limit of {weekly_limit}."
        if final_status in {"Casual Leave", "Medical Leave"}:
            code = "CL" if final_status == "Casual Leave" else "ML"
            requested_days = (
                0.5 if code == "CL" and item.get("requested_leave_day_part") in {"first_half", "second_half"} else 1.0
            )
            available, reason = _leave_correction_availability(
                employee, attendance_date, code, request_id, requested_days,
            )
            if not available:
                return False, final_status, reason

    now = datetime.now(timezone.utc)
    values: dict[str, Any] = {
        "status": "Leave" if final_status in {"Casual Leave", "Medical Leave"} else final_status,
        # Times come only from the employee request / HR decision; never invented.
        "check_in_time": check_in,
        "check_out_time": check_out,
        "punch_details_missing": final_status == "Present" and not check_in,
        "attendance_source": "ATTENDANCE_REQUEST",
        "attendance_type": _approved_attendance_type(existing, item, user_id, attendance_date) if final_status in {"Present", "Half-Day Present"} else None,
        "attendance_request_id": request_id,
        "attendance_request_number": request.get("request_number"),
        "marked_by": str(admin["_id"]),
        "updated_at": now,
    }
    unset = {field: "" for field in ESSL_FIELDS}
    # Approval cancels any stored Attendance Issue; the date now carries the
    # approved status and Check-Out time.
    unset.update({field: "" for field in ISSUE_FIELDS})
    if item.get("original_status") == ATTENDANCE_ISSUE:
        values["attendance_issue_resolution"] = {
            "request_id": request_id,
            "request_number": request.get("request_number"),
            "resolved_by": str(admin["_id"]),
            "resolved_at": now,
            "original_check_in_time": item.get("original_check_in_time"),
            "added_check_out_time": check_out,
        }
    if half_day_fields:
        values.update(half_day_fields)
        if half_day_fields.get("leave_request_id"):
            values["leave_request_id"] = half_day_fields["leave_request_id"]
            values["leave_day_part"] = half_day_fields["leave_day_part"]
            values["leave_type_code"] = half_day_fields["leave_type_code"]
            values["medical_leave"] = half_day_fields["medical_leave"]
        else:
            unset.update({field: "" for field in LEAVE_FIELDS})
    elif final_status in {"Casual Leave", "Medical Leave"}:
        leave_code = "CL" if final_status == "Casual Leave" else MEDICAL_LEAVE_CODE
        values.update({
            "status": "Leave",
            "leave_type_code": leave_code,
            "leave_day_part": (
                item.get("requested_leave_day_part") or "full_day"
                if final_status == "Casual Leave" else "full_day"
            ),
            "leave_request_id": None,
            "medical_leave": leave_code == MEDICAL_LEAVE_CODE,
            "attendance_source": "ATTENDANCE_REQUEST",
        })
    else:
        unset.update({field: "" for field in LEAVE_FIELDS})
        unset.update({
            "first_half_status": "", "second_half_status": "",
            "first_half_check_in_time": "", "first_half_check_out_time": "",
            "second_half_check_in_time": "", "second_half_check_out_time": "",
            "first_half_working_intervals": "", "second_half_working_intervals": "",
            "half_day_present": "", "half_day_present_side": "",
            "half_day_eligibility": "", "half_day_working_duration": "",
            "actual_working_minutes": "", "working_intervals": "",
        })
    if existing:
        values["correction_previous"] = {
            "status": existing.get("status"),
            "check_in_time": existing.get("check_in_time"),
            "check_out_time": existing.get("check_out_time"),
            "attendance_source": existing.get("attendance_source"),
            "first_half_status": existing.get("first_half_status"),
            "second_half_status": existing.get("second_half_status"),
            "first_half_check_in_time": existing.get("first_half_check_in_time"),
            "first_half_check_out_time": existing.get("first_half_check_out_time"),
            "second_half_check_in_time": existing.get("second_half_check_in_time"),
            "second_half_check_out_time": existing.get("second_half_check_out_time"),
        }
        compare_fields = (
            "first_half_status", "second_half_status",
            "first_half_check_in_time", "first_half_check_out_time",
            "second_half_check_in_time", "second_half_check_out_time",
        )
        written = attendance_collection.update_one(
            {
                "_id": existing["_id"],
                "status": existing.get("status"),
                "check_in_time": existing.get("check_in_time"),
                "check_out_time": existing.get("check_out_time"),
                **{field: existing.get(field) for field in compare_fields},
            },
            {"$set": values, "$unset": unset},
        )
        if written.matched_count != 1:
            return False, final_status, "Attendance was changed while this response was being processed; the existing record was preserved."
    else:
        try:
            attendance_collection.insert_one({
                **values, "user_id": user_id, "employee_id": request.get("employee_id", ""),
                "attendance_date": attendance_date, "created_at": now,
            })
        except DuplicateKeyError:
            current = attendance_collection.find_one(key) or {}
            return False, final_status, f"Attendance was recorded as {current.get('status', 'another status')} while this response was being processed; the existing record was preserved."

    # A calculated (draft) payroll no longer matches attendance: flag it so it
    # cannot be approved until HR disapproves and recalculates. If payroll was
    # finalized in the meantime, undo this write instead.
    flagged = payroll_collection.update_one(
        {"employee_id": request.get("employee_id", ""), "period": period, "status": {"$in": list(PAYROLL_DRAFT_STATUSES)}},
        {
            "$set": {
                "attendance_outdated": True,
                "attendance_outdated_at": now,
                "attendance_outdated_reason": f"Attendance request {request.get('request_number')} changed attendance after payroll was calculated.",
            },
            "$addToSet": {"attendance_outdated_dates": attendance_date},
        },
    )
    payroll_note = ""
    if flagged.matched_count:
        payroll_note = f" Payroll for {period} was already calculated and is now marked outdated; disapprove and recalculate it."
    else:
        current_payroll = _payroll_status(request.get("employee_id", ""), period)
        if current_payroll in PAYROLL_FINALIZED_STATUSES:
            if existing:
                attendance_collection.replace_one({"_id": existing["_id"], "attendance_request_id": request_id}, existing)
            else:
                attendance_collection.delete_one({**key, "attendance_request_id": request_id})
            payroll_cache[period] = current_payroll
            return False, final_status, _payroll_lock_reason(period, current_payroll) or "Payroll is locked."

    try:
        audit_logs_collection.insert_one({
            "user_id": str(admin["_id"]),
            "action": "attendance.request_decision",
            "old_value": {
                "user_id": user_id, "attendance_date": attendance_date, "status": current_status,
                "check_in_time": (existing or {}).get("check_in_time"), "check_out_time": (existing or {}).get("check_out_time"),
            },
            "new_value": {
                "attendance_date": attendance_date, "status": values["status"], "final_status": final_status,
                "check_in_time": check_in, "check_out_time": check_out,
                "attendance_source": "ATTENDANCE_REQUEST", "attendance_request_id": request_id,
            },
            "timestamp": now,
        })
    except Exception:
        logger.exception("Unable to write audit log for attendance request %s on %s", request.get("request_number"), attendance_date)
    return True, final_status, f"Recorded as {final_status}{_times_text(check_in, check_out)}.{payroll_note}"


def _validate_decisions(request: dict[str, Any], payload: AttendanceRequestResponsePayload, employee: dict[str, Any]) -> dict[str, AttendanceDecisionIn]:
    requested_dates = [item["attendance_date"] for item in request.get("dates", [])]
    decisions: dict[str, AttendanceDecisionIn] = {}
    for decision in payload.decisions:
        iso = decision.attendance_date.isoformat()
        if iso in decisions:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{iso} has more than one decision.")
        decisions[iso] = decision
    unknown = sorted(set(decisions) - set(requested_dates))
    missing = [iso for iso in requested_dates if iso not in decisions]
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"These dates are not part of the request: {', '.join(unknown)}.")
    if missing:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Approve or reject every requested date. Missing: {', '.join(missing)}.")
    if any(decision.action == "reject" for decision in decisions.values()) and not payload.review_comments:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Enter response remarks when rejecting a date.")

    problems: list[str] = []
    added: dict[str, dict[str, float]] = {}
    # Weekly Off days approved in this response also unlock Medical Leave.
    approved_weekly_offs: dict[str, int] = {}
    for iso, decision in decisions.items():
        if decision.action == "approve" and decision.final_status == "Weekly Off":
            approved_weekly_offs[iso[:7]] = approved_weekly_offs.get(iso[:7], 0) + 1
    usage_cache: dict[str, dict[str, int]] = {}
    for item in request.get("dates", []):
        iso = item["attendance_date"]
        decision = decisions[iso]
        if decision.action == "reject":
            continue
        original = item.get("original_status", "Not Marked")
        if not decision.final_status:
            problems.append(f"{iso}: select the final attendance status to approve.")
            continue
        hr_only = decision.final_status == NOT_APPLICABLE and original != NOT_APPLICABLE
        approved_day_leaves = _approved_leaves_for_date(iso, request["user_id"])
        approved_parts = {
            str(leave_item.get("day_part") or "").casefold()
            for leave_item in approved_day_leaves
        }
        half_leave_remaining_present = (
            decision.final_status == "Half-Day Present"
            and len(approved_parts) == 1
            and approved_parts.issubset({"first_half", "second_half"})
            and not any(str(leave_item.get("day_part") or "full_day").casefold() == "full_day"
                        for leave_item in approved_day_leaves)
        )
        if not hr_only and decision.final_status not in STATUS_TRANSITIONS.get(original, ()) and not half_leave_remaining_present:
            problems.append(f"{iso}: {decision.final_status} is not a permitted correction for a {original} date.")
            continue
        if decision.final_status == "Permission":
            if not decision.final_permission_start_time or not decision.final_permission_end_time or decision.final_permission_end_time <= decision.final_permission_start_time:
                problems.append(f"{iso}: valid Permission start and end times are required.")
                continue
            if not (decision.final_permission_reason or item.get("requested_permission_reason") or "").strip():
                problems.append(f"{iso}: Permission reason is required.")
                continue
            if not item.get("requested_permission_start_time"):
                problems.append(f"{iso}: Permission was not the requested correction type.")
                continue
            try:
                leave._permission_eligibility(
                    employee, date.fromisoformat(iso),
                    decision.final_permission_start_time, decision.final_permission_end_time,
                    validate_window=False,
                )
            except HTTPException as exc:
                problems.append(f"{iso}: {exc.detail}")
                continue
            continue
        if decision.final_status == "Half-Day Present":
            try:
                _half_day_request_fields(employee, date.fromisoformat(iso), {
                    "first_half_status": decision.final_first_half_status,
                    "second_half_status": decision.final_second_half_status,
                    "first_half_check_in_time": decision.final_first_half_check_in_time,
                    "first_half_check_out_time": decision.final_first_half_check_out_time,
                    "second_half_check_in_time": decision.final_second_half_check_in_time,
                    "second_half_check_out_time": decision.final_second_half_check_out_time,
                })
            except HTTPException as exc:
                problems.append(f"{iso}: {exc.detail}")
            continue
        time_problem = _time_problem(
            decision.final_status, decision.final_check_in_time, decision.final_check_out_time,
            {"status": original, "check_in_time": item.get("original_check_in_time"), "check_out_time": item.get("original_check_out_time")},
        ) or _issue_checkout_problem(original, decision.final_status, decision.final_check_out_time)
        if time_problem:
            problems.append(f"{iso}: {time_problem}")
            continue
        if decision.final_status in {"Weekly Off", "Casual Leave", "Medical Leave"}:
            period = iso[:7]
            if period not in usage_cache:
                day = date.fromisoformat(iso)
                usage_cache[period] = _month_usage(employee, _month_context(employee, day.year, day.month), exclude_request_id=str(request["_id"]))
                added[period] = {"Weekly Off": 0, "Medical Leave": 0, "Casual Leave": 0}
            used = usage_cache[period]
            day_for_limit = date.fromisoformat(iso)
            weekly_limit = _weekly_off_limit(employee, day_for_limit.year, day_for_limit.month)
            if decision.final_status == "Weekly Off" and used["weekly_off_used"] + added[period]["Weekly Off"] >= weekly_limit:
                problems.append(f"{iso}: Weekly Off would exceed the monthly limit of {weekly_limit}.")
                continue
            if decision.final_status in {"Casual Leave", "Medical Leave"}:
                code = "CL" if decision.final_status == "Casual Leave" else "ML"
                requested_days = (
                    0.5 if code == "CL" and item.get("requested_leave_day_part") in {"first_half", "second_half"} else 1.0
                )
                available, reason = _leave_correction_availability(
                    employee, date.fromisoformat(iso), code, str(request["_id"]), requested_days,
                )
                already_requested = float(added[period].get(decision.final_status, 0))
                if not available or already_requested + requested_days > _leave_correction_balance(
                    employee, date.fromisoformat(iso), code, str(request["_id"]),
                ) + 1e-9:
                    problems.append(f"{iso}: {reason}")
                    continue
                added[period][decision.final_status] = already_requested + requested_days
            else:
                added[period][decision.final_status] = added[period].get(decision.final_status, 0) + 1
    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Correct these decisions: " + "; ".join(problems))
    return decisions


def _bulk_date_decision(item: dict[str, Any], action: str) -> AttendanceDecisionIn:
    """Rebuild one date's decision exactly as the employee requested it.

    Used only by bulk approval. The normal validation in the respond endpoint
    still runs, so a date that needs HR to choose a different status or
    different times makes that whole request fail and stay pending for a
    manual review.
    """
    iso = item["attendance_date"]
    if action == "reject":
        return AttendanceDecisionIn(attendance_date=iso, action="reject")
    final_status = item.get("requested_status")
    present = final_status == "Present"
    half = final_status == "Half-Day Present"
    permission = final_status == "Permission"
    first = item.get("requested_first_half_status") or item.get("original_first_half_status") if half else None
    second = item.get("requested_second_half_status") or item.get("original_second_half_status") if half else None

    def pick(name: str) -> str | None:
        return item.get(f"requested_{name}") or item.get(f"original_{name}")

    return AttendanceDecisionIn(
        attendance_date=iso,
        action="approve",
        final_status=final_status,
        final_check_in_time=pick("check_in_time") if present else None,
        final_check_out_time=pick("check_out_time") if present else None,
        final_first_half_status=first,
        final_second_half_status=second,
        final_first_half_check_in_time=pick("first_half_check_in_time") if half and first == "Present" else None,
        final_first_half_check_out_time=pick("first_half_check_out_time") if half and first == "Present" else None,
        final_second_half_check_in_time=pick("second_half_check_in_time") if half and second == "Present" else None,
        final_second_half_check_out_time=pick("second_half_check_out_time") if half and second == "Present" else None,
        final_permission_start_time=item.get("requested_permission_start_time") if permission else None,
        final_permission_end_time=item.get("requested_permission_end_time") if permission else None,
        final_permission_reason=item.get("requested_permission_reason") if permission else None,
    )


@router.post("/bulk-respond")
def bulk_respond_to_attendance_requests(payload: BulkDecisionPayload, authorization: str | None = Header(default=None)):
    """Approve every date of several requests as requested, or reject them all.

    A request whose dates fail the normal validation is reported as failed and
    left pending so it can be reviewed date by date.
    """
    actor = _current_user(authorization)
    comments = payload.remarks or (BULK_APPROVE_DEFAULT_REMARKS if payload.action == "approve" else None)

    def handle(request_id: str) -> Any:
        request = _load_request(request_id)
        dates = request.get("dates") or []
        if not dates:
            raise HTTPException(status.HTTP_409_CONFLICT, "This request has no dates to decide.")
        try:
            decisions = [_bulk_date_decision(item, payload.action) for item in dates]
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                f"Needs a manual review: the requested values are not valid ({exc}).") from exc
        try:
            return respond_to_attendance_request(
                request_id,
                AttendanceRequestResponsePayload(decisions=decisions, review_comments=comments),
                authorization,
            )
        except HTTPException as exc:
            if exc.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT and payload.action == "approve":
                detail = exc.detail if isinstance(exc.detail, str) else "the requested values need a decision"
                raise HTTPException(exc.status_code, f"Needs a manual review: {detail}") from exc
            raise

    return run_bulk("attendance_request", actor, payload, handle)


@router.post("/{request_id}/respond")
def respond_to_attendance_request(
    request_id: str,
    payload: AttendanceRequestResponsePayload,
    authorization: str | None = Header(default=None),
):
    actor = _current_user(authorization)
    request = _load_request(request_id)
    current_index = int(request.get("approval_stage_index") or 0)
    chain = request.get("approval_chain") or []
    assigned = request.get("current_approver_id") == str(actor["_id"])
    if chain and assigned and current_index < len(chain) - 1:
        if request.get("status") not in ACTIVE_REQUEST_STATUSES:
            raise HTTPException(status.HTTP_409_CONFLICT, "This attendance request has already been processed.")
        if request.get("user_id") == str(actor["_id"]):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot approve your own attendance request.")
        if not payload.review_comments:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Please enter a professional response before submitting your decision.")
        reject = any(item.action == "reject" for item in payload.decisions)
        if reject:
            # A manager's rejection is recorded but does not terminate the
            # request. Escalate directly to the final HR Admin for the binding
            # decision; only HR Admin can finalize attendance or release claims.
            now = datetime.now(timezone.utc)
            history = list(request.get("approval_history") or [])
            current = chain[current_index]
            history.append({"stage": current.get("stage"), "label": current.get("label"), "approver_id": str(actor["_id"]),
                "approver_name": actor.get("name"), "decision": "rejected", "comments": payload.review_comments,
                "forwarded_to_hr_admin": True, "at": now})
            hr_index = len(chain) - 1
            hr_admin = chain[hr_index]
            updated = attendance_requests_collection.find_one_and_update(
                {"_id": request["_id"], "current_approver_id": str(actor["_id"]), "status": {"$in": list(ACTIVE_REQUEST_STATUSES)}},
                {"$set": {"status": "pending", "approval_history": history, "approval_stage_index": hr_index,
                    "current_approver_id": hr_admin["user_id"], "current_approver_stage": "hr_admin",
                    "intermediate_rejection": {"stage": current.get("stage"), "approver_id": str(actor["_id"]),
                        "approver_name": actor.get("name"), "comments": payload.review_comments, "at": now},
                    "updated_at": now}},
                return_document=ReturnDocument.AFTER,
            )
            if not updated:
                raise HTTPException(status.HTTP_409_CONFLICT, "This request was already updated. Refresh and try again.")
            _notify_current_attendance_approver(updated, hr_admin, hr_index)
            _notify(request["user_id"], "Attendance Request Escalated to HR Admin",
                f"Your attendance request {request.get('request_number')} was not supported by {current.get('label')} "
                f"{actor.get('name', '')}. Response: {payload.review_comments}. The request has been forwarded to HR Admin "
                "for the final decision. Your attendance has not been changed.", updated, f"rejected_forwarded_{current_index}")
            _audit(actor, "ATTENDANCE_REQUEST_RESPONDED", updated,
                {"stage": current.get("stage"), "decision": "rejected_forwarded_to_hr_admin"})
            return _serialize(updated)
        now = datetime.now(timezone.utc)
        history = list(request.get("approval_history") or [])
        current = chain[current_index]
        history.append({"stage": current.get("stage"), "label": current.get("label"), "approver_id": str(actor["_id"]),
            "approver_name": actor.get("name"), "decision": "approved", "comments": payload.review_comments, "at": now})
        next_index = current_index + 1
        next_approver = chain[next_index]
        updated = attendance_requests_collection.find_one_and_update(
            {"_id": request["_id"], "current_approver_id": str(actor["_id"]), "status": {"$in": list(ACTIVE_REQUEST_STATUSES)}},
            {"$set": {"approval_history": history, "approval_stage_index": next_index,
                "current_approver_id": next_approver["user_id"], "current_approver_stage": next_approver["stage"],
                "status": "pending", "updated_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if not updated:
            raise HTTPException(status.HTTP_409_CONFLICT, "This request was already updated. Refresh and try again.")
        _notify_current_attendance_approver(updated, next_approver, next_index)
        _notify(request["user_id"], "Attendance Request Approval Progress",
            f"Your attendance request {request.get('request_number')} was approved by {current.get('label')} {actor.get('name', '')}. "
            f"It has now been forwarded to {next_approver.get('label')} {next_approver.get('name', '')} for the next review. "
            f"Response: {payload.review_comments}.", updated, f"progress_{current_index}")
        _audit(actor, "ATTENDANCE_REQUEST_RESPONDED", updated, {"stage": current.get("stage"), "decision": "approved"})
        return _serialize(updated)

    admin = _require_hr_admin(authorization, "Only HR Admin or Administrator can respond to the final attendance request.")
    chain_for_stage = request.get("approval_chain") or []
    stage_index_for_stage = int(request.get("approval_stage_index") or 0)
    current_stage_for_stage = request.get("current_approver_stage") or (
        chain_for_stage[stage_index_for_stage].get("stage")
        if 0 <= stage_index_for_stage < len(chain_for_stage) else None
    )
    if chain_for_stage and current_stage_for_stage != "hr_admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The request has not reached the final HR Admin decision stage.")
    if request.get("request_type") == "weekly_off_selection":
        raise HTTPException(status.HTTP_409_CONFLICT, "Use the Weekly Off page to review this request.")
    # The final HR Admin decision is role-authorized, rather than tied to the
    # particular HR Admin account selected when the approval chain was built.
    # Intermediate stages are still restricted to their assigned approver.
    if request.get("user_id") == str(admin["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot respond to your own attendance request. Another HR Admin must review it.")
    if request.get("status") not in ACTIVE_REQUEST_STATUSES:
        raise HTTPException(status.HTTP_409_CONFLICT, f"This attendance request has already been {request.get('status', 'processed').replace('_', ' ')}.")
    employee = _employee_for_request(request)
    decisions = _validate_decisions(request, payload, employee)

    # Claim the request so only one reviewer can apply it; a stale claim from
    # an interrupted attempt can be retried after the timeout.
    now = datetime.now(timezone.utc)
    token = str(ObjectId())
    claimed = attendance_requests_collection.find_one_and_update(
        {
            "_id": request["_id"],
            "$or": [
                {"status": "pending"},
                {"status": "processing", "processing_started_at": {"$lt": now - PROCESSING_TIMEOUT}},
            ],
        },
        {"$set": {"status": "processing", "processing_token": token, "processing_by": str(admin["_id"]), "processing_started_at": now, "updated_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        raise HTTPException(status.HTTP_409_CONFLICT, "This attendance request is already being processed or has been processed. Refresh the list.")

    def release_to_pending() -> None:
        attendance_requests_collection.update_one(
            {"_id": claimed["_id"], "processing_token": token},
            {"$set": {"status": "pending", "updated_at": datetime.now(timezone.utc)}, "$unset": {"processing_token": "", "processing_by": "", "processing_started_at": ""}},
        )

    try:
        _reserve_final_casual_leave_claims(claimed, decisions)
    except Exception:
        release_to_pending()
        raise

    # Serialize responses per employee and month so concurrent approvals cannot
    # exceed the monthly Weekly Off / Medical Leave limits.
    if attendance_requests_collection.find_one({
        "_id": {"$ne": claimed["_id"]}, "user_id": claimed["user_id"],
        "status": "processing", "periods": {"$in": claimed.get("periods", [])},
    }):
        release_to_pending()
        raise HTTPException(status.HTTP_409_CONFLICT, "Another response for this employee and month is being saved. Retry in a moment.")

    payroll_cache: dict[str, str | None] = {}
    results = []
    try:
        # Apply Medical Leave last so Weekly Off days approved here unlock it.
        ordered = sorted(claimed["dates"], key=lambda entry: decisions[entry["attendance_date"]].final_status == "Medical Leave")
        for item in ordered:
            item = {"original_status": "Not Marked", **item}
            decision = decisions[item["attendance_date"]]
            if decision.action == "reject":
                results.append({**item, "decision": "reject", "final_status": None, "final_check_in_time": None, "final_check_out_time": None,
                                "outcome": "rejected", "applied": False, "message": "Rejected by HR Admin; attendance unchanged."})
                continue
            applied, final_status, message = _apply_date_decision(claimed, item, decision, admin, employee, payroll_cache)
            if decision.final_status == "Half-Day Present":
                final_present_times = [
                    (decision.final_first_half_check_in_time, decision.final_first_half_check_out_time),
                    (decision.final_second_half_check_in_time, decision.final_second_half_check_out_time),
                ]
                final_present_times = [pair for pair in final_present_times if pair[0] and pair[1]]
                final_in = min((pair[0] for pair in final_present_times), default=None)
                final_out = max((pair[1] for pair in final_present_times), default=None)
            else:
                final_in = decision.final_check_in_time if final_status == "Present" else None
                final_out = decision.final_check_out_time if final_status == "Present" else None
            if not applied:
                outcome = "not_applied"
            elif final_status == item["requested_status"] and (final_in, final_out) == (item.get("requested_check_in_time"), item.get("requested_check_out_time")):
                outcome = "approved"
            else:
                outcome = "changed"
            results.append({
                **item, "decision": "approve", "final_status": final_status,
                "final_check_in_time": final_in, "final_check_out_time": final_out,
                "final_first_half_status": decision.final_first_half_status if decision.final_status == "Half-Day Present" else None,
                "final_second_half_status": decision.final_second_half_status if decision.final_status == "Half-Day Present" else None,
                "final_first_half_check_in_time": decision.final_first_half_check_in_time if decision.final_status == "Half-Day Present" else None,
                "final_first_half_check_out_time": decision.final_first_half_check_out_time if decision.final_status == "Half-Day Present" else None,
                "final_second_half_check_in_time": decision.final_second_half_check_in_time if decision.final_status == "Half-Day Present" else None,
                "final_second_half_check_out_time": decision.final_second_half_check_out_time if decision.final_status == "Half-Day Present" else None,
                "outcome": outcome, "applied": applied, "message": message,
            })
    except Exception as exc:
        # Leave the claim to expire so a retry resumes idempotently; dates
        # already written are recognised by attendance_request_id.
        logger.exception("Attendance request %s failed while applying decisions", claimed.get("request_number"))
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "The response could not be fully saved. No notification was sent; please retry in a few minutes.") from exc

    results.sort(key=lambda entry: entry["attendance_date"])
    applied_count = sum(1 for item in results if item["applied"])
    rejected_count = sum(1 for item in results if item["outcome"] == "rejected")
    if applied_count == 0 and rejected_count == 0:
        # Nothing could be saved (all dates locked/changed): keep the request
        # pending, report every date, and do not notify the employee.
        release_to_pending()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"message": "No date could be updated, so the request is still pending.", "dates": [{"attendance_date": item["attendance_date"], "message": item["message"]} for item in results]},
        )

    overall = "approved" if applied_count == len(results) else ("rejected" if applied_count == 0 else "partially_approved")
    reviewed_at = datetime.now(timezone.utc)
    approval_history = list(claimed.get("approval_history") or [])
    if claimed.get("approval_chain"):
        final_stage = claimed["approval_chain"][int(claimed.get("approval_stage_index") or 0)]
        approval_history.append({
            "stage": final_stage.get("stage"), "label": final_stage.get("label", "HR Admin"),
            "approver_id": str(admin["_id"]), "approver_name": admin.get("name"),
            "decision": overall, "comments": payload.review_comments, "at": reviewed_at,
        })
    finished = attendance_requests_collection.find_one_and_update(
        {"_id": claimed["_id"], "status": "processing", "processing_token": token},
        {
            "$set": {
                "dates": results, "status": overall,
                "reviewed_by": str(admin["_id"]), "reviewed_by_name": admin.get("name", ""),
                "reviewed_at": reviewed_at, "review_comments": payload.review_comments, "updated_at": reviewed_at,
                "approval_history": approval_history, "current_approver_id": None,
            },
            "$unset": {"processing_token": "", "processing_by": "", "processing_started_at": ""},
        },
        return_document=ReturnDocument.AFTER,
    )
    if not finished:
        raise HTTPException(status.HTTP_409_CONFLICT, "This request was taken over by another reviewer after a timeout. Refresh to see its current state.")
    _finalize_casual_leave_claims(str(claimed["_id"]), results)
    _release_claims(str(claimed["_id"]))
    _audit(admin, "ATTENDANCE_REQUEST_RESPONDED", finished, {
        "status": overall,
        "dates": [{k: item.get(k) for k in ("attendance_date", "original_status", "requested_status", "requested_check_in_time",
                                             "requested_check_out_time", "decision", "final_status", "final_check_in_time",
                                             "final_check_out_time", "outcome", "applied")} for item in results],
    })

    def outcome_line(item: dict[str, Any]) -> str:
        requested = f"Requested {item['requested_status']}{_times_text(item.get('requested_check_in_time'), item.get('requested_check_out_time'))}"
        final = f"{item['final_status']}{_times_text(item.get('final_check_in_time'), item.get('final_check_out_time'))}"
        if item.get("final_status") == "Permission":
            final += f" ({item.get('requested_permission_start_time') or ''}–{item.get('requested_permission_end_time') or ''})"
        text = {
            "approved": f"Approved as {final}",
            "changed": f"Approved with changes as {final}",
            "rejected": "Rejected",
            "not_applied": f"Not applied ({item['message']})",
        }[item["outcome"]]
        return f"{_date_label(item['attendance_date'])} — {requested} — {text}"

    message = (
        f"Attendance request {finished['request_number']} submitted on {_local_text(finished['submitted_at'])} "
        f"was {overall.replace('_', ' ')} on {_local_text(reviewed_at)}. " + " | ".join(outcome_line(item) for item in results)
        + (f" | Remarks: {payload.review_comments}" if payload.review_comments else "")
    )
    try:
        _notify(finished["user_id"], f"Attendance Request {overall.replace('_', ' ').title()}", message, finished, "response")
        notification_sent = True
    except Exception:
        logger.exception("Unable to notify employee about attendance request %s", finished["request_number"])
        notification_sent = False

    return {
        **_serialize(finished),
        "summary": {
            "applied": applied_count,
            "rejected": rejected_count,
            "not_applied": len(results) - applied_count - rejected_count,
            "notification_sent": notification_sent,
            "outdated_payroll_periods": sorted(
                row["period"]
                for row in payroll_collection.find(
                    {"employee_id": finished.get("employee_id", ""), "period": {"$in": finished.get("periods", [])}, "attendance_outdated": True, "status": {"$in": list(PAYROLL_DRAFT_STATUSES)}},
                    {"period": 1},
                )
            ),
        },
    }
