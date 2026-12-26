"""Employee weekly-off selection and HR Admin review."""

from __future__ import annotations

import logging
from app.timezone import ORG_TIMEZONE
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app import attendance_requests as attendance_request_logic
from app.attendance import (
    attendance_collection,
    company_today,
    employee_joining_date,
    users_collection,
)
from app.db.mongodb import db
from app.bulk_actions import BULK_APPROVE_DEFAULT_REMARKS, BulkDecisionPayload, run_bulk
from app.weekly_off_planner import monthly_weekly_off_entitlement

router = APIRouter(prefix="/api/attendance-requests/weekly-offs", tags=["Weekly Off Selection"])
logger = logging.getLogger(__name__)

attendance_requests_collection = db["attendance_requests"]
payroll_collection = db["monthly_payroll_records"]
FINALIZED_PAYROLL_STATUSES = {"Approved", "Processed", "Paid"}
FORWARD_DAYS = 14
PUNCH_FIELDS = (
    "check_in_time", "check_out_time", "first_half_check_in_time",
    "second_half_check_in_time", "first_punch", "last_punch",
    "check_in_at", "check_out_at",
)


class WeeklyOffSelectionPayload(BaseModel):
    attendance_dates: list[date] = Field(min_length=1, max_length=15)


class WeeklyOffDecisionPayload(BaseModel):
    action: Literal["approve", "reject"]
    remarks: str | None = Field(default=None, max_length=1000)


def _request_id(request: dict[str, Any]) -> str:
    return str(request["_id"])


def _approval_chain_with_employee_ids(chain: list[dict[str, Any]]) -> list[dict[str, Any]]:
    enriched = []
    for item in chain:
        step = dict(item)
        approver_id = str(step.get("approver_id") or "")
        approver = users_collection.find_one({"_id": ObjectId(approver_id)}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(approver_id) else None
        if approver:
            step["approver_name"] = step.get("approver_name") or approver.get("name", "")
            step["approver_employee_id"] = approver.get("employee_id", "")
        enriched.append(step)
    return enriched


def _public_request(request: dict[str, Any]) -> dict[str, Any]:
    item = (request.get("dates") or [{}])[0]
    return {
        "id": _request_id(request),
        "request_number": request.get("request_number"),
        "employee_id": request.get("employee_id", ""),
        "employee_name": request.get("employee_name", ""),
        "department": request.get("department", ""),
        "attendance_date": item.get("attendance_date"),
        "related_holiday_name": request.get("related_holiday_name") or item.get("related_holiday_name"),
        "related_holiday_date": request.get("related_holiday_date") or item.get("related_holiday_date"),
        "original_status": item.get("original_status", "Not Marked"),
        "status": request.get("status"),
        "approval_required": bool(request.get("approval_required")),
        "approval_reason": request.get("approval_reason"),
        "approval_stage": request.get("approval_stage"),
        "approval_chain": _approval_chain_with_employee_ids(request.get("approval_chain") or []),
        # Lets the Approval Inbox measure waiting time from the current stage.
        "approval_history": request.get("approval_history") or [],
        "approver_id": request.get("approver_id"),
        "approver_name": request.get("approver_name"),
        "routing_problem": request.get("routing_problem"),
        "original_approver_id": request.get("reviewed_by"),
        "original_approver_name": request.get("reviewed_by_name"),
        "previous_weekly_off_date": request.get("previous_weekly_off_date"),
        "submitted_at": request.get("submitted_at"),
        "reviewed_by_name": request.get("reviewed_by_name"),
        "reviewed_at": request.get("reviewed_at"),
        "review_comments": request.get("review_comments"),
        "cancellation": request.get("cancellation"),
        "cancellation_history": request.get("cancellation_history") or [],
        "payroll_status": request.get("payroll_status"),
        "auto_applied": bool(request.get("auto_applied")),
    }


def _month_context(user: dict[str, Any], year: int, month: int) -> dict[str, Any]:
    return attendance_request_logic._month_context(user, year, month)


def _month_entitlement(user: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    limit = monthly_weekly_off_entitlement(ctx.get("joining"), ctx["start"].year, ctx["start"].month)
    usage = attendance_request_logic._month_usage(user, ctx)
    period = ctx["start"].strftime("%Y-%m")
    payroll_status = attendance_request_logic._payroll_status(str(user.get("employee_id") or ""), period)
    return {
        "period": period,
        "limit": limit,
        "used": int(usage["weekly_off_used"]),
        "remaining": max(0, limit - int(usage["weekly_off_used"])),
        "payroll_status": payroll_status,
        "payroll_locked": payroll_status in FINALIZED_PAYROLL_STATUSES,
    }


def _has_activity(record: dict[str, Any] | None) -> bool:
    return bool(record and any(record.get(field) for field in PUNCH_FIELDS))


def _needs_approval(day_status: str, record: dict[str, Any] | None) -> tuple[bool, str | None]:
    if day_status in {"Holiday", "Leave", "Absent"}:
        return True, f"Current attendance is {day_status}; HR Admin approval is required."
    if day_status in {"Not Marked", "Upcoming"} and not _has_activity(record):
        return False, None
    return True, f"Current attendance is {day_status}; HR Admin approval is required before it can be changed."


def _related_holiday(user: dict[str, Any], selected: date) -> tuple[str | None, str | None]:
    """Resolve the nearest applicable holiday immediately adjacent to a Weekly Off date."""
    holidays = attendance_request_logic.leave._holiday_names(
        user, selected - timedelta(days=1), selected + timedelta(days=1),
    )
    nearby = [
        (abs((holiday_date - selected).days), holiday_date, name)
        for holiday_date, name in holidays.items()
        if abs((holiday_date - selected).days) == 1
    ]
    if not nearby:
        return None, None
    _, holiday_date, holiday_name = min(nearby, key=lambda value: (value[0], value[1]))
    return str(holiday_name), holiday_date.isoformat()


def _holiday_proximity_reason(user: dict[str, Any], selected: date) -> str | None:
    """Only the calendar day immediately before or after a holiday needs HR Admin."""
    holidays = attendance_request_logic.leave._holiday_names(
        user, selected - timedelta(days=1), selected + timedelta(days=1),
    )
    nearby = [
        (abs((holiday_date - selected).days), holiday_date, name)
        for holiday_date, name in holidays.items()
        if abs((holiday_date - selected).days) == 1
    ]
    if not nearby:
        return None
    gap, holiday_date, name = min(nearby)
    relation = "before" if holiday_date > selected else "after"
    return (
        f"This Weekly Off is immediately {relation} the approved holiday "
        f"({name}) on {holiday_date.isoformat()}; HR Admin approval is required."
    )


def _previous_weekly_off_within_three_days(
    user: dict[str, Any], selected: date, additional_dates: list[date] | None = None,
) -> date | None:
    """Return the nearest earlier selected/approved Weekly Off within 1–3 days."""
    candidates: set[date] = {
        value for value in (additional_dates or [])
        if value < selected and 1 <= (selected - value).days <= 3
    }
    user_id = str(user.get("_id") or "")
    for request in attendance_requests_collection.find({
        "user_id": user_id,
        "request_type": "weekly_off_selection",
        "status": {"$nin": ["rejected", "cancelled"]},
    }, {"attendance_dates": 1, "dates.attendance_date": 1}):
        values = request.get("attendance_dates") or [
            item.get("attendance_date") for item in request.get("dates", [])
        ]
        for value in values:
            try:
                prior = date.fromisoformat(str(value)[:10])
            except (TypeError, ValueError):
                continue
            if prior < selected and 1 <= (selected - prior).days <= 3:
                candidates.add(prior)
    # Include legacy/manual Weekly Off attendance records that predate this
    # selection workflow, without treating the selected date itself as prior.
    for record in attendance_collection.find({
        "user_id": user_id, "status": "Weekly Off",
        "attendance_date": {"$lt": selected.isoformat(), "$gte": (selected - timedelta(days=3)).isoformat()},
    }, {"attendance_date": 1}):
        try:
            prior = date.fromisoformat(str(record.get("attendance_date"))[:10])
        except (TypeError, ValueError):
            continue
        if 1 <= (selected - prior).days <= 3:
            candidates.add(prior)
    return max(candidates) if candidates else None


def _adjacent_recorded_weekly_off_or_leave(
    user: dict[str, Any], selected: date,
) -> tuple[str | None, str | None]:
    """Find an already-recorded Weekly Off or approved leave one day either side."""
    user_id = str(user.get("_id") or "")
    start = (selected - timedelta(days=1)).isoformat()
    end = (selected + timedelta(days=1)).isoformat()
    candidates: list[tuple[int, date, str]] = []

    # Attendance is the authoritative source for Weekly Off and leave dates
    # already reflected in the employee's attendance calendar.
    for item in attendance_collection.find({
        "user_id": user_id,
        "attendance_date": {"$gte": start, "$lte": end, "$ne": selected.isoformat()},
        "status": {"$in": ["Weekly Off", "Leave", "Casual Leave", "Medical Leave"]},
    }, {"attendance_date": 1, "status": 1}):
        try:
            other_date = date.fromisoformat(str(item.get("attendance_date"))[:10])
        except (TypeError, ValueError):
            continue
        if abs((other_date - selected).days) == 1:
            kind = "Weekly Off" if item.get("status") == "Weekly Off" else "Leave"
            candidates.append((abs((other_date - selected).days), other_date, kind))

    # Also check approved leave requests, including dates not yet backfilled
    # into attendance by the daily synchronization job.
    leave_collection = attendance_request_logic.leave.leave_requests_collection
    for item in leave_collection.find({
        "user_id": user_id,
        "status": "approved",
        "leave_dates": {"$in": [start, end]},
    }, {"leave_dates": 1}):
        for raw_date in item.get("leave_dates") or []:
            try:
                other_date = date.fromisoformat(str(raw_date)[:10])
            except (TypeError, ValueError):
                continue
            if abs((other_date - selected).days) == 1:
                candidates.append((abs((other_date - selected).days), other_date, "Leave"))

    if not candidates:
        return None, None
    _, other_date, kind = sorted(candidates, key=lambda value: (value[0], value[1]))[0]
    relation = "before" if other_date > selected else "after"
    return kind, (
        f"An existing {kind} is recorded on {other_date.isoformat()}, immediately "
        f"{relation} this Weekly Off date; HR Admin approval is required."
    )


def _approval_requirement(
    user: dict[str, Any],
    selected: date,
    day_status: str,
    record: dict[str, Any] | None,
    additional_weekly_off_dates: list[date] | None = None,
) -> tuple[bool, str | None]:
    required, reason = _needs_approval(day_status, record)
    holiday_reason = _holiday_proximity_reason(user, selected)
    previous_date = _previous_weekly_off_within_three_days(user, selected, additional_weekly_off_dates)
    previous_reason = (
        f"Another Weekly Off was selected on {previous_date.isoformat()}, only "
        f"{(selected - previous_date).days} calendar day(s) before {selected.isoformat()}; "
        "HR Admin approval is required because the gap is less than 4 days."
        if previous_date else None
    )
    _, adjacent_record_reason = _adjacent_recorded_weekly_off_or_leave(user, selected)
    reasons = [value for value in (reason, holiday_reason, previous_reason, adjacent_record_reason) if value]
    return bool(required or holiday_reason or previous_reason or adjacent_record_reason), " ".join(reasons) or None


def _resolve_weekly_off_approver(user: dict[str, Any], approval_stage: str = "reporting_manager") -> tuple[str, dict[str, Any]]:
    """Resolve the first authority; Reporting Manager then Line Manager is final."""
    stage = approval_stage if approval_stage in {"reporting_manager", "hr_admin"} else "reporting_manager"
    approver = attendance_request_logic.leave._resolve_stage_approver(
        user, stage, "Weekly Off requests", status_code=422
    )
    return stage, approver


def _resolve_weekly_off_chain(user: dict[str, Any], stage: str) -> list[dict[str, Any]]:
    """The chain a pending request belongs to: HR Admin exception, or RM -> LM / HOD."""
    leave_logic = attendance_request_logic.leave
    if stage == "hr_admin":
        # Assigned HR Admin, else any active HR Admin (same rule as cancellations).
        _, admin = _weekly_off_stage_holder(user, "hr_admin")
        return [{"stage": "hr_admin", "approver_id": str(admin["_id"]), "approver_name": admin.get("name", "")}]
    return leave_logic._resolve_chain_with_line_manager_fallback(
        user, ["reporting_manager", "line_manager"], "Weekly Off requests", status_code=422, hr_admin_fallback=True,
    )


def _reroute_pending_weekly_off(request: dict[str, Any]) -> str:
    """Recalculate the approver of one pending Weekly Off request (same rules as Leave)."""
    leave_logic = attendance_request_logic.leave
    applicant_id = str(request.get("user_id") or "")
    applicant = users_collection.find_one({"_id": ObjectId(applicant_id)}) if ObjectId.is_valid(applicant_id) else None
    current_stage = request.get("approval_stage") or "reporting_manager"
    now = datetime.now(timezone.utc)
    match = {"_id": request["_id"], "status": "pending", "approver_id": request.get("approver_id")}
    try:
        if not applicant:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The applicant account is missing.")
        chain = _resolve_weekly_off_chain(applicant, current_stage)
        step = leave_logic.rerouted_approval_step(chain, current_stage)
        chain, _ = leave_logic.merge_rerouted_chain(
            request.get("approval_chain") or [],
            leave_logic.current_step_index(request.get("approval_chain") or [], current_stage, request.get("approver_id")),
            chain, step,
        )
        approver = users_collection.find_one({"_id": ObjectId(step["approver_id"]), "is_active": True})
        if not approver:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"The assigned {leave_logic.APPROVAL_STAGES[step['stage']][2]} is inactive.")
    except HTTPException as exc:
        # Never auto-approve, reject or hand the request to an arbitrary user.
        if request.get("approver_id") or request.get("routing_problem") != exc.detail:
            attendance_requests_collection.update_one(match, {
                "$set": {"approver_id": None, "approver_name": "", "routing_problem": exc.detail, "updated_at": now},
                "$push": {"approval_history": {"stage": None, "approver_id": None, "action": "unassigned",
                                               "reason": exc.detail, "at": now}},
            })
            logger.warning("Weekly Off request %s has no valid approver: %s", request.get("request_number"), exc.detail)
        return "unassigned"
    approver_id = str(approver["_id"])
    stage = step["stage"]
    if request.get("approver_id") == approver_id and current_stage == stage:
        changes: dict[str, Any] = {}
        if leave_logic._chain_key(request.get("approval_chain")) != leave_logic._chain_key(chain):
            changes["$set"] = {"approval_chain": chain, "updated_at": now}
        if request.get("routing_problem"):
            changes["$unset"] = {"routing_problem": ""}
        if changes:
            attendance_requests_collection.update_one(match, changes)
        return "unchanged"
    updated = attendance_requests_collection.find_one_and_update(match, {
        "$set": {"approval_stage": stage, "approver_id": approver_id, "approver_name": approver.get("name", ""),
                 "approval_chain": chain, "updated_at": now},
        "$unset": {"routing_problem": ""},
        "$push": {"approval_history": {"stage": stage, "approver_id": approver_id, "approver_name": approver.get("name", ""),
                                       "action": "reassigned" if request.get("approver_id") else "assigned",
                                       "previous_approver_id": request.get("approver_id"), "at": now}},
    }, return_document=ReturnDocument.AFTER)
    if not updated:
        return "conflict"
    _notify_approver(updated)
    return "reassigned"


def reroute_pending_weekly_off_requests(user_ids: list[str] | set[str]) -> int:
    """Re-evaluate pending Weekly Off requests affected by these users.

    Covers requests of these applicants, requests assigned to them and every
    request still waiting for a valid approver. Requests being decided right
    now ("processing") and pending cancellations are left alone.
    """
    ids = sorted({str(value) for value in user_ids if value})
    if not ids:
        return 0
    changed = 0
    for request in list(attendance_requests_collection.find({
        "request_type": "weekly_off_selection",
        "status": "pending",
        "$or": [
            {"user_id": {"$in": ids}},
            {"approver_id": {"$in": ids}},
            {"routing_problem": {"$exists": True}},
        ],
    })):
        changed += _reroute_pending_weekly_off(request) == "reassigned"
    return changed


def _weekly_off_stage_holder(applicant: dict[str, Any], stage: str) -> tuple[str, dict[str, Any]]:
    """Current holder of a Weekly Off approval stage (requests and cancellations)."""
    leave_logic = attendance_request_logic.leave
    if stage != "hr_admin":
        try:
            # Reporting Manager, or Line Manager -> HOD.
            return leave_logic.cancellation_replacement(applicant, stage)
        except HTTPException:
            if stage not in {"line_manager", "hod"}:
                raise  # The Reporting Manager has no fallback.
        stage = "hr_admin"  # No Line Manager or HOD: next approver is HR Admin.
    try:
        return stage, leave_logic._resolve_stage_approver(applicant, "hr_admin", "Weekly Off cancellation", status_code=409)
    except HTTPException:
        # Same rule as legacy cancellations: any active HR Admin may review it.
        admin = users_collection.find_one({
            "is_active": True, "_id": {"$ne": applicant["_id"]},
            "role": {"$regex": r"^\s*(hr admin|administrator)\s*$", "$options": "i"},
        })
        if not admin:
            raise HTTPException(status.HTTP_409_CONFLICT, "No active HR Admin is available to review this cancellation.")
        return stage, admin


def reroute_pending_weekly_off_cancellations(user_ids: list[str] | set[str]) -> int:
    """Re-route pending Weekly Off cancellations whose original approver left.

    The original approver keeps the decision while active; only a deactivated
    or deleted approver is replaced by the current holder of the same stage.
    """
    ids = sorted({str(value) for value in user_ids if value})
    if not ids:
        return 0
    changed = 0
    for request in list(attendance_requests_collection.find({
        "request_type": "weekly_off_selection", "status": "approved", "cancellation.status": "pending",
        "$or": [
            {"user_id": {"$in": ids}},
            {"cancellation.approver_id": {"$in": ids}},
            {"cancellation.routing_problem": {"$exists": True}},
        ],
    })):
        cancellation = request.get("cancellation") or {}
        current_id = str(cancellation.get("approver_id") or "")
        if not current_id and not cancellation.get("routing_problem"):
            continue  # Legacy cancellation without an approver: HR Admin reviews it.
        approver_active = bool(ObjectId.is_valid(current_id) and users_collection.find_one(
            {"_id": ObjectId(current_id), "is_active": True}, {"_id": 1},
        ))
        if approver_active and not cancellation.get("routing_problem"):
            continue  # The original approver keeps the decision.
        stage = cancellation.get("approval_stage") or request.get("approval_stage") or "hr_admin"
        applicant_id = str(request.get("user_id") or "")
        applicant = users_collection.find_one({"_id": ObjectId(applicant_id)}) if ObjectId.is_valid(applicant_id) else None
        now = datetime.now(timezone.utc)
        match = {"_id": request["_id"], "status": "approved", "cancellation.status": "pending",
                 "cancellation.approver_id": cancellation.get("approver_id")}
        try:
            if not applicant:
                raise HTTPException(status.HTTP_409_CONFLICT, "The applicant account is missing.")
            new_stage, approver = _weekly_off_stage_holder(applicant, stage)
        except HTTPException as exc:
            if cancellation.get("approver_id") or cancellation.get("routing_problem") != exc.detail:
                attendance_requests_collection.update_one(match, {
                    "$set": {"cancellation.approver_id": None, "cancellation.routing_problem": exc.detail, "updated_at": now},
                    "$push": {"cancellation.approval_history": {"stage": stage, "approver_id": None, "action": "unassigned",
                                                                "reason": exc.detail, "at": now}},
                })
                logger.warning("Weekly Off cancellation %s has no valid approver: %s", request.get("request_number"), exc.detail)
            continue
        updated = attendance_requests_collection.find_one_and_update(match, {
            "$set": {"cancellation.approver_id": str(approver["_id"]), "cancellation.approver_name": approver.get("name", ""),
                     "cancellation.approval_stage": new_stage, "updated_at": now},
            "$unset": {"cancellation.routing_problem": ""},
            "$push": {"cancellation.approval_history": {"stage": new_stage, "approver_id": str(approver["_id"]),
                                                        "approver_name": approver.get("name", ""), "action": "reassigned",
                                                        "previous_approver_id": cancellation.get("approver_id"), "at": now}},
        }, return_document=ReturnDocument.AFTER)
        if updated:
            _notify_approver(updated, cancellation=True)
            changed += 1
    return changed


def _latest_assignment(history: list[dict[str, Any]], recipient_id: str) -> tuple[int, Any] | None:
    """(position, time) of the latest history entry that gave this request to the recipient."""
    for position in range(len(history) - 1, -1, -1):
        entry = history[position] if isinstance(history[position], dict) else {}
        assigned_here = (
            (entry.get("action") in {"assigned", "reassigned"} and str(entry.get("approver_id") or "") == recipient_id)
            or str(entry.get("next_approver_id") or "") == recipient_id
            or str(entry.get("forwarded_to_approver_id") or "") == recipient_id
        )
        if assigned_here:
            return position, entry.get("at")
    return None


def _notify_approver(request: dict[str, Any], cancellation: bool = False) -> bool:
    """Create one idempotent leave-style notification for the assigned approver."""
    notification_collection = attendance_request_logic.leave_notifications_collection
    sequences = attendance_request_logic.notification_sequences_collection
    request_id = _request_id(request)
    item = (request.get("dates") or [{}])[0]
    cancellation_data = request.get("cancellation") or {}
    recipient_value = cancellation_data.get("approver_id") if cancellation else request.get("approver_id")
    recipient_id = str(recipient_value or "")
    if not ObjectId.is_valid(recipient_id):
        logger.error("Weekly Off request %s has no valid approver", request.get("request_number"))
        return False
    recipient = users_collection.find_one({"_id": ObjectId(recipient_id), "is_active": True})
    if not recipient:
        return False
    stage = cancellation_data.get("approval_stage") or request.get("approval_stage") or "reporting_manager"
    authority = {"hr_admin": "HR Admin", "line_manager": "Line Manager", "hod": "HOD"}.get(stage, "Reporting Manager")
    event = "cancellation" if cancellation else "approval"
    # One notification per assignment: a retry of the same event is suppressed,
    # but a request that is re-routed back to this person notifies them again.
    if cancellation:
        attempt_key = str(cancellation_data.get("requested_at") or "legacy")
        latest = _latest_assignment(cancellation_data.get("approval_history") or [], recipient_id)
        if latest:
            attempt_key += f":{latest[1]}"
    else:
        latest = _latest_assignment(request.get("approval_history") or [], recipient_id)
        # The submission's own assignment keeps the original key.
        attempt_key = "initial" if not latest or latest[0] == 0 else f"assigned:{latest[1]}"
    key = f"weekly_off:{request_id}:{event}:{recipient_id}:{attempt_key}"
    if notification_collection.find_one({"weekly_off_event_key": key}):
        return True
    if cancellation:
        title = "Weekly Off Cancellation Approval Required"
        message = (
            f"{request.get('employee_name', 'Employee')} ({request.get('employee_id', '')}) "
            f"requested cancellation of the Weekly Off on {item.get('attendance_date')}. "
            f"Please review this cancellation as the original approving authority."
        )
    elif stage == "hr_admin":
        title = "HR Admin Weekly Off Approval Required"
        message = (
            f"{request.get('employee_name', 'Employee')} ({request.get('employee_id', '')}) "
            f"requested Weekly Off on {date.fromisoformat(str(item.get('attendance_date'))[:10]).strftime('%A, %d %b %Y') if item.get('attendance_date') else 'the selected date'}. "
            f"{request.get('approval_reason') or 'HR Admin approval is required.'}"
        )
    elif stage == "line_manager":
        title = "Line Manager Weekly Off Approval Required"
        message = (
            f"{request.get('employee_name', 'Employee')} ({request.get('employee_id', '')}) "
            f"submitted a Weekly Off request for {date.fromisoformat(str(item.get('attendance_date'))[:10]).strftime('%A, %d %b %Y') if item.get('attendance_date') else 'the selected date'}. "
            "The request has reached your Line Manager approval stage. Please review and decide."
        )
    else:
        title = "Weekly Off Approval Required"
        message = (
            f"{request.get('employee_name', 'Employee')} ({request.get('employee_id', '')}) "
            f"submitted a Weekly Off request for {date.fromisoformat(str(item.get('attendance_date'))[:10]).strftime('%A, %d %b %Y') if item.get('attendance_date') else 'the selected date'}. "
            "Please review and approve or reject the request."
        )
    try:
        sequence = sequences.find_one_and_update(
            {"_id": "leave_notification"}, {"$inc": {"value": 1}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        notification_collection.insert_one({
            "leave_notification_id": f"L{int(sequence['value']):03d}",
            "weekly_off_event_key": key,
            "recipient_user_id": recipient_id,
            "employee_name": request.get("employee_name"),
            "employee_id": request.get("employee_id"),
            "leave_request_id": None,
            "attendance_request_id": None,
            "weekly_off_request_id": request_id,
            "related_user_id": request.get("user_id"),
            "related_user_name": request.get("employee_name"),
            "notification_type": "weekly_off_cancellation" if cancellation else "weekly_off_request",
            "title": title,
            "message": message,
            "is_read": False, "is_starred": False, "is_deleted": False,
            "created_at": datetime.now(timezone.utc), "expires_at": None,
            "read_at": None, "deleted_at": None,
        })
        return True
    except DuplicateKeyError:
        return True
    except Exception:
        logger.exception("Unable to notify %s %s about Weekly Off request %s", authority, recipient_id, request.get("request_number"))
        return False


def _notify_employee_decision(request: dict[str, Any], approved: bool, admin: dict[str, Any]) -> None:
    """Notify the employee after a persisted HR Admin decision; safe to retry."""
    recipient_id = str(request.get("user_id") or "")
    request_id = _request_id(request)
    item = (request.get("dates") or [{}])[0]
    notification_collection = attendance_request_logic.leave_notifications_collection
    sequences = attendance_request_logic.notification_sequences_collection
    key = f"weekly_off:{request_id}:decision:{recipient_id}"
    try:
        if notification_collection.find_one({"weekly_off_event_key": key}):
            return
        recipient = users_collection.find_one({"_id": ObjectId(recipient_id)}) if ObjectId.is_valid(recipient_id) else None
        if not recipient:
            return
        action = "approved" if approved else "rejected"
        authority = {"hr_admin": "HR Admin", "line_manager": "your Line Manager"}.get(request.get("approval_stage"), "your Reporting Manager")
        sequence = sequences.find_one_and_update(
            {"_id": "leave_notification"}, {"$inc": {"value": 1}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        notification_collection.insert_one({
            "leave_notification_id": f"L{int(sequence['value']):03d}",
            "weekly_off_event_key": key,
            "recipient_user_id": recipient_id,
            "employee_name": request.get("employee_name"),
            "employee_id": request.get("employee_id"),
            "leave_request_id": None,
            "attendance_request_id": None,
            "weekly_off_request_id": request_id,
            "related_user_id": recipient_id,
            "related_user_name": request.get("employee_name"),
            "approver_user_id": str(admin.get("_id") or ""),
            "approver_name": admin.get("name"),
            "notification_type": "weekly_off_decision",
            "title": f"Weekly Off Request {action.title()}",
            "message": f"Your Weekly Off request {request.get('request_number')} for {item.get('attendance_date')} was {action} by {admin.get('name') or 'HR Admin'}." + (f" Remarks: {request.get('review_comments')}" if request.get("review_comments") else ""),
            "is_read": False, "is_starred": False, "is_deleted": False,
            "created_at": datetime.now(timezone.utc), "expires_at": None,
            "read_at": None, "deleted_at": None,
        })
    except DuplicateKeyError:
        return
    except Exception:
        logger.exception("Weekly Off decision was saved but employee notification failed for %s", request.get("request_number"))


def _notify_employee_cancellation_decision(request: dict[str, Any], approved: bool, approver: dict[str, Any]) -> None:
    recipient_id = str(request.get("user_id") or "")
    request_id = _request_id(request)
    cancellation = request.get("cancellation") or {}
    attempt_key = str(cancellation.get("requested_at") or "legacy")
    key = f"weekly_off:{request_id}:cancellation_decision:{recipient_id}:{attempt_key}"
    collection = attendance_request_logic.leave_notifications_collection
    sequences = attendance_request_logic.notification_sequences_collection
    if collection.find_one({"weekly_off_event_key": key}):
        return
    if not ObjectId.is_valid(recipient_id) or not users_collection.find_one({"_id": ObjectId(recipient_id), "is_active": True}):
        return
    stage = (request.get("cancellation") or {}).get("approval_stage") or request.get("approval_stage") or "reporting_manager"
    authority = "HR Admin" if stage == "hr_admin" else "your Reporting Manager"
    action = "approved" if approved else "rejected"
    try:
        sequence = sequences.find_one_and_update(
            {"_id": "leave_notification"}, {"$inc": {"value": 1}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        item = (request.get("dates") or [{}])[0]
        collection.insert_one({
            "leave_notification_id": f"L{int(sequence['value']):03d}",
            "weekly_off_event_key": key,
            "recipient_user_id": recipient_id,
            "employee_name": request.get("employee_name"),
            "employee_id": request.get("employee_id"),
            "weekly_off_request_id": request_id,
            "related_user_id": recipient_id,
            "related_user_name": request.get("employee_name"),
            "approver_user_id": str(approver.get("_id") or ""),
            "approver_name": approver.get("name"),
            "notification_type": "weekly_off_cancellation_decision",
            "title": f"Weekly Off Cancellation {action.title()}",
            "message": f"Your cancellation request for Weekly Off on {item.get('attendance_date')} was {action} by {authority} ({approver.get('name') or 'approver'}).",
            "is_read": False, "is_starred": False, "is_deleted": False,
            "created_at": datetime.now(timezone.utc), "expires_at": None,
            "read_at": None, "deleted_at": None,
        })
    except DuplicateKeyError:
        return
    except Exception:
        logger.exception("Unable to notify employee about Weekly Off cancellation decision %s", request.get("request_number"))


def _load_weekly_off_request(request_id: str) -> dict[str, Any]:
    if not ObjectId.is_valid(request_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid Weekly Off request ID.")
    request = attendance_requests_collection.find_one({
        "_id": ObjectId(request_id), "request_type": "weekly_off_selection",
    })
    if not request:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Weekly Off request not found.")
    return request


def _month_data_for_dates(user: dict[str, Any], dates: list[date]) -> dict[str, dict[str, Any]]:
    contexts: dict[str, dict[str, Any]] = {}
    for selected in dates:
        period = selected.strftime("%Y-%m")
        if period not in contexts:
            contexts[period] = _month_context(user, selected.year, selected.month)
    return contexts


def _existing_claim(user_id: str, iso: str) -> dict[str, Any] | None:
    return attendance_request_logic.attendance_request_date_claims_collection.find_one({"user_id": user_id, "attendance_date": iso})


def _selection_records(user_id: str) -> list[dict[str, Any]]:
    records = attendance_requests_collection.find(
        {"user_id": user_id, "request_type": "weekly_off_selection"},
    ).sort("submitted_at", -1).limit(200)
    return [_public_request(item) for item in records]


@router.get("/my")
def my_weekly_off_selections(authorization: str | None = Header(default=None)):
    user = attendance_request_logic._current_user(authorization)
    today = company_today()
    end = today + timedelta(days=FORWARD_DAYS)
    dates: list[date] = []
    current = today
    while current <= end:
        dates.append(current)
        current += timedelta(days=1)
    contexts = _month_data_for_dates(user, dates)
    joining = employee_joining_date(user)
    user_id = str(user["_id"])
    month_summaries = {
        period: _month_entitlement(user, ctx)
        for period, ctx in contexts.items()
    }
    eligible_dates = []
    for selected in dates:
        iso = selected.isoformat()
        period = selected.strftime("%Y-%m")
        ctx = contexts[period]
        summary = month_summaries[period]
        record = ctx["records"].get(iso)
        day_status = attendance_request_logic._day_status(selected, record, ctx)
        reason = None
        claim = _existing_claim(user_id, iso)
        holiday_map = attendance_request_logic.leave._holiday_names(user, selected, selected)
        holiday_name = holiday_map.get(selected)
        if holiday_name:
            reason = f"Company Holiday – Not Selectable: {holiday_name}"
        elif joining and selected < joining:
            reason = "This date is before your joining date."
        elif claim:
            reason = "A Weekly Off selection or attendance request already covers this date."
        elif summary["payroll_locked"]:
            reason = f"Payroll for {period} is {summary['payroll_status']}; this month is locked."
        elif summary["remaining"] <= 0:
            reason = f"The monthly entitlement of {summary['limit']} Weekly Off days has been used."
        elif day_status in {"Leave", "Casual Leave", "Medical Leave"}:
            reason = "Leave – Not Selectable"
        elif day_status == "Weekly Off":
            reason = "This date is already recorded as a Weekly Off."
        approval_required, approval_reason = _approval_requirement(user, selected, day_status, record)
        approval_preview_chain = []
        if reason is None:
            try:
                if "HR Admin approval is required" in str(approval_reason or ""):
                    admin = attendance_request_logic.leave._resolve_stage_approver(user, "hr_admin", "Weekly Off requests", status_code=422)
                    approval_preview_chain = [{"stage": "hr_admin", "approver_id": str(admin["_id"]), "approver_name": admin.get("name", ""), "approver_employee_id": admin.get("employee_id", "")}]
                else:
                    approval_preview_chain = attendance_request_logic.leave._resolve_chain_with_line_manager_fallback(
                        user, ["reporting_manager", "line_manager"], "Weekly Off requests", status_code=422, hr_admin_fallback=True,
                    )
            except HTTPException as exc:
                approval_preview_chain = []
                approval_reason = f"{approval_reason or ''} {exc.detail}".strip()
        previous_weekly_off_date = _previous_weekly_off_within_three_days(user, selected)
        eligible_dates.append({
            "attendance_date": iso,
            "day": selected.strftime("%A"),
            "current_status": "Holiday" if holiday_name else day_status,
            "is_holiday": bool(holiday_name),
            "holiday_name": holiday_name,
            "can_select": reason is None,
            "reason": reason,
            "approval_required": approval_required,
            "approval_reason": approval_reason,
            "approval_chain": approval_preview_chain,
            "previous_weekly_off_date": previous_weekly_off_date.isoformat() if previous_weekly_off_date else None,
            "period": period,
        })
    return {
        "today": today.isoformat(),
        "last_date": end.isoformat(),
        "eligible_dates": eligible_dates,
        "monthly_entitlements": list(month_summaries.values()),
        "requests": _selection_records(user_id),
    }


@router.post("", status_code=status.HTTP_201_CREATED)
def create_weekly_off_selections(
    payload: WeeklyOffSelectionPayload,
    authorization: str | None = Header(default=None),
):
    user = attendance_request_logic._current_user(authorization)
    user_id = str(user["_id"])
    today = company_today()
    last_date = today + timedelta(days=FORWARD_DAYS)
    selected_dates = sorted(payload.attendance_dates)
    holiday_map = attendance_request_logic.leave._holiday_names(user, min(selected_dates), max(selected_dates))
    holiday_dates = [selected for selected in selected_dates if selected in holiday_map]
    if holiday_dates:
        labels = ", ".join(f"{item.isoformat()} ({holiday_map[item]})" for item in holiday_dates)
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Company holidays cannot be selected as Weekly Off: {labels}.")
    if len(set(selected_dates)) != len(selected_dates):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Each Weekly Off date can be selected only once.")
    if any(selected < today or selected > last_date for selected in selected_dates):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Weekly Off dates can be selected only from {today.isoformat()} through {last_date.isoformat()}.",
        )
    joining = employee_joining_date(user)
    if joining and any(selected < joining for selected in selected_dates):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A Weekly Off date cannot be before your joining date.")

    contexts = _month_data_for_dates(user, selected_dates)
    summaries = {period: _month_entitlement(user, ctx) for period, ctx in contexts.items()}
    grouped: dict[str, list[date]] = {}
    for selected in selected_dates:
        grouped.setdefault(selected.strftime("%Y-%m"), []).append(selected)
    for period, values in grouped.items():
        summary = summaries[period]
        if summary["payroll_locked"]:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Payroll for {period} is {summary['payroll_status']}; this month is locked.")
        if summary["used"] + len(values) > summary["limit"]:
            available = max(0, summary["limit"] - summary["used"])
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"Only {available} more Weekly Off date(s) can be selected for {period} (limit {summary['limit']}, already used or pending {summary['used']}).",
            )

    submissions: list[dict[str, Any]] = []
    for selected_index, selected in enumerate(selected_dates):
        iso = selected.isoformat()
        ctx = contexts[selected.strftime("%Y-%m")]
        record = ctx["records"].get(iso)
        current_status = attendance_request_logic._day_status(selected, record, ctx)
        if current_status in {"Leave", "Casual Leave", "Medical Leave"}:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Weekly Off cannot be requested for this date because Leave attendance is already recorded.",
            )
        if current_status == "Weekly Off":
            raise HTTPException(status.HTTP_409_CONFLICT, f"{iso} is already recorded as a Weekly Off.")
        earlier_submitted_dates = selected_dates[:selected_index]
        approval_required, approval_reason = _approval_requirement(
            user, selected, current_status, record, earlier_submitted_dates,
        )
        previous_weekly_off_date = _previous_weekly_off_within_three_days(
            user, selected, earlier_submitted_dates,
        )
        related_holiday_name, related_holiday_date = _related_holiday(user, selected)
        holiday_adjacent = bool(related_holiday_name)
        adjacent_special_type, adjacent_special_reason = _adjacent_recorded_weekly_off_or_leave(user, selected)
        attendance_conflict, _ = _needs_approval(current_status, record)
        approval_stage = "hr_admin" if "HR Admin approval is required" in str(approval_reason or "") else "reporting_manager"
        approval_stage, approver = _resolve_weekly_off_approver(user, approval_stage)
        payroll_status = summaries[selected.strftime("%Y-%m")]["payroll_status"]
        if _existing_claim(user_id, iso):
            raise HTTPException(status.HTTP_409_CONFLICT, f"{iso} is already covered by another attendance or Weekly Off request.")
        original_attendance = {key: value for key, value in (record or {}).items() if key != "_id"}
        submissions.append({
            "selected": selected,
            "iso": iso,
            "period": selected.strftime("%Y-%m"),
            "original_status": current_status,
            "original_attendance": original_attendance if record else None,
            "approval_required": True,
            "approval_reason": (
                approval_reason or (
                    "HR Admin approval is required because this date is immediately before or after a holiday."
                    if holiday_adjacent else
                    "HR Admin approval is required because this date is close to an existing Weekly Off or Leave date."
                    if adjacent_special_reason or previous_weekly_off_date else
                    "Reporting Manager and Line Manager approval is required for a general Weekly Off date."
                )
            ),
            "approval_stage": approval_stage,
            "approval_chain": (
                [{"stage": "hr_admin", "approver_id": str(approver["_id"]), "approver_name": approver.get("name", "")}]
                if approval_stage == "hr_admin"
                else attendance_request_logic.leave._resolve_chain_with_line_manager_fallback(
                    user, ["reporting_manager", "line_manager"], "Weekly Off requests", status_code=422, hr_admin_fallback=True,
                )
            ),
            "adjacent_recorded_date_type": adjacent_special_type,
            "approver_id": str(approver["_id"]),
            "approver_name": approver.get("name", ""),
            "payroll_status": payroll_status,
            "previous_weekly_off_date": previous_weekly_off_date.isoformat() if previous_weekly_off_date else None,
            "related_holiday_name": related_holiday_name,
            "related_holiday_date": related_holiday_date,
        })

    # HR Admin exception dates retain the existing HR Admin authority rule;
    # ordinary dates follow Reporting Manager then Line Manager.
    for item in submissions:
        if "HR Admin approval is required" in str(item.get("approval_reason") or ""):
            stage, admin = _resolve_weekly_off_approver(user, "hr_admin")
            item["approval_stage"] = stage
            item["approver_id"] = str(admin["_id"])
            item["approver_name"] = admin.get("name", "")
            item["approval_chain"] = [{"stage": "hr_admin", "approver_id": str(admin["_id"]), "approver_name": admin.get("name", "")}]

    created: list[dict[str, Any]] = []
    claimed_request_ids: list[str] = []
    try:
        for item in submissions:
            request_id = ObjectId()
            attendance_request_logic.attendance_request_date_claims_collection.insert_one({
                "user_id": user_id,
                "attendance_date": item["iso"],
                "request_id": str(request_id),
                "created_at": datetime.now(timezone.utc),
            })
            claimed_request_ids.append(str(request_id))
            now = datetime.now(timezone.utc)
            request = {
                "_id": request_id,
                "request_type": "weekly_off_selection",
                "user_id": user_id,
                "employee_id": user.get("employee_id", ""),
                "employee_name": user.get("name", ""),
                "department": attendance_request_logic._department(user),
                "dates": [{
                    "attendance_date": item["iso"],
                    "requested_status": "Weekly Off",
                    "original_status": item["original_status"],
                    "original_attendance": item["original_attendance"],
                    "related_holiday_name": item.get("related_holiday_name"),
                    "related_holiday_date": item.get("related_holiday_date"),
                }],
                "related_holiday_name": item.get("related_holiday_name"),
                "related_holiday_date": item.get("related_holiday_date"),
                "attendance_dates": [item["iso"]],
                "periods": [item["period"]],
                "status": "pending",
                "approval_required": True,
                "approval_reason": item["approval_reason"],
                "approval_stage": item["approval_stage"],
                "approval_chain": item.get("approval_chain") or [],
                "approval_history": [{"stage": item["approval_stage"], "approver_id": item["approver_id"], "action": "assigned", "at": now}],
                "approver_id": item["approver_id"],
                "approver_name": item["approver_name"],
                "previous_weekly_off_date": item["previous_weekly_off_date"],
                "payroll_status": item["payroll_status"],
                "submitted_at": now,
                "created_at": now,
                "updated_at": now,
            }
            request["request_number"] = attendance_request_logic._next_request_number()
            attendance_requests_collection.insert_one(request)
            created.append(request)
    except DuplicateKeyError as exc:
        for request_id in claimed_request_ids:
            attendance_request_logic._release_claims(request_id)
        for request in created:
            attendance_requests_collection.delete_one({"_id": request["_id"], "status": "pending"})
        raise HTTPException(status.HTTP_409_CONFLICT, "Another request already covers one of these dates. Refresh and try again.") from exc
    except Exception as exc:
        for request_id in claimed_request_ids:
            attendance_request_logic._release_claims(request_id)
        for request in created:
            attendance_requests_collection.delete_one({"_id": request["_id"], "status": "pending"})
        logger.exception("Unable to save Weekly Off selection for employee %s", user_id)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Weekly Off selections could not be saved.") from exc

    # Recount after reserving every date to avoid exceeding a month when two
    # employees' requests race for the same remaining entitlement.
    for period, values in grouped.items():
        ctx = contexts[period]
        used = int(attendance_request_logic._month_usage(user, ctx)["weekly_off_used"])
        if used > summaries[period]["limit"]:
            for request_id in claimed_request_ids:
                attendance_request_logic._release_claims(request_id)
            for request in created:
                attendance_requests_collection.delete_one({"_id": request["_id"], "status": "pending"})
            raise HTTPException(status.HTTP_409_CONFLICT, "The remaining monthly entitlement was used by another request. Refresh and try again.")

    pending_requests = list(attendance_requests_collection.find({
        "_id": {"$in": [request["_id"] for request in created]},
        "status": "pending",
    }))
    notification_results = [_notify_approver(request) for request in pending_requests]
    notification_sent = all(notification_results) if pending_requests else True
    return {
        "message": "Weekly Off dates submitted successfully. Requests are reviewed by your Reporting Manager first and then forwarded to your Line Manager for final approval.",
        "requests": [_public_request(item) for item in attendance_requests_collection.find({"_id": {"$in": [r["_id"] for r in created]}})],
        "notification_sent": notification_sent,
    }


def _attendance_matches_selection(request: dict[str, Any], existing: dict[str, Any] | None) -> bool:
    item = (request.get("dates") or [{}])[0]
    original = item.get("original_attendance")
    if original is None:
        return existing is None
    if existing is None:
        return False
    current = {key: value for key, value in existing.items() if key != "_id"}
    return current == original


def _mark_payroll_outdated(request: dict[str, Any], reason: str) -> None:
    period = (request.get("periods") or [""])[0]
    payroll_status = attendance_request_logic._payroll_status(request.get("employee_id", ""), period)
    if payroll_status != "Calculated":
        return
    now = datetime.now(timezone.utc)
    payroll_collection.update_one(
        {"employee_id": request.get("employee_id", ""), "period": period, "status": "Calculated"},
        {"$set": {"attendance_outdated": True, "attendance_outdated_at": now, "attendance_outdated_reason": reason},
         "$addToSet": {"attendance_outdated_dates": (request.get("attendance_dates") or [""])[0]}},
    )


def _apply_weekly_off(request: dict[str, Any], actor: dict[str, Any], source: str) -> None:
    item = (request.get("dates") or [{}])[0]
    iso = item["attendance_date"]
    selected = date.fromisoformat(iso)
    employee = users_collection.find_one({"_id": ObjectId(request["user_id"])})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The employee for this Weekly Off request no longer exists.")
    period = iso[:7]
    payroll_status = attendance_request_logic._payroll_status(request.get("employee_id", ""), period)
    lock_reason = attendance_request_logic._payroll_lock_reason(period, payroll_status)
    if lock_reason:
        raise HTTPException(status.HTTP_409_CONFLICT, lock_reason)
    key = {"user_id": request["user_id"], "attendance_date": iso}
    existing = attendance_collection.find_one(key)
    request_id = _request_id(request)
    if existing and existing.get("weekly_off_selection_id") == request_id:
        return
    if not _attendance_matches_selection(request, existing):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Attendance for {iso} changed after selection; refresh before applying it.")
    ctx = _month_context(employee, selected.year, selected.month)
    current_status = attendance_request_logic._day_status(selected, existing, ctx)
    original_status = item.get("original_status", "Not Marked")
    if current_status != original_status and not (original_status == "Upcoming" and current_status == "Not Marked" and not existing):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Attendance for {iso} is now {current_status}; the original record was preserved.")
    if source == "EMPLOYEE_WEEKLY_OFF":
        holiday_reason = _holiday_proximity_reason(employee, selected)
        if holiday_reason:
            raise HTTPException(status.HTTP_409_CONFLICT, holiday_reason)
    usage = attendance_request_logic._month_usage(employee, ctx)
    limit = monthly_weekly_off_entitlement(ctx.get("joining"), selected.year, selected.month)
    if usage["weekly_off_used"] > limit:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Weekly Off would exceed the monthly entitlement of {limit} for {period}.")

    now = datetime.now(timezone.utc)
    changes = {
        "status": "Weekly Off",
        "attendance_type": None,
        "attendance_source": source,
        "weekly_off_selection_id": request_id,
        "weekly_off_request_number": request.get("request_number"),
        "weekly_off_applied_at": now,
        "check_in_time": None,
        "check_out_time": None,
        "punch_details_missing": False,
        "marked_by": str(actor["_id"]),
        "updated_at": now,
    }
    clear_fields = {
        "first_half_status": "", "second_half_status": "",
        "first_half_check_in_time": "", "first_half_check_out_time": "",
        "second_half_check_in_time": "", "second_half_check_out_time": "",
        "first_punch": "", "last_punch": "", "check_in_at": "", "check_out_at": "",
        "last_essl_sync_at": "", "last_essl_sync_id": "",
        "wfh_auto_absent": "", "wfh_scheduled_end_time": "",
        "attendance_issue": "", "attendance_issue_original_status": "",
        "attendance_issue_reason": "", "attendance_issue_marked_at": "",
        "leave_request_id": "", "leave_day_part": "", "leave_type_code": "", "medical_leave": "",
    }
    if existing:
        result = attendance_collection.update_one(
            {"_id": existing["_id"], "status": existing.get("status"), "updated_at": existing.get("updated_at")},
            {"$set": changes, "$unset": clear_fields},
        )
        if not result.modified_count:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Attendance for {iso} changed while Weekly Off was being applied.")
    else:
        try:
            attendance_collection.insert_one({
                "user_id": request["user_id"], "attendance_date": iso, "created_at": now, **changes,
            })
        except DuplicateKeyError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, f"Attendance for {iso} was created concurrently.") from exc
    _mark_payroll_outdated(request, f"Weekly Off selection {request.get('request_number')} changed attendance.")
    attendance_request_logic._audit(actor, "WEEKLY_OFF_APPLIED", request, {"attendance_date": iso, "source": source})


@router.get("/pending")
def pending_weekly_off_selections(authorization: str | None = Header(default=None)):
    approver = attendance_request_logic._current_user(authorization)
    approver_id = str(approver["_id"])
    is_hr_admin = str(approver.get("role") or "").strip().lower() in {"hr admin", "administrator"}
    assigned_conditions = [
        {"status": "pending", "approver_id": approver_id},
        {"status": "approved", "cancellation.status": "pending", "cancellation.approver_id": approver_id},
    ]
    if is_hr_admin:
        # Keep requests created before assigned-approver routing reviewable.
        assigned_conditions.extend([
            {"status": "pending", "approver_id": {"$exists": False}},
            {"status": "approved", "cancellation.status": "pending", "cancellation.approver_id": {"$exists": False}},
        ])
    records = attendance_requests_collection.find({
        "request_type": "weekly_off_selection",
        "user_id": {"$ne": approver_id},
        "$or": assigned_conditions,
    }).sort("submitted_at", 1).limit(500)
    return [_public_request(item) for item in records]




def _notify_reporting_manager_after_hr_decision(request: dict[str, Any], cancellation: bool = False) -> None:
    """Send an idempotent informational notice after an HR Admin decision."""
    employee_id = str(request.get("user_id") or "")
    employee = users_collection.find_one({"_id": ObjectId(employee_id)}) if ObjectId.is_valid(employee_id) else None
    if not employee:
        return
    manager_value = attendance_request_logic.leave._get_reporting_manager_id(employee)
    manager_id = str(manager_value or "")
    if not ObjectId.is_valid(manager_id):
        return
    manager = users_collection.find_one({"_id": ObjectId(manager_id), "is_active": True})
    if not manager:
        return
    item = (request.get("dates") or [{}])[0]
    iso = item.get("attendance_date") or ""
    selected = date.fromisoformat(iso) if iso else None
    holiday_name = request.get("related_holiday_name") or item.get("related_holiday_name")
    holiday_iso = request.get("related_holiday_date") or item.get("related_holiday_date")
    if selected and not holiday_iso:
        holiday_name, holiday_iso = _related_holiday(employee, selected)
    holiday_label = holiday_name or "Not applicable"
    holiday_date_label = date.fromisoformat(holiday_iso).strftime("%d %B %Y") if holiday_iso else "Not applicable"
    weekly_off_label = selected.strftime("%d %B %Y") if selected else iso
    request_id = _request_id(request)
    event = "cancellation_approved" if cancellation else "approved"
    key = f"weekly_off:{request_id}:hr_admin_manager_info:{event}"
    collection = attendance_request_logic.leave_notifications_collection
    sequences = attendance_request_logic.notification_sequences_collection
    if collection.find_one({"weekly_off_event_key": key}):
        return
    cancellation_data = request.get("cancellation") or {}
    approved_at = cancellation_data.get("reviewed_at") if cancellation else request.get("reviewed_at")
    if approved_at and hasattr(approved_at, "strftime"):
        approved_label = approved_at.astimezone(ORG_TIMEZONE).strftime("%d %B %Y, %I:%M %p")
    else:
        approved_label = "Recorded"
    employee_name = request.get("employee_name") or employee.get("name") or "Employee"
    employee_number = request.get("employee_id") or employee.get("employee_id") or ""
    department = request.get("department") or ""
    if cancellation:
        title = "Team Member Weekly Off Cancellation Approved"
        message = (
            f"Dear {manager.get('name') or 'Reporting Manager'},\n\n"
            "This is to inform you that the cancellation request for the approved Weekly Off of your team member "
            "has been successfully approved by HR Admin.\n\n"
            "Employee Details:\n"
            f"Employee Name: {employee_name}\nEmployee ID: {employee_number}\n"
            f"Department: {department}\nOriginal Weekly Off Date: {weekly_off_label}\n"
            f"Related Holiday: {holiday_label}\nHoliday Date: {holiday_date_label}\n"
            f"Cancellation Approved By: HR Admin\nCancellation Approval Date: {approved_label}\n\n"
            "The Weekly Off cancellation has been processed successfully in the Attendance Module.\n\n"
            "This notification is for your information and reference.\n\nRegards,\nHR Administration"
        )
    else:
        title = "Team Member Weekly Off Approved by HR Admin"
        message = (
            f"Dear {manager.get('name') or 'Reporting Manager'},\n\n"
            "This is to inform you that the Weekly Off request submitted by your team member "
            "has been successfully approved by HR Admin.\n\n"
            "Employee Details:\n"
            f"Employee Name: {employee_name}\nEmployee ID: {employee_number}\n"
            f"Department: {department}\nApproved Weekly Off Date: {weekly_off_label}\n"
            f"Related Holiday: {holiday_label}\nHoliday Date: {holiday_date_label}\n"
            f"Approved By: HR Admin\nApproval Date: {approved_label}\n\n"
            "The approved Weekly Off has been recorded in the Attendance Module.\n\n"
            "This notification is for your information and reference.\n\nRegards,\nHR Administration"
        )
    try:
        sequence = sequences.find_one_and_update({"_id": "leave_notification"}, {"$inc": {"value": 1}}, upsert=True, return_document=ReturnDocument.AFTER)
        collection.insert_one({
            "leave_notification_id": f"L{int(sequence['value']):03d}",
            "weekly_off_event_key": key, "recipient_user_id": manager_id,
            "employee_name": employee_name, "employee_id": employee_number,
            "weekly_off_request_id": request_id, "related_user_id": employee_id,
            "related_user_name": employee_name, "approver_user_id": str(request.get("reviewed_by") or ""),
            "approver_name": "HR Admin", "notification_type": "weekly_off_manager_information",
            "title": title, "message": message, "is_read": False, "is_starred": False,
            "is_deleted": False, "created_at": datetime.now(timezone.utc), "expires_at": None,
            "read_at": None, "deleted_at": None,
            "related_holiday_name": holiday_name, "related_holiday_date": holiday_iso,
        })
    except DuplicateKeyError:
        return
    except Exception:
        logger.exception("Could not notify Reporting Manager for Weekly Off %s", request.get("request_number"))


@router.post("/bulk-decision")
def bulk_decide_weekly_off_selection(payload: BulkDecisionPayload, authorization: str | None = Header(default=None)):
    """Approve or reject several pending Weekly Off requests; each runs the normal checks."""
    actor = attendance_request_logic._current_user(authorization)
    decision = WeeklyOffDecisionPayload(
        action=payload.action,
        remarks=payload.remarks or (BULK_APPROVE_DEFAULT_REMARKS if payload.action == "approve" else None),
    )
    return run_bulk("weekly_off", actor, payload,
                    lambda request_id: decide_weekly_off_selection(request_id, decision, authorization))


@router.put("/{request_id}/decision")
def decide_weekly_off_selection(
    request_id: str,
    payload: WeeklyOffDecisionPayload,
    authorization: str | None = Header(default=None),
):
    approver = attendance_request_logic._current_user(authorization)
    request = _load_weekly_off_request(request_id)
    if request.get("user_id") == str(approver["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot review your own Weekly Off request.")
    if request.get("status") != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, "Only pending Weekly Off requests can be reviewed.")
    if request.get("routing_problem") and not request.get("approver_id"):
        # Unassigned by re-routing: the legacy "no approver" path below must not apply.
        raise HTTPException(status.HTTP_409_CONFLICT, f"This Weekly Off request has no valid approver yet: {request['routing_problem']} HR Admin must correct the approver assignment.")
    stage = request.get("approval_stage") or "hr_admin"
    assigned_approver_id = str(request.get("approver_id") or "")
    if assigned_approver_id and assigned_approver_id != str(approver["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the assigned approver can approve or reject this Weekly Off request.")
    if not assigned_approver_id:
        applicant = users_collection.find_one({"_id": ObjectId(str(request.get("user_id")))}) if ObjectId.is_valid(str(request.get("user_id"))) else None
        if not applicant:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "The Weekly Off applicant could not be verified.")
        expected_stage, expected = _resolve_weekly_off_approver(applicant)
        if str(expected["_id"]) != str(approver["_id"]):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the assigned Reporting Manager can review this legacy Weekly Off request.")
    claimed = attendance_requests_collection.find_one_and_update(
        {"_id": request["_id"], "status": "pending", "$or": [
            {"approver_id": str(approver["_id"])},
            {"approver_id": {"$exists": False}} if not assigned_approver_id else {"approver_id": str(approver["_id"])},
        ]},
        {"$set": {"status": "processing", "reviewed_by": str(approver["_id"]), "updated_at": datetime.now(timezone.utc)}},
    )
    if not claimed:
        raise HTTPException(status.HTTP_409_CONFLICT, "This Weekly Off request is already being reviewed.")
    request = claimed
    next_step = None
    if payload.action == "approve" and stage == "reporting_manager":
        chain = request.get("approval_chain") or []
        current_index = next((index for index, item in enumerate(chain) if item.get("stage") == stage and item.get("approver_id") == str(approver["_id"])), -1)
        next_step = chain[current_index + 1] if current_index >= 0 and current_index + 1 < len(chain) else None
        if not next_step:
            applicant = users_collection.find_one({"_id": ObjectId(str(request.get("user_id")))}) if ObjectId.is_valid(str(request.get("user_id"))) else None
            if not applicant:
                attendance_requests_collection.update_one({"_id": request["_id"], "status": "processing"}, {"$set": {"status": "pending"}})
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The employee account could not be found to resolve the Line Manager.")
            try:
                fallback_chain = attendance_request_logic.leave._resolve_chain_with_line_manager_fallback(
                    applicant, ["reporting_manager", "line_manager"], "Weekly Off requests", status_code=422, hr_admin_fallback=True,
                )
            except HTTPException:
                # Never leave the request stuck in "processing".
                attendance_requests_collection.update_one({"_id": request["_id"], "status": "processing"}, {"$set": {"status": "pending"}})
                raise
            next_step = next((item for item in fallback_chain if item.get("approver_id") != str(approver["_id"])), None)
            approver_is_final_step = bool(fallback_chain) and fallback_chain[-1].get("approver_id") == str(approver["_id"])
            if not next_step and not approver_is_final_step:
                attendance_requests_collection.update_one({"_id": request["_id"], "status": "processing"}, {"$set": {"status": "pending"}})
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No valid final approver is assigned for this Weekly Off request.")
            # When the resolved chain ends with this Reporting Manager (no Line
            # Manager, and the HOD fallback is the same person) their approval
            # is final, exactly as for Permission and WFH Late Permission.
    if next_step:
        now = datetime.now(timezone.utc)
        forwarded = attendance_requests_collection.find_one_and_update(
            {"_id": request["_id"], "status": "processing"},
            {"$set": {"status": "pending", "approval_stage": next_step["stage"], "approver_id": next_step["approver_id"],
                      "approver_name": next_step.get("approver_name", ""), "updated_at": now},
             "$push": {"approval_history": {"stage": "reporting_manager", "approver_id": str(approver["_id"]), "action": "forwarded",
                                             "remarks": (payload.remarks or "").strip() or None, "at": now,
                                             "next_stage": next_step["stage"], "next_approver_id": next_step["approver_id"]}}},
            return_document=ReturnDocument.AFTER,
        )
        if not forwarded:
            raise HTTPException(status.HTTP_409_CONFLICT, "This Weekly Off request was already processed.")
        _notify_approver(forwarded)
        attendance_request_logic.leave._safe_notify(
            attendance_request_logic.leave._notify, request["user_id"],
            "Weekly Off Request Approval Progress",
            f"Your Weekly Off request was approved by {approver.get('name', 'the approver')} and forwarded to {next_step.get('approver_name') or next_step.get('stage', 'final approver')} for the next review.",
            request_id=request_id,
        )
        attendance_request_logic._audit(approver, "WEEKLY_OFF_FORWARDED", request, {"next_approver_id": next_step["approver_id"]})
        return _public_request(forwarded)

    if payload.action == "reject":
        now = datetime.now(timezone.utc)
        chain = request.get("approval_chain") or []
        current_index = next((i for i, item in enumerate(chain)
                              if item.get("stage") == stage and item.get("approver_id") == str(approver["_id"])), -1)
        if current_index >= 0 and current_index < len(chain) - 1:
            final_step = chain[-1]
            forwarded = attendance_requests_collection.find_one_and_update(
                {"_id": request["_id"], "status": "processing"},
                {"$set": {"status": "pending", "approval_stage": final_step["stage"],
                          "approver_id": final_step["approver_id"],
                          "approver_name": final_step.get("approver_name", ""),
                          "intermediate_rejection": {"stage": stage, "approver_id": str(approver["_id"]),
                              "approver_name": approver.get("name", ""), "remarks": (payload.remarks or "").strip() or None, "at": now},
                          "updated_at": now},
                 "$push": {"approval_history": {"stage": stage, "approver_id": str(approver["_id"]),
                     "approver_name": approver.get("name", ""), "action": "rejected_forwarded",
                     "remarks": (payload.remarks or "").strip() or None, "at": now,
                     "forwarded_to_stage": final_step["stage"], "forwarded_to_approver_id": final_step["approver_id"]}}},
                return_document=ReturnDocument.AFTER,
            )
            if not forwarded:
                raise HTTPException(status.HTTP_409_CONFLICT, "This Weekly Off request was already reviewed.")
            _notify_approver(forwarded)
            attendance_request_logic.leave._safe_notify(
                attendance_request_logic.leave._notify, request["user_id"],
                "Weekly Off Request Escalated for Final Decision",
                f"Your Weekly Off request was not supported by {approver.get('name', 'the approver')} and has been forwarded to {final_step.get('approver_name') or 'the final approver'} for the final decision. Your attendance has not been changed. Remarks: {(payload.remarks or '').strip() or 'Not provided'}.",
                notification_type="weekly_off",
            )
            attendance_request_logic._audit(approver, "WEEKLY_OFF_REJECTION_FORWARDED", request, {"final_approver_id": final_step["approver_id"]})
            return _public_request(forwarded)

        updated = attendance_requests_collection.find_one_and_update(
            {"_id": request["_id"], "status": "processing"},
            {"$set": {"status": "rejected", "reviewed_by": str(approver["_id"]), "reviewed_by_name": approver.get("name", ""),
                      "reviewed_at": now, "review_comments": (payload.remarks or "").strip() or None, "updated_at": now},
             "$push": {"approval_history": {"stage": stage, "approver_id": str(approver["_id"]),
                 "approver_name": approver.get("name", ""), "action": "rejected",
                 "remarks": (payload.remarks or "").strip() or None, "at": now}}},
        )
        if not updated:
            raise HTTPException(status.HTTP_409_CONFLICT, "This Weekly Off request was already reviewed.")
        attendance_request_logic._release_claims(request_id)
        attendance_request_logic._audit(approver, "WEEKLY_OFF_REJECTED", request, {"attendance_date": request["attendance_dates"][0]})
        final_request = attendance_requests_collection.find_one({"_id": request["_id"]})
        _notify_employee_decision(final_request or updated, False, approver)
        return _public_request(final_request)
    try:
        _apply_weekly_off(request, approver, "APPROVED_WEEKLY_OFF_REQUEST")
    except Exception:
        attendance_requests_collection.update_one(
            {"_id": request["_id"], "status": "processing"},
            {"$set": {"status": "pending", "updated_at": datetime.now(timezone.utc)},
             "$unset": {"reviewed_by": ""}},
        )
        raise
    now = datetime.now(timezone.utc)
    updated = attendance_requests_collection.find_one_and_update(
        {"_id": request["_id"], "status": "processing"},
        {"$set": {"status": "approved", "reviewed_by": str(approver["_id"]), "reviewed_by_name": approver.get("name", ""),
                  "reviewed_at": now, "review_comments": (payload.remarks or "").strip() or None, "updated_at": now},
         "$push": {"approval_history": {"stage": stage, "approver_id": str(approver["_id"]),
             "approver_name": approver.get("name", ""), "action": "approved",
             "remarks": (payload.remarks or "").strip() or None, "at": now}}},
    )
    if not updated:
        raise HTTPException(status.HTTP_409_CONFLICT, "This Weekly Off request was already reviewed.")
    attendance_request_logic._release_claims(request_id)
    attendance_request_logic._audit(approver, "WEEKLY_OFF_APPROVED", request, {"attendance_date": request["attendance_dates"][0]})
    final_request = attendance_requests_collection.find_one({"_id": request["_id"]})
    _notify_employee_decision(final_request or updated, True, approver)
    if stage == "hr_admin" and str(approver.get("role") or "").strip().lower() in {"hr admin", "administrator"}:
        _notify_reporting_manager_after_hr_decision(final_request or updated, cancellation=False)
    return _public_request(final_request)


def _restore_original_attendance(request: dict[str, Any], admin: dict[str, Any]) -> None:
    iso = (request.get("attendance_dates") or [""])[0]
    key = {"user_id": request["user_id"], "attendance_date": iso}
    existing = attendance_collection.find_one(key)
    if not existing or existing.get("status") != "Weekly Off" or existing.get("weekly_off_selection_id") != _request_id(request):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Attendance for {iso} changed after approval; it was not cancelled.")
    original = (request.get("dates") or [{}])[0].get("original_attendance")
    if original is None:
        attendance_collection.delete_one({"_id": existing["_id"], "weekly_off_selection_id": _request_id(request)})
    else:
        restored = {"_id": existing["_id"], **original}
        attendance_collection.replace_one(
            {"_id": existing["_id"], "weekly_off_selection_id": _request_id(request)},
            restored,
        )
    _mark_payroll_outdated(request, f"Weekly Off cancellation for {request.get('request_number')} changed attendance.")
    attendance_request_logic._audit(admin, "WEEKLY_OFF_CANCELLATION_APPLIED", request, {"attendance_date": iso})


@router.put("/{request_id}/cancellation-decision")
def decide_weekly_off_cancellation(
    request_id: str,
    payload: WeeklyOffDecisionPayload,
    authorization: str | None = Header(default=None),
):
    approver = attendance_request_logic._current_user(authorization)
    request = _load_weekly_off_request(request_id)
    cancellation = request.get("cancellation") or {}
    if request.get("user_id") == str(approver["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot review your own Weekly Off cancellation.")
    if request.get("status") != "approved" or cancellation.get("status") != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, "This Weekly Off cancellation is no longer pending.")
    if cancellation.get("routing_problem") and not cancellation.get("approver_id"):
        # Unassigned by re-routing: the legacy HR Admin path below must not apply.
        raise HTTPException(status.HTTP_409_CONFLICT, f"This Weekly Off cancellation has no valid approver yet: {cancellation['routing_problem']} HR Admin must correct the approver assignment.")
    cancellation_approver_id = str(cancellation.get("approver_id") or "")
    is_hr_admin = str(approver.get("role") or "").strip().lower() in {"hr admin", "administrator"}
    if cancellation_approver_id and cancellation_approver_id != str(approver["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the person who originally approved this Weekly Off can decide its cancellation.")
    if not cancellation_approver_id and not is_hr_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only HR Admin can review this legacy Weekly Off cancellation.")
    if cancellation.get("approval_stage") == "hr_admin" and not is_hr_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only HR Admin can review this Weekly Off cancellation.")
    period = (request.get("periods") or [""])[0]
    payroll_status = attendance_request_logic._payroll_status(request.get("employee_id", ""), period)
    lock_reason = attendance_request_logic._payroll_lock_reason(period, payroll_status)
    if lock_reason:
        raise HTTPException(status.HTTP_409_CONFLICT, lock_reason)
    claimed = attendance_requests_collection.find_one_and_update(
        {"_id": request["_id"], "status": "approved", "cancellation.status": "pending",
         "$or": [{"cancellation.approver_id": str(approver["_id"])},
                 {"cancellation.approver_id": {"$exists": False}} if not cancellation_approver_id else {"cancellation.approver_id": str(approver["_id"])}]},
        {"$set": {"cancellation.status": "processing", "cancellation.reviewed_by": str(approver["_id"]),
                  "updated_at": datetime.now(timezone.utc)}},
    )
    if not claimed:
        raise HTTPException(status.HTTP_409_CONFLICT, "This Weekly Off cancellation is already being reviewed.")
    request = claimed
    now = datetime.now(timezone.utc)
    try:
        if payload.action == "approve":
            _restore_original_attendance(request, approver)
            update = {"status": "cancelled", "cancellation.status": "approved"}
            action = "WEEKLY_OFF_CANCELLATION_APPROVED"
        else:
            update = {"cancellation.status": "rejected"}
            action = "WEEKLY_OFF_CANCELLATION_REJECTED"
        result = attendance_requests_collection.update_one(
            {"_id": request["_id"], "status": "approved", "cancellation.status": "processing"},
            {"$set": {**update, "cancellation.reviewed_by": str(approver["_id"]),
                      "cancellation.reviewed_by_name": approver.get("name", ""), "cancellation.reviewed_at": now,
                      "cancellation.remarks": (payload.remarks or "").strip() or None, "updated_at": now}},
        )
        if not result.modified_count:
            raise HTTPException(status.HTTP_409_CONFLICT, "This Weekly Off cancellation changed while being processed.")
        if payload.action == "approve":
            attendance_request_logic._release_claims(request_id)
        attendance_request_logic._audit(approver, action, request, {"attendance_date": request["attendance_dates"][0]})
    except Exception:
        attendance_requests_collection.update_one(
            {"_id": request["_id"], "status": "approved", "cancellation.status": "processing"},
            {"$set": {"cancellation.status": "pending", "updated_at": datetime.now(timezone.utc)},
             "$unset": {"cancellation.reviewed_by": ""}},
        )
        raise
    final_request = attendance_requests_collection.find_one({"_id": request["_id"]})
    _notify_employee_cancellation_decision(final_request or request, payload.action == "approve", approver)
    if payload.action == "approve" and (cancellation.get("approval_stage") or request.get("approval_stage")) == "hr_admin" and is_hr_admin:
        _notify_reporting_manager_after_hr_decision(final_request or request, cancellation=True)
    return _public_request(final_request)


@router.delete("/my/{request_id}")
def cancel_my_weekly_off_selection(request_id: str, authorization: str | None = Header(default=None)):
    user = attendance_request_logic._current_user(authorization)
    request = _load_weekly_off_request(request_id)
    if request.get("user_id") != str(user["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can cancel only your own Weekly Off selection.")
    if request.get("status") == "pending":
        now = datetime.now(timezone.utc)
        updated = attendance_requests_collection.find_one_and_update(
            {"_id": request["_id"], "user_id": str(user["_id"]), "status": "pending"},
            {"$set": {"status": "cancelled", "cancelled_at": now, "updated_at": now}},
        )
        if not updated:
            raise HTTPException(status.HTTP_409_CONFLICT, "This Weekly Off request was already processed.")
        attendance_request_logic._release_claims(request_id)
        attendance_request_logic._audit(user, "WEEKLY_OFF_REQUEST_CANCELLED", request, {"attendance_date": request["attendance_dates"][0]})
        return _public_request(attendance_requests_collection.find_one({"_id": request["_id"]}))
    if request.get("status") != "approved":
        raise HTTPException(status.HTTP_409_CONFLICT, "Only pending or approved Weekly Off selections can be cancelled.")
    if (request.get("cancellation") or {}).get("status") in {"pending", "processing"}:
        raise HTTPException(status.HTTP_409_CONFLICT, "A cancellation request is already waiting for the original approver.")
    period = (request.get("periods") or [""])[0]
    payroll_status = attendance_request_logic._payroll_status(request.get("employee_id", ""), period)
    lock_reason = attendance_request_logic._payroll_lock_reason(period, payroll_status)
    if lock_reason:
        raise HTTPException(status.HTTP_409_CONFLICT, lock_reason)

    # The cancellation follows the authority that approved the original request.
    original_approver_id = "" if request.get("auto_applied") else str(request.get("reviewed_by") or request.get("approver_id") or "")
    original_stage = request.get("approval_stage") or "hr_admin"
    if not ObjectId.is_valid(original_approver_id):
        # Legacy automatically-applied records have no external approver. Route
        # them to HR Admin rather than allowing an employee to reverse approval.
        admin = users_collection.find_one({
            "is_active": True,
            "role": {"$regex": r"^\s*(hr admin|administrator)\s*$", "$options": "i"},
        }, {"_id": 1})
        if not admin:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No active original approver or HR Admin is available to review this cancellation.")
        original_approver_id = str(admin["_id"])
        original_stage = "hr_admin"
    approver = users_collection.find_one({"_id": ObjectId(original_approver_id), "is_active": True})
    if not approver:
        # The original approver has left: the current holder of that stage
        # decides instead (Line Manager -> HOD -> HR Admin).
        try:
            original_stage, approver = _weekly_off_stage_holder(user, original_stage)
        except HTTPException as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"The original approving authority is no longer active and no replacement approver is assigned: {exc.detail}") from exc
        original_approver_id = str(approver["_id"])
    now = datetime.now(timezone.utc)
    cancellation_update = {
        "$set": {
            "cancellation": {
                "status": "pending", "requested_at": now,
                "requested_by": str(user["_id"]), "requested_by_name": user.get("name", ""),
                "approver_id": original_approver_id, "approval_stage": original_stage,
            },
            "updated_at": now,
        },
    }
    if request.get("cancellation"):
        cancellation_update["$push"] = {"cancellation_history": request["cancellation"]}
    updated = attendance_requests_collection.find_one_and_update(
        {"_id": request["_id"], "status": "approved", "cancellation.status": {"$nin": ["pending", "processing"]}},
        cancellation_update,
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(status.HTTP_409_CONFLICT, "A cancellation request is already waiting for the original approver.")
    attendance_request_logic._audit(user, "WEEKLY_OFF_CANCELLATION_REQUESTED", request, {
        "attendance_date": request["attendance_dates"][0], "original_approver_id": original_approver_id,
    })
    notification_sent = _notify_approver(updated, cancellation=True)
    return {**_public_request(updated), "notification_sent": notification_sent}
