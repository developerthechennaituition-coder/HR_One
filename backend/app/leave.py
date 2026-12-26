from __future__ import annotations

import csv
import io
import calendar
import base64
import binascii
import logging
import re
from app.timezone import ORG_TIMEZONE
from datetime import date, datetime, timedelta, timezone
from typing import Any

from bson import ObjectId
from bson.binary import Binary
from fastapi import APIRouter, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, field_validator
from pymongo.errors import DuplicateKeyError
from pymongo import ReturnDocument

from app.attendance import (
    CALENDAR_FORWARD_DAYS,
    COMPANY_START_TIME,
    WEEKDAY_NAMES,
    attendance_collection,
    company_now,
    company_weekly_off_weekdays,
    employee_joining_date,
    leave_cancel_deadline,
    remove_leave_attendance,
    sync_leave_for_today,
)
from app.db.mongodb import db
from app.bulk_actions import BULK_APPROVE_DEFAULT_REMARKS, BulkDecisionPayload, run_bulk
from app.session import authenticate_token

router = APIRouter(prefix="/api/leave", tags=["Leave Management"])

leave_types_collection = db["leave_types"]
leave_policies_collection = db["leave_policies"]
leave_balances_collection = db["leave_balances"]
leave_requests_collection = db["leave_requests"]
users_collection = db["users"]
employee_details_collection = db["employee_details"]
holidays_collection = db["holidays"]
employee_holiday_calendars_collection = db["employee_holiday_calendars"]
leave_notifications_collection = db["leave_notifications"]
permission_requests_collection = db["permission_requests"]
notification_sequences_collection = db["notification_sequences"]
audit_logs_collection = db["audit_logs"]
leave_ml_carryforwards_collection = db["leave_ml_carryforwards"]
leave_ml_cycles_collection = db["leave_ml_cycles"]
# Atomic per-employee/per-month CL request claims prevent concurrent duplicate reservations.
leave_cl_monthly_claims_collection = db["leave_cl_monthly_claims"]
logger = logging.getLogger(__name__)

APPROVER_ROLES = {"hr admin", "administrator", "hr manager"}
# Medical Leave (code ML) supports policy-controlled supporting documents; allocation is policy-configurable.
MEDICAL_LEAVE_CODE = "ML"
# Legacy attendance-correction requests retain their one-day/month ML correction cap.
# New CL/ML leave applications use the Leave Management balance and six-month ML ledger.
MEDICAL_LEAVE_DAYS_PER_MONTH = 1
HR_ADMIN_ROLE = "hr admin"
# The HOD role keeps its stored identifier "HR Manager" (permissions and
# role_id depend on it); only the displayed label is "HOD".
HOD_ROLE = "hr manager"
# permission_requests rows created by the WFH late check-in flow ("Late Permission").
WFH_LATE_PERMISSION_REQUEST_TYPE = "wfh_late_check_in"
PENDING_STATUSES = ("pending", "pending_hr_admin")
# Approval stage -> (assignment field on the user, required approver role, label).
APPROVAL_STAGES: dict[str, tuple[str, str | None, str]] = {
    "reporting_manager": ("reporting_manager_id", None, "Reporting Manager"),
    "line_manager": ("line_manager_id", None, "Line Manager"),
    "hod": ("hod_id", HOD_ROLE, "HOD"),
    "hr_admin": ("hr_admin_id", HR_ADMIN_ROLE, "HR Admin"),
}


class LeaveTypeCreate(BaseModel):
    code: str = Field(min_length=1, max_length=20)
    name: str = Field(min_length=1, max_length=100)
    description: str | None = None
    is_paid: bool = True
    allow_half_day: bool = True
    requires_attachment: bool = False
    is_active: bool = True

    @field_validator("code", "name")
    @classmethod
    def clean_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class LeavePolicyCreate(BaseModel):
    leave_type_id: str = Field(min_length=1)
    annual_entitlement: float = Field(default=0, ge=0)
    allocation_period: str = "annual"
    monthly_entitlement: float = Field(default=0, ge=0)
    is_unlimited: bool = False
    eligible_work_stages: list[str] = Field(default_factory=lambda: ["Probation", "Employee"])
    carry_forward_allowed: bool = False
    max_carry_forward: float = Field(default=0, ge=0)
    accrual_enabled: bool = False
    accrual_frequency: str = "annual"
    is_active: bool = True

    @field_validator("allocation_period")
    @classmethod
    def valid_allocation_period(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"monthly", "annual", "unlimited"}:
            raise ValueError("Allocation period must be monthly, annual or unlimited")
        return value

    @field_validator("eligible_work_stages")
    @classmethod
    def valid_eligible_stages(cls, value: list[str]) -> list[str]:
        allowed = {"Probation", "Employee", "Internship"}
        cleaned = list(dict.fromkeys(str(item).strip().title() for item in value if str(item).strip()))
        if not set(cleaned).issubset(allowed):
            raise ValueError("Eligible Work Stages may contain only Probation, Employee, or Internship.")
        return cleaned

    @field_validator("accrual_frequency")
    @classmethod
    def valid_frequency(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"annual", "monthly", "quarterly"}:
            raise ValueError("Accrual frequency must be annual, monthly or quarterly")
        return value


class LeaveApplicationCreate(BaseModel):
    leave_type_id: str = Field(min_length=1)
    from_date: date
    to_date: date
    day_part: str = "full_day"
    reason: str = Field(min_length=1, max_length=1000)
    attachment_name: str | None = Field(default=None, max_length=255)
    attachment_content_base64: str | None = Field(default=None, max_length=7_000_000)
    attachment_content_type: str | None = Field(default=None, max_length=100)
    supporting_document_days: int = Field(default=3, ge=1, le=3)

    @field_validator("reason")
    @classmethod
    def clean_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Reason is required")
        return value

    @field_validator("day_part")
    @classmethod
    def valid_day_part(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in {"full_day", "first_half", "second_half"}:
            raise ValueError("Invalid day part")
        return value


class LeaveDecisionPayload(BaseModel):
    remarks: str | None = Field(default=None, max_length=1000)


class SupportingDocumentPayload(BaseModel):
    attachment_name: str = Field(min_length=1, max_length=255)
    attachment_content_base64: str = Field(min_length=1, max_length=7_000_000)
    attachment_content_type: str | None = Field(default=None, max_length=100)
    remarks: str | None = Field(default=None, max_length=1000)


class LeaveTypeUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    is_paid: bool | None = None
    allow_half_day: bool | None = None
    requires_attachment: bool | None = None
    is_active: bool | None = None


class LeavePolicyUpdate(BaseModel):
    annual_entitlement: float | None = Field(default=None, ge=0)
    allocation_period: str | None = None
    monthly_entitlement: float | None = Field(default=None, ge=0)
    is_unlimited: bool | None = None
    eligible_work_stages: list[str] | None = None
    carry_forward_allowed: bool | None = None
    max_carry_forward: float | None = Field(default=None, ge=0)
    accrual_enabled: bool | None = None
    accrual_frequency: str | None = None
    is_active: bool | None = None

    @field_validator("allocation_period")
    @classmethod
    def valid_update_allocation_period(cls, value: str | None) -> str | None:
        if value is None: return None
        value = value.strip().lower()
        if value not in {"monthly", "annual", "unlimited"}:
            raise ValueError("Allocation period must be monthly, annual or unlimited")
        return value

    @field_validator("eligible_work_stages")
    @classmethod
    def valid_update_eligible_stages(cls, value: list[str] | None) -> list[str] | None:
        if value is None: return None
        allowed = {"Probation", "Employee", "Internship"}
        cleaned = list(dict.fromkeys(str(item).strip().title() for item in value if str(item).strip()))
        if not set(cleaned).issubset(allowed):
            raise ValueError("Eligible Work Stages may contain only Probation, Employee, or Internship.")
        return cleaned

    @field_validator("accrual_frequency")
    @classmethod
    def valid_frequency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().lower()
        if value not in {"annual", "monthly", "quarterly"}:
            raise ValueError("Accrual frequency must be annual, monthly or quarterly")
        return value


class LeaveCompanyPolicy(BaseModel):
    weekly_offs_per_month: int = Field(default=4, ge=1, le=4)
    # Configured by HR Admin; no weekday is a weekly off until HR selects one.
    weekly_off_weekdays: list[str] = Field(default_factory=list, max_length=6)
    probation_period_months: int = Field(default=3, ge=0, le=24)
    sick_leave_after_probation: float = Field(default=1, ge=0)
    sick_leave_before_probation_allowed: bool = False
    one_day_approver: str = "reporting_manager"
    continuous_two_day_leave_allowed: bool = True
    more_than_two_days_approver: str = "hr_admin"
    medical_certificate_required: bool = True
    religion_holidays_enabled: bool = True

    @field_validator("weekly_off_weekdays")
    @classmethod
    def validate_weekdays(cls, value: list[str]) -> list[str]:
        days = {str(item).strip().lower() for item in value}
        if not days <= set(WEEKDAY_NAMES):
            raise ValueError("Weekly off days must be valid weekdays.")
        return [day for day in WEEKDAY_NAMES if day in days]

    @field_validator("one_day_approver", "more_than_two_days_approver")
    @classmethod
    def validate_approver(cls, value: str) -> str:
        value = value.strip().lower()
        allowed = {"reporting_manager", "hr_admin"}
        if value not in allowed:
            raise ValueError("Approver must be reporting_manager or hr_admin.")
        return value


def ensure_leave_indexes() -> None:
    leave_types_collection.create_index("code", unique=True)
    leave_policies_collection.create_index("leave_type_id", unique=True)
    leave_balances_collection.create_index(
        [("user_id", 1), ("leave_type_id", 1), ("year", 1)], unique=True
    )
    leave_ml_carryforwards_collection.create_index([("user_id", 1), ("month", 1)], unique=True)
    leave_ml_cycles_collection.create_index([("user_id", 1), ("cycle_start", 1)], unique=True)
    leave_cl_monthly_claims_collection.create_index([("user_id", 1), ("leave_type_id", 1), ("month", 1)], unique=True)
    leave_cl_monthly_claims_collection.create_index("request_id")
    leave_requests_collection.create_index([("user_id", 1), ("created_at", -1)])
    leave_requests_collection.create_index([("status", 1), ("created_at", -1)])
    leave_requests_collection.create_index([("user_id", 1), ("from_date", 1), ("to_date", 1)])
    leave_notifications_collection.create_index("leave_notification_id", unique=True)
    permission_requests_collection.create_index([("user_id", 1), ("permission_date", -1)])
    permission_requests_collection.create_index([("status", 1), ("reporting_manager_id", 1)])
    leave_notifications_collection.create_index([("recipient_user_id", 1), ("is_read", 1), ("created_at", -1)])
    audit_logs_collection.create_index([("created_at", -1)])
    existing_ids = [
        record.get("leave_notification_id", "")
        for record in leave_notifications_collection.find({}, {"leave_notification_id": 1})
    ]
    maximum_id = max(
        (int(value[1:]) for value in existing_ids if value.startswith("L") and value[1:].isdigit()),
        default=0,
    )
    notification_sequences_collection.update_one(
        {"_id": "leave_notification"},
        {"$max": {"value": maximum_id}},
        upsert=True,
    )
    # EL is retired from the live module. Historical requests/balances remain intact.
    leave_types_collection.update_many({"code": "EL"}, {"$set": {"is_active": False, "updated_at": datetime.now(timezone.utc)}})
    leave_types_collection.update_many({"code": {"$in": ["CL", "ML"]}}, {"$set": {"is_paid": True}})
    leave_types_collection.update_many({"code": "LOP"}, {"$set": {"is_paid": False}})
    company_policy_defaults = LeaveCompanyPolicy().model_dump()
    leave_policies_collection.update_one(
        {"leave_type_id": "__company_policy__"},
        {
            "$setOnInsert": {
                "leave_type_id": "__company_policy__",
                **company_policy_defaults,
                "created_at": datetime.now(timezone.utc),
            },
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
        upsert=True,
    )
    # One-time migration from the old single weekly_off_weekday field. Its
    # "sunday" value was a seeded default, so only an HR-chosen other day is kept.
    legacy_policy = leave_policies_collection.find_one(
        {"leave_type_id": "__company_policy__", "weekly_off_weekdays": {"$exists": False}}
    )
    if legacy_policy:
        legacy_day = str(legacy_policy.get("weekly_off_weekday") or "").strip().lower()
        leave_policies_collection.update_one(
            {"_id": legacy_policy["_id"]},
            {
                "$set": {"weekly_off_weekdays": [legacy_day] if legacy_day in WEEKDAY_NAMES and legacy_day != "sunday" else []},
                "$unset": {"weekly_off_weekday": ""},
            },
        )

    defaults = [
        {"code": "CL", "name": "Casual Leave", "description": "Casual leave", "is_paid": True, "allow_half_day": True, "requires_attachment": False, "is_active": True},
        {"code": MEDICAL_LEAVE_CODE, "name": "Medical Leave", "description": "Medical leave funded by unused monthly Casual Leave within a six-month cycle", "is_paid": True, "allow_half_day": True, "requires_attachment": False, "is_active": True},
        {"code": "LOP", "name": "Loss of Pay", "description": "Leave without pay", "is_paid": False, "allow_half_day": True, "requires_attachment": False, "is_active": True},
    ]
    default_entitlements = {"CL": 12, MEDICAL_LEAVE_CODE: 0, "LOP": 0}
    now = datetime.now(timezone.utc)
    _migrate_sl_to_medical_leave(now)
    for item in defaults:
        leave_types_collection.update_one(
            {"code": item["code"]},
            {"$setOnInsert": {**item, "created_at": now, "updated_at": now}},
            upsert=True,
        )
    for code, entitlement in default_entitlements.items():
        leave_type = leave_types_collection.find_one({"code": code})
        if not leave_type:
            continue
        leave_type_id = str(leave_type["_id"])
        defaults_for_type = {
            "leave_type_id": leave_type_id, "annual_entitlement": entitlement,
            "carry_forward_allowed": False, "max_carry_forward": 0,
            "accrual_enabled": False, "accrual_frequency": "annual",
            "is_active": True, "created_at": now, "updated_at": now,
        }
        if code == "CL":
            defaults_for_type.update({"allocation_period": "monthly", "monthly_entitlement": max(entitlement / 12, 0)})
        elif code == MEDICAL_LEAVE_CODE:
            defaults_for_type.update({"allocation_period": "annual", "monthly_entitlement": 0})
        leave_policies_collection.update_one(
            {"leave_type_id": leave_type_id},
            {"$setOnInsert": defaults_for_type},
            upsert=True,
        )
        if code == "CL":
            existing_policy = leave_policies_collection.find_one({"leave_type_id": leave_type_id}) or {}
            if existing_policy.get("allocation_period") != "monthly" or "monthly_entitlement" not in existing_policy:
                monthly = float(existing_policy.get("monthly_entitlement", 0) or 0)
                if "monthly_entitlement" not in existing_policy or monthly <= 0:
                    annual_value = float(existing_policy.get("annual_entitlement", entitlement) or entitlement)
                    monthly = round(annual_value / 12, 2)
                leave_policies_collection.update_one(
                    {"leave_type_id": leave_type_id},
                    {"$set": {"allocation_period": "monthly", "monthly_entitlement": monthly, "updated_at": now}},
                )


def _migrate_sl_to_medical_leave(now: datetime) -> None:
    """Replace the retired SL leave type with ML (Medical Leave). Idempotent."""
    medical = leave_types_collection.find_one({"code": MEDICAL_LEAVE_CODE})
    for retired in list(leave_types_collection.find({"code": "SL"})):
        if not medical:
            # Keep the same _id so balances, policies and requests stay linked.
            leave_types_collection.update_one(
                {"_id": retired["_id"]},
                {"$set": {"code": MEDICAL_LEAVE_CODE, "name": "Medical Leave", "description": "Medical leave - 1 day per month", "updated_at": now}},
            )
            medical = leave_types_collection.find_one({"_id": retired["_id"]})
            continue
        retired_id, medical_id = str(retired["_id"]), str(medical["_id"])
        leave_requests_collection.update_many({"leave_type_id": retired_id}, {"$set": {"leave_type_id": medical_id}})
        for balance in leave_balances_collection.find({"leave_type_id": retired_id}):
            used, pending = float(balance.get("used", 0)), float(balance.get("pending", 0))
            if used or pending:
                _ensure_balance(balance["user_id"], medical_id, int(balance["year"]))
                leave_balances_collection.update_one(
                    {"user_id": balance["user_id"], "leave_type_id": medical_id, "year": balance["year"]},
                    {"$inc": {"used": used, "pending": pending}, "$set": {"updated_at": now}},
                )
            leave_balances_collection.delete_one({"_id": balance["_id"]})
        leave_policies_collection.delete_many({"leave_type_id": retired_id})
        leave_types_collection.delete_one({"_id": retired["_id"]})
    db["attendance"].update_many({"leave_type_code": "SL"}, {"$set": {"leave_type_code": MEDICAL_LEAVE_CODE}})


def _serialize(record: dict[str, Any]) -> dict[str, Any]:
    result = dict(record)
    if "_id" in result:
        result["id"] = str(result.pop("_id"))
    for key, value in list(result.items()):
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            result[key] = value.isoformat()
        elif isinstance(value, ObjectId):
            result[key] = str(value)
    return result


def _parse_object_id(raw_id: str, name: str = "id") -> ObjectId:
    if not ObjectId.is_valid(raw_id):
        raise HTTPException(status_code=400, detail=f"Invalid {name}")
    return ObjectId(raw_id)


def _current_user(authorization: str | None) -> dict[str, Any]:
    if not isinstance(authorization, str) or not authorization:
        raise HTTPException(status_code=401, detail="Authentication required")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Authentication required")
    user = authenticate_token(token.strip())
    if not user:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    return user


def _is_admin_or_hr(user: dict[str, Any]) -> bool:
    return str(user.get("role", "")).strip().lower() in APPROVER_ROLES


def _is_hr_admin(user: dict[str, Any]) -> bool:
    return str(user.get("role", "")).strip().lower() == HR_ADMIN_ROLE


def _company_policy() -> dict[str, Any]:
    record = leave_policies_collection.find_one({"leave_type_id": "__company_policy__"})
    defaults = LeaveCompanyPolicy().model_dump()
    return {**defaults, **(record or {})}


def _get_reporting_manager_id(user: dict[str, Any]) -> str | None:
    manager_id = user.get("reporting_manager_id")
    if manager_id:
        return str(manager_id)
    details = employee_details_collection.find_one(
        {"user_id": str(user["_id"])},
        {"reporting_manager_id": 1},
    )
    manager_id = details.get("reporting_manager_id") if details else None
    return str(manager_id) if manager_id else None


def _direct_report_ids(manager_id: str) -> set[str]:
    manager_ids: list[str | ObjectId] = [manager_id]
    if ObjectId.is_valid(manager_id):
        manager_ids.append(ObjectId(manager_id))
    report_ids = {
        str(record["_id"])
        for record in users_collection.find(
            {"is_active": True, "reporting_manager_id": {"$in": manager_ids}},
            {"_id": 1},
        )
    }
    detail_records = employee_details_collection.find(
        {"reporting_manager_id": {"$in": manager_ids}},
        {"user_id": 1},
    )
    for record in detail_records:
        employee_id = str(record.get("user_id", ""))
        if not ObjectId.is_valid(employee_id):
            continue
        employee = users_collection.find_one(
            {"_id": ObjectId(employee_id), "is_active": True},
            {"_id": 1},
        )
        if employee:
            report_ids.add(employee_id)
    return report_ids


def _applicant_category(user: dict[str, Any]) -> str:
    """Role precedence for routing: HR Admin > HOD > Reporting Manager > employee.

    A Reporting Manager is anyone with at least one active direct report
    (the existing Team Members rule), whatever their stored role.
    """
    if _is_hr_admin(user):
        return "hr_admin"
    if str(user.get("role", "")).strip().lower() == HOD_ROLE:
        return "hod"
    if _direct_report_ids(str(user["_id"])):
        return "reporting_manager"
    return "employee"


def _required_approval_stages(category: str, days: float) -> list[str]:
    """Ordered approval chain based on requested working days."""
    stages = ["reporting_manager", "line_manager"]
    if days > 1:
        stages.append("hod")
    if days > 2:
        stages.append("hr_admin")
    return stages


def _resolve_stage_approver(user: dict[str, Any], stage: str, duration: str, status_code: int = 400) -> dict[str, Any]:
    if stage == "reporting_manager":
        approver_id = _get_reporting_manager_id(user)
    elif stage == "line_manager":
        manager_id = _get_reporting_manager_id(user)
        manager = users_collection.find_one({"_id": ObjectId(manager_id)}) if manager_id and ObjectId.is_valid(manager_id) else None
        approver_id = _get_reporting_manager_id(manager) if manager else None
    else:
        field, required_role, label = APPROVAL_STAGES[stage]
        approver_id = str(user[field]) if user.get(field) else None
    label = APPROVAL_STAGES[stage][2]
    required_role = APPROVAL_STAGES[stage][1]
    if not approver_id or not ObjectId.is_valid(str(approver_id)):
        raise HTTPException(status_code=status_code, detail=f"No {label} is assigned to approve {duration}. Please ask HR Admin to assign a valid {label} in your employee details.")
    approver = users_collection.find_one({"_id": ObjectId(str(approver_id)), "is_active": True})
    if not approver or str(approver_id) == str(user["_id"]) or (required_role and str(approver.get("role", "")).strip().lower() != required_role):
        raise HTTPException(status_code=status_code, detail=f"The assigned {label} cannot approve {duration}: the account is inactive, does not have the {label} role, or is the applicant. Please ask HR Admin to assign a valid {label} in your employee details.")
    return approver


def _resolve_chain_with_line_manager_fallback(
    user: dict[str, Any], stages: list[str], duration: str, status_code: int = 400,
    hr_admin_fallback: bool = False,
) -> list[dict[str, str]]:
    """Resolve an approval chain, substituting HOD when the line manager is absent/inactive.

    Existing later stages are preserved; HOD is added only when it is the fallback
    authority for an otherwise two-stage chain. Duplicate approvers are omitted.
    With ``hr_admin_fallback`` a missing/inactive HOD is in turn replaced by the
    employee's assigned HR Admin, so the request goes on to the next approver
    instead of being held (every workflow on this hierarchy: Leave, Permission,
    WFH Late Permission, Weekly Off and Time Adjustment).
    """
    resolved: list[dict[str, str]] = []
    effective_stages = list(stages)
    if "line_manager" in effective_stages:
        try:
            line_manager = _resolve_stage_approver(user, "line_manager", duration, status_code=status_code)
            line_manager_id = str(line_manager["_id"])
        except HTTPException:
            line_manager = None
            line_manager_id = ""
        reporting_id = _get_reporting_manager_id(user)
        if line_manager and str(line_manager.get("_id")) == str(reporting_id or ""):
            line_manager = None
        if not line_manager:
            effective_stages.remove("line_manager")
            if "hod" not in effective_stages:
                insert_at = effective_stages.index("reporting_manager") + 1 if "reporting_manager" in effective_stages else 0
                effective_stages.insert(insert_at, "hod")
    for stage in effective_stages:
        if stage == "line_manager" and line_manager:
            approver = line_manager
        else:
            try:
                approver = _resolve_stage_approver(user, stage, duration, status_code=status_code)
            except HTTPException as exc:
                if not (hr_admin_fallback and stage == "hod"):
                    raise
                if "hr_admin" in effective_stages:
                    continue  # No HOD: HR Admin is already the next approver.
                try:
                    approver = _resolve_stage_approver(user, "hr_admin", duration, status_code=status_code)
                except HTTPException as hr_exc:
                    raise HTTPException(status_code=status_code, detail=f"{exc.detail} {hr_exc.detail}") from hr_exc
                stage = "hr_admin"
        approver_id = str(approver["_id"])
        if any(item["approver_id"] == approver_id for item in resolved):
            continue
        resolved.append({
            "stage": stage, "approver_id": approver_id,
            "approver_name": approver.get("name", ""),
            "approver_employee_id": approver.get("employee_id", ""),
        })
    return resolved


def resolve_leave_approval_chain(user: dict[str, Any], days: float) -> list[dict[str, str]]:
    return _resolve_chain_with_line_manager_fallback(
        user, _required_approval_stages(_applicant_category(user), days),
        f"{days:g} day(s) of leave", hr_admin_fallback=True,
    )


def resolve_leave_approver(user: dict[str, Any], days: float) -> tuple[str, dict[str, Any]]:
    first = resolve_leave_approval_chain(user, days)[0]
    approver = users_collection.find_one({"_id": ObjectId(first["approver_id"]), "is_active": True})
    return first["stage"], approver


def resolve_permission_approval_chain(user: dict[str, Any]) -> list[dict[str, str]]:
    return _resolve_chain_with_line_manager_fallback(
        user, ["reporting_manager", "line_manager"], "permission requests", status_code=422,
        hr_admin_fallback=True,
    )


def resolve_wfh_late_check_in_approval_chain(user: dict[str, Any]) -> list[dict[str, str]]:
    """WFH late check-in has exactly one final approver after the reporting manager."""
    return _resolve_chain_with_line_manager_fallback(
        user, ["reporting_manager", "line_manager"], "WFH late check-in permission", status_code=422,
        hr_admin_fallback=True,
    )


def resolve_permission_approver(user: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    first = resolve_permission_approval_chain(user)[0]
    approver = users_collection.find_one({"_id": ObjectId(first["approver_id"]), "is_active": True})
    return first["stage"], approver


def _history_entry(action: str, stage: str | None, approver: dict[str, Any] | None, now: datetime, **extra: Any) -> dict[str, Any]:
    return {
        "action": action,
        "stage": stage,
        "approver_id": str(approver["_id"]) if approver else None,
        "approver_name": approver.get("name") if approver else None,
        "at": now,
        **extra,
    }


def _reroute_pending_request(record: dict[str, Any]) -> str:
    """Recalculate the approver of one pending request. Returns the outcome."""
    request_id = str(record["_id"])
    employee_id = str(record.get("user_id", ""))
    employee = users_collection.find_one({"_id": ObjectId(employee_id)}) if ObjectId.is_valid(employee_id) else None
    now = datetime.now(timezone.utc)
    match = {"_id": record["_id"], "status": record.get("status"), "approver_id": record.get("approver_id")}
    try:
        if not employee:
            raise HTTPException(status_code=400, detail="The applicant account is missing.")
        chain = resolve_leave_approval_chain(employee, float(record.get("days", 0)))
        # Keep the request at its place in the chain (a replaced Line Manager /
        # HOD stage moves on to the next approver, not back to the first).
        selected = rerouted_approval_step(chain, record.get("approval_stage"))
        chain, _ = merge_rerouted_chain(
            record.get("approval_chain") or [],
            current_step_index(record.get("approval_chain") or [], record.get("approval_stage"), record.get("approver_id")),
            chain, selected,
        )
        stage = selected["stage"]
        approver = users_collection.find_one({"_id": ObjectId(selected["approver_id"]), "is_active": True})
        if not approver:
            raise HTTPException(status_code=400, detail=f"The assigned {APPROVAL_STAGES[stage][2]} is inactive.")
    except HTTPException as exc:
        # Never auto-approve, reject or hand the request to an arbitrary user.
        if record.get("approver_id") or record.get("routing_problem") != exc.detail:
            leave_requests_collection.update_one(match, {
                "$set": {"approver_id": None, "routing_problem": exc.detail, "updated_at": now},
                "$push": {"approval_history": _history_entry("unassigned", None, None, now, reason=exc.detail)},
            })
            logger.warning("Leave request %s has no valid approver: %s", request_id, exc.detail)
        return "unassigned"
    approver_id = str(approver["_id"])
    if record.get("approver_id") == approver_id and record.get("approval_stage") == stage and record.get("status") == "pending":
        # Same approver now, but later steps may have changed: approval
        # forwards along the stored chain, so keep it current.
        changes: dict[str, Any] = {}
        if _chain_key(record.get("approval_chain")) != _chain_key(chain):
            changes["$set"] = {"approval_chain": chain, "updated_at": now}
        if record.get("routing_problem"):
            changes["$unset"] = {"routing_problem": ""}
        if changes:
            leave_requests_collection.update_one(match, changes)
        return "unchanged"
    result = leave_requests_collection.update_one(match, {
        "$set": {"status": "pending", "approval_stage": stage, "approver_id": approver_id, "approval_chain": chain, "updated_at": now},
        "$unset": {"routing_problem": ""},
        "$push": {"approval_history": _history_entry(
            "reassigned" if record.get("approver_id") else "assigned", stage, approver, now,
            previous_approver_id=record.get("approver_id"),
        )},
    })
    if result.matched_count:
        name = employee.get("name", "Employee")
        _notify(
            approver_id,
            "Leave Request Assigned for Approval",
            f"{name}'s {float(record.get('days', 0)):g} day(s) leave request from {record.get('from_date')} is now assigned to you for {APPROVAL_STAGES[stage][2]} approval.",
            request_id=request_id,
        )
        return "reassigned"
    return "conflict"


def reroute_pending_leave_requests(user_ids: list[str] | set[str]) -> int:
    """Re-evaluate pending leave of these applicants and of requests they approve.

    Called when HR Admin changes reporting assignments, roles or account status.
    Completed requests are never touched.
    """
    ids = sorted({str(value) for value in user_ids if value})
    if not ids:
        return 0
    changed = 0
    for record in list(leave_requests_collection.find({
        "status": {"$in": list(PENDING_STATUSES)},
        "$or": [{"user_id": {"$in": ids}}, {"approver_id": {"$in": ids}}],
    })):
        changed += _reroute_pending_request(record) == "reassigned"
    # Permission, WFH Late Permission and Weekly Off follow the same hierarchy,
    # so every assignment change that re-routes Leave re-routes them too.
    _reroute_related_pending_approvals(ids)
    return changed


STAGE_ORDER = ("reporting_manager", "line_manager", "hod", "hr_admin")


def rerouted_approval_step(chain: list[dict[str, Any]], current_stage: str | None) -> dict[str, Any]:
    """Where a pending request belongs in its re-resolved approval chain.

    The request keeps its current stage when that stage still exists. A request
    already past the first stage stays at the final step, so a Line Manager
    stage becomes the HOD fallback (and vice versa) and an approval already
    given is never asked for again.
    """
    same_stage = next((step for step in chain if step.get("stage") == current_stage), None)
    if same_stage:
        return same_stage
    if not current_stage or current_stage == chain[0].get("stage"):
        return chain[0]
    # The stage was replaced (Line Manager -> HOD -> HR Admin): move to the
    # first later stage of the new chain, never back to an earlier one.
    order = {stage: index for index, stage in enumerate(STAGE_ORDER)}
    current_rank = order.get(current_stage, len(STAGE_ORDER))
    later = next((step for step in chain[1:] if order.get(step.get("stage"), len(STAGE_ORDER)) >= current_rank), None)
    return later or chain[-1]


def current_step_index(chain: list[dict[str, Any]], stage: str | None, approver_id: Any) -> int:
    """Position of a request's current step in its stored chain (0 when unknown)."""
    approver_id = str(approver_id or "")
    exact = next((index for index, step in enumerate(chain)
                  if step.get("stage") == stage and str(step.get("approver_id") or step.get("user_id") or "") == approver_id), -1)
    if exact >= 0:
        return exact
    return next((index for index, step in enumerate(chain) if step.get("stage") == stage), 0)


def merge_rerouted_chain(
    old_chain: list[dict[str, Any]], current_index: int, new_chain: list[dict[str, Any]],
    new_step: dict[str, Any], id_key: str = "approver_id",
) -> tuple[list[dict[str, Any]], int]:
    """Completed steps stay exactly as they were; the rest follows the current hierarchy.

    Re-routing must not rewrite who already approved (the audit trail and the
    "current stage" shown to users are derived from the chain). Later steps
    never ask someone who already approved this request again. Returns the
    merged chain and the index of the current step in it.
    """
    done = list(old_chain[:max(0, min(current_index, len(old_chain)))])
    remaining = new_chain[new_chain.index(new_step):]
    done_ids = {str(step.get(id_key) or "") for step in done}
    later = [step for step in remaining[1:] if str(step.get(id_key) or "") not in done_ids]
    return done + [remaining[0]] + later, len(done)


def _chain_key(chain: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(str(step.get("stage")), str(step.get("approver_id"))) for step in chain or []]


def _reroute_pending_permission(record: dict[str, Any]) -> str:
    """Recalculate the approver of one pending Permission / WFH Late Permission request."""
    request_id = str(record["_id"])
    is_late = record.get("request_type") == WFH_LATE_PERMISSION_REQUEST_TYPE
    employee_id = str(record.get("user_id", ""))
    employee = users_collection.find_one({"_id": ObjectId(employee_id)}) if ObjectId.is_valid(employee_id) else None
    now = datetime.now(timezone.utc)
    match = {"_id": record["_id"], "status": "pending", "approver_id": record.get("approver_id")}
    try:
        if not employee:
            raise HTTPException(status_code=422, detail="The applicant account is missing.")
        resolver = resolve_wfh_late_check_in_approval_chain if is_late else resolve_permission_approval_chain
        chain = resolver(employee)
        step = rerouted_approval_step(chain, record.get("approval_stage") or "reporting_manager")
        chain, _ = merge_rerouted_chain(
            record.get("approval_chain") or [],
            current_step_index(record.get("approval_chain") or [], record.get("approval_stage") or "reporting_manager",
                               record.get("approver_id")),
            chain, step,
        )
        stage = step["stage"]
        approver = users_collection.find_one({"_id": ObjectId(step["approver_id"]), "is_active": True})
        if not approver:
            raise HTTPException(status_code=422, detail=f"The assigned {APPROVAL_STAGES[stage][2]} is inactive.")
    except HTTPException as exc:
        # Never auto-approve, reject or hand the request to an arbitrary user.
        if record.get("approver_id") or record.get("routing_problem") != exc.detail:
            permission_requests_collection.update_one(match, {
                "$set": {"approver_id": None, "routing_problem": exc.detail, "updated_at": now},
                "$push": {"approval_history": _history_entry("unassigned", None, None, now, reason=exc.detail)},
            })
            logger.warning("Permission request %s has no valid approver: %s", request_id, exc.detail)
        return "unassigned"
    approver_id = str(approver["_id"])
    if record.get("approver_id") == approver_id and record.get("approval_stage") == stage:
        # Same approver now; later steps of the chain may still have changed.
        changes: dict[str, Any] = {}
        if _chain_key(record.get("approval_chain")) != _chain_key(chain):
            changes["$set"] = {"approval_chain": chain, "updated_at": now}
        if record.get("routing_problem"):
            changes["$unset"] = {"routing_problem": ""}
        if changes:
            permission_requests_collection.update_one(match, changes)
        return "unchanged"
    result = permission_requests_collection.update_one(match, {
        "$set": {"approval_stage": stage, "approver_id": approver_id, "approval_chain": chain, "updated_at": now},
        "$unset": {"routing_problem": ""},
        "$push": {"approval_history": _history_entry(
            "reassigned" if record.get("approver_id") else "assigned", stage, approver, now,
            previous_approver_id=record.get("approver_id"),
        )},
    })
    if not result.matched_count:
        return "conflict"
    if record.get("approver_id") == approver_id:
        return "reassigned"  # Only the stored stage was normalised; already notified.
    label = "WFH Late Permission" if is_late else "Permission"
    _safe_notify(
        _permission_notify, approver_id, f"{label} Request Assigned for Approval",
        f"{employee.get('name', 'Employee')}'s {label} request for {record.get('permission_date')} "
        f"({record.get('start_time')}–{record.get('end_time')}) is now assigned to you for "
        f"{APPROVAL_STAGES[stage][2]} approval.",
        request_id,
    )
    return "reassigned"


def reroute_pending_permission_requests(user_ids: list[str] | set[str]) -> int:
    """Re-evaluate pending Permission / WFH Late Permission requests affected by these users.

    Covers requests of these applicants, requests assigned to them (including
    legacy WFH requests that stored only the reporting manager) and every
    request still waiting for a valid approver.
    """
    ids = sorted({str(value) for value in user_ids if value})
    if not ids:
        return 0
    changed = 0
    for record in list(permission_requests_collection.find({
        "status": "pending",
        "request_type": {"$in": [None, WFH_LATE_PERMISSION_REQUEST_TYPE]},
        "$or": [
            {"user_id": {"$in": ids}},
            {"approver_id": {"$in": ids}},
            {"approver_id": {"$exists": False}, "reporting_manager_id": {"$in": ids}},
            {"routing_problem": {"$exists": True}},
        ],
    })):
        changed += _reroute_pending_permission(record) == "reassigned"
    return changed


def _active_user_doc(user_id: Any) -> dict[str, Any] | None:
    value = str(user_id or "")
    return users_collection.find_one({"_id": ObjectId(value), "is_active": True}) if ObjectId.is_valid(value) else None


def cancellation_replacement(
    applicant: dict[str, Any], stage: str, hr_admin_fallback: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Current holder of a stage whose original cancellation approver is gone.

    A missing Line Manager falls back to the HOD, as when the cancellation is
    first requested; with ``hr_admin_fallback`` a missing HOD falls back to the
    assigned HR Admin. Raises HTTPException when nobody valid holds the stage.
    """
    fallbacks = {"line_manager": "hod", "hod": "hr_admin" if hr_admin_fallback else None}
    while True:
        try:
            return stage, _resolve_stage_approver(applicant, stage, "cancellation approval", status_code=409)
        except HTTPException:
            next_stage = fallbacks.get(stage)
            if not next_stage:
                raise
            stage = next_stage


def _reroute_pending_cancellation(collection: Any, record: dict[str, Any], kind: str, notify: Any) -> str:
    """Re-route one pending Leave / Permission cancellation whose approvers left.

    The original approvers keep the cancellation decision while they are
    active. Only steps whose approver is no longer active (deactivated or
    deleted) are given to the current holder of that stage; steps already
    decided are kept as they are.
    """
    cancellation = record.get("cancellation") or {}
    chain = list(cancellation.get("approval_chain") or record.get("approval_chain") or [])
    if not chain:
        chain = [{"stage": cancellation.get("approval_stage") or "reporting_manager", "approver_id": cancellation.get("approver_id")}]
    stage = cancellation.get("approval_stage")
    current_id = str(cancellation.get("approver_id") or "")
    current_index = next((index for index, step in enumerate(chain)
                          if step.get("stage") == stage and str(step.get("approver_id") or "") == current_id), -1)
    if current_index < 0:
        current_index = next((index for index, step in enumerate(chain) if step.get("stage") == stage), 0)
    done, remaining = chain[:current_index], chain[current_index:]
    if not cancellation.get("routing_problem") and all(_active_user_doc(step.get("approver_id")) for step in remaining):
        return "unchanged"
    applicant_id = str(record.get("user_id") or "")
    applicant = _active_user_doc(applicant_id) or (
        users_collection.find_one({"_id": ObjectId(applicant_id)}) if ObjectId.is_valid(applicant_id) else None
    )
    now = datetime.now(timezone.utc)
    match = {"_id": record["_id"], "status": "approved", "cancellation.status": "pending",
             "cancellation.approver_id": cancellation.get("approver_id")}
    try:
        if not applicant:
            raise HTTPException(status_code=409, detail="The applicant account is missing.")
        used = {applicant_id} | {str(step.get("approver_id") or "") for step in done}
        rebuilt: list[dict[str, Any]] = []
        for step in remaining:
            active = _active_user_doc(step.get("approver_id"))
            step_stage, approver = (step.get("stage"), active) if active else cancellation_replacement(
                applicant, step.get("stage"), hr_admin_fallback=True,
            )
            approver_id = str(approver["_id"])
            if approver_id in used:
                continue  # Never ask the same person twice in one cancellation.
            used.add(approver_id)
            rebuilt.append({**step, "stage": step_stage, "approver_id": approver_id,
                            "approver_name": approver.get("name", ""),
                            "approver_employee_id": approver.get("employee_id", "")})
        if not rebuilt:
            raise HTTPException(status_code=409, detail="No active approver remains for this cancellation.")
    except HTTPException as exc:
        # Never decide the cancellation or hand it to an arbitrary user.
        if cancellation.get("approver_id") or cancellation.get("routing_problem") != exc.detail:
            collection.update_one(match, {
                "$set": {"cancellation.approver_id": None, "cancellation.approver_name": None,
                         "cancellation.routing_problem": exc.detail, "updated_at": now},
                "$push": {"cancellation.approval_history": _history_entry("unassigned", stage, None, now, reason=exc.detail)},
            })
            logger.warning("%s cancellation %s has no valid approver: %s", kind, record["_id"], exc.detail)
        return "unassigned"
    first = rebuilt[0]
    new_approver = _active_user_doc(first["approver_id"])
    result = collection.update_one(match, {
        "$set": {"cancellation.approval_chain": done + rebuilt, "cancellation.approver_id": first["approver_id"],
                 "cancellation.approver_name": first["approver_name"], "cancellation.approval_stage": first["stage"],
                 "cancellation.updated_at": now, "updated_at": now},
        "$unset": {"cancellation.routing_problem": ""},
        "$push": {"cancellation.approval_history": _history_entry(
            "reassigned", first["stage"], new_approver, now, previous_approver_id=cancellation.get("approver_id"),
        )},
    })
    if not result.matched_count:
        return "conflict"
    if first["approver_id"] != current_id:
        name = (applicant or {}).get("name") or "Employee"
        _safe_notify(notify, first["approver_id"], f"{kind} Cancellation Assigned for Approval",
                     f"{name}'s {kind} cancellation request is now assigned to you for "
                     f"{APPROVAL_STAGES.get(first['stage'], (None, None, 'cancellation'))[2]} approval because "
                     "the original approver is no longer available.",
                     str(record["_id"]))
    return "reassigned"


def reroute_pending_cancellations(user_ids: list[str] | set[str]) -> int:
    """Re-route pending Leave and Permission cancellations affected by these users."""
    ids = sorted({str(value) for value in user_ids if value})
    if not ids:
        return 0
    query = {
        "status": "approved", "cancellation.status": "pending",
        "$or": [
            {"user_id": {"$in": ids}},
            {"cancellation.approver_id": {"$in": ids}},
            {"cancellation.approval_chain.approver_id": {"$in": ids}},
            {"cancellation.routing_problem": {"$exists": True}},
        ],
    }
    changed = 0
    for collection, kind, notify in (
        (leave_requests_collection, "Leave", lambda recipient, title, message, request_id: _notify(recipient, title, message, request_id=request_id)),
        (permission_requests_collection, "Permission", _permission_notify),
    ):
        for record in list(collection.find(query)):
            changed += _reroute_pending_cancellation(collection, record, kind, notify) == "reassigned"
    return changed


def _reroute_related_pending_approvals(ids: list[str]) -> None:
    # Imported lazily: both modules import this one.
    from app.time_adjustments import reroute_pending_time_adjustment_cancellations, reroute_pending_time_adjustments
    from app.weekly_off_selection import reroute_pending_weekly_off_cancellations, reroute_pending_weekly_off_requests
    from app.wfh_manual_attendance import reroute_pending_manual_requests

    for name, reroute in (
        ("permission", reroute_pending_permission_requests),
        ("weekly off", reroute_pending_weekly_off_requests),
        ("leave / permission cancellation", reroute_pending_cancellations),
        ("weekly off cancellation", reroute_pending_weekly_off_cancellations),
        ("time adjustment", reroute_pending_time_adjustments),
        ("time adjustment cancellation", reroute_pending_time_adjustment_cancellations),
        ("WFH manual attendance", reroute_pending_manual_requests),
    ):
        try:
            reroute(ids)
        except Exception:
            # A re-routing failure must not block the assignment change itself.
            logger.exception("Unable to re-route pending %s requests for %s", name, ids)


def _reconcile_pending_leave_routing() -> None:
    """Startup migration: give every legacy pending request a single valid approver."""
    for record in list(leave_requests_collection.find({
        "status": {"$in": list(PENDING_STATUSES)},
        "approver_id": {"$exists": False},
    })):
        _reroute_pending_request(record)


def _notify_approvers_of_cancellation(
    record: dict[str, Any],
    old_status: str,
    request_id: str,
) -> None:
    employee_id = str(record.get("user_id", ""))
    employee = (
        users_collection.find_one(
            {"_id": ObjectId(employee_id)},
            {"name": 1, "employee_id": 1},
        )
        if ObjectId.is_valid(employee_id)
        else None
    )
    employee_name = employee.get("name", "Employee") if employee else "Employee"
    display_employee_id = (
        str(employee.get("employee_id") or employee_id)
        if employee
        else employee_id or "Unknown"
    )
    days = float(record.get("days", 0))
    message = (
        f"Employee {display_employee_id} - {employee_name} cancelled their "
        f"{days:g} day(s) leave request for {record.get('from_date', 'the selected dates')}."
    )
    if old_status not in {"pending", "pending_hr_admin", "approved"}:
        return
    # Only the approver this request was assigned to (or who approved it).
    if old_status == "approved":
        approver_id = record.get("approved_by")
    else:
        approver_id = record.get("approver_id")
    if not approver_id and "approver_id" not in record:
        # Requests created before single-approver routing.
        approver_id = record.get("reporting_manager_id")
        if not approver_id and employee:
            approver_id = _get_reporting_manager_id({"_id": ObjectId(employee_id), **employee})
    approver_id = str(approver_id) if approver_id else ""
    if ObjectId.is_valid(approver_id) and approver_id != employee_id:
        approver = users_collection.find_one({"_id": ObjectId(approver_id), "is_active": True}, {"_id": 1})
        if approver:
            _notify(str(approver["_id"]), "Leave Request Cancelled", message, request_id=request_id)


def _get_leave_type(leave_type_id: str, active_only: bool = True) -> dict[str, Any]:
    query: dict[str, Any] = {"_id": _parse_object_id(leave_type_id, "leave type")}
    if active_only:
        query["is_active"] = True
    record = leave_types_collection.find_one(query)
    if not record:
        raise HTTPException(status_code=404, detail="Leave type not found")
    return record


def _get_policy(leave_type_id: str) -> dict[str, Any] | None:
    return leave_policies_collection.find_one({"leave_type_id": leave_type_id, "is_active": True})


def _employee_work_stage(user: dict[str, Any]) -> str:
    details = employee_details_collection.find_one({"user_id": str(user.get("_id"))}, {"work_stage": 1}) or {}
    value = str(details.get("work_stage") or user.get("work_stage") or "Employee").strip().title()
    return value if value in {"Probation", "Employee", "Internship"} else "Employee"


def _leave_allocation_period(leave_type: dict[str, Any], policy: dict[str, Any] | None) -> str:
    if str(leave_type.get("code", "")).upper() == "LOP":
        return "unlimited"
    if policy and policy.get("allocation_period") in {"monthly", "annual", "unlimited"}:
        return str(policy["allocation_period"])
    if policy and policy.get("accrual_enabled") and policy.get("accrual_frequency") == "monthly":
        return "monthly"
    return "annual"


def _leave_stage_allowed(user: dict[str, Any], leave_type: dict[str, Any]) -> bool:
    policy = leave_policies_collection.find_one({"leave_type_id": str(leave_type["_id"])}) or {}
    eligible = policy.get("eligible_work_stages")
    if eligible is None:
        eligible = ["Probation", "Employee"]
    return _employee_work_stage(user) in eligible


def _monthly_leave_usage(
    user_id: str,
    leave_type_id: str,
    year: int,
    month: int,
    exclude_attendance_request_id: str | None = None,
) -> tuple[float, float]:
    start = date(year, month, 1)
    end = date(year + (month == 12), (month % 12) + 1, 1)
    used = pending = 0.0
    for request in leave_requests_collection.find({
        "user_id": user_id, "leave_type_id": leave_type_id,
        "status": {"$in": ["approved", "pending", "pending_hr_admin", "partially_approved"]},
        "from_date": {"$lt": end.isoformat()}, "to_date": {"$gte": start.isoformat()},
    }):
        dates = request.get("leave_dates") or []
        month_dates = [str(value)[:10] for value in dates if str(value)[:7] == f"{year:04d}-{month:02d}"]
        if not month_dates:
            continue
        day_value = 0.5 if request.get("day_part") in {"first_half", "second_half"} else 1.0
        amount = len(month_dates) * day_value
        if request.get("status") == "approved":
            used += amount
        else:
            pending += amount
    leave_type = leave_types_collection.find_one({"_id": ObjectId(leave_type_id)}, {"code": 1})
    leave_code = str((leave_type or {}).get("code") or "").upper()
    if leave_code in {"CL", MEDICAL_LEAVE_CODE}:
        for record in db["attendance"].find({
            "user_id": user_id,
            "attendance_date": {"$gte": start.isoformat(), "$lt": end.isoformat()},
            "leave_type_code": leave_code,
            "attendance_source": {"$in": ["HISTORICAL_ATTENDANCE_CORRECTION", "ATTENDANCE_REQUEST"]},
            "leave_request_id": {"$in": [None, ""]},
        }, {"leave_day_part": 1}):
            used += 0.5 if record.get("leave_day_part") in {"first_half", "second_half"} else 1.0
        query: dict[str, Any] = {
            "user_id": user_id,
            "status": {"$in": ["pending", "processing"]},
            "request_type": {"$ne": "weekly_off_selection"},
            "periods": start.strftime("%Y-%m"),
        }
        if exclude_attendance_request_id and ObjectId.is_valid(exclude_attendance_request_id):
            query["_id"] = {"$ne": ObjectId(exclude_attendance_request_id)}
        requested_status = "Casual Leave" if leave_code == "CL" else "Medical Leave"
        for request in db["attendance_requests"].find(query, {"dates": 1}):
            pending += sum(
                (0.5 if item.get("requested_leave_day_part") in {"first_half", "second_half"} else 1.0)
                for item in request.get("dates", [])
                if str(item.get("attendance_date", "")).startswith(start.strftime("%Y-%m"))
                and item.get("requested_status") == requested_status
            )
    return round(used, 2), round(pending, 2)


def _reserve_cl_monthly_claims(user_id: str, leave_type_id: str, working_dates: list[date], request_id: str) -> None:
    """Reserve one CL request per employee/month, including concurrent submissions."""
    months = sorted({value.strftime("%Y-%m") for value in working_dates})
    reserved_months: list[str] = []
    try:
        for month_key in months:
            claim = {
                "user_id": user_id, "leave_type_id": leave_type_id,
                "month": month_key, "request_id": request_id,
                "status": "pending", "created_at": datetime.now(timezone.utc),
            }
            leave_cl_monthly_claims_collection.insert_one(claim)
            reserved_months.append(month_key)
    except DuplicateKeyError as error:
        if reserved_months:
            leave_cl_monthly_claims_collection.delete_many({"request_id": request_id, "month": {"$in": reserved_months}})
        raise HTTPException(
            status_code=409,
            detail=f"You have already submitted or used your Casual Leave for {month_key}. Only one CL request is allowed per calendar month.",
        ) from error
    except Exception:
        if reserved_months:
            leave_cl_monthly_claims_collection.delete_many({"request_id": request_id, "month": {"$in": reserved_months}})
        raise


def _release_cl_monthly_claims(request_id: str) -> None:
    if request_id:
        leave_cl_monthly_claims_collection.delete_many({"request_id": request_id})


def _commit_cl_monthly_claims(request_id: str) -> None:
    if request_id:
        leave_cl_monthly_claims_collection.update_many(
            {"request_id": request_id},
            {"$set": {"status": "approved", "approved_at": datetime.now(timezone.utc)}},
        )


def _employee_id_for_user(user: dict[str, Any]) -> str | None:
    value = user.get("employee_id")
    return str(value).strip() if value else None


def _joining_date(user: dict[str, Any]) -> date | None:
    return employee_joining_date(user)


def _add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _is_medical_leave_type(leave_type: dict[str, Any]) -> bool:
    return str(leave_type.get("code", "")).strip().upper() == MEDICAL_LEAVE_CODE


def _holiday_dates(user: dict[str, Any], start: date, end: date) -> set[date]:
    return set(_holiday_names(user, start, end))


def _holiday_names(user: dict[str, Any], start: date, end: date) -> dict[date, str]:
    """Holiday dates with names: published religion calendar plus assigned calendar."""
    from app.religion_holidays import published_religion_holidays

    result = {
        day: str(holiday.get("holiday_name") or "Holiday")
        for day, holiday in published_religion_holidays(user, start, end).items()
    }
    names = _assigned_holiday_names(user, start, end)
    for day, name in names.items():
        result.setdefault(day, name)
    return result


def _assigned_holiday_names(user: dict[str, Any], start: date, end: date) -> dict[date, str]:
    employee_id = _employee_id_for_user(user)
    if not employee_id:
        return {}
    assignment = employee_holiday_calendars_collection.find_one(
        {"employee_id": employee_id, "is_active": True}
    )
    if not assignment:
        return {}
    company_policy = _company_policy()
    employee_details = employee_details_collection.find_one(
        {"user_id": str(user["_id"])},
        {"religion": 1},
    )
    employee_religion = str((employee_details or {}).get("religion", "")).strip().casefold()
    result: dict[date, str] = {}
    for record in holidays_collection.find({"calendar_id": assignment.get("calendar_id"), "is_active": True}):
        applicable_religion = str(record.get("applicable_religion") or "").strip().casefold()
        if applicable_religion and (
            not company_policy.get("religion_holidays_enabled")
            or not employee_religion
            or applicable_religion != employee_religion
        ):
            continue
        value = record.get("holiday_date")
        if isinstance(value, datetime):
            value = value.date()
        if isinstance(value, date) and start <= value <= end:
            result[value] = str(record.get("holiday_name") or "Holiday")
    return result


def _assigned_holiday_dates(user: dict[str, Any], start: date, end: date) -> set[date]:
    employee_id = _employee_id_for_user(user)
    if not employee_id:
        return set()
    assignment = employee_holiday_calendars_collection.find_one({"employee_id": employee_id, "is_active": True})
    if not assignment:
        return set()
    company_policy = _company_policy()
    employee_details = employee_details_collection.find_one(
        {"user_id": str(user["_id"])},
        {"religion": 1},
    )
    employee_religion = str((employee_details or {}).get("religion", "")).strip().casefold()
    records = holidays_collection.find({"calendar_id": assignment.get("calendar_id"), "is_active": True})
    result: set[date] = set()
    for record in records:
        applicable_religion = str(record.get("applicable_religion") or "").strip().casefold()
        if applicable_religion and (
            not company_policy.get("religion_holidays_enabled")
            or not employee_religion
            or applicable_religion != employee_religion
        ):
            continue
        value = record.get("holiday_date")
        if isinstance(value, datetime):
            value = value.date()
        if isinstance(value, date) and start <= value <= end:
            result.add(value)
    return result


def _working_dates(user: dict[str, Any], start: date, end: date) -> list[date]:
    if end < start:
        raise HTTPException(status_code=400, detail="To date must be on or after from date")
    holidays = _holiday_dates(user, start, end)
    weekly_offs = company_weekly_off_weekdays()
    result: list[date] = []
    current = start
    while current <= end:
        if current.weekday() not in weekly_offs and current not in holidays:
            result.append(current)
        current += timedelta(days=1)
    return result


def _weekly_off_conflicts(user_id: str, start: date, end: date) -> dict[str, str]:
    """Selected or approved Weekly Off dates that conflict with a leave range."""
    records: dict[str, str] = {}
    for attendance in attendance_collection.find({
        "user_id": user_id,
        "attendance_date": {"$gte": start.isoformat(), "$lte": end.isoformat()},
        "status": "Weekly Off",
    }, {"attendance_date": 1}):
        iso = str(attendance.get("attendance_date") or "")[:10]
        if iso:
            records[iso] = "approved"
    for request in db["attendance_requests"].find({
        "user_id": user_id,
        "request_type": "weekly_off_selection",
        "status": {"$nin": ["rejected", "cancelled"]},
    }, {"attendance_dates": 1, "dates.attendance_date": 1, "status": 1}):
        values = request.get("attendance_dates") or [
            item.get("attendance_date") for item in request.get("dates", [])
        ]
        selection_status = "approved" if request.get("status") == "approved" else "selected"
        for value in values:
            iso = str(value or "")[:10]
            try:
                selected = date.fromisoformat(iso)
            except ValueError:
                continue
            if start <= selected <= end:
                records[iso] = selection_status
    return records


def _weekly_off_conflict_message(conflicts: dict[str, str]) -> str:
    labels = ", ".join(
        f"{iso} ({'approved' if status == 'approved' else 'selected/pending'})"
        for iso, status in sorted(conflicts.items())
    )
    return f"Leave cannot be requested on a selected or approved Weekly Off date: {labels}."


def _overlap_exists(
    user_id: str, start: date, end: date,
    exclude_request_id: str | None = None,
    day_part: str = "full_day",
) -> bool:
    query: dict[str, Any] = {
        "user_id": user_id,
        "status": {"$in": ["pending", "approved", "partially_approved"]},
        "from_date": {"$lte": end.isoformat()},
        "to_date": {"$gte": start.isoformat()},
    }
    if exclude_request_id:
        query["_id"] = {"$ne": _parse_object_id(exclude_request_id, "leave request")}
    matches = list(leave_requests_collection.find(query, {
        "from_date": 1, "to_date": 1, "day_part": 1, "leave_dates": 1,
    }))
    if not matches:
        return False
    # Two separate half-day requests may occupy opposite halves of the same
    # single working date. All other date overlaps remain blocked.
    if start == end and day_part in {"first_half", "second_half"}:
        opposite = "second_half" if day_part == "first_half" else "first_half"
        for existing in matches:
            existing_dates = {str(value)[:10] for value in (existing.get("leave_dates") or [])}
            # Legacy single-date requests may not have leave_dates populated.
            single_date_matches = (
                existing.get("from_date") == start.isoformat()
                and existing.get("to_date") == end.isoformat()
                and (not existing_dates or existing_dates == {start.isoformat()})
            )
            if single_date_matches and existing.get("day_part") == opposite:
                continue
            return True
        return False
    return True


def _carry_forward(user_id: str, leave_type_id: str, year: int, policy: dict[str, Any]) -> float:
    leave_type = leave_types_collection.find_one({"_id": _parse_object_id(leave_type_id, "leave type")})
    if (leave_type and _is_medical_leave_type(leave_type)) or not policy.get("carry_forward_allowed") or year <= 2000:
        return 0.0
    previous = leave_balances_collection.find_one({"user_id": user_id, "leave_type_id": leave_type_id, "year": year - 1})
    if not previous:
        return 0.0
    previous_available = max(float(previous.get("entitled", 0)) - float(previous.get("used", 0)), 0.0)
    return min(previous_available, float(policy.get("max_carry_forward", 0)))


def _ensure_balance(user_id: str, leave_type_id: str, year: int) -> dict[str, Any]:
    existing = leave_balances_collection.find_one({"user_id": user_id, "leave_type_id": leave_type_id, "year": year})
    if existing:
        return existing
    policy = _get_policy(leave_type_id) or {}
    annual = float(policy.get("annual_entitlement", 0))
    carry = _carry_forward(user_id, leave_type_id, year, policy)
    now = datetime.now(timezone.utc)
    balance = {"user_id": user_id, "leave_type_id": leave_type_id, "year": year, "annual_entitlement": annual, "carry_forward": carry, "entitled": annual + carry, "used": 0.0, "pending": 0.0, "created_at": now, "updated_at": now}
    try:
        leave_balances_collection.insert_one(balance)
    except DuplicateKeyError:
        pass
    return leave_balances_collection.find_one({"user_id": user_id, "leave_type_id": leave_type_id, "year": year})


def _effective_entitled(balance: dict[str, Any], policy: dict[str, Any] | None, year: int) -> float:
    base = float(balance.get("annual_entitlement", balance.get("entitled", 0)))
    carry = float(balance.get("carry_forward", 0))
    if (not policy or policy.get("allocation_period") in {"monthly", "annual", "unlimited"} or not policy.get("accrual_enabled") or policy.get("accrual_frequency") == "annual" or year != datetime.now(timezone.utc).year):
        return base + carry
    now = datetime.now(timezone.utc)
    if policy.get("accrual_frequency") == "monthly":
        accrued = base * now.month / 12
    else:
        accrued = base * ((now.month - 1) // 3 + 1) / 4
    return accrued + carry


def _six_month_cycle(joined: date, as_of: date) -> tuple[date, date]:
    """Return the joining-month anchored six-month cycle [start, end)."""
    joined = date(joined.year, joined.month, 1)
    if as_of < joined:
        return joined, _add_months(joined, 6)
    months = (as_of.year - joined.year) * 12 + as_of.month - joined.month
    cycle_number = max(months, 0) // 6
    start = _add_months(joined, cycle_number * 6)
    if start > as_of:
        cycle_number -= 1
        start = _add_months(joined, max(cycle_number, 0) * 6)
    return start, _add_months(start, 6)


def _ml_cycle_balance(
    user: dict[str, Any],
    as_of: date,
    process_rollovers: bool = True,
    exclude_request_id: str | None = None,
) -> dict[str, Any]:
    """Persist unused monthly CL credits and the employee's six-month ML ledgers."""
    user_id = str(user["_id"])
    joined = _joining_date(user) or as_of
    cycle_start, cycle_end = _six_month_cycle(joined, as_of)
    cl_type = leave_types_collection.find_one({"code": "CL", "is_active": True})
    ml_type = leave_types_collection.find_one({"code": MEDICAL_LEAVE_CODE, "is_active": True})
    if not ml_type:
        return {"cycle_start": cycle_start.isoformat(), "cycle_end": cycle_end.isoformat(), "cycle_end_display": (cycle_end - timedelta(days=1)).isoformat(), "credited": 0.0, "used": 0.0, "pending": 0.0, "available": 0.0}
    ml_id = str(ml_type["_id"])
    now = datetime.now(timezone.utc)

    def ensure_cycle(start: date, end: date) -> dict[str, Any]:
        key = {"user_id": user_id, "cycle_start": start.isoformat()}
        try:
            leave_ml_cycles_collection.update_one(
                key,
                {"$setOnInsert": {
                    "user_id": user_id, "employee_id": _employee_id_for_user(user),
                    "leave_type_id": ml_id, "cycle_start": start.isoformat(),
                    "cycle_end": end.isoformat(), "credited": 0.0,
                    "created_at": now,
                }, "$set": {"updated_at": now}},
                upsert=True,
            )
        except DuplicateKeyError:
            pass
        return leave_ml_cycles_collection.find_one(key) or {}

    cycle_doc = ensure_cycle(cycle_start, cycle_end)
    if process_rollovers and cl_type:
        cl_id = str(cl_type["_id"])
        cl_policy = _get_policy(cl_id) or {}
        # Company policy may configure the monthly amount, but CL is capped at one day per month.
        monthly_limit = min(float(cl_policy.get("monthly_entitlement", 0) or 0), 1.0)
        month_cursor = date(joined.year, joined.month, 1)
        current_month = date(as_of.year, as_of.month, 1)
        while month_cursor < current_month:
            month_key = month_cursor.strftime("%Y-%m")
            month_cycle_start, month_cycle_end = _six_month_cycle(joined, month_cursor)
            ensure_cycle(month_cycle_start, month_cycle_end)
            month_used, month_pending = _monthly_leave_usage(user_id, cl_id, month_cursor.year, month_cursor.month)
            # Wait for every in-month CL request to be approved/rejected before
            # finalizing the rollover; otherwise a pending reservation could be
            # lost or later counted twice.
            if month_pending > 0:
                # A pending CL request reserves that month's allocation. If a
                # stale legacy event exists, neutralize it until the request is
                # resolved so it cannot inflate or understate the ML ledger.
                leave_ml_carryforwards_collection.update_one(
                    {"user_id": user_id, "month": month_key},
                    {"$set": {
                        "user_id": user_id, "employee_id": _employee_id_for_user(user),
                        "month": month_key, "cycle_start": month_cycle_start.isoformat(),
                        "cl_leave_type_id": cl_id, "ml_leave_type_id": ml_id,
                        "allocated": round(monthly_limit, 2), "used": round(month_used, 2),
                        "pending_reserved": round(month_pending, 2), "credited": 0.0,
                        "updated_at": now, "reconciled_at": now,
                    }},
                    upsert=True,
                )
                month_cursor = _add_months(month_cursor, 1)
                continue
            unused = max(monthly_limit - month_used, 0.0)
            event = {
                "user_id": user_id, "employee_id": _employee_id_for_user(user),
                "month": month_key, "cycle_start": month_cycle_start.isoformat(),
                "cl_leave_type_id": cl_id, "ml_leave_type_id": ml_id,
                "allocated": round(monthly_limit, 2), "used": round(month_used, 2),
                "pending_reserved": round(month_pending, 2), "credited": round(unused, 2),
                "created_at": now,
            }
            # Reconcile the month event from the authoritative CL requests and
            # attendance records. A prior partial/incorrect event must not freeze
            # an under-credited ML balance permanently. Upsert is idempotent and
            # the unique employee/month key prevents duplicate credits.
            leave_ml_carryforwards_collection.update_one(
                {"user_id": user_id, "month": month_key},
                {"$set": {**event, "reconciled_at": now}},
                upsert=True,
            )
            month_cursor = _add_months(month_cursor, 1)

        # Rebuild each stored cycle total from its reconciled monthly events.
        # This repairs interrupted processing and previously under-credited months.
        for stored_cycle in leave_ml_cycles_collection.find({"user_id": user_id}, {"cycle_start": 1, "cycle_end": 1}):
            cycle_key = stored_cycle.get("cycle_start")
            if not cycle_key:
                continue
            credits = sum(
                float(item.get("credited", 0) or 0)
                for item in leave_ml_carryforwards_collection.find(
                    {"user_id": user_id, "cycle_start": cycle_key}, {"credited": 1}
                )
            )
            leave_ml_cycles_collection.update_one(
                {"user_id": user_id, "cycle_start": cycle_key},
                {"$set": {"credited": round(credits, 2), "updated_at": now}},
            )
        cycle_doc = leave_ml_cycles_collection.find_one({"user_id": user_id, "cycle_start": cycle_start.isoformat()}) or cycle_doc

    # Count ML requests in this exact six-month cycle, including pending reservations.
    used = pending = 0.0
    for request in leave_requests_collection.find({
        "user_id": user_id, "leave_type_id": ml_id,
        "status": {"$in": ["approved", "pending", "pending_hr_admin", "partially_approved"]},
    }, {"leave_dates": 1, "day_part": 1, "status": 1}):
        dates = [date.fromisoformat(str(value)[:10]) for value in (request.get("leave_dates") or []) if value]
        count = sum(cycle_start <= selected_date < cycle_end for selected_date in dates)
        amount = count * (0.5 if request.get("day_part") in {"first_half", "second_half"} else 1.0)
        if request.get("status") == "approved":
            used += amount
        else:
            pending += amount
    for record in db["attendance"].find({
        "user_id": user_id,
        "attendance_date": {"$gte": cycle_start.isoformat(), "$lt": cycle_end.isoformat()},
        "leave_type_code": MEDICAL_LEAVE_CODE,
        "attendance_source": {"$in": ["HISTORICAL_ATTENDANCE_CORRECTION", "ATTENDANCE_REQUEST"]},
        "leave_request_id": {"$in": [None, ""]},
    }, {"leave_day_part": 1}):
        used += 0.5 if record.get("leave_day_part") in {"first_half", "second_half"} else 1.0
    attendance_request_query: dict[str, Any] = {
        "user_id": user_id,
        "status": {"$in": ["pending", "processing"]},
        "request_type": {"$ne": "weekly_off_selection"},
    }
    if exclude_request_id and ObjectId.is_valid(exclude_request_id):
        attendance_request_query["_id"] = {"$ne": ObjectId(exclude_request_id)}
    for request in db["attendance_requests"].find(attendance_request_query, {"dates": 1}):
        pending += sum(
            1.0 for item in request.get("dates", [])
            if cycle_start.isoformat() <= str(item.get("attendance_date", "")) < cycle_end.isoformat()
            and item.get("requested_status") == "Medical Leave"
        )
    credited = float(cycle_doc.get("credited", 0) or 0)
    return {
        "cycle_start": cycle_start.isoformat(), "cycle_end": cycle_end.isoformat(),
        "cycle_end_display": (cycle_end - timedelta(days=1)).isoformat(),
        "credited": round(credited, 2), "used": round(used, 2),
        "pending": round(pending, 2), "available": round(max(credited - used - pending, 0.0), 2),
    }


def _balance_response(balance: dict[str, Any], leave_type: dict[str, Any], user: dict[str, Any], as_of_date: date | None = None) -> dict[str, Any]:
    policy = _get_policy(str(balance["leave_type_id"]))
    entitled = _effective_entitled(balance, policy, int(balance["year"]))
    used = float(balance.get("used", 0))
    pending = float(balance.get("pending", 0))
    carry_forward = float(balance.get("carry_forward", 0))
    displayed_entitled = entitled
    available = max(entitled - used - pending, 0.0)
    allocation_period = _leave_allocation_period(leave_type, policy)
    code = str(leave_type.get("code") or "").upper()
    cycle_start = cycle_end = None
    if code == MEDICAL_LEAVE_CODE:
        ml = _ml_cycle_balance(user, company_now().date())
        cycle_start, cycle_end = ml["cycle_start"], ml["cycle_end_display"]
        displayed_entitled = ml["credited"]
        used, pending = ml["used"], ml["pending"]
        available = ml["available"]
        carry_forward = ml["credited"]
        allocation_period = "six_month_cycle"
    elif code == "CL":
        now_local = as_of_date or company_now().date()
        monthly_entitlement = min(float((policy or {}).get("monthly_entitlement", 0) or 0), 1.0)
        used, pending = _monthly_leave_usage(str(user["_id"]), str(balance["leave_type_id"]), now_local.year, now_local.month)
        displayed_entitled = monthly_entitlement
        available = max(displayed_entitled - used - pending, 0.0)
    monthly_entitlement = float((policy or {}).get("monthly_entitlement", 0) or 0)
    if code == "CL":
        monthly_entitlement = min(monthly_entitlement, 1.0)
    if allocation_period == "monthly" and code not in {"CL", MEDICAL_LEAVE_CODE}:
        now_local = company_now().date()
        used, pending = _monthly_leave_usage(str(user["_id"]), str(balance["leave_type_id"]), now_local.year, now_local.month)
        displayed_entitled = monthly_entitlement
        available = max(displayed_entitled - used - pending, 0.0)
    elif allocation_period == "unlimited":
        displayed_entitled = "Unlimited"
        available = "Unlimited"
    return {"id": str(balance["_id"]), "leave_type_id": str(balance["leave_type_id"]), "code": leave_type.get("code"), "name": leave_type.get("name"), "is_paid": leave_type.get("is_paid", True), "allocation_period": allocation_period, "monthly_entitlement": monthly_entitlement, "entitled": displayed_entitled if isinstance(displayed_entitled, str) else round(displayed_entitled, 2), "allocated": displayed_entitled if isinstance(displayed_entitled, str) else round(displayed_entitled, 2), "annual_entitlement": float(balance.get("annual_entitlement", entitled)), "carry_forward": carry_forward, "used": round(used, 2), "pending": round(pending, 2), "available": available if isinstance(available, str) else round(available, 2), "year": balance["year"], "accrual_enabled": bool(policy and policy.get("accrual_enabled")), "cycle_start": cycle_start, "cycle_end": cycle_end, "eligible_work_stages": (policy or {}).get("eligible_work_stages", ["Probation", "Employee"])}


def _can_cancel(record: dict[str, Any], viewer: dict[str, Any] | None) -> bool:
    """Employee can cancel until company start time on the leave start date.
    HR / Admin are exempt from the deadline only for other employees' requests."""
    if record.get("status") not in {"pending", "approved"}:
        return False
    if (record.get("cancellation") or {}).get("status") == "pending":
        return False
    # HR / Admin may cancel other employees' leave after the deadline, but the
    # deadline always applies to their own leave requests.
    if viewer and _is_admin_or_hr(viewer) and str(record.get("user_id")) != str(viewer.get("_id")):
        return True
    if not record.get("from_date"):
        return False
    return company_now() < leave_cancel_deadline(record["from_date"])


def _request_response(record: dict[str, Any], viewer: dict[str, Any] | None = None) -> dict[str, Any]:
    result = _serialize(record)
    result.pop("attachment_data", None)
    result.pop("attachment_content_type", None)
    result.pop("supporting_document_history_data", None)
    safe_history = []
    for item in result.get("supporting_document_history") or []:
        clean_item = {key: value for key, value in item.items() if key not in {"content", "data", "attachment_data"}}
        for date_key in ("uploaded_at", "reviewed_at"):
            if isinstance(clean_item.get(date_key), datetime):
                clean_item[date_key] = clean_item[date_key].isoformat()
        safe_history.append(clean_item)
    if "supporting_document_history" in result:
        result["supporting_document_history"] = safe_history
    leave_type = leave_types_collection.find_one({"_id": _parse_object_id(result["leave_type_id"], "leave type")})
    result["leave_type_code"] = leave_type.get("code") if leave_type else None
    result["leave_type_name"] = leave_type.get("name") if leave_type else None
    user = users_collection.find_one({"_id": _parse_object_id(result["user_id"], "user")})
    result["employee_name"] = user.get("name") if user else None
    result["employee_id"] = user.get("employee_id") if user else None
    employee_details = employee_details_collection.find_one(
        {"user_id": str(result["user_id"])},
        {"department": 1, "department_id": 1, "department_name": 1},
    ) or {}
    department_value = (
        (user or {}).get("department_name")
        or employee_details.get("department_name")
        or (user or {}).get("department")
        or employee_details.get("department")
        or employee_details.get("department_id")
    )
    if isinstance(department_value, dict):
        department_value = department_value.get("department_name") or department_value.get("name") or department_value.get("id")
    if department_value and ObjectId.is_valid(str(department_value)):
        department_record = db["departments"].find_one(
            {"_id": ObjectId(str(department_value))},
            {"department_name": 1, "name": 1},
        )
        if department_record:
            department_value = department_record.get("department_name") or department_record.get("name") or department_value
    result["department_name"] = str(department_value) if department_value else None
    result["day_part_label"] = {"full_day": "Full Day", "first_half": "First Half", "second_half": "Second Half"}.get(result.get("day_part"), "Full Day")
    approver_id = str(record.get("approver_id") or "")
    assigned = users_collection.find_one({"_id": ObjectId(approver_id)}, {"name": 1}) if ObjectId.is_valid(approver_id) else None
    result["assigned_approver_name"] = assigned.get("name") if assigned else None
    chain = result.get("approval_chain") or []
    for step in chain:
        approver_id_value = str(step.get("approver_id") or "")
        approver_record = users_collection.find_one({"_id": ObjectId(approver_id_value)}, {"employee_id": 1, "name": 1}) if ObjectId.is_valid(approver_id_value) else None
        if approver_record:
            step["approver_name"] = step.get("approver_name") or approver_record.get("name", "")
            step["approver_employee_id"] = approver_record.get("employee_id", "")
    stage = record.get("approved_stage") if record.get("approval_stage") == "completed" else record.get("approval_stage")
    result["approval_level"] = APPROVAL_STAGES.get(stage or "", (None, None, None))[2]
    result.pop("approval_history", None)
    result["can_cancel"] = _can_cancel(record, viewer)
    result["cancel_deadline"] = leave_cancel_deadline(record["from_date"]).isoformat() if record.get("from_date") else None
    return result


def _update_balance(user_id: str, leave_type_id: str, year: int, used_delta: float = 0.0, pending_delta: float = 0.0) -> None:
    _ensure_balance(user_id, leave_type_id, year)
    leave_balances_collection.update_one({"user_id": user_id, "leave_type_id": leave_type_id, "year": year}, {"$inc": {"used": used_delta, "pending": pending_delta}, "$set": {"updated_at": datetime.now(timezone.utc)}})


def _audit(actor: dict[str, Any], action: str, entity_id: str, details: dict[str, Any] | None = None) -> None:
    try:
        audit_logs_collection.insert_one({"user_id": str(actor["_id"]), "action": action, "entity": "leave", "entity_id": entity_id, "details": details or {}, "created_at": datetime.now(timezone.utc)})
    except Exception:
        pass


def _safe_notify(send: Any, *args: Any, **kwargs: Any) -> bool:
    """Send one notification; the saved request stays authoritative if it fails."""
    try:
        send(*args, **kwargs)
        return True
    except Exception:  # noqa: BLE001 - delivery failure must not undo a saved request
        logger.exception("Notification could not be created")
        return False



def _format_leave_notification_message(message: str) -> str:
    """Remove internal request IDs and render embedded ISO timestamps in the organization timezone."""
    value = str(message or "")
    value = re.sub(
        r"(?i)(Medical Leave\s+request)\s+[0-9a-f]{24}",
        r"\1",
        value,
    )
    # Legacy and current messages may contain raw ISO deadlines.
    iso_pattern = re.compile(
        r"(?<![\w])\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
    )
    def _to_ist(match: re.Match[str]) -> str:
        raw = match.group(0)
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            formatted = parsed.astimezone(ORG_TIMEZONE).strftime("%d %b %Y, %I:%M %p %Z")
            return formatted.replace(" AM ", " am ").replace(" PM ", " pm ")
        except (ValueError, OverflowError):
            return raw
    return iso_pattern.sub(_to_ist, value)


def _notify(
    user_id: str,
    title: str,
    message: str,
    notification_type: str = "leave",
    request_id: str | None = None,
) -> None:
    if not ObjectId.is_valid(user_id):
        raise ValueError("Leave notification recipient ID is invalid.")
    recipient = users_collection.find_one({"_id": ObjectId(user_id)}, {"name": 1, "employee_id": 1})
    leave_request = None
    employee = None
    approver = None
    if request_id and ObjectId.is_valid(request_id):
        leave_request = leave_requests_collection.find_one({"_id": ObjectId(request_id)})
        if leave_request:
            employee_id = leave_request.get("user_id")
            employee = users_collection.find_one(
                {"_id": ObjectId(employee_id)} if ObjectId.is_valid(employee_id) else {"_id": None},
                {"name": 1, "employee_id": 1},
            )
            approver_id = leave_request.get("approved_by") or leave_request.get("reporting_manager_approved_by")
            if approver_id and ObjectId.is_valid(approver_id):
                approver = users_collection.find_one({"_id": ObjectId(approver_id)}, {"name": 1})
    message = _format_leave_notification_message(message)
    now = datetime.now(timezone.utc)
    sequence = notification_sequences_collection.find_one_and_update(
        {"_id": "leave_notification"},
        {"$inc": {"value": 1}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    leave_notifications_collection.insert_one(
        {
            "leave_notification_id": f"L{int(sequence['value']):03d}",
            "recipient_user_id": user_id,
            "employee_name": (employee or recipient or {}).get("name"),
            "employee_id": (employee or recipient or {}).get("employee_id"),
            "leave_request_id": request_id,
            "related_user_id": leave_request.get("user_id") if leave_request else user_id,
            "related_user_name": (employee or recipient or {}).get("name"),
            "approver_user_id": (
                leave_request.get("approved_by") or leave_request.get("reporting_manager_approved_by")
            ) if leave_request else None,
            "approver_name": approver.get("name") if approver else None,
            "notification_type": notification_type,
            "title": title,
            "message": message,
            "is_read": False,
            "is_starred": False,
            "is_deleted": False,
            "created_at": now,
            "expires_at": None,
            "read_at": None,
            "deleted_at": None,
        }
    )


@router.on_event("startup")
def startup_leave_module():
    ensure_leave_indexes()
    _reconcile_pending_leave_routing()
    _reconcile_permission_cancellation_approvers()


@router.get("/types")
def list_leave_types(authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    records = list(leave_types_collection.find({"is_active": True, "code": {"$ne": "EL"}}).sort("name", 1))
    if not _is_admin_or_hr(user):
        records = [record for record in records if _leave_stage_allowed(user, record)]
    return [_serialize(record) for record in records]


@router.get("/balance")
def get_leave_balance(authorization: str | None = Header(default=None), year: int | None = None, month: int | None = None):
    user = _current_user(authorization)
    target_year = year or company_now().year
    if target_year < 2000 or target_year > 2100:
        raise HTTPException(status_code=400, detail="Invalid year")
    if month is not None and not 1 <= month <= 12:
        raise HTTPException(status_code=400, detail="Invalid month")
    as_of_date = date(target_year, month, 1) if month is not None else company_now().date()
    response_data = []
    for leave_type in leave_types_collection.find({"is_active": True, "code": {"$ne": "EL"}}).sort("name", 1):
        if not _is_admin_or_hr(user) and not _leave_stage_allowed(user, leave_type):
            continue
        balance = _ensure_balance(str(user["_id"]), str(leave_type["_id"]), target_year)
        response_data.append(_balance_response(balance, leave_type, user, as_of_date=as_of_date))
    return response_data


# Permission can be applied for today and the next 14 days.
PERMISSION_FORWARD_DAYS = 14


def _validate_leave_window(from_date: date, to_date: date) -> None:
    """Leave dates must fall between today and the 90th day (today + 89)."""
    today = company_now().date()
    last_day = today + timedelta(days=CALENDAR_FORWARD_DAYS)
    if from_date < today:
        raise HTTPException(status_code=400, detail="Leave cannot be applied for a past date. Choose today or a later date.")
    if to_date > last_day:
        raise HTTPException(status_code=400, detail=f"Leave can be applied only up to {last_day.isoformat()} (90 days including today).")


@router.get("/approval-preview")
def leave_approval_preview(
    from_date: date,
    to_date: date,
    day_part: str = Query(default="full_day", pattern="^(full_day|first_half|second_half)$"),
    authorization: str | None = Header(default=None),
):
    """Duration and approver the backend would use; informational only."""
    user = _current_user(authorization)
    if day_part != "full_day" and from_date != to_date:
        raise HTTPException(status_code=400, detail="Half-day leave can be applied for a single date only")
    try:
        _validate_leave_window(from_date, to_date)
    except HTTPException as exc:
        return {"days": 0, "approval_stage": None, "approval_level": None, "approver_name": None, "problem": exc.detail}
    weekly_off_conflicts = _weekly_off_conflicts(str(user["_id"]), from_date, to_date)
    if weekly_off_conflicts:
        return {
            "days": 0, "approval_stage": None, "approval_level": None,
            "approver_name": None, "problem": _weekly_off_conflict_message(weekly_off_conflicts),
        }
    working_dates = _working_dates(user, from_date, to_date)
    days = float(len(working_dates)) if day_part == "full_day" else (0.5 if working_dates else 0.0)
    if not days:
        return {"days": 0, "approval_stage": None, "approval_level": None, "approver_name": None, "problem": "Selected dates contain no working days"}
    try:
        chain = resolve_leave_approval_chain(user, days)
        stage = chain[0]["stage"]
        approver = users_collection.find_one({"_id": ObjectId(chain[0]["approver_id"]), "is_active": True})
        for step in chain:
            step_user = users_collection.find_one({"_id": ObjectId(step["approver_id"])}, {"employee_id": 1, "name": 1})
            if step_user:
                step["approver_name"] = step_user.get("name", step.get("approver_name", ""))
                step["approver_employee_id"] = step_user.get("employee_id", "")
    except HTTPException as exc:
        return {"days": days, "approval_stage": None, "approval_level": None, "approver_name": None, "approval_chain": [], "problem": exc.detail}
    return {"days": days, "approval_stage": stage, "approval_level": APPROVAL_STAGES[stage][2], "approver_name": approver.get("name") if approver else None, "approver_employee_id": approver.get("employee_id") if approver else None, "approval_chain": chain, "problem": None}


@router.post("/apply", status_code=status.HTTP_201_CREATED)
def apply_leave(payload: LeaveApplicationCreate, authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    leave_type = _get_leave_type(payload.leave_type_id)
    _validate_leave_window(payload.from_date, payload.to_date)
    weekly_off_conflicts = _weekly_off_conflicts(str(user["_id"]), payload.from_date, payload.to_date)
    if weekly_off_conflicts:
        raise HTTPException(status_code=409, detail=_weekly_off_conflict_message(weekly_off_conflicts))
    if payload.day_part != "full_day":
        if not leave_type.get("allow_half_day", True):
            raise HTTPException(status_code=400, detail="Half-day leave is not allowed for this leave type")
        if payload.from_date != payload.to_date:
            raise HTTPException(status_code=400, detail="Half-day leave can be applied for a single date only")
    company_policy = _company_policy()
    is_medical_leave = _is_medical_leave_type(leave_type)
    attachment_bytes = None
    attachment_mime_type = None
    has_attachment_metadata = bool(
        payload.attachment_content_base64 or payload.attachment_content_type or payload.attachment_name
    )
    requires_supporting_document = is_medical_leave and bool(company_policy.get("medical_certificate_required", True))

    # The company rule controls whether ML requires a supporting document.
    # Validate the actual binary signature instead of trusting browser MIME metadata.
    if has_attachment_metadata:
        if not is_medical_leave:
            raise HTTPException(status_code=400, detail="Supporting documents can only be uploaded with ML - Medical Leave requests.")
        if not payload.attachment_content_base64 or not payload.attachment_name:
            raise HTTPException(status_code=400, detail="Please select a complete supporting document file.")
        try:
            attachment_bytes = base64.b64decode(payload.attachment_content_base64, validate=True)
        except (binascii.Error, ValueError) as error:
            raise HTTPException(status_code=400, detail="Supporting document data is invalid. Please upload the file again.") from error
        if not attachment_bytes or len(attachment_bytes) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Supporting document must be a non-empty file smaller than 5 MB.")

        # Detect MIME from file signatures. PNG/JPEG signatures use actual byte
        # escapes (not literal backslash characters), fixing the previous PNG rejection.
        if attachment_bytes.startswith(b"%PDF-"):
            detected_mime = "application/pdf"
        elif attachment_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
            detected_mime = "image/png"
        elif attachment_bytes.startswith(b"\xff\xd8\xff"):
            detected_mime = "image/jpeg"
        else:
            raise HTTPException(status_code=400, detail="Unsupported or invalid file content. Upload a genuine PDF, PNG or JPEG document.")
        extension = str(payload.attachment_name or "").rsplit(".", 1)[-1].lower()
        expected_extension = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": None}[detected_mime]
        if extension not in ({"jpg", "jpeg"} if detected_mime == "image/jpeg" else {expected_extension}):
            raise HTTPException(status_code=400, detail="The file extension does not match the actual document content")

        declared_mime = (payload.attachment_content_type or "").split(";", 1)[0].strip().lower()
        mime_aliases = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "image/x-png": "image/png", "application/x-pdf": "application/pdf", "": detected_mime, "application/octet-stream": detected_mime}
        declared_mime = mime_aliases.get(declared_mime, declared_mime)
        if declared_mime != detected_mime:
            raise HTTPException(status_code=400, detail="The selected file content does not match its declared file type. Please select the original file again.")
        attachment_mime_type = detected_mime
    working_dates = _working_dates(user, payload.from_date, payload.to_date)
    if not working_dates:
        raise HTTPException(status_code=400, detail="Selected dates contain no working days")
    # ML entitlement is the employee's accumulated unused CL within the active
    # six-month joining-date cycle; it is not subject to the legacy one-day/month cap.
    days = float(len(working_dates)) if payload.day_part == "full_day" else 0.5
    user_id = str(user["_id"])
    if _overlap_exists(user_id, payload.from_date, payload.to_date, day_part=payload.day_part):
        raise HTTPException(status_code=409, detail="You already have pending or approved leave overlapping these dates")
    if not _leave_stage_allowed(user, leave_type):
        raise HTTPException(status_code=403, detail=f"{leave_type.get('name', 'This leave type')} is not available for your current Work Stage ({_employee_work_stage(user)}). Contact HR Admin if your Work Stage is incorrect.")
    balance = _ensure_balance(user_id, payload.leave_type_id, payload.from_date.year)
    policy = _get_policy(payload.leave_type_id) or {}
    if _is_medical_leave_type(leave_type):
        cycle = _ml_cycle_balance(user, company_now().date())
        if any(not (date.fromisoformat(cycle["cycle_start"]) <= value < date.fromisoformat(cycle["cycle_end"])) for value in working_dates):
            raise HTTPException(status_code=400, detail="Medical Leave dates must fall within the current six-month cycle.")
        if days > cycle["available"] + 1e-9:
            raise HTTPException(status_code=400, detail=f"Insufficient Medical Leave balance for the current six-month cycle. Available: {cycle['available']:g} day(s).")
    allocation_period = _leave_allocation_period(leave_type, policy)
    if leave_type.get("is_paid", True) and allocation_period == "monthly":
        monthly_limit = min(float(policy.get("monthly_entitlement", 0) or 0), 1.0) if str(leave_type.get("code") or "").upper() == "CL" else float(policy.get("monthly_entitlement", 0) or 0)
        if monthly_limit <= 0:
            raise HTTPException(status_code=400, detail=f"A monthly allocation must be configured for {leave_type.get('name', 'this leave type')}.")
        requested_by_month: dict[tuple[int, int], float] = {}
        for selected_day in working_dates:
            month_key = (selected_day.year, selected_day.month)
            requested_by_month[month_key] = requested_by_month.get(month_key, 0.0) + (0.5 if payload.day_part != "full_day" else 1.0)
        for (selected_year, selected_month), requested_month_days in requested_by_month.items():
            used_month, pending_month = _monthly_leave_usage(user_id, payload.leave_type_id, selected_year, selected_month)
            if used_month + pending_month + requested_month_days > monthly_limit + 1e-9:
                available_month = max(monthly_limit - used_month - pending_month, 0.0)
                raise HTTPException(status_code=400, detail=f"Insufficient {leave_type.get('name', 'leave')} balance for {calendar.month_name[selected_month]} {selected_year}. Available: {available_month:g} day(s).")
    elif not _is_medical_leave_type(leave_type):
        entitled = _effective_entitled(balance, policy, payload.from_date.year)
        available = entitled - float(balance.get("used", 0)) - float(balance.get("pending", 0))
        if leave_type.get("is_paid", True) and allocation_period != "unlimited" and days > available:
            raise HTTPException(status_code=400, detail=f"Insufficient {leave_type.get('name', 'leave')} balance. Available: {available:g} day(s).")
    now = datetime.now(timezone.utc)
    # Single approver from the applicant's role, assignments and working-day count.
    approval_chain = resolve_leave_approval_chain(user, days)
    approval_stage = approval_chain[0]["stage"]
    approver_id = approval_chain[0]["approver_id"]
    approver = users_collection.find_one({"_id": ObjectId(approver_id), "is_active": True})
    manager_id = _get_reporting_manager_id(user)
    initial_status = "pending"
    record = {
        "user_id": user_id, "leave_type_id": payload.leave_type_id,
        "from_date": payload.from_date.isoformat(), "to_date": payload.to_date.isoformat(),
        "days": days, "day_part": payload.day_part,
        # working days (weekends + holidays removed) - used by Attendance integration
        "leave_dates": [d.isoformat() for d in working_dates],
        "reason": payload.reason.strip(), "attachment_name": payload.attachment_name,
        "status": initial_status,
        "supporting_document_required": requires_supporting_document,
        "supporting_document_status": (
            "submitted" if attachment_bytes is not None else
            ("pending_upload" if requires_supporting_document else "not_required")
        ),
        "supporting_document_deadline_days": payload.supporting_document_days if requires_supporting_document and attachment_bytes is None else None,
        "supporting_document_deadline": (now + timedelta(days=payload.supporting_document_days)) if requires_supporting_document and attachment_bytes is None else None,
        "supporting_document_version": 1 if attachment_bytes is not None else 0,
        "supporting_document_history": ([{"version": 1, "name": payload.attachment_name, "content_type": attachment_mime_type, "uploaded_at": now, "status": "submitted"}] if attachment_bytes is not None else []),
        "approval_stage": approval_stage,
        "approver_id": approver_id,
        "reporting_manager_id": manager_id,
        "approval_chain": approval_chain,
        "approval_history": [_history_entry("assigned", approval_stage, approver, now)],
        "created_at": now, "updated_at": now,
    }
    if attachment_bytes is not None:
        record["attachment_data"] = Binary(attachment_bytes)
        record["attachment_content_type"] = attachment_mime_type
    result = leave_requests_collection.insert_one(record)
    record["_id"] = result.inserted_id
    inserted_id = result.inserted_id
    _update_balance(user_id, payload.leave_type_id, payload.from_date.year, pending_delta=days)
    # Notify every person in the configured approval chain when the request is
    # submitted. Decision rights remain sequential: only record.approver_id can
    # approve/reject at the current stage.
    approval_sequence = " → ".join(
        step.get("approver_name") or APPROVAL_STAGES.get(step.get("stage"), (None, None, "Approver"))[2]
        for step in approval_chain
    )
    leave_date_label = payload.from_date.strftime("%A, %d %b %Y")
    if payload.to_date != payload.from_date:
        leave_date_label += f" to {payload.to_date.strftime('%A, %d %b %Y')}"
    notification_results = []
    for step in approval_chain:
        stage_label = APPROVAL_STAGES[step["stage"]][2]
        notification_results.append(_safe_notify(
            _notify, step["approver_id"], "New Leave Request",
            f"{user.get('name', 'Employee')} submitted {days:g} day(s) of {leave_type.get('name')} for {leave_date_label}. Approval sequence: {approval_sequence}. "
            + ("You are the current approver." if step["approver_id"] == approver_id else "You will receive a follow-up notification when the request reaches your approval stage.")
            + f" Your stage: {stage_label}.",
            request_id=str(inserted_id),
        ))
    record["approver_notified"] = all(notification_results)
    record["approver_notifications"] = notification_results
    _audit(user, "LEAVE_APPLIED", str(inserted_id), {"days": days, "leave_type": leave_type.get("code"), "approval_stage": approval_stage, "approver_id": approver_id})
    return _request_response(record, user)


def process_medical_leave_document_deadlines() -> None:
    """Public scheduler entry point for document reminders and deadline expiry."""
    _expire_medical_document_deadlines()


def _expire_medical_document_deadlines() -> None:
    """Mark overdue partially-approved medical requests once and notify both parties."""
    now = datetime.now(timezone.utc)
    reminder_due = list(leave_requests_collection.find({
        "status": "partially_approved", "supporting_document_required": True,
        "supporting_document_deadline": {"$gt": now, "$lte": now + timedelta(hours=24)},
        "supporting_document_status": {"$in": ["pending_upload", "rejected"]},
        "supporting_document_reminder_sent": {"$ne": True},
    }))
    for reminder in reminder_due:
        marked = leave_requests_collection.update_one(
            {"_id": reminder["_id"], "supporting_document_reminder_sent": {"$ne": True}, "supporting_document_deadline": {"$gt": now}},
            {"$set": {"supporting_document_reminder_sent": True, "supporting_document_reminder_sent_at": now}},
        )
        if marked.modified_count:
            reminder_id = str(reminder["_id"])
            reminder_message = f"The supporting-document deadline for your Medical Leave request {reminder_id} is within 24 hours. Please upload the document before {reminder.get('supporting_document_deadline').isoformat()}."
            _safe_notify(_notify, str(reminder.get("user_id")), "Medical Leave Supporting Document Deadline Reminder", reminder_message, request_id=reminder_id)
            reminder_approver = str(reminder.get("approver_id") or "")
            if ObjectId.is_valid(reminder_approver):
                _safe_notify(_notify, reminder_approver, "Medical Leave Supporting Document Deadline Reminder", reminder_message, request_id=reminder_id)
    overdue = list(leave_requests_collection.find({
        "status": "partially_approved",
        "supporting_document_required": True,
        "supporting_document_deadline": {"$lte": now},
        "supporting_document_status": {"$in": ["pending_upload", "rejected"]},
    }))
    for record in overdue:
        changed = leave_requests_collection.update_one(
            {"_id": record["_id"], "status": "partially_approved", "supporting_document_status": record.get("supporting_document_status"), "supporting_document_deadline": {"$lte": now}},
            {"$set": {"supporting_document_status": "expired", "updated_at": now}},
        )
        if not changed.modified_count:
            continue
        request_id = str(record["_id"])
        message = f"The supporting-document submission deadline for Medical Leave request {request_id} has expired. The request remains Partially Approved and requires HR review."
        _safe_notify(_notify, str(record.get("user_id")), "Medical Leave Document Deadline Expired", message, request_id=request_id)
        approver_id = str(record.get("approver_id") or "")
        if ObjectId.is_valid(approver_id):
            _safe_notify(_notify, approver_id, "Medical Leave Document Deadline Expired", message, request_id=request_id)


@router.get("/my-requests")
def my_leave_requests(authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    _expire_medical_document_deadlines()
    records = leave_requests_collection.find({"user_id": str(user["_id"])}).sort("created_at", -1)
    return [_request_response(record, user) for record in records]


@router.get("/requests/{request_id}")
def get_leave_request(request_id: str, authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    record = leave_requests_collection.find_one({"_id": _parse_object_id(request_id, "leave request")})
    if not record:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if record["user_id"] != str(user["_id"]) and not _is_admin_or_hr(user) and record.get("approver_id") != str(user["_id"]):
        raise HTTPException(status_code=403, detail="Access denied")
    return _request_response(record, user)


@router.get("/requests/{request_id}/attachment")
def download_leave_attachment(
    request_id: str,
    inline: bool = Query(default=False),
    authorization: str | None = Header(default=None),
):
    user = _current_user(authorization)
    record = leave_requests_collection.find_one(
        {"_id": _parse_object_id(request_id, "leave request")}
    )
    if not record:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if (
        record.get("user_id") != str(user["_id"])
        and record.get("approver_id") != str(user["_id"])
        and not _is_admin_or_hr(user)
    ):
        raise HTTPException(status_code=403, detail="Access denied")
    attachment_data = record.get("attachment_data")
    if not attachment_data:
        raise HTTPException(status_code=404, detail="No supporting document is available for this leave request")
    filename = (
        str(record.get("attachment_name") or "supporting-document")
        .replace("\\", "/")
        .rsplit("/", 1)[-1]
        .replace('"', "")
        .replace("\r", "")
        .replace("\n", "")
    )
    return Response(
        content=bytes(attachment_data),
        media_type=record.get("attachment_content_type") or "application/octet-stream",
        headers={
            "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.post("/requests/{request_id}/supporting-document")
def upload_medical_supporting_document(request_id: str, payload: SupportingDocumentPayload, authorization: str | None = Header(default=None)):
    employee = _current_user(authorization)
    object_id = _parse_object_id(request_id, "leave request")
    record = leave_requests_collection.find_one({"_id": object_id})
    if not record:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if str(record.get("user_id")) != str(employee["_id"]):
        raise HTTPException(status_code=403, detail="Only the employee who submitted this leave request can upload its supporting document")
    if record.get("status") != "partially_approved" or not record.get("supporting_document_required"):
        raise HTTPException(status_code=409, detail="This request is not awaiting a Medical Leave supporting document")
    deadline = record.get("supporting_document_deadline")
    if not isinstance(deadline, datetime):
        raise HTTPException(status_code=409, detail="The supporting document deadline is missing. Contact HR Admin.")
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    if now > deadline:
        leave_requests_collection.update_one({"_id": object_id, "status": "partially_approved"}, {"$set": {"supporting_document_status": "expired", "updated_at": now}})
        raise HTTPException(status_code=410, detail="The selected supporting document submission deadline has expired")
    try:
        content = base64.b64decode(payload.attachment_content_base64, validate=True)
    except (binascii.Error, ValueError) as error:
        raise HTTPException(status_code=400, detail="Supporting document data is invalid") from error
    if not content or len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Supporting document must be non-empty and no larger than 5 MB")
    if content.startswith(b"%PDF-"):
        detected = "application/pdf"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        detected = "image/png"
    elif content.startswith(b"\xff\xd8\xff"):
        detected = "image/jpeg"
    else:
        raise HTTPException(status_code=400, detail="Upload a genuine PDF, PNG or JPEG document")
    extension = payload.attachment_name.rsplit(".", 1)[-1].lower() if "." in payload.attachment_name else ""
    allowed_extensions = {"application/pdf": {"pdf"}, "image/png": {"png"}, "image/jpeg": {"jpg", "jpeg"}}
    if extension not in allowed_extensions[detected]:
        raise HTTPException(status_code=400, detail="The file extension does not match the actual document content")
    declared = (payload.attachment_content_type or "").split(";", 1)[0].strip().lower()
    aliases = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg", "application/x-pdf": "application/pdf", "": detected, "application/octet-stream": detected}
    if aliases.get(declared, declared) != detected:
        raise HTTPException(status_code=400, detail="The file content does not match its declared file type")
    version = int(record.get("supporting_document_version", 0)) + 1
    history_item = {"version": version, "name": payload.attachment_name, "content_type": detected, "uploaded_at": now, "status": "submitted", "remarks": payload.remarks}
    updated = leave_requests_collection.update_one(
        {"_id": object_id, "status": "partially_approved", "supporting_document_deadline": {"$gte": now}, "supporting_document_version": int(record.get("supporting_document_version", 0))},
        {"$set": {"attachment_name": payload.attachment_name, "attachment_data": Binary(content), "attachment_content_type": detected, "supporting_document_status": "submitted", "supporting_document_version": version, "updated_at": now}, "$push": {"supporting_document_history": history_item}},
    )
    if not updated.matched_count:
        raise HTTPException(status_code=409, detail="The request changed or the supporting document deadline expired. Refresh and try again.")
    request_id = str(object_id)
    approver_id = str(record.get("approver_id") or "")
    if ObjectId.is_valid(approver_id):
        _safe_notify(_notify, approver_id, "Medical Leave Supporting Document Submitted", f"{employee.get('name', 'Employee')} uploaded supporting document version {version} for Medical Leave request {request_id}. Please review it.", request_id=request_id)
    _safe_notify(_notify, str(employee["_id"]), "Supporting Document Submitted", f"Your supporting document for Medical Leave request {request_id} was submitted and is awaiting approver review.", request_id=request_id)
    _audit(employee, "MEDICAL_LEAVE_DOCUMENT_SUBMITTED", request_id, {"version": version})
    return _request_response(leave_requests_collection.find_one({"_id": object_id}), employee)


@router.put("/requests/{request_id}/supporting-document/{decision}")
def decide_medical_supporting_document(request_id: str, decision: str, payload: LeaveDecisionPayload, authorization: str | None = Header(default=None)):
    approver = _current_user(authorization)
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=400, detail="Decision must be approve or reject")
    object_id = _parse_object_id(request_id, "leave request")
    record = leave_requests_collection.find_one({"_id": object_id})
    if not record:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if record.get("status") != "partially_approved" or record.get("supporting_document_status") != "submitted" or not record.get("attachment_data"):
        raise HTTPException(status_code=409, detail="No submitted supporting document is awaiting review")
    if str(record.get("approver_id")) != str(approver["_id"]):
        raise HTTPException(status_code=403, detail="Only the assigned Leave Approver can review this document")
    if decision == "reject" and not (payload.remarks or "").strip():
        raise HTTPException(status_code=400, detail="Please provide a reason for rejecting the supporting document")
    now = datetime.now(timezone.utc)
    history = record.get("supporting_document_history") or []
    version = int(record.get("supporting_document_version", 1))
    if history and history[-1].get("version") == version:
        history[-1]["status"] = "approved" if decision == "approve" else "rejected"
        history[-1]["reviewed_at"] = now
        history[-1]["reviewed_by"] = str(approver["_id"])
        history[-1]["reviewer_name"] = approver.get("name")
        history[-1]["review_remarks"] = payload.remarks
    new_status = "approved" if decision == "approve" else "rejected"
    set_fields = {"supporting_document_status": new_status, "supporting_document_history": history, "supporting_document_reviewed_at": now, "supporting_document_reviewed_by": str(approver["_id"]), "supporting_document_review_remarks": payload.remarks, "updated_at": now}
    if decision == "approve":
        set_fields.update({"status": "approved", "approval_stage": "completed", "supporting_document_approved_at": now})
    updated = leave_requests_collection.update_one({"_id": object_id, "status": "partially_approved", "supporting_document_status": "submitted", "supporting_document_version": version}, {"$set": set_fields})
    if not updated.matched_count:
        raise HTTPException(status_code=409, detail="The document was already reviewed or replaced. Refresh the request.")
    if decision == "approve":
        _update_balance(record["user_id"], record["leave_type_id"], int(record["from_date"][:4]), used_delta=float(record["days"]), pending_delta=-float(record["days"]))
        approved_record = leave_requests_collection.find_one({"_id": object_id})
        sync_leave_for_today(approved_record)
        _notify(record["user_id"], "Medical Leave Approved", f"Your Medical Leave supporting document has been approved by {approver.get('name', 'your approver')}. Your leave request is now Approved.", request_id=request_id)
        _audit(approver, "MEDICAL_LEAVE_DOCUMENT_APPROVED", request_id, {"version": version})
    else:
        _notify(record["user_id"], "Medical Leave Supporting Document Rejected", f"Your supporting document for Medical Leave request {request_id} was rejected. Reason: {payload.remarks}. You may upload a corrected document before {record.get('supporting_document_deadline').isoformat()}.", request_id=request_id)
        _audit(approver, "MEDICAL_LEAVE_DOCUMENT_REJECTED", request_id, {"version": version, "remarks": payload.remarks})
    return _request_response(leave_requests_collection.find_one({"_id": object_id}), approver)


@router.put("/requests/{request_id}/expired-document/reject")
def reject_expired_medical_leave(request_id: str, payload: LeaveDecisionPayload, authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    if not _is_hr_admin(actor):
        raise HTTPException(status_code=403, detail="Only HR Admin can resolve an expired Medical Leave document request")
    if not (payload.remarks or "").strip():
        raise HTTPException(status_code=400, detail="Please enter the HR Admin resolution remarks")
    object_id = _parse_object_id(request_id, "leave request")
    record = leave_requests_collection.find_one({"_id": object_id})
    if not record:
        raise HTTPException(status_code=404, detail="Leave request not found")
    if record.get("status") != "partially_approved" or record.get("supporting_document_status") != "expired":
        raise HTTPException(status_code=409, detail="This request is not awaiting HR Admin resolution for an expired document")
    now = datetime.now(timezone.utc)
    updated = leave_requests_collection.update_one(
        {"_id": object_id, "status": "partially_approved", "supporting_document_status": "expired"},
        {"$set": {"status": "rejected", "approval_stage": "completed", "supporting_document_resolution": "rejected_by_hr_admin", "supporting_document_resolution_remarks": payload.remarks, "supporting_document_resolved_by": str(actor["_id"]), "supporting_document_resolved_at": now, "updated_at": now}},
    )
    if not updated.matched_count:
        raise HTTPException(status_code=409, detail="This request was already resolved")
    _update_balance(record["user_id"], record["leave_type_id"], int(record["from_date"][:4]), pending_delta=-float(record["days"]))
    _notify(record["user_id"], "Medical Leave Request Rejected", f"Your Medical Leave request was rejected by HR Admin because the supporting-document deadline expired. Remarks: {payload.remarks}", request_id=request_id)
    _audit(actor, "MEDICAL_LEAVE_EXPIRED_DOCUMENT_RESOLVED", request_id, {"decision": "rejected", "remarks": payload.remarks})
    return _request_response(leave_requests_collection.find_one({"_id": object_id}), actor)


@router.get("/pending")
def pending_leave_requests(authorization: str | None = Header(default=None)):
    """Pending requests assigned to the current user as the single approver."""
    user = _current_user(authorization)
    _expire_medical_document_deadlines()
    user_id = str(user["_id"])
    records = list(leave_requests_collection.find({
        "status": {"$in": list(PENDING_STATUSES)},
        "approver_id": user_id,
        "user_id": {"$ne": user_id},
    }).sort("created_at", 1))
    role = str(user.get("role", "")).strip().lower()
    if _is_hr_admin(user):
        approval_role = "hr_admin"
    elif role == HOD_ROLE:
        approval_role = "hod"
    elif records or _direct_report_ids(user_id):
        approval_role = "reporting_manager"
    else:
        approval_role = None
    document_reviews = list(leave_requests_collection.find({
        "status": "partially_approved", "approver_id": user_id,
        "supporting_document_status": "submitted", "user_id": {"$ne": user_id},
    }).sort("updated_at", 1))
    expired_document_reviews = list(leave_requests_collection.find({
        "status": "partially_approved", "supporting_document_status": "expired",
    }).sort("updated_at", 1)) if _is_hr_admin(user) else []
    # Read-only status panels are scoped to requests assigned to / approved by this approver.
    partially_approved_requests = list(leave_requests_collection.find({
        "status": "partially_approved",
        "approver_id": user_id,
        "user_id": {"$ne": user_id},
    }).sort("updated_at", -1).limit(200))
    approved_requests = list(leave_requests_collection.find({
        "status": "approved",
        "user_id": {"$ne": user_id},
        "$or": [
            {"approved_by": user_id},
            {"reporting_manager_approved_by": user_id},
            {"approver_id": user_id},
        ],
    }).sort("updated_at", -1).limit(200))
    # Cancellation requests for leave this user originally approved.
    cancellations = list(leave_requests_collection.find({
        "status": "approved", "cancellation.status": "pending", "cancellation.approver_id": user_id,
    }).sort("cancellation.requested_at", 1))
    return {
        "can_approve": bool(records or document_reviews or expired_document_reviews or cancellations or approval_role or partially_approved_requests or approved_requests),
        "approval_role": approval_role,
        "requests": [_request_response(record, user) for record in records],
        "document_reviews": [_request_response(record, user) for record in document_reviews],
        "expired_document_reviews": [_request_response(record, user) for record in expired_document_reviews],
        "partially_approved_requests": [_request_response(record, user) for record in partially_approved_requests],
        "approved_requests": [_request_response(record, user) for record in approved_requests],
        "cancellation_requests": [_request_response(record, user) for record in cancellations],
    }


def _assert_assigned_approver(record: dict[str, Any], approver: dict[str, Any], action: str) -> None:
    """Only the request's assigned approver may decide, never the applicant."""
    if record.get("status") not in PENDING_STATUSES:
        raise HTTPException(status_code=409, detail=f"This leave request is already {record.get('status')} and cannot be {action}.")
    approver_id = str(approver["_id"])
    if str(record.get("user_id")) == approver_id:
        raise HTTPException(status_code=403, detail="You cannot approve or reject your own leave request.")
    if not record.get("approver_id"):
        raise HTTPException(status_code=409, detail=record.get("routing_problem") or "This leave request has no valid approver yet. HR Admin must assign one in the employee details.")
    if str(record.get("approver_id")) != approver_id:
        raise HTTPException(status_code=403, detail="This leave request is assigned to another approver.")


@router.put("/requests/{request_id}/approve")
def approve_leave(request_id: str, payload: LeaveDecisionPayload, authorization: str | None = Header(default=None)):
    approver = _current_user(authorization)
    object_id = _parse_object_id(request_id, "leave request")
    record = leave_requests_collection.find_one({"_id": object_id})
    if not record:
        raise HTTPException(status_code=404, detail="Leave request not found")
    _assert_assigned_approver(record, approver, "approved")

    weekly_off_conflicts = _weekly_off_conflicts(
        str(record["user_id"]),
        date.fromisoformat(record["from_date"]),
        date.fromisoformat(record["to_date"]),
    )
    if weekly_off_conflicts:
        raise HTTPException(status_code=409, detail=_weekly_off_conflict_message(weekly_off_conflicts))

    if _overlap_exists(
        record["user_id"],
        date.fromisoformat(record["from_date"]),
        date.fromisoformat(record["to_date"]),
        request_id,
        day_part=str(record.get("day_part") or "full_day"),
    ):
        raise HTTPException(status_code=409, detail="Another pending or approved leave overlaps this request")

    now = datetime.now(timezone.utc)
    days = float(record["days"])
    stage = record.get("approval_stage")
    chain = record.get("approval_chain") or []
    current_index = next((i for i, item in enumerate(chain) if item.get("stage") == stage and item.get("approver_id") == str(approver["_id"])), -1)
    if current_index >= 0 and current_index + 1 < len(chain):
        next_step = chain[current_index + 1]
        changed = leave_requests_collection.update_one(
            {"_id": object_id, "status": record.get("status"), "approver_id": str(approver["_id"])},
            {"$set": {"approval_stage": next_step["stage"], "approver_id": next_step["approver_id"], "updated_at": now},
             "$push": {"approval_history": _history_entry("forwarded", stage, approver, now, remarks=payload.remarks, next_stage=next_step["stage"], next_approver_id=next_step["approver_id"], next_approver_name=next_step.get("approver_name"))}},
        )
        if not changed.matched_count:
            raise HTTPException(status_code=409, detail="Leave request was already processed")
        _safe_notify(_notify, next_step["approver_id"], f"{APPROVAL_STAGES[next_step['stage']][2]} Approval Required", f"{record.get('employee_name') or 'Employee'}'s {days:g} day(s) leave request is forwarded to you for {APPROVAL_STAGES[next_step['stage']][2]} approval.", request_id=request_id)
        _safe_notify(_notify, record["user_id"], "Leave Request Approval Progress", f"Your {days:g} day(s) leave request was approved by {approver.get('name', 'the approver')} and forwarded to {next_step.get('approver_name') or APPROVAL_STAGES[next_step['stage']][2]} for the next review.", request_id=request_id)
        forwarded = leave_requests_collection.find_one({"_id": object_id})
        _audit(approver, "LEAVE_FORWARDED", request_id, {"next_stage": next_step["stage"], "next_approver_id": next_step["approver_id"]})
        return _request_response(forwarded, approver)
    needs_document = bool(record.get("supporting_document_required")) and not record.get("attachment_data")
    target_status = "partially_approved" if needs_document else "approved"
    update_fields = {
        "status": target_status,
        "approval_stage": "completed",
        "approved_stage": stage,
        "approved_by": str(approver["_id"]),
        "approver_name": approver.get("name"),
        "remarks": payload.remarks,
        "decided_at": now,
        "updated_at": now,
    }
    if not needs_document:
        update_fields["supporting_document_status"] = "approved" if record.get("supporting_document_required") else record.get("supporting_document_status", "not_required")
    updated = leave_requests_collection.update_one(
        # Atomic: still pending and still assigned to this approver.
        {"_id": object_id, "status": record.get("status"), "approver_id": str(approver["_id"])},
        {"$set": update_fields, "$push": {"approval_history": _history_entry("partially_approved" if needs_document else "approved", stage, approver, now, remarks=payload.remarks)}},
    )
    if updated.matched_count == 0:
        raise HTTPException(status_code=409, detail="Leave request was already processed")

    year = int(record["from_date"][:4])
    if not needs_document:
        _update_balance(record["user_id"], record["leave_type_id"], year, used_delta=days, pending_delta=-days)
    if str((leave_types_collection.find_one({"_id": _parse_object_id(record["leave_type_id"], "leave type")}) or {}).get("code") or "").upper() == "CL" and not needs_document:
        _commit_cl_monthly_claims(request_id)
    approved_record = leave_requests_collection.find_one({"_id": object_id})
    if needs_document:
        _notify(record["user_id"], "Medical Leave Partially Approved", f"Your Medical Leave dates have been partially approved. Upload the required supporting document by {approved_record.get('supporting_document_deadline').isoformat()}.", request_id=request_id)
        _audit(approver, "LEAVE_PARTIALLY_APPROVED", request_id, {"employee_user_id": record["user_id"], "days": days, "stage": stage})
    else:
        sync_leave_for_today(approved_record)
        _notify(record["user_id"], "Leave Approved", f"Your {days:g} day(s) leave request has been approved by {approver.get('name', 'your approver')}.", request_id=request_id)
        _audit(approver, "LEAVE_APPROVED", request_id, {"employee_user_id": record["user_id"], "days": days, "stage": stage})
    return _request_response(approved_record, approver)


@router.put("/requests/{request_id}/reject")
def reject_leave(request_id: str, payload: LeaveDecisionPayload, authorization: str | None = Header(default=None)):
    approver = _current_user(authorization)
    object_id = _parse_object_id(request_id, "leave request")
    record = leave_requests_collection.find_one({"_id": object_id})
    if not record:
        raise HTTPException(status_code=404, detail="Leave request not found")
    _assert_assigned_approver(record, approver, "rejected")

    now = datetime.now(timezone.utc)
    stage = record.get("approval_stage")
    chain = record.get("approval_chain") or []
    current_index = next((i for i, item in enumerate(chain)
                          if item.get("stage") == stage and item.get("approver_id") == str(approver["_id"])), -1)
    if current_index >= 0 and current_index < len(chain) - 1:
        final_step = chain[-1]
        updated = leave_requests_collection.update_one(
            {"_id": object_id, "status": record.get("status"), "approver_id": str(approver["_id"])},
            {"$set": {"status": "pending", "approval_stage": final_step["stage"],
                      "approver_id": final_step["approver_id"], "intermediate_rejection": {
                          "stage": stage, "approver_id": str(approver["_id"]),
                          "approver_name": approver.get("name"), "remarks": payload.remarks, "at": now,
                      }, "updated_at": now},
             "$push": {"approval_history": _history_entry(
                 "rejected_forwarded", stage, approver, now, remarks=payload.remarks,
                 forwarded_to_stage=final_step["stage"], forwarded_to_approver_id=final_step["approver_id"],
                 forwarded_to_approver_name=final_step.get("approver_name"),
             )}},
        )
        if not updated.matched_count:
            raise HTTPException(status_code=409, detail="Leave request was already processed")
        final_label = APPROVAL_STAGES[final_step["stage"]][2]
        _safe_notify(_notify, final_step["approver_id"], "Leave Request Escalated for Final Decision",
                     f"{record.get('employee_name') or 'Employee'}'s {float(record.get('days', 0)):g} day(s) leave request was not supported by {approver.get('name', APPROVAL_STAGES[stage][2])}. It has been forwarded to you for the final decision. Remarks: {payload.remarks or 'Not provided'}.",
                     request_id=request_id)
        _safe_notify(_notify, record["user_id"], "Leave Request Escalated for Final Decision",
                     f"Your leave request was not supported by {approver.get('name', APPROVAL_STAGES[stage][2])} and has been forwarded to {final_step.get('approver_name') or final_label} for the final decision. Your leave balance and attendance have not been changed. Remarks: {payload.remarks or 'Not provided'}.",
                     request_id=request_id)
        _audit(approver, "LEAVE_REJECTION_FORWARDED", request_id, {"stage": stage, "final_approver_id": final_step["approver_id"]})
        return _request_response(leave_requests_collection.find_one({"_id": object_id}), approver)

    updated = leave_requests_collection.update_one(
        {"_id": object_id, "status": record.get("status"), "approver_id": str(approver["_id"])},
        {"$set": {
            "status": "rejected", "approval_stage": "completed", "approved_stage": stage,
            "approved_by": str(approver["_id"]), "approver_name": approver.get("name"),
            "remarks": payload.remarks, "decided_at": now, "updated_at": now,
        }, "$push": {"approval_history": _history_entry("rejected", stage, approver, now, remarks=payload.remarks)}},
    )
    if updated.matched_count == 0:
        raise HTTPException(status_code=409, detail="Leave request was already processed")
    year = int(record["from_date"][:4])
    _update_balance(record["user_id"], record["leave_type_id"], year, pending_delta=-float(record["days"]))
    if str((leave_types_collection.find_one({"_id": _parse_object_id(record["leave_type_id"], "leave type")}) or {}).get("code") or "").upper() == "CL":
        _release_cl_monthly_claims(request_id)
    _notify(record["user_id"], "Leave Rejected", f"Your leave request was rejected. {payload.remarks or ''}".strip(), request_id=request_id)
    _audit(approver, "LEAVE_REJECTED", request_id, {"employee_user_id": record["user_id"], "days": record["days"], "stage": stage})
    return _request_response(leave_requests_collection.find_one({"_id": object_id}), approver)


class CancellationRequestPayload(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)


@router.put("/requests/{request_id}/cancel")
def cancel_leave(
    request_id: str,
    authorization: str | None = Header(default=None),
    payload: CancellationRequestPayload | None = None,
):
    """Pending leave is cancelled at once; approved leave follows its approval hierarchy for cancellation."""
    user = _current_user(authorization)
    object_id = _parse_object_id(request_id, "leave request")
    record = leave_requests_collection.find_one({"_id": object_id})
    if not record:
        raise HTTPException(status_code=404, detail="Leave request not found")
    user_id = str(user["_id"])
    if record["user_id"] != user_id and not _is_admin_or_hr(user):
        raise HTTPException(status_code=403, detail="Access denied")
    if record["status"] not in {"pending", "pending_hr_admin", "approved"}:
        raise HTTPException(status_code=400, detail="Only pending or approved leave can be cancelled")
    if (record.get("cancellation") or {}).get("status") == "pending":
        raise HTTPException(status_code=409, detail="A cancellation request for this leave is already waiting for approval.")
    if not _can_cancel(record, user):
        raise HTTPException(status_code=400, detail=f"Leave can be cancelled only until {COMPANY_START_TIME} on the leave start date ({record['from_date']}).")
    now = datetime.now(timezone.utc)
    if record["user_id"] == user_id and record["status"] == "approved":
        # Leave remains approved until every stage in its original approval
        # hierarchy has reviewed the cancellation request.
        chain = record.get("approval_chain") or []
        first_id = str(chain[0].get("approver_id")) if chain else str(record.get("approved_by") or "")
        approver = users_collection.find_one({"_id": ObjectId(first_id), "is_active": True}) if ObjectId.is_valid(first_id) else None
        if not approver and not chain:
            # Legacy leave without a chain: there is no stage to re-derive.
            raise HTTPException(status_code=409, detail="The leave approval chain is no longer available. Please contact HR Admin.")
        # Approvers who have left are replaced inside _cancellation_request
        # (Line Manager -> HOD -> HR Admin); it refuses only when nobody is left.
        _cancellation_request(leave_requests_collection, record, approver or {"_id": first_id, "name": ""},
                              payload.reason if payload else None, now)
        saved = (leave_requests_collection.find_one({"_id": object_id}) or {}).get("cancellation") or {}
        chain = saved.get("approval_chain") or chain
        first_id = str(saved.get("approver_id") or first_id)
        sequence = " → ".join(step.get("approver_name") or APPROVAL_STAGES.get(step.get("stage"), (None, None, "Approver"))[2] for step in chain)
        notified_results = []
        # Notify the people who will actually decide, not the original chain.
        for step in chain or [{"approver_id": first_id, "stage": "reporting_manager"}]:
            notified_results.append(_safe_notify(
                _notify, str(step["approver_id"]), "Leave Cancellation Requested",
                f"{user.get('name', 'Employee')} requested cancellation of the approved {float(record['days']):g} day(s) leave from {record['from_date']}. Cancellation approval sequence: {sequence or 'Approver'}. "
                + ("You are the current approver." if str(step["approver_id"]) == first_id else "You will receive a follow-up notification when the request reaches your approval stage."),
                request_id=request_id,
            ))
        _audit(user, "LEAVE_CANCELLATION_REQUESTED", request_id, {"approver_id": first_id, "approval_chain": chain})
        response = _request_response(leave_requests_collection.find_one({"_id": object_id}), user)
        response["approver_notified"] = all(notified_results)
        return response
    old_status = record["status"]
    result = leave_requests_collection.update_one({"_id": object_id, "status": old_status}, {"$set": {"status": "cancelled", "cancelled_by": user_id, "cancelled_at": now, "updated_at": now}})
    if result.matched_count == 0:
        raise HTTPException(status_code=409, detail="Leave request was already processed")
    year = int(record["from_date"][:4])
    days = float(record["days"])
    if old_status in {"pending", "pending_hr_admin"}:
        _update_balance(record["user_id"], record["leave_type_id"], year, pending_delta=-days)
    else:
        _update_balance(record["user_id"], record["leave_type_id"], year, used_delta=-days)
        # Attendance link: remove every "Leave" record created by this request.
        remove_leave_attendance(request_id)
    if str((leave_types_collection.find_one({"_id": _parse_object_id(record["leave_type_id"], "leave type")}) or {}).get("code") or "").upper() == "CL":
        _release_cl_monthly_claims(request_id)
    cancellation_message = (
        f"Your {days:g} day(s) leave request was cancelled by you."
        if record["user_id"] == user_id
        else f"Your {days:g} day(s) leave request was cancelled by {user.get('name', 'HR')}."
    )
    _notify(record["user_id"], "Leave Cancelled", cancellation_message, request_id=request_id)
    if record["user_id"] == user_id:
        _notify_approvers_of_cancellation(record, old_status, request_id)
    _audit(user, "LEAVE_CANCELLED", request_id, {"old_status": old_status, "days": days})
    return _request_response(leave_requests_collection.find_one({"_id": object_id}), user)


@router.post("/types", status_code=status.HTTP_201_CREATED)
def create_leave_type(payload: LeaveTypeCreate, authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    if not _is_admin_or_hr(user):
        raise HTTPException(status_code=403, detail="Only HR/Admin can manage leave types")
    code = payload.code.upper()
    if code == "EL":
        raise HTTPException(status_code=400, detail="EL - Earned Leave is retired and cannot be created.")
    if leave_types_collection.find_one({"code": code}):
        raise HTTPException(status_code=409, detail="Leave type code already exists")
    now = datetime.now(timezone.utc)
    record = {**payload.model_dump(), "code": code, "created_at": now, "updated_at": now}
    if code in {"CL", "EL", "ML"}: record["is_paid"] = True
    if code == "LOP": record["is_paid"] = False
    result = leave_types_collection.insert_one(record)
    record["_id"] = result.inserted_id
    _audit(user, "LEAVE_TYPE_CREATED", str(result.inserted_id), {"code": code})
    return _serialize(record)


@router.put("/types/{leave_type_id}")
def update_leave_type(leave_type_id: str, payload: LeaveTypeUpdate, authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    if not _is_admin_or_hr(user):
        raise HTTPException(status_code=403, detail="Only HR/Admin can manage leave types")
    object_id = _parse_object_id(leave_type_id, "leave type")
    existing_type = leave_types_collection.find_one({"_id": object_id})
    if not existing_type:
        raise HTTPException(status_code=404, detail="Leave type not found")
    if str(existing_type.get("code") or "").upper() == "EL":
        raise HTTPException(status_code=400, detail="EL - Earned Leave is retired and cannot be modified.")
    values = {k: v for k, v in payload.model_dump().items() if v is not None}
    code = str(leave_types_collection.find_one({"_id": object_id}, {"code": 1}).get("code") or "").upper()
    if code in {"CL", "EL", "ML"}: values["is_paid"] = True
    if code == "LOP": values["is_paid"] = False
    if "name" in values:
        values["name"] = values["name"].strip()
    values["updated_at"] = datetime.now(timezone.utc)
    result = leave_types_collection.update_one({"_id": object_id}, {"$set": values})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Leave type not found")
    _audit(user, "LEAVE_TYPE_UPDATED", leave_type_id, values)
    return _serialize(leave_types_collection.find_one({"_id": object_id}))


@router.get("/policies/{leave_type_id}")
def get_leave_policy(leave_type_id: str, authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    if not _is_admin_or_hr(user):
        raise HTTPException(status_code=403, detail="Only HR/Admin can view leave policies")
    selected_type = _get_leave_type(leave_type_id, active_only=False)
    if str(selected_type.get("code") or "").upper() == "EL":
        raise HTTPException(status_code=404, detail="Leave type not found")
    policy = leave_policies_collection.find_one({"leave_type_id": leave_type_id})
    if not policy:
        raise HTTPException(status_code=404, detail="Leave policy not found")
    return _serialize(policy)


@router.post("/policies", status_code=status.HTTP_201_CREATED)
def create_or_update_policy(payload: LeavePolicyCreate, authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    if not _is_admin_or_hr(user):
        raise HTTPException(status_code=403, detail="Only HR/Admin can manage leave policies")
    selected_type = _get_leave_type(payload.leave_type_id, active_only=False)
    if str(selected_type.get("code") or "").upper() == "EL":
        raise HTTPException(status_code=404, detail="Leave type not found")
    now = datetime.now(timezone.utc)
    values = payload.model_dump()
    if values.get("allocation_period") == "monthly" and float(values.get("monthly_entitlement", 0) or 0) <= 0:
        raise HTTPException(status_code=422, detail="Configure a monthly leave allocation greater than zero.")
    if str(selected_type.get("code", "")).upper() == "LOP":
        values.update({"allocation_period": "unlimited", "is_unlimited": True, "annual_entitlement": 0, "monthly_entitlement": 0})
    else:
        values["is_unlimited"] = False
        if values.get("allocation_period") == "monthly":
            values.update({"carry_forward_allowed": False, "max_carry_forward": 0, "accrual_enabled": False})
    values["updated_at"] = now
    leave_policies_collection.update_one({"leave_type_id": payload.leave_type_id}, {"$set": values, "$setOnInsert": {"created_at": now}}, upsert=True)
    record = leave_policies_collection.find_one({"leave_type_id": payload.leave_type_id})
    _audit(user, "LEAVE_POLICY_UPDATED", payload.leave_type_id, values)
    return _serialize(record)


@router.put("/policies/{leave_type_id}")
def update_policy(leave_type_id: str, payload: LeavePolicyUpdate, authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    if not _is_admin_or_hr(user):
        raise HTTPException(status_code=403, detail="Only HR/Admin can manage leave policies")
    selected_type = _get_leave_type(leave_type_id, active_only=False)
    if str(selected_type.get("code") or "").upper() == "EL":
        raise HTTPException(status_code=404, detail="Leave type not found")
    values = {k: v for k, v in payload.model_dump().items() if v is not None}
    current_policy = leave_policies_collection.find_one({"leave_type_id": leave_type_id}) or {}
    if values.get("allocation_period", current_policy.get("allocation_period")) == "monthly":
        monthly_value = values.get("monthly_entitlement", current_policy.get("monthly_entitlement", 0))
        if float(monthly_value or 0) <= 0:
            raise HTTPException(status_code=422, detail="Configure a monthly leave allocation greater than zero.")
    if str(selected_type.get("code", "")).upper() == "LOP":
        values.update({"allocation_period": "unlimited", "is_unlimited": True, "annual_entitlement": 0, "monthly_entitlement": 0})
    elif "allocation_period" in values:
        values["is_unlimited"] = False
        if values.get("allocation_period") == "monthly":
            values.update({"carry_forward_allowed": False, "max_carry_forward": 0, "accrual_enabled": False})
    values["updated_at"] = datetime.now(timezone.utc)
    leave_policies_collection.update_one({"leave_type_id": leave_type_id}, {"$set": values, "$setOnInsert": {"created_at": datetime.now(timezone.utc)}}, upsert=True)
    record = leave_policies_collection.find_one({"leave_type_id": leave_type_id})
    _audit(user, "LEAVE_POLICY_UPDATED", leave_type_id, values)
    return _serialize(record)


@router.get("/company-policy")
def get_company_leave_policy(authorization: str | None = Header(default=None)):
    _current_user(authorization)
    return _serialize(_company_policy())


@router.put("/company-policy")
def update_company_leave_policy(
    payload: LeaveCompanyPolicy,
    authorization: str | None = Header(default=None),
):
    user = _current_user(authorization)
    if not _is_hr_admin(user):
        raise HTTPException(status_code=403, detail="Only HR Admin can manage company leave policy")
    now = datetime.now(timezone.utc)
    values = payload.model_dump()
    leave_policies_collection.update_one(
        {"leave_type_id": "__company_policy__"},
        {
            "$set": {**values, "updated_at": now},
            "$setOnInsert": {"created_at": now},
        },
        upsert=True,
    )
    saved_policy = _company_policy()
    _audit(user, "COMPANY_LEAVE_POLICY_UPDATED", "__company_policy__", values)
    return _serialize(saved_policy)


@router.get("/dashboard")
def leave_dashboard(authorization: str | None = Header(default=None), year: int | None = None):
    user = _current_user(authorization)
    target_year = year or datetime.now(timezone.utc).year
    own_filter = {} if _is_admin_or_hr(user) else {"user_id": str(user["_id"])}
    requests = list(leave_requests_collection.find({**own_filter, "from_date": {"$regex": f"^{target_year}-"}}))
    summary = {"total_requests": len(requests), "pending": 0, "approved": 0, "rejected": 0, "cancelled": 0, "total_days": 0.0, "approved_days": 0.0}
    by_type: dict[str, float] = {}
    for item in requests:
        state = item.get("status", "pending")
        summary[state] = summary.get(state, 0) + 1
        days = float(item.get("days", 0))
        summary["total_days"] += days
        if state == "approved":
            summary["approved_days"] += days
        code_record = leave_types_collection.find_one({"_id": _parse_object_id(item["leave_type_id"], "leave type")})
        code = code_record.get("code", "Unknown") if code_record else "Unknown"
        if state == "approved":
            by_type[code] = by_type.get(code, 0) + days
    summary["total_days"] = round(summary["total_days"], 2)
    summary["approved_days"] = round(summary["approved_days"], 2)
    balance_rows = []
    for leave_type in leave_types_collection.find({"is_active": True, "code": {"$ne": "EL"}}).sort("name", 1):
        if not _leave_stage_allowed(user, leave_type):
            continue
        balance = _ensure_balance(str(user["_id"]), str(leave_type["_id"]), target_year)
        balance_rows.append(_balance_response(balance, leave_type, user))
    paid_rows = [row for row in balance_rows if row.get("is_paid")]
    unpaid_used = sum(float(row.get("used", 0) or 0) for row in balance_rows if not row.get("is_paid"))
    def numeric(value):
        try: return float(value)
        except (TypeError, ValueError): return 0.0
    paid_allocated = sum(numeric(row.get("allocated")) for row in paid_rows)
    paid_used = sum(numeric(row.get("used")) for row in paid_rows)
    paid_pending = sum(numeric(row.get("pending")) for row in balance_rows)
    paid_available = sum(numeric(row.get("available")) for row in paid_rows)
    summary["paid_leave_allocated"] = round(paid_allocated, 2)
    summary["paid_leave_used"] = round(paid_used, 2)
    summary["pending_leave_days"] = round(paid_pending, 2)
    summary["remaining_paid_leave"] = round(paid_available, 2)
    summary["unpaid_leave_used"] = round(unpaid_used, 2)
    return {"year": target_year, "summary": summary, "days_by_leave_type": by_type, "leave_type_balances": balance_rows}


@router.get("/reports")
def leave_report(authorization: str | None = Header(default=None), year: int | None = None, month: int | None = Query(default=None, ge=1, le=12), status_filter: str | None = Query(default=None, alias="status"), employee_id: str | None = None, leave_type_id: str | None = None):
    user = _current_user(authorization)
    if not _is_admin_or_hr(user):
        raise HTTPException(status_code=403, detail="Only HR/Admin can view leave reports")
    target_year = year or datetime.now(timezone.utc).year
    query: dict[str, Any] = {}
    if status_filter:
        query["status"] = status_filter.lower()
    if employee_id:
        target = users_collection.find_one({"employee_id": employee_id})
        query["user_id"] = str(target["_id"]) if target else "__not_found__"
    if leave_type_id:
        query["leave_type_id"] = leave_type_id
    records = []
    for record in leave_requests_collection.find(query).sort("created_at", -1):
        if not str(record.get("from_date", "")).startswith(f"{target_year}-"):
            continue
        if month and int(record["from_date"][5:7]) != month:
            continue
        records.append(_request_response(record, user))
    totals = {"requests": len(records), "days": round(sum(float(r.get("days", 0)) for r in records), 2), "approved_days": round(sum(float(r.get("days", 0)) for r in records if r.get("status") == "approved"), 2)}
    return {"year": target_year, "month": month, "totals": totals, "rows": records}


@router.get("/reports/csv")
def leave_report_csv(authorization: str | None = Header(default=None), year: int | None = None, month: int | None = Query(default=None, ge=1, le=12)):
    # Explicit None values: calling an endpoint function directly would otherwise
    # pass FastAPI's Query(...) default objects (truthy) into the filters.
    data = leave_report(authorization=authorization, year=year, month=month, status_filter=None, employee_id=None, leave_type_id=None)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Employee ID", "Employee Name", "Leave Type", "From", "To", "Days", "Day Part", "Status", "Reason", "Approver", "Remarks"])
    for row in data["rows"]:
        writer.writerow([row.get("employee_id", ""), row.get("employee_name", ""), row.get("leave_type_name", ""), row.get("from_date", ""), row.get("to_date", ""), row.get("days", ""), row.get("day_part_label", ""), row.get("status", ""), row.get("reason", ""), row.get("approver_name", ""), row.get("remarks", "")])
    suffix = f"-{data['month']:02d}" if data["month"] else ""
    filename = f"leave-report-{data['year']}{suffix}.csv"
    return Response(content=output.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/notifications")
def leave_notifications(authorization: str | None = Header(default=None), limit: int = Query(default=20, ge=1, le=100)):
    user = _current_user(authorization)
    now = datetime.now(timezone.utc)
    records = leave_notifications_collection.find(
        {
            "recipient_user_id": str(user["_id"]),
            "is_deleted": {"$ne": True},
            "deleted_at": None,
            "$or": [{"expires_at": {"$gt": now}}, {"expires_at": None}, {"expires_at": {"$exists": False}}],
        }
    ).sort("created_at", -1).limit(limit)
    response = []
    for record in records:
        item = _serialize(record)
        item["message"] = _format_leave_notification_message(item.get("message", ""))
        response.append(item)
    return response

# Employee permission workflow (separate from full/half-day leave requests).
class PermissionApplicationCreate(BaseModel):
    permission_date: date
    start_time: str = Field(min_length=5, max_length=5)
    end_time: str = Field(min_length=5, max_length=5)
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("start_time", "end_time")
    @classmethod
    def validate_time(cls, value: str) -> str:
        try:
            datetime.strptime(value, "%H:%M")
        except ValueError as exc:
            raise ValueError("Time must use 24-hour HH:MM format") from exc
        return value

    @field_validator("reason")
    @classmethod
    def validate_permission_reason(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Reason is required")
        return value

    def validate_interval(self) -> None:
        if self.end_time <= self.start_time:
            raise HTTPException(status_code=422, detail="End time must be later than start time on the selected date.")


def _permission_eligibility(
    user: dict[str, Any], permission_date: date, start_time: str, end_time: str,
    validate_window: bool = True,
) -> dict[str, Any]:
    try:
        datetime.strptime(start_time, "%H:%M")
        datetime.strptime(end_time, "%H:%M")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="Permission times must use 24-hour HH:MM format.") from exc
    if end_time <= start_time:
        raise HTTPException(status_code=422, detail="End time must be later than start time on the selected date.")
    if validate_window:
        today = company_now().date()
        if permission_date < today:
            raise HTTPException(status_code=422, detail="Permission cannot be applied for a past date.")
        if permission_date > today + timedelta(days=PERMISSION_FORWARD_DAYS):
            raise HTTPException(
                status_code=422,
                detail=f"Permission can be applied only from today to {(today + timedelta(days=PERMISSION_FORWARD_DAYS)).isoformat()} (the next {PERMISSION_FORWARD_DAYS} days).",
            )
    if permission_date.weekday() in company_weekly_off_weekdays():
        raise HTTPException(status_code=422, detail="Permission cannot be requested on a Weekly Off date.")
    conflicts = _weekly_off_conflicts(str(user["_id"]), permission_date, permission_date)
    if conflicts:
        raise HTTPException(status_code=422, detail="Permission cannot be requested on a selected or approved Weekly Off date.")

    from app import attendance_requests as attendance_request_logic
    calendar = attendance_request_logic._build_calendar(user, permission_date.year, permission_date.month)
    day = next(
        (item for item in calendar["days"] if item.get("attendance_date") == permission_date.isoformat()),
        None,
    )
    if not day:
        raise HTTPException(status_code=422, detail="Attendance status is unavailable for the selected permission date.")
    if day.get("is_holiday") or day.get("status") == "Holiday":
        raise HTTPException(status_code=422, detail="Permission cannot be requested on a Holiday.")

    approved_leaves = attendance_request_logic._approved_leaves_for_date(
        permission_date.isoformat(), str(user["_id"]),
    )
    if any(str(item.get("day_part") or "full_day").casefold() == "full_day" for item in approved_leaves):
        raise HTTPException(status_code=422, detail="Permission cannot be requested on an approved Leave date.")

    half_side = None
    half_leave = next(
        (
            item for item in approved_leaves
            if str(item.get("day_part") or "").casefold() in {"first_half", "second_half"}
        ),
        None,
    )
    if half_leave:
        half_side = "second" if half_leave.get("day_part") == "first_half" else "first"
        attendance_status = "Half-Day Present"
    else:
        attendance_status = str(day.get("status") or "")
        if attendance_status == "Half-Day Present":
            present_side = day.get("half_day_present_side")
            if present_side not in {"first", "second"}:
                raise HTTPException(status_code=422, detail="The remaining working half could not be determined for this Half-Day Present date.")
            half_side = "second" if present_side == "first" else "first"
        elif attendance_status == "Half-Day Not Marked":
            half_statuses = {
                "first": str(day.get("first_half_status") or ""),
                "second": str(day.get("second_half_status") or ""),
            }
            unmarked = [side for side, value in half_statuses.items() if value.casefold() == "not marked"]
            if len(unmarked) != 1:
                raise HTTPException(status_code=422, detail="The remaining working half could not be determined for this date.")
            half_side = unmarked[0]
        elif attendance_status not in {"Present", "Not Marked", "Upcoming"}:
            raise HTTPException(
                status_code=422,
                detail=f"Permission cannot be requested for an attendance status of {attendance_status or 'Unknown'}.",
            )

    from app.working_details import applicable_schedule, clock_minutes
    schedule = applicable_schedule(str(user["_id"]), permission_date)
    shift_start = clock_minutes(schedule.get("scheduled_work_start_time"))
    shift_end = clock_minutes(schedule.get("scheduled_work_end_time"))
    if shift_start is None or shift_end is None:
        raise HTTPException(status_code=422, detail="A working schedule is not configured for the selected permission date.")
    shift_duration = (shift_end - shift_start) % 1440
    if shift_duration <= 0:
        raise HTTPException(status_code=422, detail="The working schedule is invalid for the selected permission date.")
    request_start = clock_minutes(start_time)
    request_end = clock_minutes(end_time)
    if request_start is None or request_end is None or request_end <= request_start:
        raise HTTPException(status_code=422, detail="Enter a valid Permission time interval.")
    offset_start = (request_start - shift_start) % 1440
    duration = request_end - request_start
    offset_end = offset_start + duration
    if offset_end > shift_duration:
        raise HTTPException(
            status_code=422,
            detail=f"Permission must fall within the scheduled working time ({schedule['scheduled_work_start_time']}–{schedule['scheduled_work_end_time']}).",
        )
    if half_side:
        midpoint = shift_duration // 2
        if half_side == "first" and offset_end > midpoint:
            raise HTTPException(status_code=422, detail="Permission must fall within the remaining first working half.")
        if half_side == "second" and offset_start < midpoint:
            raise HTTPException(status_code=422, detail="Permission must fall within the remaining second working half.")

    return {
        "eligible": True,
        "attendance_status": attendance_status,
        "remaining_half": f"{half_side}_half" if half_side else None,
        "scheduled_start_time": schedule["scheduled_work_start_time"],
        "scheduled_end_time": schedule["scheduled_work_end_time"],
    }


def _permission_response(record: dict[str, Any]) -> dict[str, Any]:
    result = _serialize(record)
    employee = users_collection.find_one({"_id": _parse_object_id(result["user_id"], "employee user")})
    result["employee_name"] = employee.get("name") if employee else "Employee"
    result["employee_id"] = employee.get("employee_id") if employee else None
    # A request unassigned by re-routing has no approver (not the stored manager).
    approver_id = "" if record.get("routing_problem") and not record.get("approver_id") else _permission_approver_id(record)
    approver = users_collection.find_one({"_id": ObjectId(approver_id)}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(approver_id) else None
    result["approver_name"] = approver.get("name") if approver else None
    result["approver_employee_id"] = approver.get("employee_id") if approver else None
    for step in result.get("approval_chain") or []:
        step_id = str(step.get("approver_id") or "")
        step_user = users_collection.find_one({"_id": ObjectId(step_id)}, {"employee_id": 1, "name": 1}) if ObjectId.is_valid(step_id) else None
        if step_user:
            step["approver_name"] = step.get("approver_name") or step_user.get("name", "")
            step["approver_employee_id"] = step_user.get("employee_id", "")
    result["approval_level"] = APPROVAL_STAGES.get(record.get("approval_stage") or "reporting_manager", (None, None, None))[2]
    cancellation = record.get("cancellation") or {}
    result["can_request_cancellation"] = (
        record.get("status") == "approved"
        and cancellation.get("status") != "pending"
        and str(record.get("permission_date", "")) >= company_now().date().isoformat()
    )
    return result


def wfh_late_permission_month_summary(user_id: str, today: date | None = None) -> dict[str, Any]:
    """One employee's WFH Late Permission requests for the current month.

    The month is the organization's (Asia/Kolkata) calendar month and the
    requests are matched on their organization-local ``permission_date``, so
    the employee page and every approval view report the same numbers.
    Cancelled requests are not counted.
    """
    today = today or company_now().date()
    month_start = today.replace(day=1)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    counts = {"pending": 0, "approved": 0, "rejected": 0}
    for row in permission_requests_collection.aggregate([
        {"$match": {
            "user_id": str(user_id),
            "request_type": WFH_LATE_PERMISSION_REQUEST_TYPE,
            "permission_date": {"$gte": month_start.isoformat(), "$lt": next_month.isoformat()},
            "status": {"$ne": "cancelled"},
        }},
        {"$group": {"_id": "$status", "count": {"$sum": 1}}},
    ]):
        key = str(row.get("_id") or "")
        counts[key] = counts.get(key, 0) + int(row.get("count") or 0)
    return {
        "month": month_start.strftime("%Y-%m"),
        "month_label": month_start.strftime("%B %Y"),
        "timezone": str(ORG_TIMEZONE),
        "total": sum(counts.values()),
        "approved": counts.get("approved", 0),
        "pending": counts.get("pending", 0),
        "rejected": counts.get("rejected", 0),
    }


def _late_permission_response(record: dict[str, Any]) -> dict[str, Any]:
    """Permission response plus the WFH-specific details the employee page shows."""
    result = _permission_response(record)
    clicked = record.get("check_in_button_clicked_at") or record.get("check_in_attempted_at")
    if isinstance(clicked, datetime):
        if clicked.tzinfo is None:
            clicked = clicked.replace(tzinfo=timezone.utc)
        result["check_in_clicked_time"] = clicked.astimezone(ORG_TIMEZONE).strftime("%H:%M")
    else:
        result["check_in_clicked_time"] = None
    decided_id = str(record.get("decided_by") or "")
    decided = users_collection.find_one({"_id": ObjectId(decided_id)}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(decided_id) else None
    result["decided_by_name"] = decided.get("name") if decided else None
    result["decided_by_employee_id"] = decided.get("employee_id") if decided else None
    result["permission_label"] = "Late Permission"
    # Cancellation is not part of the WFH Late Permission workflow.
    result["can_request_cancellation"] = False
    return result


def _permission_notify(recipient_id: str, title: str, message: str, permission_id: str) -> None:
    # Reuse the established Leave notification collection, ID sequence, and UI.
    if not ObjectId.is_valid(recipient_id):
        return
    recipient = users_collection.find_one({"_id": ObjectId(recipient_id)})
    if not recipient:
        return
    sequence = notification_sequences_collection.find_one_and_update(
        {"_id": "leave_notification"}, {"$inc": {"value": 1}},
        upsert=True, return_document=ReturnDocument.AFTER,
    )
    related_request = permission_requests_collection.find_one(
        {"_id": ObjectId(permission_id)}, {"request_type": 1},
    ) if ObjectId.is_valid(str(permission_id)) else None
    notification_type = "wfh_late_check_in" if related_request and related_request.get("request_type") == "wfh_late_check_in" else "permission"
    leave_notifications_collection.insert_one({
        "leave_notification_id": f"L{int(sequence['value']):03d}",
        "recipient_user_id": recipient_id,
        "employee_name": recipient.get("name"),
        "employee_id": recipient.get("employee_id"),
        "leave_request_id": None,
        "permission_request_id": permission_id,
        "related_user_id": recipient_id,
        "related_user_name": recipient.get("name"),
        "notification_type": notification_type, "title": title, "message": message,
        "is_read": False, "is_starred": False, "is_deleted": False,
        "created_at": datetime.now(timezone.utc), "expires_at": None,
        "read_at": None, "deleted_at": None,
    })


@router.get("/permissions/approval-preview")
def permission_approval_preview(authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    try:
        chain = resolve_permission_approval_chain(user)
        for step in chain:
            approver = users_collection.find_one({"_id": ObjectId(step["approver_id"])}, {"name": 1, "employee_id": 1})
            if approver:
                step["approver_name"] = approver.get("name", "")
                step["approver_employee_id"] = approver.get("employee_id", "")
        return {"approval_chain": chain, "problem": None}
    except HTTPException as exc:
        return {"approval_chain": [], "problem": exc.detail}


@router.get("/permissions/eligibility")
def permission_eligibility_preview(
    permission_date: date,
    start_time: str,
    end_time: str,
    authorization: str | None = Header(default=None),
):
    user = _current_user(authorization)
    try:
        eligibility = _permission_eligibility(user, permission_date, start_time, end_time)
        return {**eligibility, "problem": None}
    except HTTPException as exc:
        return {"eligible": False, "problem": exc.detail}


@router.post("/permissions", status_code=status.HTTP_201_CREATED)
def apply_permission(payload: PermissionApplicationCreate, authorization: str | None = Header(default=None)):
    payload.validate_interval()
    user = _current_user(authorization)
    _permission_eligibility(user, payload.permission_date, payload.start_time, payload.end_time)
    # Employee -> Reporting Manager, Reporting Manager -> HOD, HOD / HR Admin -> HR Admin.
    approval_chain = resolve_permission_approval_chain(user)
    approval_stage = approval_chain[0]["stage"]
    approver_id = approval_chain[0]["approver_id"]
    approver = users_collection.find_one({"_id": ObjectId(approver_id), "is_active": True})
    overlapping = permission_requests_collection.find_one({
        "user_id": str(user["_id"]), "permission_date": payload.permission_date.isoformat(),
        "request_type": {"$exists": False},
        "status": {"$in": ["pending", "approved"]},
        "start_time": {"$lt": payload.end_time}, "end_time": {"$gt": payload.start_time},
    })
    if overlapping:
        raise HTTPException(status_code=409, detail="This permission overlaps an existing pending or approved request.")
    now = datetime.now(timezone.utc)
    record = {
        "user_id": str(user["_id"]), "reporting_manager_id": _get_reporting_manager_id(user),
        "approver_id": approver_id, "approval_stage": approval_stage,
        "approval_chain": approval_chain, "approval_history": [{"stage": approval_stage, "approver_id": approver_id, "action": "assigned", "at": now}],
        "permission_date": payload.permission_date.isoformat(), "start_time": payload.start_time,
        "end_time": payload.end_time, "reason": payload.reason, "status": "pending",
        "created_at": now, "updated_at": now,
    }
    result = permission_requests_collection.insert_one(record)
    record["_id"] = result.inserted_id
    record["approver_notified"] = _safe_notify(
        _permission_notify, approver_id, "Permission approval required",
        f"{user.get('name', 'Employee')} requested permission on {payload.permission_date.strftime('%A, %d %b %Y')} from {payload.start_time} to {payload.end_time} for your {APPROVAL_STAGES[approval_stage][2]} approval.",
        str(result.inserted_id),
    )
    _audit(user, "PERMISSION_SUBMITTED", str(result.inserted_id), {"permission_date": payload.permission_date.isoformat(), "approver_id": approver_id})
    return _permission_response(record)


@router.get("/permissions/my-requests")
def my_permission_requests(authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    records = permission_requests_collection.find({
        "user_id": str(user["_id"]), "request_type": {"$exists": False},
    }).sort("created_at", -1)
    return [_permission_response(record) for record in records]


@router.get("/permissions/my-late-permissions")
def my_late_permission_requests(authorization: str | None = Header(default=None)):
    """The employee's WFH Late Permission requests and current-month count."""
    user = _current_user(authorization)
    user_id = str(user["_id"])
    records = permission_requests_collection.find({
        "user_id": user_id, "request_type": WFH_LATE_PERMISSION_REQUEST_TYPE,
    }).sort([("permission_date", -1), ("created_at", -1)])
    return {
        "summary": wfh_late_permission_month_summary(user_id),
        "requests": [_late_permission_response(record) for record in records],
    }


@router.get("/permissions/time-balance")
def my_permission_time_balance(authorization: str | None = Header(default=None)):
    user = _current_user(authorization)
    from app.time_adjustments import _permission_time_summary
    return _permission_time_summary(str(user["_id"]))


@router.get("/permissions/pending")
def pending_permission_requests(authorization: str | None = Header(default=None)):
    """Permission requests and cancellation requests assigned to the current user."""
    user = _current_user(authorization)
    user_id = str(user["_id"])
    query: dict[str, Any] = {
        "status": "pending",
        "user_id": {"$ne": user_id},
        "$or": [
            {"approver_id": user_id},
            # Records created before per-role routing (and WFH late check-in).
            {"approver_id": {"$exists": False}, "reporting_manager_id": user_id},
        ],
    }
    records = list(permission_requests_collection.find(query).sort("created_at", 1))
    cancellations = list(permission_requests_collection.find({
        "status": "approved", "cancellation.status": "pending", "cancellation.approver_id": user_id,
    }).sort("cancellation.requested_at", 1))
    role = str(user.get("role", "")).strip().lower()
    summaries: dict[str, dict[str, Any]] = {}

    def with_late_summary(record: dict[str, Any]) -> dict[str, Any]:
        result = _permission_response(record)
        applicant_id = str(record.get("user_id") or "")
        if applicant_id not in summaries:
            summaries[applicant_id] = wfh_late_permission_month_summary(applicant_id)
        result["late_permission_month_summary"] = summaries[applicant_id]
        return result

    return {
        "can_approve": bool(records or cancellations or _direct_report_ids(user_id) or role in {HOD_ROLE, HR_ADMIN_ROLE}),
        "requests": [with_late_summary(record) for record in records],
        "cancellation_requests": [_permission_response(record) for record in cancellations],
    }


def _permission_approver_id(record: dict[str, Any]) -> str:
    return str(record.get("approver_id") or record.get("reporting_manager_id") or "")


def _decide_permission(request_id: str, approved: bool, approver: dict[str, Any], remarks: str | None) -> dict[str, Any]:
    record = permission_requests_collection.find_one({"_id": _parse_object_id(request_id, "permission request")})
    if not record:
        raise HTTPException(status_code=404, detail="Permission request not found")
    if record.get("status") != "pending":
        raise HTTPException(status_code=409, detail="This permission request has already been decided.")
    if str(record.get("user_id")) == str(approver["_id"]):
        raise HTTPException(status_code=403, detail="You cannot approve or reject your own permission request.")
    if record.get("routing_problem") and not record.get("approver_id"):
        # Unassigned by re-routing: no stored manager may decide it until HR Admin fixes the hierarchy.
        raise HTTPException(status_code=409, detail=f"This permission request has no valid approver yet: {record['routing_problem']} HR Admin must correct the approver assignment.")

    # Older WFH late-check-in requests were stored with only a reporting_manager_id.
    # Normalize them to the same two-stage chain used by regular Permission requests
    # before checking the current approver or attempting the atomic decision update.
    if record.get("request_type") == "wfh_late_check_in" and not record.get("approval_chain"):
        employee_id = str(record.get("user_id") or "")
        employee = users_collection.find_one({"_id": _parse_object_id(employee_id, "employee user")}) if ObjectId.is_valid(employee_id) else None
        if not employee:
            raise HTTPException(status_code=404, detail="Permission applicant not found.")
        chain_resolver = resolve_wfh_late_check_in_approval_chain if record.get("request_type") == "wfh_late_check_in" else resolve_permission_approval_chain
        chain = chain_resolver(employee)
        first = chain[0]
        legacy_assignee = _permission_approver_id(record)
        if legacy_assignee and legacy_assignee != first["approver_id"]:
            raise HTTPException(status_code=409, detail="The WFH permission approval assignment has changed. Refresh the request and contact HR Admin if it remains unassigned.")
        permission_requests_collection.update_one(
            {"_id": record["_id"], "status": "pending", "approval_chain": {"$exists": False}},
            {"$set": {
                "approval_chain": chain,
                "approval_stage": first["stage"],
                "approver_id": first["approver_id"],
                "reporting_manager_id": first["approver_id"],
                "updated_at": datetime.now(timezone.utc),
            }},
        )
        record = permission_requests_collection.find_one({"_id": record["_id"]}) or {
            **record, "approval_chain": chain, "approval_stage": first["stage"], "approver_id": first["approver_id"],
        }

    if _permission_approver_id(record) != str(approver["_id"]):
        raise HTTPException(status_code=403, detail="Only the currently assigned approver can approve or reject this permission request.")
    if approved and record.get("request_type") != "wfh_late_check_in":
        employee = users_collection.find_one({"_id": _parse_object_id(record["user_id"], "employee user")})
        if not employee:
            raise HTTPException(status_code=404, detail="Permission applicant not found.")
        _permission_eligibility(
            employee, date.fromisoformat(record["permission_date"]),
            record["start_time"], record["end_time"], validate_window=False,
        )
    now = datetime.now(timezone.utc)
    chain = record.get("approval_chain") or []
    current_index = next((i for i, item in enumerate(chain) if item.get("stage") == record.get("approval_stage") and item.get("approver_id") == str(approver["_id"])), -1)
    if approved and current_index >= 0 and current_index + 1 < len(chain):
        next_step = chain[current_index + 1]
        changed = permission_requests_collection.update_one(
            {"_id": record["_id"], "status": "pending", "approver_id": str(approver["_id"])},
            {"$set": {"approval_stage": next_step["stage"], "approver_id": next_step["approver_id"], "updated_at": now},
             "$push": {"approval_history": {"stage": record.get("approval_stage"), "approver_id": str(approver["_id"]), "action": "forwarded", "remarks": remarks, "at": now, "next_stage": next_step["stage"], "next_approver_id": next_step["approver_id"]}}},
        )
        if changed.modified_count != 1:
            raise HTTPException(status_code=409, detail="This permission request was already processed.")
        _permission_notify(next_step["approver_id"], f"{APPROVAL_STAGES[next_step['stage']][2]} Permission Approval Required", f"Permission request for {record['permission_date']} from {record['start_time']} to {record['end_time']} is forwarded to you for {APPROVAL_STAGES[next_step['stage']][2]} approval.", request_id)
        _permission_notify(record["user_id"], "Permission approval progress", f"Your permission request for {record['permission_date']} ({record['start_time']}–{record['end_time']}) was approved by {approver.get('name', 'the approver')} and forwarded to {next_step.get('approver_name') or APPROVAL_STAGES[next_step['stage']][2]} for the next review.", request_id)
        return _permission_response(permission_requests_collection.find_one({"_id": record["_id"]}))
    if not approved and current_index >= 0 and current_index < len(chain) - 1:
        final_step = chain[-1]
        changed = permission_requests_collection.update_one(
            {"_id": record["_id"], "status": "pending", "approver_id": str(approver["_id"])},
            {"$set": {"approval_stage": final_step["stage"], "approver_id": final_step["approver_id"],
                      "intermediate_rejection": {"stage": record.get("approval_stage"),
                          "approver_id": str(approver["_id"]), "approver_name": approver.get("name"),
                          "remarks": remarks, "at": now}, "updated_at": now},
             "$push": {"approval_history": {"stage": record.get("approval_stage"),
                 "approver_id": str(approver["_id"]), "action": "rejected_forwarded",
                 "remarks": remarks, "at": now, "forwarded_to_stage": final_step["stage"],
                 "forwarded_to_approver_id": final_step["approver_id"]}}},
        )
        if changed.modified_count != 1:
            raise HTTPException(status_code=409, detail="This permission request was already processed.")
        final_label = APPROVAL_STAGES[final_step["stage"]][2]
        _permission_notify(final_step["approver_id"], "Permission request escalated for final decision",
            f"Permission request for {record['permission_date']} from {record['start_time']} to {record['end_time']} was rejected by {approver.get('name', 'an intermediate approver')} and is forwarded to you for the final decision. Remarks: {remarks or 'Not provided'}.", request_id)
        _permission_notify(record["user_id"], "Permission request escalated",
            f"Your permission request for {record['permission_date']} ({record['start_time']}–{record['end_time']}) was not supported by {approver.get('name', 'the approver')} and has been forwarded to {final_step.get('approver_name') or final_label} for the final decision. Remarks: {remarks or 'Not provided'}.", request_id)
        _audit(approver, "PERMISSION_REJECTION_FORWARDED", request_id, {"final_approver_id": final_step["approver_id"]})
        return _permission_response(permission_requests_collection.find_one({"_id": record["_id"]}))

    new_status = "approved" if approved else "rejected"
    result = permission_requests_collection.update_one(
        {"_id": record["_id"], "status": "pending", "approver_id": str(approver["_id"])},
        {"$set": {"status": new_status, "decided_by": str(approver["_id"]), "decision_remarks": remarks, "decided_at": now, "updated_at": now},
         "$push": {"approval_history": _history_entry(new_status, record.get("approval_stage"), approver, now, remarks=remarks)}},
    )
    if result.modified_count != 1:
        raise HTTPException(status_code=409, detail="This permission request was already processed.")
    employee_id = str(record["user_id"])
    employee = users_collection.find_one({"_id": _parse_object_id(employee_id, "employee user")})
    if approved:
        if record.get("request_type") != "wfh_late_check_in":
            # Regular Permission requests may attach their approved interval to
            # attendance and consume an eligible Permission-time credit. WFH late
            # check-in approval only extends the WFH check-in deadline; it must not
            # consume regular Permission balances or write a regular Permission row.
            attendance = db["attendance"]
            attendance.update_one(
                {"user_id": employee_id, "attendance_date": record["permission_date"]},
                {"$set": {"approved_permission": {"request_id": request_id, "start_time": record["start_time"], "end_time": record["end_time"], "reason": record["reason"], "approved_by": str(approver["_id"]), "approved_at": now}}},
            )
            from app.time_adjustments import consume_permission_credit
            consume_permission_credit(
                permission_requests_collection.find_one({"_id": record["_id"]}) or record,
                str(approver["_id"]),
            )
        _permission_notify(employee_id, "Permission approved", f"Your permission for {record['permission_date']} from {record['start_time']} to {record['end_time']} was approved.", request_id)
    else:
        _permission_notify(employee_id, "Permission rejected", f"Your permission request for {record['permission_date']} from {record['start_time']} to {record['end_time']} was rejected.", request_id)
    _audit(approver, "PERMISSION_APPROVED" if approved else "PERMISSION_REJECTED", request_id, {"employee_user_id": employee_id, "remarks": remarks})
    updated = permission_requests_collection.find_one({"_id": record["_id"]})
    return _permission_response(updated)


@router.put("/permissions/{request_id}/approve")
def approve_permission(request_id: str, payload: LeaveDecisionPayload, authorization: str | None = Header(default=None)):
    return _decide_permission(request_id, True, _current_user(authorization), payload.remarks)


@router.put("/permissions/{request_id}/reject")
def reject_permission(request_id: str, payload: LeaveDecisionPayload, authorization: str | None = Header(default=None)):
    return _decide_permission(request_id, False, _current_user(authorization), payload.remarks)


@router.post("/requests/bulk-decision")
def bulk_decide_leave(payload: BulkDecisionPayload, authorization: str | None = Header(default=None)):
    """Approve or reject several pending leave requests; each one runs the normal checks."""
    actor = _current_user(authorization)
    decision = LeaveDecisionPayload(remarks=payload.remarks or (BULK_APPROVE_DEFAULT_REMARKS if payload.action == "approve" else None))
    handler = approve_leave if payload.action == "approve" else reject_leave
    return run_bulk("leave", actor, payload, lambda request_id: handler(request_id, decision, authorization))


@router.post("/permissions/bulk-decision")
def bulk_decide_permissions(payload: BulkDecisionPayload, authorization: str | None = Header(default=None)):
    """Approve or reject several pending permission / WFH late check-in requests."""
    actor = _current_user(authorization)
    remarks = payload.remarks or (BULK_APPROVE_DEFAULT_REMARKS if payload.action == "approve" else None)
    return run_bulk("permission", actor, payload,
                    lambda request_id: _decide_permission(request_id, payload.action == "approve", _current_user(authorization), remarks))



# ---------------------------------------------------------------------------
# Cancellation of approved leave / permission, routed through the original leave hierarchy
# ---------------------------------------------------------------------------

def _original_approver(approver_id: Any, applicant_id: str) -> dict[str, Any]:
    """The person who approved the request; never re-derived from current assignments."""
    approver_id = str(approver_id or "")
    approver = users_collection.find_one({"_id": ObjectId(approver_id), "is_active": True}) if ObjectId.is_valid(approver_id) else None
    if not approver or approver_id == applicant_id:
        raise HTTPException(
            status_code=409,
            detail="The person who approved this request is no longer available to decide a cancellation. Please contact HR Admin.",
        )
    return approver


def _cancellation_request(collection: Any, record: dict[str, Any], approver: dict[str, Any], reason: str | None, now: datetime) -> None:
    # Reuse the original leave approval hierarchy and preserve its order. The
    # first approver owns the active decision; subsequent approvers receive the
    # request as it is forwarded through the same chain.
    chain = list(record.get("approval_chain") or [])
    if not chain:
        chain = [{"stage": record.get("approved_stage") or "reporting_manager", "approver_id": str(approver["_id"]), "approver_name": approver.get("name", "")}]
    applicant_id = str(record.get("user_id") or "")
    applicant = users_collection.find_one({"_id": ObjectId(applicant_id)}) if ObjectId.is_valid(applicant_id) else None
    active_chain: list[dict[str, Any]] = []
    seen_approvers: set[str] = {applicant_id}
    for step in chain:
        step_id = str(step.get("approver_id") or "")
        stage = step.get("stage")
        active_user = users_collection.find_one({"_id": ObjectId(step_id), "is_active": True}) if ObjectId.is_valid(step_id) else None
        if active_user and step_id in seen_approvers and stage == "line_manager":
            active_user = None  # Line Manager duplicates an earlier approver: use the fallback.
        if not active_user:
            # The original approver is gone: the current holder of the stage
            # takes over (Line Manager -> HOD -> HR Admin), as for new requests.
            if not applicant:
                raise HTTPException(status_code=409, detail="The employee account could not be verified to replace an unavailable approver.")
            try:
                stage, active_user = cancellation_replacement(
                    applicant, "hod" if stage == "line_manager" and step_id in seen_approvers else stage,
                    hr_admin_fallback=True,
                )
            except HTTPException as exc:
                label = APPROVAL_STAGES.get(step.get("stage"), (None, None, "approver"))[2]
                raise HTTPException(status_code=409, detail=f"The {label} in the original approval chain is no longer available and no replacement approver is assigned: {exc.detail}") from exc
            step = {"stage": stage, "approver_id": str(active_user["_id"]), "approver_name": active_user.get("name", ""),
                    "approver_employee_id": active_user.get("employee_id", "")}
        approver_id = str(active_user["_id"])
        if approver_id in seen_approvers:
            continue  # Never ask the same person twice in one cancellation.
        active_chain.append({**step, "approver_name": step.get("approver_name") or active_user.get("name", "")})
        seen_approvers.add(approver_id)
    chain = active_chain
    first = chain[0] if chain else {}
    current = users_collection.find_one({"_id": ObjectId(str(first.get("approver_id"))), "is_active": True}) if ObjectId.is_valid(str(first.get("approver_id") or "")) else None
    if not current:
        raise HTTPException(status_code=409, detail="The leave approval chain is no longer available. Please contact HR Admin.")
    result = collection.update_one(
        {"_id": record["_id"], "status": "approved", "cancellation.status": {"$ne": "pending"}},
        {"$set": {
            "cancellation": {
                "status": "pending", "reason": (reason or "").strip() or None,
                "requested_at": now, "approver_id": str(current["_id"]),
                "approver_name": current.get("name"), "approval_stage": first.get("stage"),
                "approval_chain": chain, "approval_history": [],
            },
            "updated_at": now,
        }},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=409, detail="A cancellation is already pending, or the request is no longer approved.")


def _assert_cancellation_approver(record: dict[str, Any], approver: dict[str, Any]) -> None:
    cancellation = record.get("cancellation") or {}
    if record.get("status") != "approved" or cancellation.get("status") != "pending":
        raise HTTPException(status_code=409, detail="There is no pending cancellation request for this record.")
    if str(record.get("user_id")) == str(approver["_id"]):
        raise HTTPException(status_code=403, detail="You cannot decide the cancellation of your own request.")
    if cancellation.get("routing_problem") and not cancellation.get("approver_id"):
        raise HTTPException(status_code=409, detail=f"This cancellation has no valid approver yet: {cancellation['routing_problem']} HR Admin must correct the approver assignment.")
    if cancellation.get("approver_id") != str(approver["_id"]):
        raise HTTPException(status_code=403, detail="This cancellation is assigned to another approver in the approval hierarchy.")


def _cancellation_update(approved: bool, remarks: str | None, now: datetime) -> dict[str, Any]:
    return {
        "cancellation.status": "approved" if approved else "rejected",
        "cancellation.decided_at": now,
        "cancellation.remarks": remarks,
        "updated_at": now,
    }


def _cancellation_decision_filter(record: dict[str, Any], approver: dict[str, Any]) -> dict[str, Any]:
    return {"_id": record["_id"], "status": "approved", "cancellation.status": "pending", "cancellation.approver_id": str(approver["_id"])}


@router.put("/requests/{request_id}/cancellation/{decision}")
def decide_leave_cancellation(
    request_id: str,
    decision: str,
    payload: LeaveDecisionPayload,
    authorization: str | None = Header(default=None),
):
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=404, detail="Unknown decision")
    approver = _current_user(authorization)
    object_id = _parse_object_id(request_id, "leave request")
    record = leave_requests_collection.find_one({"_id": object_id})
    if not record:
        raise HTTPException(status_code=404, detail="Leave request not found")
    _assert_cancellation_approver(record, approver)
    now = datetime.now(timezone.utc)
    days = float(record["days"])
    approved = decision == "approve"
    cancellation = record.get("cancellation") or {}
    chain = cancellation.get("approval_chain") or record.get("approval_chain") or []
    current_index = next((i for i, step in enumerate(chain)
                          if str(step.get("approver_id") or "") == str(approver["_id"])
                          and step.get("stage") == cancellation.get("approval_stage")), -1)
    if current_index < 0:
        raise HTTPException(status_code=409, detail="The cancellation approval stage is no longer valid.")

    if not approved and current_index < len(chain) - 1:
        # Match the leave approval policy: an intermediate rejection is
        # escalated to the final authority for the final cancellation decision.
        final_step = chain[-1]
        final_approver = users_collection.find_one({"_id": ObjectId(str(final_step.get("approver_id"))), "is_active": True}) if ObjectId.is_valid(str(final_step.get("approver_id") or "")) else None
        if not final_approver:
            raise HTTPException(status_code=409, detail="The final cancellation approver is unavailable. Please contact HR Admin.")
        result = leave_requests_collection.update_one(
            _cancellation_decision_filter(record, approver),
            {"$set": {"cancellation.approver_id": str(final_approver["_id"]),
                      "cancellation.approver_name": final_approver.get("name"),
                      "cancellation.approval_stage": final_step.get("stage"),
                      "cancellation.intermediate_rejection": {
                          "stage": cancellation.get("approval_stage"), "approver_id": str(approver["_id"]),
                          "approver_name": approver.get("name"), "remarks": payload.remarks, "at": now,
                      },
                      "cancellation.updated_at": now, "updated_at": now},
             "$push": {"cancellation.approval_history": _history_entry("rejected_forwarded", cancellation.get("approval_stage"), approver, now, remarks=payload.remarks, forwarded_to_stage=final_step.get("stage"), forwarded_to_approver_id=str(final_approver["_id"]))}},
        )
        if not result.matched_count:
            raise HTTPException(status_code=409, detail="This cancellation was already processed.")
        _safe_notify(_notify, str(final_approver["_id"]), "Leave Cancellation Escalated for Final Decision",
                     f"{record.get('employee_name') or 'Employee'}'s cancellation request was not supported by {approver.get('name', 'an approver')}. It has been escalated to you for the final cancellation decision.", request_id=request_id)
        _safe_notify(_notify, str(record["user_id"]), "Leave Cancellation Escalated",
                     f"Your leave cancellation was not supported by {approver.get('name', 'an approver')} and has been forwarded to {final_approver.get('name', 'the final approver')} for the final decision.", request_id=request_id)
        _audit(approver, "LEAVE_CANCELLATION_REJECTED_FORWARDED", request_id, {"final_approver_id": str(final_approver["_id"])})
        return _request_response(leave_requests_collection.find_one({"_id": object_id}), approver)

    if approved and current_index + 1 < len(chain):
        next_step = chain[current_index + 1]
        next_approver = users_collection.find_one({"_id": ObjectId(str(next_step.get("approver_id"))), "is_active": True}) if ObjectId.is_valid(str(next_step.get("approver_id") or "")) else None
        if not next_approver:
            raise HTTPException(status_code=409, detail="The next cancellation approver is unavailable. Please contact HR Admin.")
        result = leave_requests_collection.update_one(
            _cancellation_decision_filter(record, approver),
            {"$set": {"cancellation.approver_id": str(next_approver["_id"]),
                      "cancellation.approver_name": next_approver.get("name"),
                      "cancellation.approval_stage": next_step.get("stage"),
                      "cancellation.updated_at": now, "updated_at": now},
             "$push": {"cancellation.approval_history": _history_entry("forwarded", cancellation.get("approval_stage"), approver, now, remarks=payload.remarks, next_stage=next_step.get("stage"), next_approver_id=str(next_approver["_id"]))}},
        )
        if not result.matched_count:
            raise HTTPException(status_code=409, detail="This cancellation was already processed.")
        _safe_notify(_notify, str(next_approver["_id"]), "Leave Cancellation Approval Required",
                     f"{record.get('employee_name') or 'Employee'}'s cancellation request for leave from {record['from_date']} has been forwarded to you for {APPROVAL_STAGES[next_step['stage']][2]} approval.", request_id=request_id)
        _safe_notify(_notify, str(record["user_id"]), "Leave Cancellation Approval Progress",
                     f"Your leave cancellation was approved by {approver.get('name', 'an approver')} and forwarded to {next_approver.get('name', 'the next approver')}.", request_id=request_id)
        _audit(approver, "LEAVE_CANCELLATION_FORWARDED", request_id, {"next_approver_id": str(next_approver["_id"])})
        return _request_response(leave_requests_collection.find_one({"_id": object_id}), approver)

    update = _cancellation_update(approved, payload.remarks, now)
    update["cancellation.approver_id"] = None
    if approved:
        update.update({"status": "cancelled", "cancelled_by": str(record["user_id"]), "cancelled_at": now})
    result = leave_requests_collection.update_one(_cancellation_decision_filter(record, approver), {
        "$set": update,
        "$push": {"cancellation.approval_history": _history_entry("approved" if approved else "rejected", cancellation.get("approval_stage"), approver, now, remarks=payload.remarks)},
    })
    if result.matched_count == 0:
        raise HTTPException(status_code=409, detail="This cancellation was already decided.")
    if approved:
        _update_balance(record["user_id"], record["leave_type_id"], int(record["from_date"][:4]), used_delta=-days)
        remove_leave_attendance(request_id)
        if str((leave_types_collection.find_one({"_id": _parse_object_id(record["leave_type_id"], "leave type")}) or {}).get("code") or "").upper() == "CL":
            _release_cl_monthly_claims(request_id)
        _safe_notify(_notify, record["user_id"], "Leave Cancellation Approved", f"Your cancellation of {days:g} day(s) leave from {record['from_date']} was approved by {approver.get('name', 'your approver')}.", request_id=request_id)
    else:
        _safe_notify(_notify, record["user_id"], "Leave Cancellation Rejected", f"Your cancellation request for the leave from {record['from_date']} was rejected; the leave remains approved. {payload.remarks or ''}".strip(), request_id=request_id)
    _audit(approver, "LEAVE_CANCELLATION_APPROVED" if approved else "LEAVE_CANCELLATION_REJECTED", request_id, {"employee_user_id": record["user_id"], "days": days})
    return _request_response(leave_requests_collection.find_one({"_id": object_id}), approver)



def _permission_final_step(record: dict[str, Any], approver: dict[str, Any]) -> dict[str, Any]:
    """The approval step of the person who finally approved a permission."""
    approver_id = str(approver["_id"])
    step = next((item for item in reversed(record.get("approval_chain") or [])
                 if str(item.get("approver_id") or "") == approver_id), None)
    return {
        "stage": (step or {}).get("stage") or record.get("approval_stage") or "reporting_manager",
        "approver_id": approver_id,
        "approver_name": approver.get("name", ""),
        "approver_employee_id": approver.get("employee_id", ""),
    }


def _reconcile_permission_cancellation_approvers() -> None:
    """Startup fix: pending permission cancellations go to the final approver.

    Cancellations requested before this rule were assigned to the first step of
    the approval chain. Move each one to the person who finally approved the
    permission while that person is active; otherwise leave it to re-routing.
    """
    for record in list(permission_requests_collection.find({
        "status": "approved", "cancellation.status": "pending", "decided_by": {"$exists": True},
    })):
        cancellation = record.get("cancellation") or {}
        final_id = str(record.get("decided_by") or "")
        if not final_id or cancellation.get("approver_id") == final_id or final_id == str(record.get("user_id")):
            continue
        if any(entry.get("action") in {"reassigned", "unassigned"} for entry in cancellation.get("approval_history") or []):
            continue  # Already re-routed deliberately (e.g. the final approver had left).
        final_approver = _active_user_doc(final_id)
        if not final_approver:
            continue
        step = _permission_final_step(record, final_approver)
        now = datetime.now(timezone.utc)
        result = permission_requests_collection.update_one(
            {"_id": record["_id"], "status": "approved", "cancellation.status": "pending",
             "cancellation.approver_id": cancellation.get("approver_id")},
            {"$set": {"cancellation.approver_id": final_id, "cancellation.approver_name": step["approver_name"],
                      "cancellation.approval_stage": step["stage"], "cancellation.approval_chain": [step],
                      "cancellation.updated_at": now, "updated_at": now},
             "$unset": {"cancellation.routing_problem": ""},
             "$push": {"cancellation.approval_history": _history_entry(
                 "reassigned", step["stage"], final_approver, now,
                 previous_approver_id=cancellation.get("approver_id"), reason="Final approver decides the cancellation.",
             )}},
        )
        if result.modified_count:
            _safe_notify(_permission_notify, final_id, "Permission cancellation requested",
                         f"A cancellation of the permission on {record.get('permission_date')} "
                         f"({record.get('start_time')}–{record.get('end_time')}) that you approved is waiting for your decision.",
                         str(record["_id"]))


@router.put("/permissions/{request_id}/cancel")
def request_permission_cancellation(
    request_id: str,
    payload: CancellationRequestPayload | None = None,
    authorization: str | None = Header(default=None),
):
    """Employee asks the original approver to cancel an approved permission."""
    user = _current_user(authorization)
    record = permission_requests_collection.find_one({"_id": _parse_object_id(request_id, "permission request")})
    if not record:
        raise HTTPException(status_code=404, detail="Permission request not found")
    if str(record.get("user_id")) != str(user["_id"]):
        raise HTTPException(status_code=403, detail="You can cancel only your own permission requests.")
    if record.get("status") != "approved":
        raise HTTPException(status_code=409, detail="Only an approved permission can be cancelled through approval.")
    if record.get("request_type") == WFH_LATE_PERMISSION_REQUEST_TYPE:
        # A WFH Late Permission only extends that day's check-in deadline; it is
        # not a cancellable Permission (and a cancelled one would block a new
        # late check-in request for the same day).
        raise HTTPException(status_code=409, detail="A WFH Late Permission cannot be cancelled. Please contact your approver or HR Admin.")
    if str(record.get("permission_date", "")) < company_now().date().isoformat():
        raise HTTPException(status_code=409, detail="A permission for a past date cannot be cancelled.")
    try:
        approver = _original_approver(record.get("decided_by"), str(user["_id"]))
        final_step = _permission_final_step(record, approver)
    except HTTPException:
        # The final approver has left: the current holder of their stage
        # decides instead (Line Manager -> HOD -> HR Admin).
        original = _permission_final_step(record, {"_id": record.get("decided_by") or "", "name": ""})
        try:
            stage, approver = cancellation_replacement(user, original["stage"], hr_admin_fallback=True)
        except HTTPException as exc:
            raise HTTPException(status_code=409, detail=f"The person who approved this permission is no longer available and no replacement approver is assigned: {exc.detail}") from exc
        final_step = {"stage": stage, "approver_id": str(approver["_id"]), "approver_name": approver.get("name", ""),
                      "approver_employee_id": approver.get("employee_id", "")}
    now = datetime.now(timezone.utc)
    # The final approver of the permission is the single approver of its
    # cancellation (Leave cancellations keep walking their full chain).
    _cancellation_request(
        permission_requests_collection, {**record, "approval_chain": [final_step]},
        approver, payload.reason if payload else None, now,
    )
    notified = _safe_notify(
        _permission_notify, str(approver["_id"]), "Permission cancellation requested",
        f"{user.get('name', 'Employee')} asked to cancel the approved permission on {record['permission_date']} ({record['start_time']}–{record['end_time']}).",
        request_id,
    )
    _audit(user, "PERMISSION_CANCELLATION_REQUESTED", request_id, {"approver_id": str(approver["_id"])})
    response = _permission_response(permission_requests_collection.find_one({"_id": record["_id"]}))
    response["approver_notified"] = notified
    return response


@router.put("/permissions/{request_id}/cancellation/{decision}")
def decide_permission_cancellation(
    request_id: str,
    decision: str,
    payload: LeaveDecisionPayload,
    authorization: str | None = Header(default=None),
):
    if decision not in {"approve", "reject"}:
        raise HTTPException(status_code=404, detail="Unknown decision")
    approver = _current_user(authorization)
    record = permission_requests_collection.find_one({"_id": _parse_object_id(request_id, "permission request")})
    if not record:
        raise HTTPException(status_code=404, detail="Permission request not found")
    _assert_cancellation_approver(record, approver)
    if decision == "approve":
        from app.time_adjustments import validate_permission_credit_restoration
        validate_permission_credit_restoration(record)
    now = datetime.now(timezone.utc)
    approved = decision == "approve"
    update = _cancellation_update(approved, payload.remarks, now)
    if approved:
        update.update({"status": "cancelled", "cancelled_at": now})
    result = permission_requests_collection.update_one(_cancellation_decision_filter(record, approver), {"$set": update})
    if result.matched_count == 0:
        raise HTTPException(status_code=409, detail="This cancellation was already decided.")
    employee_id = str(record["user_id"])
    if approved:
        # Remove the approved-permission metadata this request added to attendance.
        db["attendance"].update_one(
            {"user_id": employee_id, "attendance_date": record["permission_date"], "approved_permission.request_id": request_id},
            {"$unset": {"approved_permission": ""}},
        )
        from app.time_adjustments import restore_permission_credit
        restore_permission_credit(
            permission_requests_collection.find_one({"_id": record["_id"]}) or record,
            str(approver["_id"]),
        )
        _safe_notify(_permission_notify, employee_id, "Permission cancellation approved", f"Your permission on {record['permission_date']} ({record['start_time']}–{record['end_time']}) is cancelled.", request_id)
    else:
        _safe_notify(_permission_notify, employee_id, "Permission cancellation rejected", f"Your cancellation request for the permission on {record['permission_date']} was rejected; the permission remains approved.", request_id)
    _audit(approver, "PERMISSION_CANCELLATION_APPROVED" if approved else "PERMISSION_CANCELLATION_REJECTED", request_id, {"employee_user_id": employee_id})
    return _permission_response(permission_requests_collection.find_one({"_id": record["_id"]}))


def _approval_history_json(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _approval_history_json(item) for key, item in value.items() if key not in {"attachment_data", "supporting_document_history_data"}}
    if isinstance(value, list):
        return [_approval_history_json(item) for item in value]
    return value


def _approval_history_stage(record: dict[str, Any], chain: list[dict[str, Any]]) -> str | None:
    """Return a stage that reflects the live request status, not a stale stored stage."""
    status_value = str(record.get("status") or "").strip().lower().replace(" ", "_")
    if status_value in {"approved", "rejected", "cancelled", "canceled", "withdrawn"}:
        return "completed"
    history = record.get("approval_history") or []
    if status_value in {"pending", "partially_approved", "partially-approved"}:
        for step in chain:
            step_id = str(step.get("approver_id") or "")
            stage = str(step.get("stage") or "")
            actions = [
                str(entry.get("action") or "").strip().lower()
                for entry in history
                if str(entry.get("approver_id") or "") == step_id
                and str(entry.get("stage") or "") == stage
            ]
            if not any(action in {"approved", "forwarded"} for action in actions):
                return stage or None
        if chain and all(
            any(
                str(entry.get("approver_id") or "") == str(step.get("approver_id") or "")
                and str(entry.get("stage") or "") == str(step.get("stage") or "")
                and str(entry.get("action") or "").strip().lower() in {"approved", "forwarded"}
                for entry in history
            )
            for step in chain
        ):
            return "completed"
    return record.get("approval_stage")


def _is_approval_participant(record: dict[str, Any], user_id: str) -> bool:
    if str(record.get("user_id") or "") == user_id:
        return True
    if str(record.get("approver_id") or "") == user_id:
        return True
    return any(str(step.get("approver_id") or "") == user_id for step in (record.get("approval_chain") or []))


@router.get("/approval-history")
def leave_approval_history(authorization: str | None = Header(default=None), limit: int = Query(default=200, ge=1, le=500)):
    """Return Leave, Permission and Weekly Off history only to approval participants."""
    viewer = _current_user(authorization)
    viewer_id = str(viewer["_id"])
    collections = (
        ("leave", leave_requests_collection),
        ("permission", permission_requests_collection),
        ("wfh_late_check_in", permission_requests_collection),
        ("weekly_off", db["attendance_requests"]),
        ("wfh_manual", db["wfh_manual_attendance_requests"]),
    )
    results: list[dict[str, Any]] = []
    for request_type, collection in collections:
        query: dict[str, Any] = {"$or": [
            {"approval_chain.approver_id": viewer_id},
            {"approver_id": viewer_id},
            {"approval_history.approver_id": viewer_id},
        ]}
        if request_type == "permission":
            query["request_type"] = {"$exists": False}
        elif request_type == "wfh_late_check_in":
            query["request_type"] = "wfh_late_check_in"
        elif request_type == "weekly_off":
            query["request_type"] = "weekly_off_selection"
        elif request_type == "wfh_manual":
            # Never the photo; and not a request still being saved.
            query["status"] = {"$ne": "submitting"}
        records = list(collection.find(query, {"photo_encrypted": 0}).sort("updated_at", -1).limit(limit))
        for record in records:
            if not _is_approval_participant(record, viewer_id):
                continue
            chain = record.get("approval_chain") or []
            for step in chain:
                step_id = str(step.get("approver_id") or "")
                step_user = users_collection.find_one({"_id": ObjectId(step_id)}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(step_id) else None
                if step_user:
                    step["approver_name"] = step.get("approver_name") or step_user.get("name", "")
                    step["approver_employee_id"] = step_user.get("employee_id", "")
            employee_id = str(record.get("user_id") or "")
            employee = users_collection.find_one({"_id": ObjectId(employee_id)}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(employee_id) else None
            details = employee_details_collection.find_one({"user_id": employee_id}, {"department": 1, "department_name": 1, "department_id": 1}) or {}
            results.append({
                "id": str(record["_id"]), "request_type": request_type,
                "employee_name": (employee or {}).get("name") or record.get("employee_name") or "Employee",
                "employee_id": (employee or {}).get("employee_id") or record.get("employee_id"),
                "department": details.get("department_name") or details.get("department") or details.get("department_id") or record.get("department"),
                "request_date": record.get("created_at") or record.get("submitted_at"),
                "status": record.get("status"), "approval_stage": _approval_history_stage(record, chain),
                "approver_id": record.get("approver_id"), "approval_chain": chain,
                "approval_history": record.get("approval_history") or [],
                "from_date": record.get("from_date"), "to_date": record.get("to_date"),
                "permission_date": record.get("permission_date"), "start_time": record.get("start_time"), "end_time": record.get("end_time"),
                "attendance_dates": record.get("attendance_dates"), "dates": record.get("dates"),
                "attendance_date": record.get("attendance_date"),
                "purpose": record.get("purpose"), "event_time": record.get("event_time"),
                "reason": record.get("reason") or record.get("approval_reason"),
                "final_decision": record.get("status"),
                "updated_at": record.get("updated_at"),
            })
    results.sort(key=lambda item: str(item.get("updated_at") or item.get("request_date") or ""), reverse=True)
    return _approval_history_json(results[:limit])


@router.get("/approval-status/{request_type}/{request_id}")
def leave_approval_status(request_type: str, request_id: str, authorization: str | None = Header(default=None)):
    """Return the real approval chain and action history for one request."""
    viewer = _current_user(authorization)
    object_id = _parse_object_id(request_id, "request")
    collections = {
        "leave": leave_requests_collection,
        "permission": permission_requests_collection,
        "wfh_late_check_in": permission_requests_collection,
        "weekly_off": db["attendance_requests"],
        "wfh_manual": db["wfh_manual_attendance_requests"],
    }
    collection = collections.get(request_type)
    if collection is None:
        raise HTTPException(status_code=400, detail="Unsupported request type")
    query: dict[str, Any] = {"_id": object_id}
    if request_type == "wfh_late_check_in":
        query["request_type"] = "wfh_late_check_in"
    elif request_type == "permission":
        query["request_type"] = {"$exists": False}
    elif request_type == "weekly_off":
        query["request_type"] = "weekly_off_selection"
    elif request_type == "wfh_manual":
        query["status"] = {"$ne": "submitting"}
    record = collection.find_one(query, {"photo_encrypted": 0})
    if not record:
        raise HTTPException(status_code=404, detail="Request not found")
    chain = record.get("approval_chain") or []
    if request_type == "wfh_late_check_in" and record.get("request_type") == "wfh_late_check_in" and not chain:
        applicant_id_for_chain = str(record.get("user_id") or "")
        applicant_for_chain = users_collection.find_one({"_id": ObjectId(applicant_id_for_chain)}) if ObjectId.is_valid(applicant_id_for_chain) else None
        if applicant_for_chain:
            try:
                chain = resolve_wfh_late_check_in_approval_chain(applicant_for_chain)
            except HTTPException:
                chain = []
    participant_record = {**record, "approval_chain": chain}
    if not _is_approval_participant(participant_record, str(viewer["_id"])) and not _is_hr_admin(viewer):
        # Legacy WFH records are also visible to their stored reporting manager.
        if not (request_type == "wfh_late_check_in"
                and str(record.get("reporting_manager_id") or "") == str(viewer["_id"])):
            raise HTTPException(status_code=403, detail="You are not authorized to view this approval status")
    for step in chain:
        step_id = str(step.get("approver_id") or "")
        step_user = users_collection.find_one({"_id": ObjectId(step_id)}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(step_id) else None
        if step_user:
            step["approver_name"] = step.get("approver_name") or step_user.get("name", "")
            step["approver_employee_id"] = step_user.get("employee_id", "")
    applicant_id = str(record.get("user_id") or "")
    applicant = users_collection.find_one({"_id": ObjectId(applicant_id)}, {"name": 1}) if ObjectId.is_valid(applicant_id) else None
    leave_type = leave_types_collection.find_one({"_id": ObjectId(str(record.get("leave_type_id")))}, {"name": 1}) if ObjectId.is_valid(str(record.get("leave_type_id") or "")) else None
    weekly_off_item = (record.get("dates") or [{}])[0] if request_type == "weekly_off" else {}
    previous_weekly_off_date = (
        record.get("previous_weekly_off_date") or weekly_off_item.get("previous_weekly_off_date")
    )
    if request_type == "weekly_off" and not previous_weekly_off_date:
        # Older Weekly Off requests may not have persisted this snapshot.
        # Resolve the most recent earlier Weekly Off from attendance or an
        # active/approved Weekly Off selection without changing the request.
        selected_date = record.get("attendance_date") or weekly_off_item.get("attendance_date")
        if selected_date:
            prior_dates: list[str] = []
            prior_attendance = db["attendance"].find_one(
                {"user_id": applicant_id, "status": "Weekly Off", "attendance_date": {"$lt": str(selected_date)[:10]}},
                {"attendance_date": 1}, sort=[("attendance_date", -1)],
            )
            if prior_attendance and prior_attendance.get("attendance_date"):
                prior_dates.append(str(prior_attendance["attendance_date"])[:10])
            prior_requests = db["attendance_requests"].find(
                {"user_id": applicant_id, "request_type": "weekly_off_selection", "status": {"$nin": ["rejected", "cancelled"]}},
                {"attendance_dates": 1, "dates.attendance_date": 1},
            )
            for prior_request in prior_requests:
                values = prior_request.get("attendance_dates") or [
                    item.get("attendance_date") for item in prior_request.get("dates", [])
                ]
                prior_dates.extend(str(value)[:10] for value in values if value and str(value)[:10] < str(selected_date)[:10])
            if prior_dates:
                previous_weekly_off_date = max(prior_dates)
    return _approval_history_json({
        "id": str(record["_id"]), "request_type": request_type,
        "status": record.get("status"),
        "approval_stage": _approval_history_stage(record, chain) or ("reporting_manager" if request_type == "permission" and record.get("request_type") == "wfh_late_check_in" and chain else None),
        "current_approver_id": record.get("approver_id") or (
            record.get("reporting_manager_id")
            if request_type in {"permission", "wfh_late_check_in"} and not record.get("routing_problem") else None
        ),
        "routing_problem": record.get("routing_problem"),
        "approval_chain": chain,
        "approval_history": record.get("approval_history") or [],
        "cancellation": record.get("cancellation"),
        "final_decision": record.get("status"), "updated_at": record.get("updated_at"),
        "employee_name": (applicant or {}).get("name") or record.get("employee_name"),
        "employee_id": (users_collection.find_one({"_id": ObjectId(applicant_id)}, {"employee_id": 1}) or {}).get("employee_id") if ObjectId.is_valid(applicant_id) else record.get("employee_id"),
        "from_date": record.get("from_date"), "to_date": record.get("to_date"),
        "days": record.get("days"), "reason": record.get("reason"),
        "leave_type_name": (leave_type or {}).get("name"),
        "day_part": record.get("day_part") or "full_day",
        "permission_date": record.get("permission_date"),
        "start_time": record.get("start_time"), "end_time": record.get("end_time"),
        "attendance_date": record.get("attendance_date") or weekly_off_item.get("attendance_date"),
        # Manual WFH attendance (app.wfh_manual_attendance).
        "purpose": record.get("purpose"),
        "event_time": record.get("event_time"),
        "finish_day": record.get("finish_day"),
        "location": record.get("location") if request_type == "wfh_manual" else None,
        "failed_attempt_count": len(record.get("failed_attempts") or []) if request_type == "wfh_manual" else None,
        "decision_remarks": record.get("decision_remarks"),
        "original_status": record.get("original_status") or weekly_off_item.get("original_status"),
        "previous_weekly_off_date": previous_weekly_off_date,
        "request_number": record.get("request_number"),
        "late_permission_month_summary": (
            wfh_late_permission_month_summary(applicant_id)
            if record.get("request_type") == WFH_LATE_PERMISSION_REQUEST_TYPE and applicant_id else None
        ),
        "created_at": record.get("created_at") or record.get("submitted_at"),
        "submitted_at": record.get("submitted_at") or record.get("created_at"),
        "request_date": record.get("created_at") or record.get("submitted_at"),
        "approval_reason": record.get("approval_reason"),
        "approved_at": next((entry.get("at") for entry in reversed(record.get("approval_history") or []) if entry.get("action") == "approved"), record.get("approved_at")),
        "permission_time_is_past": bool(
            request_type == "permission"
            and record.get("permission_date")
            and str(record.get("permission_date")) == company_now().date().isoformat()
            and record.get("end_time")
            and str(record.get("end_time")) <= company_now().strftime("%H:%M")
        ),
    })


@router.get("/my-approval-role")
def my_approval_role(authorization: str | None = Header(default=None)):
    """Routing category of the current user (same precedence as the backend routing)."""
    return {"category": _applicant_category(_current_user(authorization))}
