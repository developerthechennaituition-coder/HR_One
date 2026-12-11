"""Future-dated employee check-in/check-out schedule adjustment requests."""
from __future__ import annotations

from datetime import date, datetime, time as datetime_time, timedelta, timezone
import re
import math
from typing import Any, Literal
from uuid import uuid4

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.db.mongodb import db
from app.attendance import _current_user, company_today, COMPANY_TZ, _approved_leaves_for_date, _get_leave_type_code, permission_requests_collection
from app.working_details import applicable_schedule, format_hours_minutes
from app.leave import _get_reporting_manager_id

router = APIRouter(prefix="/api/time-adjustments", tags=["Time Adjustments"])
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
    reporting = _user_by_id(_manager_id(employee))
    if not reporting or str(reporting.get("_id")) == str(employee.get("_id")):
        raise HTTPException(422, "A valid active Reporting Manager must be assigned before submitting this request.")
    line_manager = _user_by_id(_manager_id(reporting))
    if not line_manager or str(line_manager.get("_id")) in {str(employee.get("_id")), str(reporting.get("_id"))}:
        raise HTTPException(422, "A distinct active Line Manager must be assigned to the Reporting Manager. Both approvals are required.")
    return [
        {"user_id": str(reporting["_id"]), "employee_id": str(reporting.get("employee_id") or ""), "name": str(reporting.get("name") or "Reporting Manager"), "label": "Reporting Manager", "stage": "reporting_manager"},
        {"user_id": str(line_manager["_id"]), "employee_id": str(line_manager.get("employee_id") or ""), "name": str(line_manager.get("name") or "Line Manager"), "label": "Line Manager", "stage": "line_manager"},
    ]


def _schedule(employee: dict, day: date) -> dict:
    sch = applicable_schedule(str(employee["_id"]), day, user=employee)
    start = sch.get("scheduled_work_start_time") or ""
    end = sch.get("scheduled_work_end_time") or ""
    duration = int(sch.get("scheduled_work_duration") or 0)
    original_start, original_end, original_duration = start, end, duration
    if not start or not end or duration <= 0:
        raise HTTPException(422, "No effective working schedule is configured for the selected date.")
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
    approved_leaves = _approved_leaves_for_date(day.isoformat(), str(employee["_id"]))
    half_minutes = int(sch.get("half_day_working_duration") or duration // 2)
    leave_details = []
    for leave in approved_leaves:
        part = str(leave.get("day_part") or "full_day")
        leave_details.append({"day_part": part, "leave_type": _get_leave_type_code(leave) or leave.get("leave_type", "Leave")})
        if part == "full_day":
            raise HTTPException(422, "An approved full-day leave exists for the selected date; a time adjustment cannot be requested.")
        if part == "first_half":
            start_min = (_mins(sch.get("scheduled_work_start_time") or start) + half_minutes) % 1440
            start = f"{start_min//60:02d}:{start_min%60:02d}"
        elif part == "second_half":
            end_min = (_mins(sch.get("scheduled_work_start_time") or start) + half_minutes) % 1440
            end = f"{end_min//60:02d}:{end_min%60:02d}"
    duration = _duration(start, end)
    return {"check_in": start, "check_out": end, "duration_minutes": duration,
            "duration_text": format_hours_minutes(duration), "effective_from": sch.get("effective_from"),
            "original_check_in": original_start, "original_check_out": original_end,
            "original_duration_minutes": original_duration,
            "approved_permissions": approved_permissions, "approved_leaves": leave_details}


def _payroll_locked(employee: dict, day: date) -> bool:
    employee_id = str(employee.get("employee_id") or "")
    row = payroll.find_one({"employee_id": employee_id, "period": day.strftime("%Y-%m")}, {"status": 1})
    return bool(row and str(row.get("status") or "").casefold() in {"approved", "processed", "paid"})


def _notify(recipient: dict, title: str, message: str, request_id: str):
    if not recipient:
        return
    key = f"time_adjustment:{request_id}:{str(recipient.get('_id'))}:{title}"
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
    shortage_time_treatment: Literal["compensate_remaining", "use_saved_time"] | None = None
    additional_time_treatment: Literal["compensatory_time", "overtime", "adjust_compensatory_due", "save_compensatory_time"] | None = None
    additional_time_overflow_treatment: Literal["overtime", "save_compensatory_time"] | None = None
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
    if abs(delta) > max_shift:
        raise HTTPException(422, f"Check-in must be between {((start-max_shift)%1440)//60:02d}:{((start-max_shift)%60):02d} and {((start+max_shift)%1440)//60:02d}:{((start+max_shift)%60):02d} (25% rule).")
    if _mins(check_out) <= _mins(check_in):
        raise HTTPException(422, "Preferred check-out time must be later than preferred check-in time on the same day.")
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
    return {"attendance_date": attendance_date.isoformat(), "schedule": sch, "approved_adjustment": approved,
            "compensatory_time_balance_minutes": int(balance.get("balance_minutes") or 0),
            "compensatory_time_due_minutes": due_minutes}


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
    if calculation["shortage_minutes"] and payload.shortage_time_treatment not in {"compensate_remaining", "use_saved_time"}:
        raise HTTPException(422, "Choose whether to compensate the remaining working time or use previously earned compensatory time.")
    if not calculation["shortage_minutes"] and payload.shortage_time_treatment:
        raise HTTPException(422, "Shortage-time treatment is only applicable when preferred duration is shorter than scheduled duration.")
    if calculation["additional_minutes"] and not payload.additional_time_treatment:
        raise HTTPException(422, "Choose how the additional working time should be handled.")
    if not calculation["additional_minutes"] and payload.additional_time_treatment:
        raise HTTPException(422, "Additional-time treatment is only applicable when preferred duration exceeds scheduled duration.")
    if payload.additional_time_treatment != "adjust_compensatory_due" and payload.additional_time_overflow_treatment:
        raise HTTPException(422, "An overflow treatment is only applicable when adjusting against previously taken compensatory time.")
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
    if calculation["additional_minutes"] and payload.additional_time_treatment == "adjust_compensatory_due" and calculation["additional_minutes"] > due_balance and payload.additional_time_overflow_treatment not in {"overtime", "save_compensatory_time"}:
        raise HTTPException(422, "Choose how the additional time remaining after compensatory-time adjustment should be handled.")
    planned_saved_deduction = min(saved_balance, calculation["shortage_minutes"]) if payload.shortage_time_treatment == "use_saved_time" else 0
    planned_shortage_due = calculation["shortage_minutes"] - planned_saved_deduction
    planned_due_adjustment = min(due_balance, calculation["additional_minutes"]) if payload.additional_time_treatment == "adjust_compensatory_due" else 0
    planned_extra_remainder = calculation["additional_minutes"] - planned_due_adjustment
    doc = {"request_id": request_id, "employee_user_id": str(employee["_id"]), "employee_id": employee.get("employee_id"),
        "employee_name": employee.get("name"), "department": employee.get("department") or (details_collection.find_one({"user_id": str(employee["_id"])}) or {}).get("department"),
        "attendance_date": payload.attendance_date.isoformat(), "original_schedule": schedule,
        "requested_check_in": payload.requested_check_in, "requested_check_out": payload.requested_check_out,
        **calculation, "shortage_time_treatment": payload.shortage_time_treatment,
        "additional_time_treatment": payload.additional_time_treatment,
        "additional_time_overflow_treatment": payload.additional_time_overflow_treatment,
        "available_saved_compensatory_minutes_at_request": saved_balance,
        "available_compensatory_due_minutes_at_request": due_balance,
        "planned_saved_time_deduction_minutes": planned_saved_deduction,
        "planned_compensatory_due_minutes": planned_shortage_due,
        "planned_due_adjustment_minutes": planned_due_adjustment,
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
        "status": "approved", "additional_time_treatment": "compensatory_time",
        "compensatory_time_pending_minutes": {"$gt": 0},
    })
    if not comp_request:
        raise HTTPException(409, "Choose a completed date with an approved Compensate This Time request.")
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
    pending_minutes = int(comp_request.get("compensatory_time_pending_minutes") or 0)
    extra_minutes = min(max(0, actual_minutes - scheduled_minutes), pending_minutes)
    if extra_minutes <= 0:
        raise HTTPException(422, "The selected date does not contain verified extra working time against the approved compensatory schedule.")
    if settlements.find_one({"employee_user_id": str(employee["_id"]), "attendance_date": work_day.isoformat()}):
        raise HTTPException(409, "Extra working time from this date has already been applied.")
    due_rows = list(ledger.find({
        "employee_user_id": str(employee["_id"]),
        "transaction_type": "compensatory_time_due",
        "status": {"$in": ["to_be_worked", "partially_settled"]},
    }).sort("created_at", 1))
    due_rows = [row for row in due_rows if int(row.get("remaining_minutes", row.get("duration_minutes", 0)) or 0) > 0]
    outstanding = sum(int(row.get("remaining_minutes", row.get("duration_minutes", 0)) or 0) for row in due_rows)
    applied_to_due = min(extra_minutes, outstanding)
    earned_credit = extra_minutes - applied_to_due
    settlement_id = str(uuid4())
    try:
        settlements.insert_one({
            "settlement_id": settlement_id, "employee_user_id": str(employee["_id"]),
            "employee_id": employee.get("employee_id"), "attendance_date": work_day.isoformat(),
            "actual_working_minutes": actual_minutes, "scheduled_working_minutes": scheduled_minutes,
            "extra_working_minutes": extra_minutes, "applied_minutes": applied_to_due,
            "earned_balance_minutes": earned_credit, "created_at": _now(),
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
    pending_unworked = max(0, pending_minutes - extra_minutes)
    requests.update_one({"request_id": comp_request["request_id"]}, {"$set": {
        "compensatory_time_pending_minutes": 0,
        "compensatory_time_pending_status": "settled" if pending_unworked == 0 else "partially_worked",
        "compensatory_time_unworked_minutes": pending_unworked,
        "compensatory_time_earned_minutes": int(comp_request.get("compensatory_time_earned_minutes") or 0) + earned_credit,
        "compensatory_time_settled_minutes": int(comp_request.get("compensatory_time_settled_minutes") or 0) + applied_to_due,
    }})
    ledger.update_one({"request_id": comp_request["request_id"], "transaction_type": "compensatory_time_pending"}, {
        "$set": {"remaining_minutes": 0,
                 "status": "settled" if pending_unworked == 0 else "partially_worked",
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


@router.post("/{request_id}/decision")
def decide(request_id: str, payload: Decision, authorization: str | None = Header(default=None)):
    manager = _current_user(authorization)
    manager_id = str(manager["_id"])
    doc = requests.find_one({"request_id": request_id})
    if not doc: raise HTTPException(404, "Time adjustment request not found.")
    employee = users.find_one({"_id": ObjectId(doc["employee_user_id"]) if ObjectId.is_valid(doc["employee_user_id"]) else doc["employee_user_id"], "is_active": True})
    if not employee: raise HTTPException(404, "Employee is unavailable.")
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
                    f"{doc.get('employee_name')}’s time adjustment request for {doc['attendance_date']} has been approved by the Reporting Manager and is awaiting your Line Manager decision.\n\nAllocated: {doc.get('original_schedule', {}).get('check_in')}–{doc.get('original_schedule', {}).get('check_out')}\nRequested: {doc.get('requested_check_in')}–{doc.get('requested_check_out')}\nRequested duration: {format_hours_minutes(int(doc.get('requested_duration_minutes') or 0))}\nDifference: {int(doc.get('duration_difference_minutes') or 0)} minutes\nTreatment: {doc.get('additional_time_treatment') or 'Compensatory time to be worked'}\nReason: {doc.get('additional_time_reason') or doc.get('reason') or '—'}", request_id)
        return _public(moved)

    # The second and final decision must always be the Line Manager stage.
    # Do not allow malformed/legacy chains to finalize at the Reporting Manager stage.
    if not chain or stage.get("stage") != "line_manager" or stage_index != len(chain) - 1:
        raise HTTPException(409, "The Line Manager must provide the final approval for this request.")
    schedule = doc["original_schedule"]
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
    requests.update_one({"request_id": request_id}, {"$set": {
        "compensatory_time_deducted_minutes": deduction, "remaining_shortage_minutes": remaining_due,
        "compensatory_time_due_minutes": remaining_due,
        "compensatory_time_due_status": "to_be_worked" if remaining_due else "settled",
    }})
    if remaining_due:
        current_balance = int((balances.find_one({"employee_user_id": doc["employee_user_id"]}) or {}).get("balance_minutes") or 0)
        ledger.insert_one({"employee_user_id": doc["employee_user_id"], "employee_id": doc.get("employee_id"),
            "attendance_date": doc["attendance_date"], "request_id": request_id,
            "transaction_type": "compensatory_time_due", "duration_minutes": remaining_due,
            "remaining_minutes": remaining_due, "previous_balance_minutes": current_balance,
            "updated_balance_minutes": current_balance, "approval_reference": request_id,
            "created_at": _now(), "created_by": manager_id, "status": "to_be_worked"})
    # For an overlong preferred day, apply the selected amount against older compensatory time due first.
    due_adjusted = 0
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
    else:
        remaining_extra = calc["additional_minutes"]
    requests.update_one({"request_id": request_id}, {"$set": {
        "compensatory_time_due_adjusted_minutes": due_adjusted,
        "due_adjustment_allocations": due_adjustment_allocations,
        "additional_time_remaining_minutes": remaining_extra,
    }})
    extra_treatment = doc.get("additional_time_treatment")
    overflow_treatment = doc.get("additional_time_overflow_treatment")
    credit_comp = remaining_extra if extra_treatment in {"compensatory_time", "save_compensatory_time"} or (extra_treatment == "adjust_compensatory_due" and overflow_treatment == "save_compensatory_time") else 0
    credit_ot = remaining_extra if extra_treatment == "overtime" or (extra_treatment == "adjust_compensatory_due" and overflow_treatment == "overtime") else 0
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
        treatment_label = "Overtime (OT)" if doc.get("additional_time_treatment") == "overtime" else "Compensatory Time"
        treatment_message = f"\nAdditional time: {format_hours_minutes(calc['additional_minutes'])}\nTreatment: {treatment_label}"
    if remaining_due:
        treatment_message += f"\nCompensatory time to be worked: {format_hours_minutes(remaining_due)}"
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
        raise HTTPException(409, "The original final approver is no longer available.")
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

    # Remove unworked compensatory obligations/credits created by this request.
    ledger.update_one(
        {"request_id": request_id, "transaction_type": "compensatory_time_due"},
        {"$set": {"remaining_minutes": 0, "status": "cancelled", "cancelled_at": _now()}},
    )
    ledger.update_one(
        {"request_id": request_id, "transaction_type": "compensatory_time_pending"},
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

