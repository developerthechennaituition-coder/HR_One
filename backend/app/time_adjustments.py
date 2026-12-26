"""Future-dated employee check-in/check-out schedule adjustment requests."""
from __future__ import annotations

from datetime import date, datetime, time as datetime_time, timedelta, timezone
import re
import math
import logging
from typing import Any, Literal
from uuid import uuid4

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.db.mongodb import db
from app.bulk_actions import BULK_APPROVE_DEFAULT_REMARKS, BulkDecisionPayload, run_bulk
from app.attendance import _current_user, company_today, COMPANY_TZ, _approved_leaves_for_date, _get_leave_type_code, permission_requests_collection
from app.working_details import applicable_schedule, format_hours_minutes
from app.leave import _get_reporting_manager_id

router = APIRouter(prefix="/api/time-adjustments", tags=["Time Adjustments"])
logger = logging.getLogger(__name__)
requests = db["time_adjustment_requests"]
balances = db["employee_comp_time_balances"]
ledger = db["employee_comp_time_transactions"]
claims = db["time_adjustment_date_claims"]
settlements = db["employee_comp_time_settlements"]
notifications = db["leave_notifications"]
sequences = db["notification_sequences"]
users = db["users"]
details_collection = db["employee_details"]
payroll = db["monthly_payroll_records"]


def _now():
    return datetime.now(COMPANY_TZ)


def _mins(clock: str) -> int:
    try:
        h, m = map(int, clock.split(":"))
        if 0 <= h < 24 and 0 <= m < 60:
            return h * 60 + m
    except Exception:
        pass
    raise HTTPException(422, "Enter a valid time in HH:MM format.")


def _duration(start: str, end: str) -> int:
    value = (_mins(end) - _mins(start)) % 1440
    if value <= 0:
        raise HTTPException(422, "Check-out must be later than check-in.")
    return value


def _schedule_snapshot_matches(current: dict, original: dict) -> bool:
    keys = (
        "check_in", "check_out", "duration_minutes",
        "half_day_leave_part", "minimum_check_in", "maximum_check_out",
    )
    return all(current.get(key) == original.get(key) for key in keys)


def _manager_id(employee: dict) -> str | None:
    return _get_reporting_manager_id(employee)


def _user_by_id(user_id: str | None) -> dict | None:
    if not user_id:
        return None
    try:
        key = ObjectId(str(user_id)) if ObjectId.is_valid(str(user_id)) else str(user_id)
        return users.find_one({"_id": key, "is_active": {"$ne": False}})
    except Exception:
        return None


def _time_adjustment_approvers(employee: dict) -> list[dict[str, str]]:
    from app.leave import _resolve_chain_with_line_manager_fallback

    chain = _resolve_chain_with_line_manager_fallback(
        employee, ["reporting_manager", "line_manager"], "time adjustment requests", status_code=422,
        hr_admin_fallback=True,
    )
    return [
        {
            "user_id": step["approver_id"],
            "employee_id": step.get("approver_employee_id") or "",
            "name": step.get("approver_name") or step["stage"].replace("_", " ").title(),
            "label": {"reporting_manager": "Reporting Manager", "line_manager": "Line Manager", "hod": "HOD", "hr_admin": "HR Admin"}.get(step["stage"], step["stage"]),
            "stage": step["stage"],
        }
        for step in chain
    ]


def _employee_for_rerouting(doc: dict) -> dict | None:
    employee_id = str(doc.get("employee_user_id") or "")
    key = ObjectId(employee_id) if ObjectId.is_valid(employee_id) else employee_id
    return users.find_one({"_id": key}) if employee_id else None


def _reroute_pending_time_adjustment(doc: dict) -> str:
    """Recalculate the approver of one pending Time Adjustment (same rules as Leave).

    The request keeps its place in the chain (a replaced Line Manager / HOD
    stage moves on to the next approver); when nobody valid can approve it is
    unassigned with a reason instead of being handed to an arbitrary user.
    """
    from app import leave as leave_logic

    request_id = doc["request_id"]
    old_chain = list(doc.get("approval_chain") or [])
    old_index = int(doc.get("approval_stage_index") or 0)
    current_stage = (old_chain[old_index] if old_index < len(old_chain) else {}).get("stage") or "reporting_manager"
    current_id = doc.get("current_approver_id")
    # Older requests stored only assigned_manager_id; the decision treats that
    # as the current approver, so re-routing must too.
    effective_id = current_id or (None if doc.get("routing_problem") else doc.get("assigned_manager_id"))
    match = {"request_id": request_id, "status": "pending", "current_approver_id": current_id}
    employee = _employee_for_rerouting(doc)
    try:
        if not employee:
            raise HTTPException(422, "The applicant account is missing.")
        chain = _time_adjustment_approvers(employee)
        step = leave_logic.rerouted_approval_step(chain, current_stage)
        chain, index = leave_logic.merge_rerouted_chain(old_chain, old_index, chain, step, id_key="user_id")
        if not _user_by_id(step["user_id"]):
            raise HTTPException(422, f"The assigned {step.get('label') or 'approver'} is inactive.")
    except HTTPException as exc:
        if current_id or doc.get("routing_problem") != exc.detail:
            requests.update_one(match, {
                "$set": {"current_approver_id": None, "assigned_manager_id": None,
                         "routing_problem": exc.detail, "updated_at": _now()},
                "$push": {"routing_history": {"action": "unassigned", "reason": exc.detail,
                                              "previous_approver_id": current_id, "at": _now()}},
            })
            logger.warning("Time adjustment %s has no valid approver: %s", request_id, exc.detail)
        return "unassigned"
    new_id = step["user_id"]
    same_chain = [(item.get("stage"), item.get("user_id")) for item in old_chain] == [(item["stage"], item["user_id"]) for item in chain]
    if effective_id == new_id and current_stage == step["stage"]:
        changes: dict[str, Any] = {}
        if not same_chain or old_index != index or current_id != new_id:
            changes["$set"] = {"approval_chain": chain, "approval_stage_index": index, "current_approver_id": new_id}
        if doc.get("routing_problem"):
            changes["$unset"] = {"routing_problem": ""}
        if changes:
            requests.update_one(match, changes)
        return "unchanged"
    updated = requests.find_one_and_update(match, {
        "$set": {"approval_chain": chain, "approval_stage_index": index, "current_approver_id": new_id,
                 "assigned_manager_id": new_id, "updated_at": _now()},
        "$unset": {"routing_problem": ""},
        # Kept apart from approval_history, which records approval decisions only.
        "$push": {"routing_history": {"action": "reassigned", "stage": step["stage"], "approver_id": new_id,
                                      "approver_name": step.get("name"), "previous_approver_id": current_id, "at": _now()}},
    }, return_document=ReturnDocument.AFTER)
    if not updated:
        return "conflict"
    if effective_id == new_id:
        return "reassigned"  # Only the stored stage was normalised; already notified.
    _notify(_user_by_id(new_id), "Time Adjustment Approval Required",
            f"{doc.get('employee_name') or 'An employee'}’s time adjustment request for {doc.get('attendance_date')} "
            f"is now assigned to you for {step.get('label') or 'approval'}.", request_id,
            event_key=f"reassigned:{_routed_at(updated)}")
    return "reassigned"


def _sole_approver_chain(employee: dict) -> list[dict[str, str]]:
    try:
        return _time_adjustment_approvers(employee)
    except HTTPException:
        return []


def _routed_at(record: dict) -> str:
    """Time of the latest re-routing entry, used to tell repeated assignments apart."""
    history = record.get("routing_history") or []
    return str((history[-1] or {}).get("at") if history else "")


def reroute_pending_time_adjustments(user_ids: list[str] | set[str]) -> int:
    """Re-route pending Time Adjustment requests affected by these users."""
    ids = sorted({str(value) for value in user_ids if value})
    if not ids:
        return 0
    changed = 0
    for doc in list(requests.find({
        "status": "pending",
        "$or": [
            {"employee_user_id": {"$in": ids}},
            {"current_approver_id": {"$in": ids}},
            {"assigned_manager_id": {"$in": ids}},
            {"approval_chain.user_id": {"$in": ids}},
            {"routing_problem": {"$exists": True}},
        ],
    })):
        changed += _reroute_pending_time_adjustment(doc) == "reassigned"
    return changed


def _original_stage_of(doc: dict, user_id: str) -> str | None:
    """The approval stage a person held in the original request's chain."""
    return next((str(item.get("stage")) for item in doc.get("approval_chain") or []
                 if str(item.get("user_id") or "") == str(user_id)), None)


def reroute_pending_time_adjustment_cancellations(user_ids: list[str] | set[str]) -> int:
    """Re-route pending Time Adjustment cancellations whose approvers left.

    The original approvers keep the decision while active; only a deactivated
    or deleted approver is replaced by the current holder of that stage
    (Line Manager -> HOD -> HR Admin).
    """
    from app import leave as leave_logic

    ids = sorted({str(value) for value in user_ids if value})
    if not ids:
        return 0
    changed = 0
    for doc in list(requests.find({
        "status": "approved", "cancellation_request.status": "pending",
        "$or": [
            {"employee_user_id": {"$in": ids}},
            {"cancellation_request.current_approver_id": {"$in": ids}},
            {"cancellation_request.approval_chain.user_id": {"$in": ids}},
            {"cancellation_request.routing_problem": {"$exists": True}},
        ],
    })):
        cancellation = doc.get("cancellation_request") or {}
        chain = list(cancellation.get("approval_chain") or []) or [{
            "user_id": cancellation.get("approver_id"), "name": cancellation.get("approver_name"), "stage": "final_approver",
        }]
        index = min(int(cancellation.get("approval_stage_index") or 0), len(chain) - 1)
        done, remaining = chain[:index], chain[index:]
        if not cancellation.get("routing_problem") and all(_user_by_id(item.get("user_id")) for item in remaining):
            continue
        current_id = cancellation.get("current_approver_id")
        match = {"request_id": doc["request_id"], "status": "approved", "cancellation_request.status": "pending",
                 "cancellation_request.current_approver_id": current_id}
        employee = _employee_for_rerouting(doc)
        try:
            if not employee:
                raise HTTPException(409, "The applicant account is missing.")
            used = {str(employee["_id"])} | {str(item.get("user_id") or "") for item in done}
            rebuilt = []
            for item in remaining:
                active = _user_by_id(item.get("user_id"))
                if active:
                    stage, user = item.get("stage"), active
                else:
                    stage_name = item.get("stage") if item.get("stage") in leave_logic.APPROVAL_STAGES else _original_stage_of(doc, item.get("user_id"))
                    if stage_name not in leave_logic.APPROVAL_STAGES:
                        raise HTTPException(409, "The unavailable approver's stage could not be identified.")
                    stage, user = leave_logic.cancellation_replacement(employee, stage_name, hr_admin_fallback=True)
                user_id = str(user["_id"])
                if user_id in used:
                    continue
                used.add(user_id)
                rebuilt.append({"user_id": user_id, "name": str(user.get("name") or "Approver"), "stage": str(stage)})
            if not rebuilt:
                raise HTTPException(409, "No active approver remains for this cancellation.")
        except HTTPException as exc:
            if current_id or cancellation.get("routing_problem") != exc.detail:
                requests.update_one(match, {
                    "$set": {"cancellation_request.current_approver_id": None,
                             "cancellation_request.routing_problem": exc.detail},
                    "$push": {"cancellation_request.routing_history": {
                        "action": "unassigned", "reason": exc.detail, "previous_approver_id": current_id, "at": _now()}},
                })
                logger.warning("Time adjustment cancellation %s has no valid approver: %s", doc["request_id"], exc.detail)
            continue
        first, final = rebuilt[0], rebuilt[-1]
        updated = requests.find_one_and_update(match, {
            "$set": {"cancellation_request.approval_chain": done + rebuilt,
                     "cancellation_request.current_approver_id": first["user_id"],
                     "cancellation_request.approver_id": final["user_id"],
                     "cancellation_request.approver_name": final["name"]},
            "$unset": {"cancellation_request.routing_problem": ""},
            "$push": {"cancellation_request.routing_history": {
                "action": "reassigned", "stage": first["stage"], "approver_id": first["user_id"],
                "previous_approver_id": current_id, "at": _now()}},
        }, return_document=ReturnDocument.AFTER)
        if not updated:
            continue
        changed += 1
        if first["user_id"] != str(current_id or ""):
            _notify(_user_by_id(first["user_id"]), "Time Adjustment Cancellation Approval Required",
                    f"{doc.get('employee_name') or 'An employee'}’s cancellation of the time adjustment for "
                    f"{doc.get('attendance_date')} is now assigned to you because the original approver is no longer available.",
                    doc["request_id"], event_key=f"reassigned:{_routed_at(updated.get('cancellation_request') or {})}")
    return changed


def _schedule(employee: dict, day: date) -> dict:
    sch = applicable_schedule(str(employee["_id"]), day, user=employee)
    adjustment_applied = sch.get("time_adjustment", {}).get("status") == "approved"
    start = (
        (sch.get("original_scheduled_work_start_time") if adjustment_applied else None)
        or sch.get("scheduled_work_start_time") or ""
    )
    end = (
        (sch.get("original_scheduled_work_end_time") if adjustment_applied else None)
        or sch.get("scheduled_work_end_time") or ""
    )
    duration = int((
        (sch.get("original_scheduled_work_duration") if adjustment_applied else None)
        or sch.get("scheduled_work_duration") or 0
    ))
    original_start, original_end, original_duration = start, end, duration
    if not start or not end or duration <= 0:
        raise HTTPException(422, "No effective working schedule is configured for the selected date.")
    base_start = _mins(start)
    half_minutes = min(
        duration,
        int(sch.get("half_day_working_duration") or duration // 2),
    )
    approved_leaves = _approved_leaves_for_date(day.isoformat(), str(employee["_id"]))
    leave_details = []
    protected_start = None
    protected_end = None
    for leave in approved_leaves:
        part = str(leave.get("day_part") or "full_day")
        leave_details.append({"day_part": part, "leave_type": _get_leave_type_code(leave) or leave.get("leave_type", "Leave")})
        if part == "full_day":
            raise HTTPException(422, "An approved full-day leave exists for the selected date; a time adjustment cannot be requested.")
        if part == "first_half":
            protected_start = (base_start + half_minutes) % 1440
        elif part == "second_half":
            protected_end = (base_start + half_minutes) % 1440
    if protected_start is not None:
        start = f"{protected_start//60:02d}:{protected_start%60:02d}"
    if protected_end is not None:
        end = f"{protected_end//60:02d}:{protected_end%60:02d}"
    approved_permissions = []
    for item in permission_requests_collection.find({"user_id": str(employee["_id"]), "permission_date": day.isoformat(), "status": "approved", "request_type": {"$exists": False}}):
        try:
            p_start, p_end = _mins(str(item.get("start_time"))), _mins(str(item.get("end_time")))
            if p_end <= p_start: p_end += 1440
            if p_start <= _mins(start) < p_end:
                start = f"{(p_end % 1440)//60:02d}:{(p_end % 60):02d}"
            if p_start < _mins(end) <= p_end:
                end = f"{(p_start % 1440)//60:02d}:{(p_start % 60):02d}"
            approved_permissions.append({"start_time": item.get("start_time"), "end_time": item.get("end_time"), "reason": item.get("reason")})
        except Exception:
            continue
    duration = _duration(start, end)
    return {"check_in": start, "check_out": end, "duration_minutes": duration,
            "duration_text": format_hours_minutes(duration), "effective_from": sch.get("effective_from"),
            "original_check_in": original_start, "original_check_out": original_end,
            "original_duration_minutes": original_duration,
            "approved_permissions": approved_permissions, "approved_leaves": leave_details,
            "half_day_schedule": bool(leave_details),
            "half_day_leave_part": next(
                (item["day_part"] for item in leave_details if item["day_part"] in {"first_half", "second_half"}),
                None,
            ),
            "minimum_check_in": (
                f"{protected_start//60:02d}:{protected_start%60:02d}"
                if protected_start is not None else None
            ),
            "maximum_check_out": (
                f"{protected_end//60:02d}:{protected_end%60:02d}"
                if protected_end is not None else None
            )}


def _payroll_locked(employee: dict, day: date) -> bool:
    employee_id = str(employee.get("employee_id") or "")
    row = payroll.find_one({"employee_id": employee_id, "period": day.strftime("%Y-%m")}, {"status": 1})
    return bool(row and str(row.get("status") or "").casefold() in {"approved", "processed", "paid"})


def _notify(recipient: dict, title: str, message: str, request_id: str, event_key: str | None = None):
    if not recipient:
        return
    # event_key separates repeated events of the same kind (e.g. a request
    # re-routed back to an earlier approver); without it a title is sent once.
    key = f"time_adjustment:{request_id}:{str(recipient.get('_id'))}:{title}" + (f":{event_key}" if event_key else "")
    if notifications.find_one({"notification_key": key}):
        return
    seq = sequences.find_one_and_update({"_id": "leave_notification"}, {"$inc": {"value": 1}}, upsert=True, return_document=ReturnDocument.AFTER)
    notifications.insert_one({"leave_notification_id": f"L{int(seq['value']):03d}", "notification_key": key,
        "recipient_user_id": str(recipient.get("_id")), "employee_name": recipient.get("name"),
        "employee_id": recipient.get("employee_id"), "related_user_id": str(recipient.get("_id")),
        "notification_type": "time_adjustment", "title": title, "message": message,
        "is_read": False, "is_starred": False, "is_deleted": False, "created_at": _now(),
        "expires_at": None, "read_at": None, "deleted_at": None})


def _cancellation_deadline(doc: dict) -> datetime | None:
    """One-hour cutoff before the approved preferred check-in, in company time."""
    try:
        day = date.fromisoformat(str(doc.get("attendance_date")))
        clock = str(doc.get("approved_check_in") or doc.get("requested_check_in") or "")
        hour, minute = map(int, clock.split(":")[:2])
        return datetime.combine(day, datetime_time(hour, minute), tzinfo=COMPANY_TZ) - timedelta(hours=1)
    except (TypeError, ValueError):
        return None


def _public(doc: dict) -> dict:
    if not doc: return {}
    def serialize(value):
        if isinstance(value, datetime):
            # PyMongo commonly returns BSON datetimes as naive UTC values.
            # Mark those explicitly as UTC so browser-side IST conversion is exact.
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.isoformat()
        if isinstance(value, ObjectId):
            return str(value)
        if isinstance(value, dict):
            return {str(k): serialize(v) for k, v in value.items() if k != "_id"}
        if isinstance(value, list):
            return [serialize(item) for item in value]
        return value
    result = serialize({k: v for k, v in doc.items() if k != "_id"})
    result["id"] = str(doc.get("_id"))
    deadline = _cancellation_deadline(doc)
    cancellation = doc.get("cancellation_request") or {}
    cancellation_status = str(cancellation.get("status") or "").casefold()
    result["cancellation_deadline_at"] = deadline.isoformat() if deadline else None
    result["cancellation_allowed"] = bool(
        doc.get("status") == "approved"
        and deadline is not None
        and _now() <= deadline
        and cancellation_status not in {"pending", "processing", "approved"}
    )
    return result


class CreateAdjustment(BaseModel):
    attendance_date: date
    requested_check_in: str
    requested_check_out: str
    shortage_time_treatment: Literal["compensate_remaining", "permission_time_due", "use_saved_time"] | None = None
    additional_time_treatment: Literal["compensatory_time", "overtime", "adjust_compensatory_due", "save_compensatory_time", "adjust_permission_time", "save_permission_credit"] | None = None
    additional_time_overflow_treatment: Literal["overtime", "save_compensatory_time", "save_permission_credit"] | None = None
    additional_time_reason: str | None = Field(default=None, max_length=1000)
    reason: str = Field(min_length=5, max_length=1000)


class Decision(BaseModel):
    action: Literal["approve", "reject"]
    # Retained for backwards-compatible request parsing. Approvers may not
    # modify the employee's preferred check-in/check-out times.
    check_in: str | None = None
    check_out: str | None = None
    rejection_reason: str | None = None


class CancellationRequestIn(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)


class CancellationDecisionIn(BaseModel):
    action: Literal["approve", "reject"]
    rejection_reason: str | None = Field(default=None, max_length=1000)


class CompensatorySettlement(BaseModel):
    attendance_date: date


def _validate_times(schedule: dict, check_in: str, check_out: str) -> dict:
    allocated = int(schedule["duration_minutes"])
    start, end = _mins(schedule["check_in"]), _mins(schedule["check_out"])
    requested_start = _mins(check_in)
    max_shift = int(allocated * 0.25)
    delta = requested_start - start
    earliest_check_in = max(
        start - max_shift,
        _mins(schedule["minimum_check_in"]) if schedule.get("minimum_check_in") else 0,
    )
    if delta < -max_shift or delta > max_shift or requested_start < earliest_check_in:
        lower = max((start - max_shift) % 1440, _mins(schedule["minimum_check_in"]) if schedule.get("minimum_check_in") else 0)
        upper = (start + max_shift) % 1440
        raise HTTPException(422, f"Check-in must be between {lower//60:02d}:{lower%60:02d} and {upper//60:02d}:{upper%60:02d} (25% rule and approved leave boundaries).")
    if _mins(check_out) <= _mins(check_in):
        raise HTTPException(422, "Preferred check-out time must be later than preferred check-in time on the same day.")
    if schedule.get("maximum_check_out") and _mins(check_out) > _mins(schedule["maximum_check_out"]):
        raise HTTPException(422, "Preferred check-out cannot extend into an approved leave half.")
    duration = _duration(check_in, check_out)
    # The employee may request a shorter day only when it retains at least
    # 75% of the effective scheduled working duration. Round up so a fractional
    # minute never weakens the minimum requirement.
    minimum_duration = math.ceil(allocated * 0.75)
    if duration < minimum_duration:
        raise HTTPException(422, f"Preferred total working duration must be at least 75% of the effective scheduled duration ({format_hours_minutes(minimum_duration)}).")
    difference = duration - allocated
    return {
        "requested_duration_minutes": duration,
        "duration_difference_minutes": difference,
        "shortage_minutes": max(0, -difference),
        "additional_minutes": max(0, difference),
        "minimum_required_duration_minutes": minimum_duration,
        "compensatory_time_due_minutes": max(0, -difference),
    }


def _permission_interval_minutes(permission: dict) -> int:
    try:
        start = _mins(str(permission.get("start_time") or ""))
        end = _mins(str(permission.get("end_time") or ""))
    except HTTPException:
        return 0
    return max(0, end - start)


def _permission_due_rows(employee_id: str) -> list[dict]:
    return list(ledger.find({
        "employee_user_id": employee_id,
        "transaction_type": "permission_time_due",
        "status": {"$in": ["to_be_adjusted", "partially_adjusted"]},
    }).sort("created_at", 1))


def _eligible_permission_rows(employee_id: str, before_date: str | None = None) -> list[dict]:
    query: dict[str, Any] = {
        "user_id": employee_id,
        "status": "approved",
        "$or": [{"request_type": {"$exists": False}}, {"request_type": None}],
        "cancellation.status": {"$ne": "approved"},
    }
    if before_date:
        query["permission_date"] = {"$lt": before_date}
    return list(permission_requests_collection.find(query).sort(
        [("permission_date", 1), ("created_at", 1)]
    ))


def _permission_time_available(employee_id: str, before_date: str | None = None) -> int:
    due = sum(
        max(0, int(row.get("remaining_minutes", row.get("duration_minutes", 0)) or 0))
        for row in _permission_due_rows(employee_id)
    )
    taken = sum(
        max(0, _permission_interval_minutes(row) - int(row.get("permission_time_adjusted_minutes") or 0))
        for row in _eligible_permission_rows(employee_id, before_date)
    )
    return due + taken


def _split_permission_adjustment(additional_minutes: int, available_minutes: int) -> tuple[int, int]:
    adjusted = min(max(0, int(additional_minutes)), max(0, int(available_minutes)))
    return adjusted, max(0, int(additional_minutes) - adjusted)


def _plan_permission_adjustment(
    additional_minutes: int,
    available_minutes: int,
    remainder_treatment: str | None,
    error_status: int = 422,
) -> tuple[int, int]:
    adjusted, remaining = _split_permission_adjustment(additional_minutes, available_minutes)
    if adjusted <= 0:
        raise HTTPException(error_status, "No eligible previously taken Permission time is available to adjust.")
    if remaining and remainder_treatment not in {"overtime", "save_permission_credit"}:
        raise HTTPException(error_status, "Choose OT or Compensatory Permission Credit for the remaining additional time.")
    if not remaining and remainder_treatment:
        raise HTTPException(error_status, "A remaining-time option is only valid when some additional time remains.")
    return adjusted, remaining


def _permission_time_summary(employee_id: str) -> dict[str, int]:
    permission_rows = _eligible_permission_rows(employee_id, company_today().isoformat())
    eligible_minutes = sum(_permission_interval_minutes(row) for row in permission_rows)
    adjusted_minutes = sum(min(
        _permission_interval_minutes(row),
        max(0, int(row.get("permission_time_adjusted_minutes") or 0)),
    ) for row in permission_rows)
    due_minutes = sum(
        max(0, int(row.get("remaining_minutes", row.get("duration_minutes", 0)) or 0))
        for row in _permission_due_rows(employee_id)
    )
    credit_rows = list(ledger.find({
        "employee_user_id": employee_id,
        "transaction_type": "permission_time_credit",
        "status": {"$in": ["available", "partially_used"]},
    }))
    credit_minutes = sum(max(0, int(row.get("remaining_minutes") or 0)) for row in credit_rows)
    pending_credit_rows = list(ledger.find({
        "employee_user_id": employee_id,
        "transaction_type": "permission_time_credit_pending",
        "status": {"$in": ["awaiting_work", "partially_worked"]},
    }))
    pending_credit_minutes = sum(
        max(0, int(row.get("remaining_minutes") or 0)) for row in pending_credit_rows
    )
    used_rows = list(ledger.find({
        "employee_user_id": employee_id,
        "transaction_type": "permission_time_credit_usage",
        "status": {"$ne": "cancelled"},
    }))
    used_minutes = sum(max(0, int(row.get("duration_minutes") or 0)) for row in used_rows)
    return {
        "eligible_permission_minutes": eligible_minutes,
        "adjusted_permission_minutes": adjusted_minutes,
        "outstanding_permission_minutes": max(0, eligible_minutes - adjusted_minutes),
        "permission_time_due_minutes": due_minutes,
        "permission_time_credit_minutes": credit_minutes,
        "permission_time_credit_pending_minutes": pending_credit_minutes,
        "permission_time_used_minutes": used_minutes,
    }


def _allocate_permission_time(employee_id: str, attendance_date: str, minutes: int) -> list[dict]:
    remaining = minutes
    allocations: list[dict] = []
    for due in _permission_due_rows(employee_id):
        if remaining <= 0:
            break
        before = max(0, int(due.get("remaining_minutes", due.get("duration_minutes", 0)) or 0))
        take = min(before, remaining)
        if not take:
            continue
        after = before - take
        changed = ledger.update_one(
            {"_id": due["_id"], "remaining_minutes": before},
            {"$set": {
                "remaining_minutes": after,
                "status": "settled" if after == 0 else "partially_adjusted",
                "last_adjusted_at": _now(),
            }},
        )
        if changed.modified_count != 1:
            _restore_permission_time_allocations(allocations)
            raise HTTPException(409, "Permission-time balances changed while this request was being approved. Refresh and retry.")
        requests.update_one({"request_id": due.get("request_id")}, {
            "$inc": {"permission_time_settled_minutes": take},
            "$set": {"permission_time_due_minutes": after,
                     "permission_time_due_status": "settled" if after == 0 else "partially_adjusted"},
        })
        allocations.append({
            "kind": "due", "ledger_id": str(due["_id"]),
            "request_id": str(due.get("request_id") or ""), "minutes": take,
        })
        remaining -= take

    for permission in _eligible_permission_rows(employee_id, attendance_date):
        if remaining <= 0:
            break
        total = _permission_interval_minutes(permission)
        already = max(0, int(permission.get("permission_time_adjusted_minutes") or 0))
        take = min(max(0, total - already), remaining)
        if not take:
            continue
        update_filter = {"_id": permission["_id"], "status": "approved"}
        if "permission_time_adjusted_minutes" in permission:
            update_filter["permission_time_adjusted_minutes"] = already
        else:
            update_filter["permission_time_adjusted_minutes"] = {"$exists": False}
        changed = permission_requests_collection.update_one(
            update_filter, {"$inc": {"permission_time_adjusted_minutes": take}},
        )
        if changed.modified_count != 1:
            _restore_permission_time_allocations(allocations)
            raise HTTPException(409, "Previously approved Permission time changed while this request was being approved. Refresh and retry.")
        allocations.append({
            "kind": "permission", "permission_request_id": str(permission["_id"]),
            "minutes": take,
        })
        remaining -= take

    if remaining:
        _restore_permission_time_allocations(allocations)
        raise HTTPException(409, "Eligible Permission time changed and no longer covers the additional duration. Submit a new request.")
    return allocations


def _restore_permission_time_allocations(allocations: list[dict]) -> None:
    for allocation in allocations:
        minutes = max(0, int(allocation.get("minutes") or 0))
        if not minutes:
            continue
        if allocation.get("kind") == "due":
            ledger_id = str(allocation.get("ledger_id") or "")
            due = ledger.find_one({"_id": ObjectId(ledger_id)}) if ObjectId.is_valid(ledger_id) else None
            if not due:
                raise HTTPException(409, "A permission-time balance record disappeared during reversal.")
            before = max(0, int(due.get("remaining_minutes", due.get("duration_minutes", 0)) or 0))
            after = before + minutes
            total = max(0, int(due.get("duration_minutes") or after))
            status_value = "to_be_adjusted" if after >= total else "partially_adjusted"
            ledger.update_one({"_id": due["_id"]}, {"$set": {
                "remaining_minutes": after, "status": status_value,
                "last_restored_at": _now(),
            }})
            prior_request_id = str(allocation.get("request_id") or "")
            if prior_request_id:
                prior = requests.find_one({"request_id": prior_request_id}) or {}
                settled = max(0, int(prior.get("permission_time_settled_minutes") or 0) - minutes)
                requests.update_one({"request_id": prior_request_id}, {"$set": {
                    "permission_time_due_minutes": after,
                    "permission_time_settled_minutes": settled,
                    "permission_time_due_status": status_value,
                }})
        elif allocation.get("kind") == "permission":
            permission_id = allocation.get("permission_request_id")
            changed = permission_requests_collection.update_one({
                "_id": ObjectId(permission_id) if ObjectId.is_valid(str(permission_id)) else permission_id,
                "permission_time_adjusted_minutes": {"$gte": minutes},
            }, {"$inc": {"permission_time_adjusted_minutes": -minutes}})
            if changed.modified_count != 1:
                raise HTTPException(409, "A previously adjusted Permission record changed during reversal.")


def consume_permission_credit(permission: dict, actor_id: str) -> int:
    if permission.get("request_type"):
        return 0
    request_id = str(permission.get("_id") or "")
    if not request_id:
        raise HTTPException(409, "The approved Permission request has no persistent identifier.")
    existing = ledger.find_one({
        "request_id": request_id, "transaction_type": "permission_time_credit_usage",
    })
    if existing:
        return int(existing.get("duration_minutes") or 0)
    needed = _permission_interval_minutes(permission)
    remaining = needed
    allocations: list[dict] = []
    credits = list(ledger.find({
        "employee_user_id": str(permission.get("user_id")),
        "transaction_type": "permission_time_credit",
        "status": {"$in": ["available", "partially_used"]},
        "remaining_minutes": {"$gt": 0},
    }).sort("created_at", 1))
    for credit in credits:
        if remaining <= 0:
            break
        before = max(0, int(credit.get("remaining_minutes") or 0))
        take = min(before, remaining)
        if not take:
            continue
        after = before - take
        changed = ledger.update_one({
            "_id": credit["_id"], "remaining_minutes": before,
        }, {"$set": {
            "remaining_minutes": after,
            "status": "used" if after == 0 else "partially_used",
            "last_used_at": _now(),
        }})
        if changed.modified_count != 1:
            continue
        allocations.append({
            "ledger_id": str(credit["_id"]), "minutes": take,
            "remaining_minutes_after": after,
            "status_before": credit.get("status", "available"),
        })
        remaining -= take
    used = needed - remaining
    if used:
        ledger.insert_one({
            "employee_user_id": str(permission.get("user_id")),
            "employee_id": permission.get("employee_id"),
            "attendance_date": permission.get("permission_date"),
            "request_id": request_id,
            "transaction_type": "permission_time_credit_usage",
            "duration_minutes": used, "allocations": allocations,
            "created_at": _now(), "created_by": actor_id, "status": "used",
        })
        permission_requests_collection.update_one({"_id": permission["_id"]}, {"$set": {
            "permission_time_credit_used_minutes": used,
            "permission_time_credit_allocations": allocations,
        }})
    return used


def validate_permission_credit_restoration(permission: dict) -> None:
    request_id = str(permission.get("_id") or "")
    usage = ledger.find_one({
        "request_id": request_id, "transaction_type": "permission_time_credit_usage",
        "status": {"$ne": "cancelled"},
    })
    if not usage:
        return
    for allocation in usage.get("allocations") or []:
        credit_id = str(allocation.get("ledger_id") or "")
        credit = ledger.find_one({"_id": ObjectId(credit_id)}) if ObjectId.is_valid(credit_id) else None
        if not credit:
            raise HTTPException(409, "A Permission credit record is unavailable; cancellation cannot be safely applied.")


def restore_permission_credit(permission: dict, actor_id: str) -> int:
    validate_permission_credit_restoration(permission)
    request_id = str(permission.get("_id") or "")
    usage = ledger.find_one({
        "request_id": request_id, "transaction_type": "permission_time_credit_usage",
        "status": {"$ne": "cancelled"},
    })
    if not usage:
        return 0
    reversal = ledger.find_one({
        "request_id": request_id, "transaction_type": "permission_time_credit_reversal",
    })
    if reversal:
        return 0
    credits = []
    for allocation in usage.get("allocations") or []:
        credit_id = str(allocation.get("ledger_id") or "")
        credit = ledger.find_one({"_id": ObjectId(credit_id)}) if ObjectId.is_valid(credit_id) else None
        if not credit:
            raise HTTPException(409, "A Permission credit record is unavailable; cancellation cannot be safely applied.")
        credits.append((credit, allocation))
    for credit, allocation in credits:
        ledger.update_one({"_id": credit["_id"]}, {
            "$inc": {"remaining_minutes": int(allocation.get("minutes") or 0)},
            "$set": {
                "status": allocation.get("status_before", "available"),
                "last_restored_at": _now(),
            },
        })
    ledger.update_one({"_id": usage["_id"]}, {"$set": {"status": "cancelled", "cancelled_at": _now()}})
    ledger.insert_one({
        "employee_user_id": str(permission.get("user_id")),
        "employee_id": permission.get("employee_id"),
        "attendance_date": permission.get("permission_date"),
        "request_id": request_id,
        "transaction_type": "permission_time_credit_reversal",
        "duration_minutes": int(usage.get("duration_minutes") or 0),
        "created_at": _now(), "created_by": actor_id, "status": "reversed",
    })
    return int(usage.get("duration_minutes") or 0)


@router.on_event("startup")
def ensure_time_adjustment_indexes():
    requests.create_index([("employee_user_id", 1), ("attendance_date", 1), ("status", 1)])
    requests.create_index([("assigned_manager_id", 1), ("status", 1), ("submitted_at", -1)])
    ledger.create_index([("request_id", 1), ("transaction_type", 1)], unique=True)
    claims.create_index([("employee_user_id", 1), ("attendance_date", 1)], unique=True)
    settlements.create_index([("employee_user_id", 1), ("attendance_date", 1)], unique=True)
    requests.create_index([
        ("cancellation_request.approver_id", 1),
        ("cancellation_request.status", 1),
        ("cancellation_request.submitted_at", -1),
    ])


@router.get("/schedule")
def get_schedule(attendance_date: date, authorization: str | None = Header(default=None)):
    employee = _current_user(authorization)
    today = company_today()
    if attendance_date < today or attendance_date > today + timedelta(days=7):
        raise HTTPException(422, "Select a date from today through the next 7 calendar days.")
    if _payroll_locked(employee, attendance_date): raise HTTPException(409, "Payroll-approved attendance is locked for this month.")
    sch = _schedule(employee, attendance_date)
    approved = requests.find_one({"employee_user_id": str(employee["_id"]), "attendance_date": attendance_date.isoformat(), "status": "approved"}, {"_id": 0})
    balance = balances.find_one({"employee_user_id": str(employee["_id"])}, {"balance_minutes": 1}) or {}
    due_rows = list(ledger.find({"employee_user_id": str(employee["_id"]), "transaction_type": "compensatory_time_due",
                                 "status": {"$in": ["to_be_worked", "partially_settled"]}}))
    due_minutes = sum(max(0, int(x.get("remaining_minutes", x.get("duration_minutes", 0)) or 0)) for x in due_rows)
    permission_balance = _permission_time_summary(str(employee["_id"]))
    return {"attendance_date": attendance_date.isoformat(), "schedule": sch, "approved_adjustment": approved,
            "compensatory_time_balance_minutes": int(balance.get("balance_minutes") or 0),
            "compensatory_time_due_minutes": due_minutes,
            "permission_adjustment_available_minutes": _permission_time_available(
                str(employee["_id"]), attendance_date.isoformat(),
            ),
            **permission_balance}


@router.post("", status_code=201)
def create_request(payload: CreateAdjustment, authorization: str | None = Header(default=None)):
    employee = _current_user(authorization)
    today = company_today()
    if payload.attendance_date < today or payload.attendance_date > today + timedelta(days=7):
        raise HTTPException(422, "Requests are allowed only from today through the next 7 calendar days.")
    if _payroll_locked(employee, payload.attendance_date): raise HTTPException(409, "Payroll-approved attendance is locked.")
    if requests.find_one({"employee_user_id": str(employee["_id"]), "attendance_date": payload.attendance_date.isoformat(), "status": "approved"}):
        raise HTTPException(409, "An approved time adjustment already exists for this date.")
    approvers = _time_adjustment_approvers(employee)
    manager = _user_by_id(approvers[0]["user_id"])
    if payload.attendance_date == today:
        now_minutes = _now().hour * 60 + _now().minute
        if _mins(payload.requested_check_in) <= now_minutes or _mins(payload.requested_check_out) <= now_minutes:
            raise HTTPException(422, "For today's attendance, preferred check-in and check-out times must both be in the future.")
    schedule = _schedule(employee, payload.attendance_date)
    calculation = _validate_times(schedule, payload.requested_check_in, payload.requested_check_out)
    if calculation["shortage_minutes"] and payload.shortage_time_treatment not in {"compensate_remaining", "permission_time_due", "use_saved_time"}:
        raise HTTPException(422, "Choose whether to record the shortfall as Permission time or use previously earned extra working time.")
    if not calculation["shortage_minutes"] and payload.shortage_time_treatment:
        raise HTTPException(422, "Shortage-time treatment is only applicable when preferred duration is shorter than scheduled duration.")
    if calculation["additional_minutes"] and not payload.additional_time_treatment:
        raise HTTPException(422, "Choose how the additional working time should be handled.")
    if not calculation["additional_minutes"] and payload.additional_time_treatment:
        raise HTTPException(422, "Additional-time treatment is only applicable when preferred duration exceeds scheduled duration.")
    if payload.additional_time_treatment not in {"adjust_compensatory_due", "adjust_permission_time"} and payload.additional_time_overflow_treatment:
        raise HTTPException(422, "A remaining-time treatment is only applicable when adjusting against a prior balance.")
    if calculation["additional_minutes"] and len((payload.additional_time_reason or payload.reason).strip()) < 5:
        raise HTTPException(422, "Enter why the additional working time is required.")
    if requests.find_one({"employee_user_id": str(employee["_id"]), "attendance_date": payload.attendance_date.isoformat(), "status": "pending"}):
        raise HTTPException(409, "A pending time adjustment request already exists for this date.")
    request_id = str(uuid4())
    balance_doc = balances.find_one({"employee_user_id": str(employee["_id"])}) or {}
    saved_balance = max(0, int(balance_doc.get("balance_minutes") or 0))
    due_rows = list(ledger.find({"employee_user_id": str(employee["_id"]), "transaction_type": "compensatory_time_due",
                                 "status": {"$in": ["to_be_worked", "partially_settled"]}}))
    due_balance = sum(max(0, int(x.get("remaining_minutes", x.get("duration_minutes", 0)) or 0)) for x in due_rows)
    permission_available = _permission_time_available(
        str(employee["_id"]), payload.attendance_date.isoformat(),
    )
    planned_permission_adjustment = 0
    planned_permission_remainder = 0
    if calculation["additional_minutes"] and payload.additional_time_treatment == "adjust_permission_time":
        planned_permission_adjustment, planned_permission_remainder = _plan_permission_adjustment(
            calculation["additional_minutes"], permission_available,
            payload.additional_time_overflow_treatment,
        )
    elif payload.additional_time_treatment != "adjust_permission_time" and payload.additional_time_overflow_treatment == "save_permission_credit":
        raise HTTPException(422, "Compensatory Permission Credit can only handle additional time remaining after a Permission adjustment.")
    if calculation["additional_minutes"] and payload.additional_time_treatment == "adjust_compensatory_due" and calculation["additional_minutes"] > due_balance and payload.additional_time_overflow_treatment not in {"overtime", "save_compensatory_time"}:
        raise HTTPException(422, "Choose how the additional time remaining after compensatory-time adjustment should be handled.")
    planned_saved_deduction = min(saved_balance, calculation["shortage_minutes"]) if payload.shortage_time_treatment == "use_saved_time" else 0
    planned_shortage_due = calculation["shortage_minutes"] - planned_saved_deduction
    planned_due_adjustment = min(due_balance, calculation["additional_minutes"]) if payload.additional_time_treatment == "adjust_compensatory_due" else 0
    planned_extra_remainder = calculation["additional_minutes"] - planned_due_adjustment
    if payload.additional_time_treatment == "adjust_permission_time":
        planned_extra_remainder = planned_permission_remainder
    doc = {"request_id": request_id, "employee_user_id": str(employee["_id"]), "employee_id": employee.get("employee_id"),
        "employee_name": employee.get("name"), "department": employee.get("department") or (details_collection.find_one({"user_id": str(employee["_id"])}) or {}).get("department"),
        "attendance_date": payload.attendance_date.isoformat(), "original_schedule": schedule,
        "requested_check_in": payload.requested_check_in, "requested_check_out": payload.requested_check_out,
        **calculation, "shortage_time_treatment": payload.shortage_time_treatment,
        "additional_time_treatment": payload.additional_time_treatment,
        "additional_time_overflow_treatment": payload.additional_time_overflow_treatment,
        "available_saved_compensatory_minutes_at_request": saved_balance,
        "available_compensatory_due_minutes_at_request": due_balance,
        "available_permission_time_minutes_at_request": permission_available,
        "planned_saved_time_deduction_minutes": planned_saved_deduction,
        "planned_compensatory_due_minutes": planned_shortage_due if payload.shortage_time_treatment == "compensate_remaining" else 0,
        "planned_permission_time_due_minutes": planned_shortage_due if payload.shortage_time_treatment != "compensate_remaining" else 0,
        "planned_due_adjustment_minutes": planned_due_adjustment,
        "planned_permission_time_adjustment_minutes": planned_permission_adjustment if payload.additional_time_treatment == "adjust_permission_time" else 0,
        "planned_additional_remainder_minutes": planned_extra_remainder,
        "additional_time_reason": (payload.additional_time_reason or payload.reason).strip() if calculation["additional_minutes"] else None,
        "reason": payload.reason.strip(),
        "assigned_manager_id": approvers[0]["user_id"], "current_approver_id": approvers[0]["user_id"], "approval_chain": approvers, "approval_history": [], "approval_stage_index": 0, "status": "pending", "submitted_at": _now(),
        "created_by": str(employee["_id"])}
    try:
        claims.insert_one({"employee_user_id": str(employee["_id"]), "attendance_date": payload.attendance_date.isoformat(), "request_id": request_id, "created_at": _now()})
        requests.insert_one(doc)
    except DuplicateKeyError:
        claims.delete_one({"request_id": request_id})
        raise HTTPException(409, "A pending time adjustment request already exists for this date.")
    _notify(manager, "Employee Check-In / Check-Out Time Adjustment Request",
        f"{employee.get('name')} submitted a time adjustment request for {payload.attendance_date.isoformat()}.\n\nAllocated: {schedule['check_in']}–{schedule['check_out']} ({schedule['duration_text']})\nRequested: {payload.requested_check_in}–{payload.requested_check_out}\nDifference: {calculation['duration_difference_minutes']} minutes\nTreatment: {payload.additional_time_treatment or payload.shortage_time_treatment or '—'}\nSaved time deduction planned: {planned_saved_deduction} minutes\nCompensatory time due planned: {planned_shortage_due} minutes\nAdjustment against prior compensatory due: {planned_due_adjustment} minutes\nAdditional time remaining: {planned_extra_remainder} minutes\nReason: {payload.additional_time_reason or payload.reason.strip()}",
        request_id)
    return _public(doc)


@router.get("/my")
def my_requests(authorization: str | None = Header(default=None)):
    employee = _current_user(authorization)
    return [_public(x) for x in requests.find({"employee_user_id": str(employee["_id"])}).sort("submitted_at", -1).limit(100)]


@router.get("/transactions")
def my_compensatory_transactions(authorization: str | None = Header(default=None)):
    employee = _current_user(authorization)
    rows = list(ledger.find({"employee_user_id": str(employee["_id"])}).sort("created_at", -1).limit(200))
    output = []
    for row in rows:
        row.pop("_id", None)
        if isinstance(row.get("created_at"), datetime): row["created_at"] = row["created_at"].isoformat()
        output.append(row)
    return output


@router.post("/settle")
def settle_compensatory_time(payload: CompensatorySettlement, authorization: str | None = Header(default=None)):
    """Apply verified extra attendance on a selected past date to outstanding compensatory time due."""
    employee = _current_user(authorization)
    work_day = payload.attendance_date
    today = company_today()
    if work_day >= today or work_day < today - timedelta(days=90):
        raise HTTPException(422, "Choose a completed attendance date within the previous 90 days.")
    if _payroll_locked(employee, work_day):
        raise HTTPException(409, "Payroll-approved attendance is locked for this month.")
    comp_request = requests.find_one({
        "employee_user_id": str(employee["_id"]), "attendance_date": work_day.isoformat(),
        "status": "approved",
        "$or": [
            {"compensatory_time_pending_minutes": {"$gt": 0}},
            {"permission_time_credit_pending_minutes": {"$gt": 0}},
        ],
    })
    if not comp_request:
        raise HTTPException(409, "Choose a completed date with an approved additional-work adjustment awaiting attendance verification.")
    from app.attendance import _calculate_daily_attendance, _schedule_fields_for_date
    actual = _calculate_daily_attendance(str(employee["_id"]), work_day, employee)
    if actual.get("attendance_state") != "Completed" or not actual.get("last_check_out"):
        raise HTTPException(409, "The selected date must have completed attendance with a recorded check-out.")
    schedule = _schedule_fields_for_date(str(employee["_id"]), work_day)
    scheduled_minutes = int(
        schedule.get("original_scheduled_work_duration")
        or schedule.get("scheduled_work_duration") or 0
    )
    actual_minutes = int(actual.get("working_minutes") or 0)
    if scheduled_minutes <= 0:
        raise HTTPException(422, "No effective working schedule is configured for the selected date.")
    permission_credit_pending = int(comp_request.get("permission_time_credit_pending_minutes") or 0) > 0
    pending_minutes = int(
        comp_request.get("permission_time_credit_pending_minutes")
        if permission_credit_pending
        else comp_request.get("compensatory_time_pending_minutes")
        or 0
    )
    extra_minutes = min(max(0, actual_minutes - scheduled_minutes), pending_minutes)
    if extra_minutes <= 0:
        raise HTTPException(422, "The selected date does not contain verified extra working time against the approved schedule.")
    if settlements.find_one({"employee_user_id": str(employee["_id"]), "attendance_date": work_day.isoformat()}):
        raise HTTPException(409, "Extra working time from this date has already been applied.")
    due_rows = list(ledger.find({
        "employee_user_id": str(employee["_id"]),
        "transaction_type": "compensatory_time_due",
        "status": {"$in": ["to_be_worked", "partially_settled"]},
    }).sort("created_at", 1)) if not permission_credit_pending else []
    due_rows = [row for row in due_rows if int(row.get("remaining_minutes", row.get("duration_minutes", 0)) or 0) > 0]
    outstanding = sum(int(row.get("remaining_minutes", row.get("duration_minutes", 0)) or 0) for row in due_rows)
    applied_to_due = min(extra_minutes, outstanding)
    earned_credit = extra_minutes - applied_to_due
    earned_permission_credit = extra_minutes if permission_credit_pending else 0
    settlement_id = str(uuid4())
    try:
        settlements.insert_one({
            "settlement_id": settlement_id, "employee_user_id": str(employee["_id"]),
            "employee_id": employee.get("employee_id"), "attendance_date": work_day.isoformat(),
            "actual_working_minutes": actual_minutes, "scheduled_working_minutes": scheduled_minutes,
            "extra_working_minutes": extra_minutes, "applied_minutes": applied_to_due,
            "earned_balance_minutes": earned_credit,
            "earned_permission_credit_minutes": earned_permission_credit, "created_at": _now(),
        })
    except DuplicateKeyError:
        raise HTTPException(409, "Extra working time from this date has already been applied.")
    remaining_to_apply = applied_to_due
    for due in due_rows:
        if remaining_to_apply <= 0:
            break
        before = int(due.get("remaining_minutes", due.get("duration_minutes", 0)) or 0)
        take = min(before, remaining_to_apply)
        after = before - take
        ledger.update_one({"_id": due["_id"]}, {"$set": {
            "remaining_minutes": after, "status": "settled" if after == 0 else "partially_settled",
            "last_settled_at": _now(), "last_settlement_id": settlement_id,
        }})
        requests.update_one({"request_id": due.get("request_id")}, {
            "$inc": {"compensatory_time_settled_minutes": take},
            "$set": {"compensatory_time_due_minutes": after,
                     "compensatory_time_due_status": "settled" if after == 0 else "partially_settled"},
        })
        remaining_to_apply -= take
    if earned_credit:
        balance = balances.find_one_and_update(
            {"employee_user_id": str(employee["_id"])},
            {"$inc": {"balance_minutes": earned_credit}, "$set": {"updated_at": _now()}},
            upsert=True, return_document=ReturnDocument.BEFORE,
        ) or {"balance_minutes": 0}
        previous_balance = int(balance.get("balance_minutes") or 0)
        ledger.insert_one({
            "employee_user_id": str(employee["_id"]), "employee_id": employee.get("employee_id"),
            "attendance_date": work_day.isoformat(), "request_id": settlement_id,
            "transaction_type": "addition", "duration_minutes": earned_credit,
            "previous_balance_minutes": previous_balance, "updated_balance_minutes": previous_balance + earned_credit,
            "approval_reference": comp_request.get("request_id"), "created_at": _now(), "created_by": str(employee["_id"]),
        })
    if earned_permission_credit:
        prior_permission_credit = sum(
            max(0, int(row.get("remaining_minutes") or 0))
            for row in ledger.find({
                "employee_user_id": str(employee["_id"]),
                "transaction_type": "permission_time_credit",
                "status": {"$in": ["available", "partially_used"]},
            })
        )
        ledger.insert_one({
            "employee_user_id": str(employee["_id"]), "employee_id": employee.get("employee_id"),
            "attendance_date": work_day.isoformat(), "request_id": comp_request["request_id"],
            "transaction_type": "permission_time_credit", "duration_minutes": earned_permission_credit,
            "remaining_minutes": earned_permission_credit, "status": "available",
            "previous_balance_minutes": prior_permission_credit,
            "updated_balance_minutes": prior_permission_credit + earned_permission_credit,
            "approval_reference": comp_request.get("request_id"), "created_at": _now(),
            "created_by": str(employee["_id"]),
        })
    pending_unworked = max(0, pending_minutes - extra_minutes)
    pending_status = "settled" if pending_unworked == 0 else "partially_worked"
    if permission_credit_pending:
        requests.update_one({"request_id": comp_request["request_id"]}, {"$set": {
            "permission_time_credit_pending_minutes": 0,
            "permission_time_credit_pending_status": pending_status,
            "permission_time_credit_unworked_minutes": pending_unworked,
            "permission_time_credit_minutes": earned_permission_credit,
            "permission_time_credit_status": "available" if earned_permission_credit else "not_earned",
        }})
    else:
        requests.update_one({"request_id": comp_request["request_id"]}, {"$set": {
            "compensatory_time_pending_minutes": 0,
            "compensatory_time_pending_status": pending_status,
            "compensatory_time_unworked_minutes": pending_unworked,
            "compensatory_time_earned_minutes": int(comp_request.get("compensatory_time_earned_minutes") or 0) + earned_credit,
            "compensatory_time_settled_minutes": int(comp_request.get("compensatory_time_settled_minutes") or 0) + applied_to_due,
        }})
    pending_transaction_type = (
        "permission_time_credit_pending" if permission_credit_pending
        else "compensatory_time_pending"
    )
    ledger.update_one({"request_id": comp_request["request_id"], "transaction_type": pending_transaction_type}, {
        "$set": {"remaining_minutes": 0,
                 "status": pending_status,
                 "unworked_minutes": pending_unworked,
                 "last_settled_at": _now(), "last_settlement_id": settlement_id},
    })
    ledger.insert_one({
        "employee_user_id": str(employee["_id"]), "employee_id": employee.get("employee_id"),
        "attendance_date": work_day.isoformat(), "request_id": settlement_id,
        "transaction_type": "compensatory_time_settlement", "duration_minutes": applied_to_due,
        "previous_balance_minutes": outstanding, "updated_balance_minutes": outstanding - applied_to_due,
        "created_at": _now(), "status": "settled",
    })
    return {"settlement_id": settlement_id, "attendance_date": work_day.isoformat(),
            "extra_working_minutes": extra_minutes, "applied_minutes": applied_to_due,
            "earned_balance_minutes": earned_credit,
            "earned_permission_credit_minutes": earned_permission_credit,
            "remaining_compensatory_time_due_minutes": outstanding - applied_to_due,
            "remaining_pending_compensatory_minutes": 0,
            "unworked_compensatory_minutes": pending_unworked}

@router.get("/settlements")
def list_compensatory_settlements(authorization: str | None = Header(default=None)):
    employee = _current_user(authorization)
    rows = list(settlements.find({"employee_user_id": str(employee["_id"])}).sort("created_at", -1).limit(100))
    for row in rows:
        row.pop("_id", None)
        if isinstance(row.get("created_at"), datetime):
            row["created_at"] = row["created_at"].isoformat()
    return rows


@router.get("/inbox")
def manager_inbox(
    request_status: str = Query(default="pending", alias="status"),
    employee: str | None = Query(default=None, max_length=100),
    attendance_date: date | None = Query(default=None),
    department: str | None = Query(default=None, max_length=100),
    authorization: str | None = Header(default=None),
):
    manager = _current_user(authorization)
    manager_id = str(manager["_id"])
    if request_status not in {"pending", "approved", "rejected", "all"}:
        raise HTTPException(400, "Invalid time adjustment status filter.")
    if request_status == "pending":
        query: dict[str, Any] = {"status": "pending", "$or": [{"current_approver_id": manager_id}, {"current_approver_id": {"$exists": False}, "assigned_manager_id": manager_id}]}
    else:
        query = {"$or": [{"approval_chain.user_id": manager_id}, {"approval_history.approver_id": manager_id}, {"assigned_manager_id": manager_id}, {"decided_by": manager_id}]}
        if request_status != "all":
            query["status"] = request_status
    if employee and employee.strip():
        pattern = re.escape(employee.strip())
        query["$and"] = [{"$or": [
            {"employee_name": {"$regex": pattern, "$options": "i"}},
            {"employee_id": {"$regex": pattern, "$options": "i"}},
        ]}]
    if attendance_date:
        query["attendance_date"] = attendance_date.isoformat()
    if department and department.strip():
        query["department"] = {"$regex": f"^{re.escape(department.strip())}$", "$options": "i"}
    return [_public(x) for x in requests.find(query).sort("submitted_at", -1).limit(300)]


@router.post("/bulk-decision")
def bulk_decide(payload: BulkDecisionPayload, authorization: str | None = Header(default=None)):
    """Approve or reject several pending time adjustment requests; each runs the normal checks."""
    actor = _current_user(authorization)
    decision = Decision(action=payload.action, rejection_reason=payload.remarks if payload.action == "reject" else None)
    return run_bulk("time_adjustment", actor, payload, lambda request_id: decide(request_id, decision, authorization))


@router.post("/{request_id}/decision")
def decide(request_id: str, payload: Decision, authorization: str | None = Header(default=None)):
    manager = _current_user(authorization)
    manager_id = str(manager["_id"])
    doc = requests.find_one({"request_id": request_id})
    if not doc: raise HTTPException(404, "Time adjustment request not found.")
    employee = users.find_one({"_id": ObjectId(doc["employee_user_id"]) if ObjectId.is_valid(doc["employee_user_id"]) else doc["employee_user_id"], "is_active": True})
    if not employee: raise HTTPException(404, "Employee is unavailable.")
    if doc.get("routing_problem") and not doc.get("current_approver_id"):
        # Unassigned by re-routing: no stored manager may decide it meanwhile.
        raise HTTPException(409, f"This time adjustment has no valid approver yet: {doc['routing_problem']} HR Admin must correct the approver assignment.")
    current_approver = str(doc.get("current_approver_id") or doc.get("assigned_manager_id") or "")
    if current_approver != manager_id:
        raise HTTPException(403, "Only the currently assigned approver in this request's approval chain can decide it.")
    if doc.get("status") != "pending": raise HTTPException(409, "This request has already been processed.")
    day = date.fromisoformat(doc["attendance_date"])
    if _payroll_locked(employee, day): raise HTTPException(409, "Payroll-approved attendance is locked.")
    if payload.action == "reject":
        reason = (payload.rejection_reason or "").strip()
        if len(reason) < 3: raise HTTPException(422, "A rejection reason is required.")
        history = list(doc.get("approval_history") or [])
        history.append({"approver_id": manager_id, "approver_name": manager.get("name"), "stage": (doc.get("approval_chain") or [{}])[int(doc.get("approval_stage_index") or 0)].get("stage", "approver"), "decision": "rejected", "remarks": reason, "decided_at": _now()})
        updated = requests.find_one_and_update({"request_id": request_id, "status": "pending", "current_approver_id": current_approver},
            {"$set": {"status": "rejected", "rejection_reason": reason, "decided_at": _now(), "decided_by": manager_id, "approval_history": history, "current_approver_id": None}}, return_document=ReturnDocument.AFTER)
        claims.delete_one({"request_id": request_id})
        _notify(employee, "Check-In / Check-Out Time Adjustment Rejected", f"Your request for {doc['attendance_date']} was rejected by {manager.get('name')}.\nReason: {reason}", request_id)
        return _public(updated)
    chain = list(doc.get("approval_chain") or [])
    stage_index = int(doc.get("approval_stage_index") or 0)
    history = list(doc.get("approval_history") or [])
    stage = chain[stage_index] if stage_index < len(chain) else {"stage": "reporting_manager"}
    history.append({"approver_id": manager_id, "approver_name": manager.get("name"), "stage": stage.get("stage"), "decision": "approved", "remarks": None, "decided_at": _now()})
    if chain and stage_index + 1 < len(chain):
        next_approver = chain[stage_index + 1]
        moved = requests.find_one_and_update(
            {"request_id": request_id, "status": "pending", "current_approver_id": manager_id},
            {"$set": {"current_approver_id": next_approver["user_id"], "assigned_manager_id": next_approver["user_id"],
                      "approval_stage_index": stage_index + 1, "approval_history": history}},
            return_document=ReturnDocument.AFTER,
        )
        if not moved:
            raise HTTPException(409, "The request has already changed. Refresh and try again.")
        next_user = _user_by_id(next_approver["user_id"])
        if next_user:
            _notify(next_user, "Time Adjustment Approval Required",
                    f"{doc.get('employee_name')}’s time adjustment request for {doc['attendance_date']} has been approved by the Reporting Manager and is awaiting your {next_approver.get('label') or 'final approver'} decision.\n\nAllocated: {doc.get('original_schedule', {}).get('check_in')}–{doc.get('original_schedule', {}).get('check_out')}\nRequested: {doc.get('requested_check_in')}–{doc.get('requested_check_out')}\nRequested duration: {format_hours_minutes(int(doc.get('requested_duration_minutes') or 0))}\nDifference: {int(doc.get('duration_difference_minutes') or 0)} minutes\nTreatment: {doc.get('additional_time_treatment') or 'Compensatory time to be worked'}\nReason: {doc.get('additional_time_reason') or doc.get('reason') or '—'}", request_id)
        return _public(moved)

    # The final stage is the assigned Line Manager, else the HOD, else the HR
    # Admin fallback. Never finalize an incomplete chain.
    # A one-step chain is complete when the Reporting Manager is also the only
    # authority (e.g. they are the HOD and there is no Line Manager); confirm
    # that against the current hierarchy before treating it as final.
    sole_approver = bool(
        len(chain) == 1 and stage_index == 0 and stage.get("stage") == "reporting_manager"
        and [item["user_id"] for item in _sole_approver_chain(employee)] == [manager_id]
    )
    if not sole_approver and (not chain or stage.get("stage") not in {"line_manager", "hod", "hr_admin"} or stage_index != len(chain) - 1):
        raise HTTPException(409, "The assigned Line Manager, HOD or HR Admin fallback must provide the final approval for this request.")
    schedule = _schedule(employee, day)
    if not _schedule_snapshot_matches(schedule, doc["original_schedule"]):
        raise HTTPException(
            409,
            "The applicable working schedule or approved leave changed after submission. Refresh and submit a new request.",
        )
    if (payload.check_in and payload.check_in != doc.get("requested_check_in")) or (
        payload.check_out and payload.check_out != doc.get("requested_check_out")
    ):
        raise HTTPException(422, "Approvers can view the employee's preferred times but cannot edit them.")
    check_in = doc["requested_check_in"]
    check_out = doc["requested_check_out"]
    calc = _validate_times(schedule, check_in, check_out)
    if calc["additional_minutes"] and not doc.get("additional_time_treatment"):
        raise HTTPException(422, "The approved duration adds time but no additional-time treatment was selected.")
    if calc["additional_minutes"] and doc.get("additional_time_treatment") == "adjust_compensatory_due":
        current_due_rows = list(ledger.find({"employee_user_id": doc["employee_user_id"],
            "transaction_type": "compensatory_time_due", "status": {"$in": ["to_be_worked", "partially_settled"]}}))
        current_due = sum(max(0, int(x.get("remaining_minutes", x.get("duration_minutes", 0)) or 0)) for x in current_due_rows)
        if current_due < calc["additional_minutes"] and doc.get("additional_time_overflow_treatment") not in {"overtime", "save_compensatory_time"}:
            raise HTTPException(409, "Previously taken compensatory time changed and is no longer sufficient. Please submit a new request with a remaining-time option.")
    if calc["additional_minutes"] and doc.get("additional_time_treatment") == "adjust_permission_time":
        available_permission_time = _permission_time_available(doc["employee_user_id"], doc["attendance_date"])
        preflight_remainder_treatment = (
            doc.get("additional_time_overflow_treatment")
            if available_permission_time < calc["additional_minutes"] else None
        )
        _plan_permission_adjustment(
            calc["additional_minutes"], available_permission_time,
            preflight_remainder_treatment, error_status=409,
        )
    # The current_approver_id atomic filter below is the authoritative stage check;
    # the final approver is the Line Manager, not necessarily the employee's manager.
    updated = requests.find_one_and_update({"request_id": request_id, "status": "pending", "current_approver_id": current_approver},
        {"$set": {"status": "processing", "approval_history": history, "approved_check_in": check_in, "approved_check_out": check_out,
          "approved_duration_minutes": calc["requested_duration_minutes"], "duration_difference_minutes": calc["duration_difference_minutes"],
          "shortage_minutes": calc["shortage_minutes"], "additional_minutes": calc["additional_minutes"],
          "decided_at": _now(), "decided_by": manager_id, "decided_by_name": manager.get("name")}}, return_document=ReturnDocument.AFTER)
    if not updated: raise HTTPException(409, "This request has already been processed.")
    # All balance mutations happen only after final Line Manager approval.
    # The conditional balance update prevents concurrent requests from overdrawing saved time.
    shortage_treatment = doc.get("shortage_time_treatment") or "use_saved_time"  # legacy requests retain prior behaviour
    deduction = 0
    if calc["shortage_minutes"] and shortage_treatment == "use_saved_time":
        balance = balances.find_one({"employee_user_id": doc["employee_user_id"]}) or {"balance_minutes": 0}
        available = max(0, int(balance.get("balance_minutes") or 0))
        deduction = min(available, calc["shortage_minutes"])
        if deduction:
            changed = balances.find_one_and_update(
                {"employee_user_id": doc["employee_user_id"], "balance_minutes": {"$gte": deduction}},
                {"$inc": {"balance_minutes": -deduction}, "$set": {"updated_at": _now()}},
                return_document=ReturnDocument.BEFORE,
            )
            if not changed:
                requests.update_one({"request_id": request_id, "status": "processing"},
                    {"$set": {"status": "pending", "approval_history": doc.get("approval_history") or []},
                     "$unset": {"approved_check_in": "", "approved_check_out": "", "decided_at": "", "decided_by": "", "decided_by_name": ""}})
                raise HTTPException(409, "Saved compensatory balance changed during approval. Refresh and review the request.")
            previous = int(changed.get("balance_minutes") or 0)
            ledger.insert_one({"employee_user_id": doc["employee_user_id"], "employee_id": doc.get("employee_id"),
                "attendance_date": doc["attendance_date"], "request_id": request_id, "transaction_type": "deduction",
                "duration_minutes": deduction, "previous_balance_minutes": previous, "updated_balance_minutes": previous-deduction,
                "approval_reference": request_id, "created_at": _now(), "created_by": manager_id})
    remaining_due = max(0, calc["shortage_minutes"] - deduction)
    shortage_treatment = doc.get("shortage_time_treatment") or "use_saved_time"
    permission_due = remaining_due if shortage_treatment != "compensate_remaining" else 0
    compensatory_due = remaining_due if shortage_treatment == "compensate_remaining" else 0
    requests.update_one({"request_id": request_id}, {"$set": {
        "compensatory_time_deducted_minutes": deduction,
        "remaining_shortage_minutes": remaining_due,
        "compensatory_time_due_minutes": compensatory_due,
        "compensatory_time_due_status": "to_be_worked" if compensatory_due else "settled",
        "permission_time_due_minutes": permission_due,
        "permission_time_due_status": "to_be_adjusted" if permission_due else "settled",
    }})
    if compensatory_due:
        current_balance = int((balances.find_one({"employee_user_id": doc["employee_user_id"]}) or {}).get("balance_minutes") or 0)
        ledger.insert_one({"employee_user_id": doc["employee_user_id"], "employee_id": doc.get("employee_id"),
            "attendance_date": doc["attendance_date"], "request_id": request_id,
            "transaction_type": "compensatory_time_due", "duration_minutes": compensatory_due,
            "remaining_minutes": compensatory_due, "previous_balance_minutes": current_balance,
            "updated_balance_minutes": current_balance, "approval_reference": request_id,
            "created_at": _now(), "created_by": manager_id, "status": "to_be_worked"})
    if permission_due:
        ledger.insert_one({"employee_user_id": doc["employee_user_id"], "employee_id": doc.get("employee_id"),
            "attendance_date": doc["attendance_date"], "request_id": request_id,
            "transaction_type": "permission_time_due", "duration_minutes": permission_due,
            "remaining_minutes": permission_due, "approval_reference": request_id,
            "created_at": _now(), "created_by": manager_id, "status": "to_be_adjusted"})
    # For an overlong preferred day, apply the selected amount against older compensatory time due first.
    due_adjusted = 0
    permission_adjusted = 0
    due_adjustment_allocations: list[dict[str, Any]] = []
    if calc["additional_minutes"] and doc.get("additional_time_treatment") == "adjust_compensatory_due":
        due_rows = list(ledger.find({"employee_user_id": doc["employee_user_id"],
            "transaction_type": "compensatory_time_due", "status": {"$in": ["to_be_worked", "partially_settled"]}}).sort("created_at", 1))
        remaining_extra = calc["additional_minutes"]
        for due in due_rows:
            if remaining_extra <= 0:
                break
            before = max(0, int(due.get("remaining_minutes", due.get("duration_minutes", 0)) or 0))
            if before <= 0:
                continue
            take = min(before, remaining_extra)
            after = before - take
            ledger.update_one({"_id": due["_id"]}, {"$set": {
                "remaining_minutes": after, "status": "settled" if after == 0 else "partially_settled",
                "last_settled_at": _now(), "last_settlement_request_id": request_id}})
            requests.update_one({"request_id": due.get("request_id")}, {
                "$inc": {"compensatory_time_settled_minutes": take},
                "$set": {"compensatory_time_due_minutes": after,
                         "compensatory_time_due_status": "settled" if after == 0 else "partially_settled"}})
            due_adjusted += take
            due_adjustment_allocations.append({
                "ledger_id": str(due["_id"]),
                "request_id": str(due.get("request_id") or ""),
                "minutes": take,
            })
            remaining_extra -= take
        ledger.insert_one({"employee_user_id": doc["employee_user_id"], "employee_id": doc.get("employee_id"),
            "attendance_date": doc["attendance_date"], "request_id": request_id,
            "transaction_type": "compensatory_time_settlement", "duration_minutes": due_adjusted,
            "previous_balance_minutes": due_adjusted, "updated_balance_minutes": 0,
            "approval_reference": request_id, "created_at": _now(), "created_by": manager_id,
            "status": "settled"})
    elif calc["additional_minutes"] and doc.get("additional_time_treatment") == "adjust_permission_time":
        available_permission_time = _permission_time_available(doc["employee_user_id"], doc["attendance_date"])
        current_remainder_treatment = (
            doc.get("additional_time_overflow_treatment")
            if available_permission_time < calc["additional_minutes"] else None
        )
        try:
            permission_adjusted, permission_remainder = _plan_permission_adjustment(
                calc["additional_minutes"], available_permission_time,
                current_remainder_treatment, error_status=409,
            )
        except HTTPException:
            requests.update_one(
                {"request_id": request_id, "status": "processing"},
                {"$set": {"status": "pending", "approval_history": doc.get("approval_history") or []},
                 "$unset": {"approved_check_in": "", "approved_check_out": "", "decided_at": "", "decided_by": "", "decided_by_name": ""}},
            )
            raise
        try:
            allocations = _allocate_permission_time(
                doc["employee_user_id"], doc["attendance_date"], permission_adjusted,
            )
        except HTTPException:
            requests.update_one(
                {"request_id": request_id, "status": "processing"},
                {"$set": {"status": "pending", "approval_history": doc.get("approval_history") or []},
                 "$unset": {"approved_check_in": "", "approved_check_out": "", "decided_at": "", "decided_by": "", "decided_by_name": ""}},
            )
            raise
        ledger.insert_one({
            "employee_user_id": doc["employee_user_id"], "employee_id": doc.get("employee_id"),
            "attendance_date": doc["attendance_date"], "request_id": request_id,
            "transaction_type": "permission_time_settlement",
            "duration_minutes": permission_adjusted, "allocations": allocations,
            "approval_reference": request_id, "created_at": _now(),
            "created_by": manager_id, "status": "settled",
        })
        remaining_extra = calc["additional_minutes"] - permission_adjusted
    else:
        remaining_extra = calc["additional_minutes"]
    requests.update_one({"request_id": request_id}, {"$set": {
        "compensatory_time_due_adjusted_minutes": due_adjusted,
        "due_adjustment_allocations": due_adjustment_allocations,
        "permission_time_adjusted_minutes": permission_adjusted,
        "additional_time_remaining_minutes": remaining_extra,
    }})
    extra_treatment = doc.get("additional_time_treatment")
    overflow_treatment = doc.get("additional_time_overflow_treatment")
    credit_comp = remaining_extra if extra_treatment in {"compensatory_time", "save_compensatory_time"} or (extra_treatment == "adjust_compensatory_due" and overflow_treatment == "save_compensatory_time") else 0
    credit_ot = remaining_extra if (
        extra_treatment == "overtime"
        or (extra_treatment == "adjust_compensatory_due" and overflow_treatment == "overtime")
        or (extra_treatment == "adjust_permission_time" and overflow_treatment == "overtime")
    ) else 0
    if credit_comp:
        # Earned time is held pending until completed attendance verifies the extra work.
        requests.update_one({"request_id": request_id}, {"$set": {
            "compensatory_time_pending_minutes": credit_comp,
            "compensatory_time_pending_status": "awaiting_work",
            "compensatory_time_earned_minutes": 0,
        }})
        current_balance = int((balances.find_one({"employee_user_id": doc["employee_user_id"]}) or {}).get("balance_minutes") or 0)
        ledger.insert_one({"employee_user_id": doc["employee_user_id"], "employee_id": doc.get("employee_id"),
            "attendance_date": doc["attendance_date"], "request_id": request_id,
            "transaction_type": "compensatory_time_pending", "duration_minutes": credit_comp,
            "remaining_minutes": credit_comp, "status": "awaiting_work",
            "previous_balance_minutes": current_balance, "updated_balance_minutes": current_balance,
            "approval_reference": request_id, "created_at": _now(), "created_by": manager_id})
    credit_permission = remaining_extra if (
        extra_treatment == "save_permission_credit"
        or (
            extra_treatment == "adjust_permission_time"
            and overflow_treatment == "save_permission_credit"
        )
    ) else 0
    if credit_permission:
        requests.update_one({"request_id": request_id}, {"$set": {
            "permission_time_credit_pending_minutes": credit_permission,
            "permission_time_credit_pending_status": "awaiting_work",
            "permission_time_credit_minutes": 0,
            "permission_time_credit_status": "awaiting_work",
        }})
        ledger.insert_one({
            "employee_user_id": doc["employee_user_id"], "employee_id": doc.get("employee_id"),
            "attendance_date": doc["attendance_date"], "request_id": request_id,
            "transaction_type": "permission_time_credit_pending", "duration_minutes": credit_permission,
            "remaining_minutes": credit_permission, "status": "awaiting_work",
            "approval_reference": request_id, "created_at": _now(), "created_by": manager_id,
        })
    if credit_ot:
        # OT is credited to the existing OT workflow only after this final approval.
        db["overtime_requests"].update_one({"time_adjustment_request_id": request_id}, {"$set": {
            "time_adjustment_request_id": request_id, "employee_user_id": doc["employee_user_id"],
            "employee_id": doc.get("employee_id"), "attendance_date": doc["attendance_date"],
            "duration_minutes": credit_ot, "status": "approved",
            "reason": doc.get("additional_time_reason") or doc.get("reason"),
            "approved_at": _now(), "approved_by": manager_id,
        }, "$setOnInsert": {"created_at": _now()}}, upsert=True)
        requests.update_one({"request_id": request_id}, {"$set": {"overtime_request_status": "approved", "overtime_minutes": credit_ot}})
    requests.update_one({"request_id": request_id, "status": "processing"}, {"$set": {"status": "approved", "approved_finalized_at": _now()}})
    claims.delete_one({"request_id": request_id})
    treatment_message = ""
    if calc["additional_minutes"]:
        remaining_treatment_label = {
            "overtime": "Request Overtime (OT)",
            "save_permission_credit": "Save as Compensatory Permission Credit",
            "save_compensatory_time": "Save as earned Compensatory Time",
        }.get(overflow_treatment)
        treatment_label = {
            "overtime": "Overtime (OT)",
            "adjust_permission_time": (
                "Previously taken Permission adjusted"
                + (f" + {remaining_treatment_label}" if remaining_treatment_label and remaining_extra else "")
            ),
            "save_permission_credit": "Compensatory Permission credit",
        }.get(doc.get("additional_time_treatment"), "Compensatory Time")
        treatment_message = (
            f"\nAdditional time: {format_hours_minutes(calc['additional_minutes'])}"
            f"\nPermission adjusted: {format_hours_minutes(permission_adjusted)}"
            f"\nRemaining additional time: {format_hours_minutes(remaining_extra)}"
            f"\nTreatment: {treatment_label}"
        )
    if remaining_due:
        due_label = "Permission time to be adjusted" if permission_due else "Compensatory time to be worked"
        treatment_message += f"\n{due_label}: {format_hours_minutes(remaining_due)}"
    _notify(employee, "Check-In / Check-Out Time Adjustment Approved",
        f"Your request for {doc['attendance_date']} was approved.\nOriginal: {schedule['check_in']}–{schedule['check_out']}\nApproved: {check_in}–{check_out}\nApproved duration: {format_hours_minutes(calc['requested_duration_minutes'])}{treatment_message}",
        request_id)
    return _public(requests.find_one({"request_id": request_id}))

@router.post("/{request_id}/cancellation", status_code=201)
def request_cancellation(
    request_id: str,
    payload: CancellationRequestIn,
    authorization: str | None = Header(default=None),
):
    """Employee asks the original final approver to cancel an approved adjustment."""
    employee = _current_user(authorization)
    doc = requests.find_one({"request_id": request_id})
    if not doc:
        raise HTTPException(404, "Time adjustment request not found.")
    if str(doc.get("employee_user_id")) != str(employee.get("_id")):
        raise HTTPException(403, "You can request cancellation only for your own time adjustment.")
    if doc.get("status") != "approved":
        raise HTTPException(409, "Only an approved time adjustment can be cancelled.")
    deadline = _cancellation_deadline(doc)
    if deadline is None or _now() > deadline:
        raise HTTPException(409, "Cancellation is available only until one hour before the preferred check-in time.")
    previous = doc.get("cancellation_request") or {}
    previous_status = str(previous.get("status") or "").casefold()
    if previous_status in {"pending", "processing"}:
        raise HTTPException(409, "A cancellation request is already awaiting the final approver.")
    if previous_status == "approved":
        raise HTTPException(409, "This time adjustment has already been cancelled.")
    approver_id = str(doc.get("decided_by") or "")
    if not approver_id:
        raise HTTPException(409, "The original final approver could not be identified.")
    approver = _user_by_id(approver_id)
    if not approver:
        # The final approver has left: the current holder of their stage
        # decides instead (Line Manager -> HOD -> HR Admin).
        from app import leave as leave_logic
        original_stage = _original_stage_of(doc, approver_id)
        if original_stage not in leave_logic.APPROVAL_STAGES:
            raise HTTPException(409, "The original final approver is no longer available.")
        try:
            _, approver = leave_logic.cancellation_replacement(employee, original_stage, hr_admin_fallback=True)
        except HTTPException as exc:
            raise HTTPException(409, f"The original final approver is no longer available and no replacement approver is assigned: {exc.detail}") from exc
    history = list(doc.get("cancellation_history") or [])
    if previous:
        history.append(previous)
    # Reuse the original request's approval chain. The original final approver
    # remains the last and sole person who can make the cancellation decision.
    cancellation_chain = []
    seen_approvers = set()
    for stage in (doc.get("approval_chain") or []):
        stage_id = str(stage.get("user_id") or "")
        if stage_id and stage_id not in seen_approvers:
            cancellation_chain.append({
                "user_id": stage_id,
                "name": str(stage.get("name") or stage.get("approver_name") or "Approver"),
                "stage": str(stage.get("stage") or "approver"),
            })
            seen_approvers.add(stage_id)
        if stage_id == approver_id:
            break
    cancellation_chain = [stage for stage in cancellation_chain
                          if cancellation_chain.index(stage) <= next(
                              (i for i, entry in enumerate(cancellation_chain) if entry["user_id"] == approver_id),
                              len(cancellation_chain) - 1)]
    if not any(stage["user_id"] == approver_id for stage in cancellation_chain):
        cancellation_chain.append({
            "user_id": approver_id,
            "name": str(approver.get("name") or "Final Approver"),
            "stage": "final_approver",
        })
    if not cancellation_chain:
        cancellation_chain = [{"user_id": approver_id, "name": str(approver.get("name") or "Final Approver"), "stage": "final_approver"}]
    first_approver_id = cancellation_chain[0]["user_id"]
    first_approver = _user_by_id(first_approver_id)
    cancellation = {
        "status": "pending",
        "approver_id": approver_id,
        "approver_name": str(approver.get("name") or "Final Approver"),
        "current_approver_id": first_approver_id,
        "approval_chain": cancellation_chain,
        "approval_stage_index": 0,
        "approval_history": [],
        "submitted_at": _now(),
        "reason": (payload.reason or "").strip() or None,
        "decided_at": None,
        "decided_by": None,
        "rejection_reason": None,
    }
    updated = requests.find_one_and_update(
        {
            "request_id": request_id,
            "employee_user_id": str(employee.get("_id")),
            "status": "approved",
            "cancellation_request.status": {"$nin": ["pending", "processing", "approved"]},
        },
        {"$set": {"cancellation_request": cancellation, "cancellation_history": history}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "The request changed or a cancellation request already exists. Refresh and try again.")
    if not first_approver or str(approver["_id"]) != approver_id:
        # Replace any approver in the chain who has left before notifying.
        reroute_pending_time_adjustment_cancellations({str(employee.get("_id"))})
        updated = requests.find_one({"request_id": request_id}) or updated
        current = (updated.get("cancellation_request") or {}).get("current_approver_id")
        if str(current or "") != str(first_approver_id):
            # Re-routing replaced the first approver and already notified them,
            # or found nobody (shown to the employee with the reason).
            return _public(updated)
    _notify(
        first_approver or approver,
        "Time Adjustment Cancellation Approval Required",
        f"{employee.get('name')} requested cancellation of the approved time adjustment for {doc.get('attendance_date')}.\n"
        f"Preferred check-in: {doc.get('approved_check_in') or doc.get('requested_check_in')}.\n"
        f"Reason: {cancellation['reason'] or 'Not provided'}.\n"
        "Please review the cancellation request and record your response. The original final approver makes the final decision.",
        f"{request_id}:cancellation:{cancellation['submitted_at'].timestamp()}",
    )
    return _public(updated)


@router.get("/cancellations/inbox")
def cancellation_inbox(
    request_status: str = Query(default="pending", alias="status"),
    employee: str | None = Query(default=None, max_length=100),
    attendance_date: date | None = Query(default=None),
    department: str | None = Query(default=None, max_length=100),
    authorization: str | None = Header(default=None),
):
    approver = _current_user(authorization)
    approver_id = str(approver["_id"])
    if request_status not in {"pending", "approved", "rejected", "all"}:
        raise HTTPException(400, "Invalid cancellation status filter.")
    query: dict[str, Any] = {"$and": [{
        "$or": [
            {"cancellation_request.current_approver_id": approver_id},
            {"cancellation_request.approver_id": approver_id},
        ]
    }]}
    if request_status != "all":
        query["cancellation_request.status"] = request_status
    if employee and employee.strip():
        pattern = re.escape(employee.strip())
        query["$and"].append({"$or": [
            {"employee_name": {"$regex": pattern, "$options": "i"}},
            {"employee_id": {"$regex": pattern, "$options": "i"}},
        ]})
    if attendance_date:
        query["attendance_date"] = attendance_date.isoformat()
    if department and department.strip():
        query["department"] = {"$regex": f"^{re.escape(department.strip())}$", "$options": "i"}
    return [
        _public(item)
        for item in requests.find(query).sort("cancellation_request.submitted_at", -1).limit(300)
    ]


@router.post("/{request_id}/cancellation-decision")
def decide_cancellation(
    request_id: str,
    payload: CancellationDecisionIn,
    authorization: str | None = Header(default=None),
):
    """The same person who finally approved the original request decides cancellation."""
    approver = _current_user(authorization)
    approver_id = str(approver["_id"])
    doc = requests.find_one({"request_id": request_id})
    if not doc:
        raise HTTPException(404, "Time adjustment request not found.")
    cancellation = doc.get("cancellation_request") or {}
    if cancellation.get("status") != "pending":
        raise HTTPException(409, "This cancellation request has already been processed.")
    if doc.get("status") != "approved":
        raise HTTPException(409, "The original time adjustment is no longer active.")
    chain = list(cancellation.get("approval_chain") or [])
    stage_index = int(cancellation.get("approval_stage_index") or 0)
    final_approver_id = str(cancellation.get("approver_id") or "")
    if cancellation.get("routing_problem") and not cancellation.get("current_approver_id"):
        raise HTTPException(409, f"This cancellation has no valid approver yet: {cancellation['routing_problem']} HR Admin must correct the approver assignment.")
    current_approver_id = str(cancellation.get("current_approver_id") or final_approver_id)
    if current_approver_id != approver_id:
        raise HTTPException(403, "This cancellation request is assigned to another approver.")
    if chain and stage_index < len(chain) - 1:
        stage = chain[stage_index]
        next_stage = chain[stage_index + 1]
        response_history = list(cancellation.get("approval_history") or [])
        response_history.append({
            "approver_id": approver_id,
            "approver_name": str(approver.get("name") or "Approver"),
            "stage": stage.get("stage"),
            "decision": payload.action,
            "remarks": (payload.rejection_reason or "").strip() or None,
            "decided_at": _now(),
        })
        routed = requests.find_one_and_update(
            {"request_id": request_id, "status": "approved", "cancellation_request.status": "pending",
             "cancellation_request.current_approver_id": approver_id,
             "cancellation_request.approval_stage_index": stage_index},
            {"$set": {
                "cancellation_request.current_approver_id": next_stage["user_id"],
                "cancellation_request.approval_stage_index": stage_index + 1,
                "cancellation_request.approval_history": response_history,
            }},
            return_document=ReturnDocument.AFTER,
        )
        if not routed:
            raise HTTPException(409, "The cancellation request changed. Refresh and try again.")
        next_approver = _user_by_id(str(next_stage["user_id"]))
        if next_approver:
            _notify(next_approver, "Time Adjustment Cancellation Approval Required",
                    f"A cancellation request for {doc.get('employee_name')} on {doc.get('attendance_date')} is awaiting your response. The original final approver makes the final decision.",
                    f"{request_id}:cancellation-stage:{stage_index + 1}:{_now().timestamp()}")
        return _public(routed)
    if final_approver_id != approver_id:
        raise HTTPException(403, "Only the original final approver can make the final cancellation decision.")
    final_history = list(cancellation.get("approval_history") or [])
    final_history.append({
        "approver_id": approver_id,
        "approver_name": str(approver.get("name") or "Final Approver"),
        "stage": "final_approver",
        "decision": payload.action,
        "remarks": (payload.rejection_reason or "").strip() or None,
        "decided_at": _now(),
    })

    if payload.action == "reject":
        reason = (payload.rejection_reason or "").strip()
        if len(reason) < 3:
            raise HTTPException(422, "A rejection reason is required.")
        updated = requests.find_one_and_update(
            {"request_id": request_id, "status": "approved", "cancellation_request.status": "pending",
             "cancellation_request.approver_id": approver_id},
            {"$set": {
                "cancellation_request.status": "rejected",
                "cancellation_request.decided_at": _now(),
                "cancellation_request.decided_by": approver_id,
                "cancellation_request.rejection_reason": reason,
                "cancellation_request.approval_history": final_history,
                "cancellation_request.current_approver_id": None,
            }},
            return_document=ReturnDocument.AFTER,
        )
        if not updated:
            raise HTTPException(409, "The cancellation request changed. Refresh and try again.")
        employee = _user_by_id(str(doc.get("employee_user_id")))
        if employee:
            _notify(employee, "Time Adjustment Cancellation Rejected",
                    f"Your cancellation request for {doc.get('attendance_date')} was rejected by {approver.get('name')}.\nReason: {reason}",
                    f"{request_id}:cancellation-rejected:{_now().timestamp()}")
        return _public(updated)

    # Preflight all reversible records before changing state. This prevents a
    # cancellation from partially reversing legacy requests whose due-time
    # allocations were not recorded.
    due_adjusted = int(doc.get("compensatory_time_due_adjusted_minutes") or 0)
    allocations = list(doc.get("due_adjustment_allocations") or [])
    if due_adjusted and not allocations and not ledger.find_one({
        "request_id": request_id, "transaction_type": "compensatory_time_due_reversal"
    }):
        raise HTTPException(409, "This older request has no compensatory-time allocation history and needs HR review before cancellation.")
    permission_settlement = ledger.find_one({
        "request_id": request_id, "transaction_type": "permission_time_settlement",
    })
    if permission_settlement and ledger.find_one({
        "request_id": request_id, "transaction_type": "permission_time_settlement_reversal",
    }):
        raise HTTPException(409, "Permission-time adjustments for this request were already reversed.")
    permission_credit = ledger.find_one({
        "request_id": request_id, "transaction_type": "permission_time_credit",
    })
    if not permission_credit:
        permission_credit = ledger.find_one({
            "request_id": request_id, "transaction_type": "permission_time_credit_pending",
        })
    if permission_credit and int(permission_credit.get("remaining_minutes") or 0) < int(permission_credit.get("duration_minutes") or 0):
        raise HTTPException(409, "This Permission credit has already been used and cannot be cancelled automatically.")
    if permission_settlement:
        permission_allocations = list(permission_settlement.get("allocations") or [])
        if not permission_allocations:
            raise HTTPException(409, "This Permission-time adjustment has no allocation history and needs HR review before cancellation.")
        for allocation in permission_allocations:
            minutes = max(0, int(allocation.get("minutes") or 0))
            if allocation.get("kind") == "due":
                ledger_id = str(allocation.get("ledger_id") or "")
                due_record = ledger.find_one({"_id": ObjectId(ledger_id)}) if ObjectId.is_valid(ledger_id) else None
                if not due_record or due_record.get("status") == "cancelled":
                    raise HTTPException(409, "A Permission-time balance record is unavailable; cancellation cannot be safely applied.")
            elif allocation.get("kind") == "permission":
                permission_id = str(allocation.get("permission_request_id") or "")
                permission_record = permission_requests_collection.find_one({
                    "_id": ObjectId(permission_id) if ObjectId.is_valid(permission_id) else permission_id,
                    "permission_time_adjusted_minutes": {"$gte": minutes},
                })
                if not permission_record:
                    raise HTTPException(409, "A previously adjusted Permission record is unavailable; cancellation cannot be safely applied.")
    own_permission_due = ledger.find_one({
        "request_id": request_id, "transaction_type": "permission_time_due",
    })
    if own_permission_due and int(own_permission_due.get("remaining_minutes") or 0) < int(own_permission_due.get("duration_minutes") or 0):
        raise HTTPException(409, "This Permission-time balance was already adjusted and cannot be cancelled automatically.")
    for allocation in allocations:
        ledger_id = str(allocation.get("ledger_id") or "")
        due_record = ledger.find_one({"_id": ObjectId(ledger_id)}) if ObjectId.is_valid(ledger_id) else None
        if not due_record or due_record.get("status") == "cancelled":
            raise HTTPException(409, "A previous compensatory-time transaction is unavailable; cancellation cannot be safely applied.")
    overtime = db["overtime_requests"].find_one({"time_adjustment_request_id": request_id})
    if overtime and str(overtime.get("status") or "").casefold() not in {"approved", "pending"}:
        raise HTTPException(409, "The overtime record has already moved to a later processing stage and cannot be cancelled here.")

    processing = requests.find_one_and_update(
        {"request_id": request_id, "status": "approved", "cancellation_request.status": "pending",
         "cancellation_request.approver_id": approver_id},
        {"$set": {
            "cancellation_request.status": "processing",
            "cancellation_request.processing_at": _now(),
            "cancellation_request.decided_by": approver_id,
            "cancellation_request.approval_history": final_history,
            "cancellation_request.current_approver_id": None,
        }},
        return_document=ReturnDocument.AFTER,
    )
    if not processing:
        raise HTTPException(409, "The cancellation request changed. Refresh and try again.")

    employee_id = str(doc.get("employee_user_id"))
    # Restore any previously earned compensatory balance deducted by the
    # original approval. A unique reversal ledger row makes this idempotent.
    deduction = int(doc.get("compensatory_time_deducted_minutes") or 0)
    if deduction and not ledger.find_one({"request_id": request_id, "transaction_type": "deduction_reversal"}):
        before = int((balances.find_one({"employee_user_id": employee_id}) or {}).get("balance_minutes") or 0)
        balances.update_one(
            {"employee_user_id": employee_id},
            {"$inc": {"balance_minutes": deduction}, "$set": {"updated_at": _now()}},
            upsert=True,
        )
        ledger.insert_one({
            "employee_user_id": employee_id, "employee_id": doc.get("employee_id"),
            "attendance_date": doc.get("attendance_date"), "request_id": request_id,
            "transaction_type": "deduction_reversal", "duration_minutes": deduction,
            "previous_balance_minutes": before, "updated_balance_minutes": before + deduction,
            "approval_reference": request_id, "created_at": _now(), "created_by": approver_id,
        })

    # Restore older compensatory-time due entries that this request consumed.
    if due_adjusted and not ledger.find_one({"request_id": request_id, "transaction_type": "compensatory_time_due_reversal"}):
        restored = 0
        for allocation in allocations:
            minutes = max(0, int(allocation.get("minutes") or 0))
            if not minutes:
                continue
            due_row = ledger.find_one({"_id": ObjectId(str(allocation["ledger_id"]))})
            if not due_row:
                raise HTTPException(409, "A compensatory-time record disappeared during cancellation.")
            before = max(0, int(due_row.get("remaining_minutes", due_row.get("duration_minutes", 0)) or 0))
            after = before + minutes
            total = max(0, int(due_row.get("duration_minutes") or after))
            status_value = "to_be_worked" if after >= total else "partially_settled"
            ledger.update_one({"_id": due_row["_id"]}, {"$inc": {"remaining_minutes": minutes}, "$set": {
                "status": status_value, "last_restored_at": _now(), "last_restored_by_request_id": request_id,
            }})
            prior_request_id = str(allocation.get("request_id") or "")
            if prior_request_id:
                prior_request = requests.find_one({"request_id": prior_request_id}) or {}
                prior_settled = max(0, int(prior_request.get("compensatory_time_settled_minutes") or 0) - minutes)
                requests.update_one({"request_id": prior_request_id}, {"$set": {
                    "compensatory_time_due_minutes": after,
                    "compensatory_time_settled_minutes": prior_settled,
                    "compensatory_time_due_status": status_value,
                }})
            restored += minutes
        ledger.insert_one({
            "employee_user_id": employee_id, "employee_id": doc.get("employee_id"),
            "attendance_date": doc.get("attendance_date"), "request_id": request_id,
            "transaction_type": "compensatory_time_due_reversal", "duration_minutes": restored,
            "previous_balance_minutes": 0, "updated_balance_minutes": restored,
            "approval_reference": request_id, "created_at": _now(), "created_by": approver_id,
            "status": "reversed",
        })

    if permission_settlement:
        permission_allocations = list(permission_settlement.get("allocations") or [])
        _restore_permission_time_allocations(permission_allocations)
        ledger.update_one({"_id": permission_settlement["_id"]}, {"$set": {
            "status": "reversed", "reversed_at": _now(), "reversed_by": approver_id,
        }})
        ledger.insert_one({
            "employee_user_id": employee_id, "employee_id": doc.get("employee_id"),
            "attendance_date": doc.get("attendance_date"), "request_id": request_id,
            "transaction_type": "permission_time_settlement_reversal",
            "duration_minutes": int(permission_settlement.get("duration_minutes") or 0),
            "approval_reference": request_id, "created_at": _now(),
            "created_by": approver_id, "status": "reversed",
        })

    # Remove unworked compensatory obligations/credits created by this request.
    ledger.update_one(
        {"request_id": request_id, "transaction_type": "compensatory_time_due"},
        {"$set": {"remaining_minutes": 0, "status": "cancelled", "cancelled_at": _now()}},
    )
    ledger.update_one(
        {"request_id": request_id, "transaction_type": "compensatory_time_pending"},
        {"$set": {"remaining_minutes": 0, "status": "cancelled", "cancelled_at": _now()}},
    )
    ledger.update_one(
        {"request_id": request_id, "transaction_type": "permission_time_due"},
        {"$set": {"remaining_minutes": 0, "status": "cancelled", "cancelled_at": _now()}},
    )
    ledger.update_one(
        {"request_id": request_id, "transaction_type": "permission_time_credit"},
        {"$set": {"remaining_minutes": 0, "status": "cancelled", "cancelled_at": _now()}},
    )
    ledger.update_one(
        {"request_id": request_id, "transaction_type": "permission_time_credit_pending"},
        {"$set": {"remaining_minutes": 0, "status": "cancelled", "cancelled_at": _now()}},
    )
    db["overtime_requests"].update_one(
        {"time_adjustment_request_id": request_id, "status": {"$in": ["approved", "pending"]}},
        {"$set": {"status": "cancelled", "cancelled_at": _now(), "cancelled_by": approver_id}},
    )
    updated = requests.find_one_and_update(
        {"request_id": request_id, "status": "approved", "cancellation_request.status": "processing"},
        {"$set": {
            "status": "cancelled",
            "cancelled_at": _now(),
            "cancelled_by": approver_id,
            "cancellation_request.status": "approved",
            "cancellation_request.decided_at": _now(),
            "cancellation_request.decided_by": approver_id,
            "compensatory_time_due_minutes": 0,
            "compensatory_time_due_status": "cancelled",
            "compensatory_time_pending_minutes": 0,
            "compensatory_time_pending_status": "cancelled",
            "permission_time_due_minutes": 0,
            "permission_time_due_status": "cancelled",
            "permission_time_credit_pending_minutes": 0,
            "permission_time_credit_pending_status": "cancelled",
            "permission_time_credit_minutes": 0,
            "permission_time_credit_status": "cancelled",
            "overtime_request_status": "cancelled" if (overtime or doc.get("overtime_request_status")) else doc.get("overtime_request_status"),
        }},
        return_document=ReturnDocument.AFTER,
    )
    employee = _user_by_id(employee_id)
    if employee:
        _notify(employee, "Time Adjustment Cancellation Approved",
                f"Your approved time adjustment for {doc.get('attendance_date')} has been cancelled by {approver.get('name')}.",
                f"{request_id}:cancellation-approved:{_now().timestamp()}")
    return _public(updated)

