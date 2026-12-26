"""Holiday-adjacent Weekly Off requests and automated birthday notifications."""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query, status
from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.db.mongodb import db
from app.session import authenticate_token

router = APIRouter(tags=["Weekly Off Requests and Birthdays"])
logger = logging.getLogger(__name__)
from app.timezone import ORG_TIMEZONE as IST
UTC = timezone.utc

users = db["users"]
details = db["employee_details"]
requests = db["holiday_weekly_off_requests"]
attendance = db["attendance"]
payroll = db["monthly_payroll_records"]
notifications = db["notifications"]
recipients = db["notification_recipients"]
sequences = db["notification_sequences"]
birthday_ack = db["birthday_acknowledgements"]


def _now():
    return datetime.now(UTC)


def _auth(authorization: str | None):
    token = None
    if authorization:
        scheme, sep, value = authorization.strip().partition(" ")
        if sep and scheme.casefold() == "bearer":
            token = value.strip()
    user = authenticate_token(token)
    if not user:
        raise HTTPException(401, "Authentication required")
    return user


def _role(user):
    return str(user.get("role", "")).strip().casefold()


def _is_admin(user):
    return _role(user) in {"hr admin", "administrator"}


def _manager_id(user):
    from app.leave import _get_reporting_manager_id
    value = _get_reporting_manager_id(user)
    return str(value) if value else None


def _holiday_names(user, start, end):
    from app.leave import _holiday_names as lookup
    return lookup(user, start, end)


def _employee_details(user):
    return details.find_one({"user_id": str(user["_id"])}) or {}


def _payroll_locked(employee_id: str, period: str):
    row = payroll.find_one({
        "employee_id": employee_id,
        "period": period,
        "status": {"$regex": r"^(approved|processed|paid)$", "$options": "i"},
    }, {"status": 1})
    return row.get("status") if row else None


def _attendance_day_is_available(user, selected: date) -> bool:
    from app.attendance_requests import _day_status, _month_context
    record = attendance.find_one({
        "user_id": str(user["_id"]),
        "attendance_date": selected.isoformat(),
    })
    if record:
        return False
    context = _month_context(user, selected.year, selected.month)
    return _day_status(selected, None, context) in {"Not Marked", "Upcoming"}


def _notify(title, message, event_key, user_ids, notification_type, metadata=None):
    """Create recipient-scoped common notification with idempotent event key."""
    user_ids = list(dict.fromkeys(str(x) for x in user_ids if ObjectId.is_valid(str(x))))
    if not user_ids:
        return None
    existing = notifications.find_one({"event_key": event_key}, {"_id": 1})
    if existing:
        for uid in user_ids:
            recipients.update_one(
                {"notification_id": existing["_id"], "user_id": uid},
                {"$setOnInsert": {
                    "notification_id": existing["_id"], "user_id": uid,
                    "viewed_at": None, "acknowledged_at": None, "read_at": None,
                    "is_read": False, "is_starred": False, "is_deleted": False,
                    "created_at": _now(),
                }},
                upsert=True,
            )
        return str(existing["_id"])
    now = _now()
    seq = sequences.find_one_and_update(
        {"_id": "common_notification"},
        {"$inc": {"value": 1}}, upsert=True, return_document=ReturnDocument.AFTER,
    )
    doc = {
        "notification_id": f"N{int(seq['value']):03d}",
        "notification_type": notification_type,
        "title": title,
        "message": message,
        "created_by_user_id": "system",
        "created_by_name": "HRMS",
        "created_by_role": "system",
        "audience": {"type": "users"},
        "recipient_user_ids": user_ids,
        "created_at": now,
        "updated_at": now,
        "expires_at": None,
        "status": "ACTIVE",
        "is_deleted": False,
        "event_key": event_key,
        **(metadata or {}),
    }
    try:
        result = notifications.insert_one(doc)
    except DuplicateKeyError:
        existing = notifications.find_one({"event_key": event_key}, {"_id": 1})
        if not existing:
            return None
        for uid in user_ids:
            recipients.update_one(
                {"notification_id": existing["_id"], "user_id": uid},
                {"$setOnInsert": {
                    "notification_id": existing["_id"], "user_id": uid,
                    "viewed_at": None, "acknowledged_at": None, "read_at": None,
                    "is_read": False, "is_starred": False, "is_deleted": False,
                    "created_at": _now(),
                }},
                upsert=True,
            )
        return str(existing["_id"])
    recipient_docs = [{
        "notification_id": result.inserted_id,
        "user_id": uid,
        "viewed_at": None,
        "acknowledged_at": None,
        "read_at": None,
        "is_read": False,
        "is_starred": False,
        "is_deleted": False,
        "created_at": now,
    } for uid in user_ids]
    for item in recipient_docs:
        recipients.update_one(
            {"notification_id": item["notification_id"], "user_id": item["user_id"]},
            {"$setOnInsert": item}, upsert=True,
        )
    return str(result.inserted_id)


class WeeklyOffRequestPayload(BaseModel):
    holiday_date: date
    requested_date: date
    reason: str = Field(default="", max_length=1000)


class DecisionPayload(BaseModel):
    action: str
    remarks: str = Field(default="", max_length=1000)


def _serialize_request(row):
    return {
        "id": str(row["_id"]),
        "request_number": row.get("request_number"),
        "employee_id": row.get("employee_id"),
        "employee_name": row.get("employee_name"),
        "department": row.get("department"),
        "reporting_manager_name": row.get("reporting_manager_name"),
        "holiday_date": row.get("holiday_date"),
        "holiday_name": row.get("holiday_name"),
        "requested_date": row.get("requested_date"),
        "selection_type": row.get("selection_type"),
        "reason": row.get("reason", ""),
        "status": row.get("status"),
        "submitted_at": row.get("submitted_at"),
        "reviewed_at": row.get("reviewed_at"),
        "reviewed_by_name": row.get("reviewed_by_name"),
        "remarks": row.get("remarks", ""),
    }


def ensure_feature_indexes():
    requests.create_index([("user_id", 1), ("requested_date", 1)], unique=True)
    requests.create_index([("status", 1), ("submitted_at", -1)])
    requests.create_index([("request_number", 1)], unique=True)
    birthday_ack.create_index([("event_key", 1), ("recipient_id", 1)], unique=True)
    notifications.create_index("event_key", unique=True, sparse=True, name="notification_event_key_unique")
    recipients.create_index([("notification_id", 1), ("user_id", 1)], unique=True)
    birthday_ack.create_index([("birthday_date", 1), ("recipient_id", 1)])
    # Keep the shared N### sequence ahead of existing notifications without
    # running unrelated legacy notification migrations at application startup.
    maximum = 0
    for item in notifications.find({"notification_id": {"$regex": r"^N\d+$"}}, {"notification_id": 1}):
        try:
            maximum = max(maximum, int(str(item.get("notification_id"))[1:]))
        except (TypeError, ValueError):
            continue
    sequences.update_one(
        {"_id": "common_notification"},
        {"$max": {"value": maximum}},
        upsert=True,
    )


@router.get("/api/weekly-off/eligible-dates")
def eligible_weekly_off_dates(authorization: str | None = Header(default=None)):
    user = _auth(authorization)
    today = datetime.now(IST).date()
    holidays = _holiday_names(user, today, today + timedelta(days=180))
    candidates = []
    for holiday_date, holiday_name in sorted(holidays.items()):
        for delta, kind in ((-1, "previous_day"), (1, "following_day")):
            requested = holiday_date + timedelta(days=delta)
            if requested < today:
                continue
            iso = requested.isoformat()
            if not _attendance_day_is_available(user, requested):
                continue
            if _payroll_locked(str(user.get("employee_id") or ""), iso[:7]):
                continue
            if requests.find_one({"user_id": str(user["_id"]), "requested_date": iso, "status": {"$in": ["Pending", "Approved"]}}):
                continue
            candidates.append({
                "holiday_date": holiday_date.isoformat(),
                "holiday_name": holiday_name,
                "requested_date": iso,
                "selection_type": kind,
            })
    employee_detail = _employee_details(user)
    manager_id = _manager_id(user)
    manager = users.find_one({"_id": ObjectId(manager_id)}, {"name": 1}) if manager_id and ObjectId.is_valid(manager_id) else None
    return {
        "items": candidates,
        "employee": {
            "name": user.get("name", ""),
            "employee_id": user.get("employee_id", ""),
            "department": employee_detail.get("department") or user.get("department") or "",
            "reporting_manager": (manager or {}).get("name", ""),
        },
    }


@router.post("/api/weekly-off/requests", status_code=201)
def submit_weekly_off_request(payload: WeeklyOffRequestPayload, authorization: str | None = Header(default=None)):
    user = _auth(authorization)
    if not user.get("is_active", True):
        raise HTTPException(403, "Inactive employees cannot submit Weekly Off requests.")
    gap = (payload.requested_date - payload.holiday_date).days
    if abs(gap) != 1:
        raise HTTPException(422, "Select only the calendar day immediately before or after the holiday.")
    today = datetime.now(IST).date()
    if payload.requested_date < today:
        raise HTTPException(422, "Weekly Off requests can only be submitted for today or a future date.")
    holiday_map = _holiday_names(user, payload.holiday_date, payload.holiday_date)
    holiday_name = holiday_map.get(payload.holiday_date)
    if not holiday_name:
        raise HTTPException(422, "The selected date is not an applicable holiday in your assigned holiday calendar.")
    uid = str(user["_id"])
    requested_iso = payload.requested_date.isoformat()
    if not _attendance_day_is_available(user, payload.requested_date):
        raise HTTPException(409, "The selected date already has an attendance, holiday, leave or Weekly Off status and cannot be requested.")
    employee_id = str(user.get("employee_id") or "")
    locked = _payroll_locked(employee_id, requested_iso[:7])
    if locked:
        raise HTTPException(409, f"Weekly Off cannot be requested because {payload.requested_date.strftime('%B %Y')} payroll is {locked}.")
    existing = requests.find_one({"user_id": uid, "requested_date": requested_iso, "status": {"$in": ["Pending", "Approved"]}})
    if existing:
        raise HTTPException(409, "A pending or approved Weekly Off request already exists for this date.")
    manager_id = _manager_id(user)
    manager = users.find_one({"_id": ObjectId(manager_id), "is_active": True}) if manager_id and ObjectId.is_valid(manager_id) else None
    if not manager or str(manager["_id"]) == uid:
        raise HTTPException(422, "A valid Reporting Manager must be assigned before submitting this request.")
    admins = list(users.find({"is_active": True, "role": {"$regex": r"^\s*(hr admin|administrator)\s*$", "$options": "i"}}, {"_id": 1}))
    if not admins:
        raise HTTPException(422, "No active HR Admin is available to review Weekly Off requests.")
    employee_detail = _employee_details(user)
    department = employee_detail.get("department") or user.get("department") or ""
    now = _now()
    seq = sequences.find_one_and_update({"_id": "holiday_weekly_off_request"}, {"$inc": {"value": 1}}, upsert=True, return_document=ReturnDocument.AFTER)
    request_number = f"WOR{int(seq['value']):05d}"
    row = {
        "request_number": request_number,
        "user_id": uid,
        "employee_id": employee_id,
        "employee_name": user.get("name", ""),
        "department": department,
        "reporting_manager_id": str(manager["_id"]),
        "reporting_manager_name": manager.get("name", ""),
        "holiday_date": payload.holiday_date.isoformat(),
        "holiday_name": holiday_name,
        "requested_date": requested_iso,
        "selection_type": "previous_day" if gap < 0 else "following_day",
        "reason": payload.reason.strip(),
        "status": "Pending",
        "submitted_at": now,
        "reviewed_at": None,
        "reviewed_by": None,
        "reviewed_by_name": "",
        "remarks": "",
    }
    try:
        inserted = requests.insert_one(row)
    except DuplicateKeyError as exc:
        raise HTTPException(409, "A Weekly Off request already exists for this date.") from exc
    row["_id"] = inserted.inserted_id
    direction = "before" if gap < 0 else "after"
    _notify(
        "Team Member Weekly Off Request",
        f"Your team member has requested a Weekly Off adjacent to a holiday. Employee Name: {user.get('name', 'Employee')}; Employee ID / Roll Number: {employee_id}; Department: {department}; Requested Weekly Off Date: {requested_iso}; Selection: Immediately {direction} the holiday; Holiday Name: {holiday_name}; Holiday Date: {payload.holiday_date.isoformat()}; Request Submitted: {now.astimezone(IST).strftime('%d %b %Y, %I:%M %p')}; Request Status: Pending HR Admin Approval. This request has been forwarded to HR Admin for approval. Please review the information.",
        f"weekly_off_manager_info:{inserted.inserted_id}:{manager['_id']}",
        [str(manager["_id"])],
        "WEEKLY_OFF_REQUEST",
        {"weekly_off_request_id": str(inserted.inserted_id)},
    )
    _notify(
        "Weekly Off Approval Required",
        f"{user.get('name', 'Employee')} ({employee_id}) requested a Weekly Off on {requested_iso}, adjacent to {holiday_name} on {payload.holiday_date.isoformat()}. HR Admin approval is required.",
        f"weekly_off_hr_approval:{inserted.inserted_id}",
        [str(item["_id"]) for item in admins],
        "WEEKLY_OFF_REQUEST",
        {"weekly_off_request_id": str(inserted.inserted_id)},
    )
    return _serialize_request(row)


@router.get("/api/weekly-off/my-requests")
def my_weekly_off_requests(authorization: str | None = Header(default=None)):
    user = _auth(authorization)
    rows = requests.find({"user_id": str(user["_id"])}).sort("submitted_at", -1)
    return {"items": [_serialize_request(row) for row in rows]}


@router.get("/api/weekly-off/requests")
def list_weekly_off_requests(
    authorization: str | None = Header(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None),
    department: str | None = Query(default=None),
):
    user = _auth(authorization)
    if not _is_admin(user):
        raise HTTPException(403, "Only HR Admin can view all Weekly Off requests.")
    query = {}
    if status_filter and status_filter.casefold() != "all":
        query["status"] = status_filter.title()
    if department:
        query["department"] = department
    if search:
        query["$or"] = [
            {"employee_name": {"$regex": search, "$options": "i"}},
            {"employee_id": {"$regex": search, "$options": "i"}},
        ]
    rows = requests.find(query).sort("submitted_at", -1)
    return {"items": [_serialize_request(row) for row in rows]}


@router.put("/api/weekly-off/requests/{request_id}/decision")
def decide_weekly_off_request(request_id: str, payload: DecisionPayload, authorization: str | None = Header(default=None)):
    admin = _auth(authorization)
    if not _is_admin(admin):
        raise HTTPException(403, "Only HR Admin can approve or reject Weekly Off requests.")
    if payload.action not in {"approve", "reject"}:
        raise HTTPException(422, "Action must be approve or reject.")
    if not ObjectId.is_valid(request_id):
        raise HTTPException(400, "Invalid Weekly Off request ID.")
    row = requests.find_one({"_id": ObjectId(request_id)})
    if not row:
        raise HTTPException(404, "Weekly Off request not found.")
    if row.get("status") != "Pending":
        raise HTTPException(409, "This Weekly Off request has already been reviewed.")
    now = _now()
    approved = payload.action == "approve"
    if approved:
        employee = users.find_one({"_id": ObjectId(row["user_id"]), "is_active": True})
        if not employee:
            raise HTTPException(404, "The employee is no longer active.")
        locked = _payroll_locked(row.get("employee_id", ""), row["requested_date"][:7])
        if locked:
            raise HTTPException(409, f"Cannot apply Weekly Off because payroll is {locked}.")
        if attendance.find_one({"user_id": row["user_id"], "attendance_date": row["requested_date"]}):
            raise HTTPException(409, "Attendance was created after submission. The existing attendance record was preserved.")
        # Reuse the established attendance application routine and its audit/entitlement checks.
        from app.weekly_off_selection import _apply_weekly_off
        request_doc = {
            "_id": row["_id"],
            "user_id": row["user_id"],
            "employee_id": row.get("employee_id", ""),
            "request_number": row["request_number"],
            "attendance_dates": [row["requested_date"]],
            "periods": [row["requested_date"][:7]],
            "dates": [{
                "attendance_date": row["requested_date"],
                "original_status": "Not Marked",
                "original_attendance": None,
            }],
        }
        _apply_weekly_off(request_doc, admin, "HR_ADMIN_HOLIDAY_ADJACENT")
    result = requests.update_one(
        {"_id": row["_id"], "status": "Pending"},
        {"$set": {
            "status": "Approved" if approved else "Rejected",
            "reviewed_at": now,
            "reviewed_by": str(admin["_id"]),
            "reviewed_by_name": admin.get("name", ""),
            "remarks": payload.remarks.strip(),
        }},
    )
    if not result.modified_count:
        raise HTTPException(409, "This request was updated by another administrator. Refresh and try again.")
    status_text = "approved" if approved else "rejected"
    _notify(
        f"Weekly Off Request {status_text.title()}",
        f"Your Weekly Off request for {row['requested_date']} was {status_text} by HR Admin. Remarks: {payload.remarks.strip() or 'No remarks provided.'}",
        f"weekly_off_employee_decision:{request_id}:{status_text}",
        [row["user_id"]],
        "WEEKLY_OFF_APPROVED" if approved else "WEEKLY_OFF_REJECTED",
        {"weekly_off_request_id": request_id},
    )
    _notify(
        f"Team Member Weekly Off Request {status_text.title()}",
        f"{row.get('employee_name')} ({row.get('employee_id')}) Weekly Off request for {row['requested_date']} was {status_text} by HR Admin.",
        f"weekly_off_manager_decision:{request_id}:{status_text}",
        [row["reporting_manager_id"]],
        "WEEKLY_OFF_APPROVED" if approved else "WEEKLY_OFF_REJECTED",
        {"weekly_off_request_id": request_id},
    )
    return {"message": f"Weekly Off request {status_text}.", "item": _serialize_request(requests.find_one({"_id": row["_id"]}))}




def _birthday_company_name(employee: dict, employee_detail: dict) -> str:
    """Resolve the employee's configured company/legal entity without guessing a branch."""
    companies = db["companies"]
    employee_master_collection = db["employees"]
    employee_code = str(employee.get("employee_id") or "")
    employee_master = employee_master_collection.find_one({"employee_id": employee_code}) if employee_code else None
    if employee_master is None and ObjectId.is_valid(employee_code):
        employee_master = employee_master_collection.find_one({"_id": ObjectId(employee_code)})
    employee_master = employee_master or {}
    aliases = {str(employee.get("_id") or ""), employee_code}
    if employee_master.get("_id"):
        aliases.add(str(employee_master["_id"]))
    if employee_detail.get("employee_id"):
        aliases.add(str(employee_detail["employee_id"]))
    if employee_detail.get("_id"):
        aliases.add(str(employee_detail["_id"]))
    aliases.discard("")

    company = None
    company_id = (
        employee.get("company_id") or employee_detail.get("company_id")
        or employee_master.get("company_id") or employee.get("legal_entity_id")
        or employee_detail.get("legal_entity_id")
    )
    if company_id and ObjectId.is_valid(str(company_id)):
        company = companies.find_one({"_id": ObjectId(str(company_id)), "is_active": {"$ne": False}})
    if company is None and aliases:
        company = companies.find_one({
            "is_active": {"$ne": False},
            "employee_ids": {"$in": list(aliases)},
        })
    if company is None:
        location = str(
            employee.get("work_location") or employee_detail.get("work_location")
            or employee_master.get("work_location") or ""
        ).strip()
        if location:
            import re
            company = companies.find_one({
                "is_active": {"$ne": False},
                "$or": [
                    {"branch": {"$regex": f"^{re.escape(location)}$", "$options": "i"}},
                    {"location": {"$regex": f"^{re.escape(location)}$", "$options": "i"}},
                    {"branch_code": location},
                ],
            })
    if company is None:
        active = list(companies.find({"is_active": {"$ne": False}}).limit(2))
        if len(active) == 1:
            company = active[0]
    if not company:
        return "the organisation"
    return str(
        company.get("company") or company.get("company_name")
        or company.get("legal_entity") or company.get("name") or "the organisation"
    ).strip() or "the organisation"


def _birthday_for_year(birth_date: date, year: int):
    try:
        return date(year, birth_date.month, birth_date.day)
    except ValueError:
        # Celebrate 29 February birthdays on 28 February in non-leap years.
        return date(year, 2, 28)


def run_birthday_notification_sweep(today: date | None = None):
    """Idempotent sweep; safe to run every minute and from multiple workers."""
    today = today or datetime.now(IST).date()
    generated = {"reminders": 0, "announcements": 0}
    active_users = list(users.find({"is_active": True}))
    admins = [str(u["_id"]) for u in active_users if _role(u) in {"hr admin", "administrator"}]
    for employee in active_users:
        detail = _employee_details(employee)
        raw_dob = detail.get("date_of_birth")
        if isinstance(raw_dob, datetime):
            raw_dob = raw_dob.date()
        elif isinstance(raw_dob, str):
            try:
                raw_dob = date.fromisoformat(raw_dob[:10])
            except ValueError:
                raw_dob = None
        if not isinstance(raw_dob, date):
            continue
        birthday = _birthday_for_year(raw_dob, today.year)
        days_left = (birthday - today).days
        employee_id = str(employee.get("employee_id") or "")
        department = detail.get("department") or employee.get("department") or "Not specified"
        name = employee.get("name") or "Team Member"
        birthday_label = birthday.strftime("%d %B %Y")
        event_id = f"{employee['_id']}:{today.year}"
        if days_left in (1, 2):
            manager_id = _manager_id(employee)
            target_ids = list(dict.fromkeys(([manager_id] if manager_id and manager_id in {str(u['_id']) for u in active_users} else []) + admins))
            for recipient_id in target_ids:
                if birthday_ack.find_one({"event_key": event_id, "recipient_id": recipient_id, "acknowledged": True}):
                    continue
                daily_key = f"birthday_reminder:{event_id}:{recipient_id}:{today.isoformat()}"
                if notifications.find_one({"event_key": daily_key}, {"_id": 1}):
                    continue
                _notify(
                    "Upcoming Employee Birthday – 2 Days Remaining",
                    f"Birthday Reminder! {name}'s birthday is coming up on {birthday_label}. Employee Name: {name}; Employee ID / Roll Number: {employee_id}; Department: {department}; Birthday Date: {birthday.strftime('%d %B')}. Please remember the upcoming birthday and join us in wishing your team member!",
                    daily_key,
                    [recipient_id],
                    "BIRTHDAY_REMINDER",
                    {"birthday_event_id": event_id, "birthday_employee_id": str(employee["_id"])},
                )
                generated["reminders"] += 1
        elif days_left == 0:
            announcement_key = f"birthday_announcement:{event_id}"
            company_name = _birthday_company_name(employee, detail)
            personal_key = f"birthday_personal:{event_id}"
            _notify(
                f"🎉 Happy Birthday, {name}!",
                (
                    f"Dear {name},\n\nWarmest birthday wishes to you!\n\n"
                    f"On behalf of everyone at {company_name}, we are delighted to celebrate your special day "
                    "and extend our sincere wishes for happiness, good health and continued success.\n\n"
                    "We sincerely appreciate your dedication, commitment, hard work and valuable contributions "
                    "to our organisation. Your efforts are an important part of our company's growth and success.\n\n"
                    "May the year ahead bring you new opportunities, professional achievements, personal happiness "
                    "and many memorable moments.\n\nWe wish you a wonderful birthday and a successful year ahead.\n\n"
                    f"With warm regards,\n{company_name}\nManagement & Team"
                ),
                personal_key,
                [str(employee["_id"])],
                "BIRTHDAY_PERSONAL_GREETING",
                {"birthday_event_id": event_id, "birthday_employee_id": str(employee["_id"])},
            )
            _notify(
                f"Happy Birthday, {name}! 🎂",
                f"🎉 Happy Birthday, {name}! 🎂\n\nToday is the birthday of our wonderful team member!\n\nEmployee Details:\nName: {name}\nEmployee ID: {employee_id}\nDepartment: {department}\nBirthday Date: {birthday.strftime('%d %B')}\n\nLet's take a moment to celebrate and wish {name} a wonderful birthday filled with happiness, success and good health.\n\nWishing you a fantastic year ahead!\n\nHappy Birthday! 🎈🎁",
                announcement_key,
                [str(u["_id"]) for u in active_users if str(u.get("_id")) != str(employee["_id"])],
                "BIRTHDAY_ANNOUNCEMENT",
                {"birthday_event_id": event_id, "birthday_employee_id": str(employee["_id"])},
            )
            generated["announcements"] += 1
    return generated


@router.post("/api/birthday/reminders/{event_id}/acknowledge")
def acknowledge_birthday_reminder(event_id: str, authorization: str | None = Header(default=None)):
    user = _auth(authorization)
    # event_id is employee ObjectId + birthday year; only the intended reminder recipients can acknowledge.
    parts = event_id.split(":")
    if len(parts) != 2 or not ObjectId.is_valid(parts[0]) or not parts[1].isdigit():
        raise HTTPException(400, "Invalid birthday reminder event.")
    employee_id, year = parts
    employee = users.find_one({"_id": ObjectId(employee_id), "is_active": True})
    if not employee:
        raise HTTPException(404, "Birthday employee not found.")
    intended = _role(user) in {"hr admin", "administrator"} or _manager_id(employee) == str(user["_id"])
    if not intended:
        raise HTTPException(403, "You are not an intended recipient of this birthday reminder.")
    key = f"{employee_id}:{year}"
    birthday_ack.update_one(
        {"event_key": key, "recipient_id": str(user["_id"])},
        {"$set": {"acknowledged": True, "acknowledged_at": _now()}},
        upsert=True,
    )
    return {"message": "Birthday reminder acknowledged."}
