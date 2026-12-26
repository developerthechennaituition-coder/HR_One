"""
app/attendance.py

Attendance module + Leave integration.

Leave integration rules
-----------------------
1. When HR approves a leave, attendance is marked "Leave" ONLY for today
   (company time zone). Future leave dates are NOT written and NOT shown.

2. When a leave day arrives (or a past leave day is opened), the record is
   created automatically the first time that date is read (lazy sync).

3. Manual Present / Holiday records are never overwritten by lazy sync.

4. When a leave is cancelled, attendance records created by that leave
   are removed.

5. Approved FULL-DAY leave locks attendance until the leave is cancelled.

6. HR can explicitly save "Leave" from the Attendance page.
   The backend verifies the employee has an approved leave covering that
   date and stores the canonical leave information.

7. Leave information is always determined by MongoDB leave_requests.
   The frontend cannot create fake Leave attendance by sending arbitrary
   leave_request_id / leave_type_code values.

8. Future leave dates are never automatically created or returned.

9. leave.py imports helpers from this file.
   This file never imports leave.py to avoid circular imports.
"""

from __future__ import annotations

import base64
import logging
import math
import os
import re
import secrets
import hashlib
import hmac
import smtplib
import calendar
from contextlib import contextmanager
from email.message import EmailMessage
from urllib.parse import quote, urlsplit
from datetime import date, datetime, time, timedelta, timezone
from io import BytesIO
from time import time as unix_time
from typing import Any, Callable, Literal

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.utils import get_column_letter
from dotenv import load_dotenv
from pymongo import ReturnDocument
from pydantic import BaseModel, Field, field_validator
from pymongo.errors import DuplicateKeyError

from app.db.mongodb import db
from app.session import authenticate_token
from app.working_details import applicable_schedule, format_hours_minutes, schedule_duration
from app.weekly_off_planner import (
    MAX_WEEKLY_OFFS_PER_MONTH,
    rank_weekdays,
    suggest_weekly_off_dates,
    validate_weekly_off_selection,
)
from app.attendance_calculations import (
    ATTENDANCE_ISSUE_STATUS,
    effective_attendance_status,
    is_attendance_issue_status,
    missing_checkout_issue,
    calculate_half_day_portions,
    classify_half_day,
    combine_half_day_statuses,
    effective_working_minutes,
    attendance_issue,
    half_day_status_override,
    permission_minutes_outside_total_duration,
)
from app.attendance_export import (
    build_multi_employee_attendance_workbook,
    manual_punch_days,
    manual_punch_fill,
    manual_punch_text,
)

load_dotenv()
from app.wfh_face_attempts import (
    CLIENT_STAGES as WFH_ATTEMPT_CLIENT_STAGES,
    MAX_CLIENT_EVENTS_PER_DAY as WFH_ATTEMPT_MAX_CLIENT_EVENTS_PER_DAY,
    attempt_detail as wfh_attempt_detail,
    client_events_today as wfh_attempt_client_events_today,
    ensure_wfh_face_attempt_indexes,
    record_attempt_event as _record_wfh_attempt_event,
    summarize_attempts as wfh_summarize_attempts,
    wfh_face_attempts_collection,
)
from app.wfh_face_devices import (
    active_device_template,
    delete_device_templates,
    device_class_for,
    device_templates_for_admin,
    device_templates_summary,
    ensure_wfh_face_device_indexes,
    suggested_device_classes,
)
from app.wfh_biometrics import (
    FaceCheckError,
    verify_face_templates,
    create_face_template,
    decode_frames,
    decrypt_face_photo,
    encrypt_face_photo,
    encrypt_face_template,
)


router = APIRouter(
    prefix="/api/attendance",
    tags=["Attendance"],
)
logger = logging.getLogger(__name__)
WFH_MAX_LOCATION_ACCURACY_METERS = 100
# Native Android reports on a 60-second cadence; allow two missed cycles plus buffer
# before classifying a session as GPS unavailable.
WFH_GPS_STALE_AFTER_SECONDS = 300
# With the screen off, Android (Doze) and phone makers' battery managers hold
# back network access, so a phone's readings often arrive in a batch a few
# minutes late. Five minutes without any contact before "GPS unavailable"
# keeps those delays from looking like outages.
WFH_MAX_ALLOWED_RADIUS_METERS = 5000
# Smaller areas cannot be told apart from normal indoor GPS error.
WFH_MIN_ALLOWED_RADIUS_METERS = 50
# A registered WFH location must be at least this accurate (after averaging).
WFH_REGISTRATION_MAX_ACCURACY_METERS = 20.0
WFH_MAX_LOCATION_AGE_SECONDS = 120
WFH_MAX_OFFLINE_LOCATION_AGE_SECONDS = 24 * 60 * 60
WFH_MAX_LOCATION_FUTURE_SKEW_SECONDS = 120
WFH_LATE_CHECK_IN_REQUEST_TYPE = "wfh_late_check_in"
WFH_LATE_CHECK_IN_EXTENSION = timedelta(hours=2)
WFH_ATTENDANCE_ENABLED = os.getenv(
    "WFH_ATTENDANCE_ENABLED",
    "true",
).strip().lower() in {"1", "true", "yes", "on"}


# ---------------------------------------------------------------------------
# MongoDB collections
# ---------------------------------------------------------------------------

users_collection = db["users"]
employee_details_collection = db["employee_details"]
attendance_collection = db["attendance"]
wfh_punch_security_collection = db["wfh_punch_security_audit"]
attendance_remarks_collection = db["attendance_remarks"]
essl_raw_punches_collection = db["essl_raw_punches"]
audit_logs_collection = db["audit_logs"]
leave_requests_collection = db["leave_requests"]
leave_types_collection = db["leave_types"]
holidays_collection = db["holidays"]
wfh_face_templates_collection = db["wfh_face_templates"]
wfh_liveness_challenges_collection = db["wfh_liveness_challenges"]
wfh_email_tokens_collection = db["wfh_email_verification_tokens"]
wfh_email_sessions_collection = db["wfh_email_verification_sessions"]
# Shared with the Leave module's permission workflow (approval queue/decisions).
permission_requests_collection = db["permission_requests"]
wfh_date_preferences_collection = db["wfh_date_preferences"]
wfh_late_check_in_drafts_collection = db["wfh_late_check_in_drafts"]


# ---------------------------------------------------------------------------
# Company settings
# ---------------------------------------------------------------------------

from app.timezone import ORG_TIMEZONE as COMPANY_TZ, ORG_TIMEZONE_NAME

COMPANY_START_TIME = os.getenv(
    "COMPANY_START_TIME",
    "09:00",
)


def _schedule_fields_for_date(user_id: str, attendance_date: date) -> dict[str, Any]:
    """Return the employee schedule applicable on an attendance date.

    Keep this small adapter in the attendance module so all attendance API
    responses use the shared, effective-date-aware schedule implementation.
    """
    return applicable_schedule(str(user_id), attendance_date)


def _attendance_qualifying_duration(details: dict[str, Any]) -> int:
    """Actual elapsed attendance plus any approved compensatory-time offset."""
    elapsed = int(details.get("elapsed_minutes") or details.get("total_duration_minutes") or 0)
    adjustment = details.get("time_adjustment") or {}
    return elapsed + max(0, int(adjustment.get("compensatory_time_deducted_minutes") or 0))


WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def company_weekly_off_weekdays() -> set[int]:
    """Weekly-off weekdays (0=Monday) configured by HR Admin; none by default."""
    policy = db["leave_policies"].find_one(
        {"leave_type_id": "__company_policy__"},
        {"weekly_off_weekdays": 1},
    ) or {}
    return {
        WEEKDAY_NAMES.index(day)
        for day in policy.get("weekly_off_weekdays") or []
        if day in WEEKDAY_NAMES
    }


def company_now() -> datetime:
    """
    Current datetime in company timezone.
    """
    return datetime.now(COMPANY_TZ)


def company_today() -> date:
    """
    Current company-local date.
    """
    return company_now().date()


def record_effective_status(record: dict[str, Any] | None, now: datetime | None = None) -> str:
    """Status of a stored attendance record as every view and count must show it.

    A Present record that has a Check-In but no Check-Out once the day is over is an
    Attendance Issue (never Present). Everything else is returned unchanged.
    """
    record = record or {}
    stored = str(record.get("status") or "")
    # Confirmed WFH automatic absence: a legacy row whose top-level status still says
    # Not Marked is Absent. Display/count only; stored (e.g. payroll-locked) rows are not rewritten.
    if (
        is_wfh_auto_absent(record)
        and stored.strip().casefold() in {"", "not marked", "not_marked"}
        and not (record.get("check_in_time") or record.get("check_out_time"))
    ):
        return "Absent"
    check_in = record.get("check_in_time") or record.get("check_in_at")
    check_out = record.get("check_out_time") or record.get("check_out_at")
    scheduled_start = record.get("scheduled_work_start_time")
    scheduled_end = record.get("scheduled_work_end_time")
    if check_in and not check_out and not scheduled_end:
        # The punch row may not carry the schedule (e.g. ESSL rows): use the
        # schedule applicable to the employee on that attendance date.
        scheduled_start, scheduled_end = _record_schedule_times(record)
    return effective_attendance_status(
        stored,
        check_in=check_in,
        check_out=check_out,
        attendance_date=record.get("attendance_date") or "",
        now=(now or company_now()),
        scheduled_start=scheduled_start,
        scheduled_end=scheduled_end,
    ) or stored


def _record_schedule_times(record: dict[str, Any]) -> tuple[Any, Any]:
    """(start, end) of the schedule applicable to a stored record's employee and date."""
    user_id = record.get("user_id")
    try:
        day = date.fromisoformat(str(record.get("attendance_date") or "")[:10])
    except ValueError:
        return None, None
    if not user_id:
        return None, None
    try:
        schedule = _schedule_fields_for_date(str(user_id), day)
    except Exception:  # never let a schedule lookup break a status display
        return None, None
    return schedule.get("scheduled_work_start_time"), schedule.get("scheduled_work_end_time")


def is_wfh_auto_absent(record: dict[str, Any] | None) -> bool:
    """Absent created by the WFH missed-check-in sweep (a real Absent, never 'Not Marked')."""
    return bool(record) and (
        record.get("attendance_source") == "WFH_AUTO_ABSENT" or bool(record.get("wfh_auto_absent"))
    )


def employee_joining_date(user: dict[str, Any]) -> date | None:
    """Authoritative joining date: the user record, else employee details."""
    value = user.get("date_of_joining")
    if value is None and user.get("_id") is not None:
        details = db["employee_details"].find_one(
            {"user_id": str(user["_id"])},
            {"date_of_joining": 1},
        )
        value = details.get("date_of_joining") if details else None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


# Attendance calendars cover today and the following 89 days (a 90-day window).
CALENDAR_FORWARD_DAYS = 89


def validate_calendar_month(year: int, month: int, joining: date | None, today: date) -> tuple[date, date]:
    """Months from the joining month through the end of the 90-day window."""
    if month < 1 or month > 12:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid month.")
    window_end = today + timedelta(days=CALENDAR_FORWARD_DAYS)
    latest = max((window_end.year, window_end.month), (joining.year, joining.month) if joining else (0, 0))
    if year < 2000 or (year, month) > latest:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Months beyond the 90-day attendance calendar cannot be viewed.")
    # The current month always loads (pages open on it before they know the
    # joining date); its pre-joining dates are still marked Before Joining.
    earliest = min((joining.year, joining.month), (today.year, today.month)) if joining else None
    if earliest and (year, month) < earliest:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"The attendance calendar starts from the joining month ({joining.strftime('%B %Y')}).",
        )
    last_day = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1))
    return date(year, month, 1), last_day


def assert_on_or_after_joining(user: dict[str, Any], attendance_date: date) -> None:
    """Reject attendance writes dated before the employee's joining date."""
    joining = employee_joining_date(user)
    if joining and attendance_date < joining:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Attendance cannot be recorded for {attendance_date.isoformat()} because it is before "
            f"the employee's joining date ({joining.isoformat()}).",
        )


def _start_time() -> time:
    """
    Convert COMPANY_START_TIME into a time object.
    """
    try:
        hour, minute = COMPANY_START_TIME.split(":")
        return time(int(hour), int(minute))
    except (ValueError, TypeError):
        return time(9, 0)


def leave_cancel_deadline(from_date_iso: str) -> datetime:
    """
    Leave cancellation is allowed until company start time
    on the leave start date.
    """
    return datetime.combine(
        date.fromisoformat(from_date_iso),
        _start_time(),
        tzinfo=COMPANY_TZ,
    )


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class AttendanceCreate(BaseModel):
    user_id: str
    attendance_date: str
    status: str
    check_in_time: str | None = None
    check_out_time: str | None = None
    permission_start_time: str | None = None
    permission_end_time: str | None = None
    permission_reason: str | None = None
    modification_reason: str | None = None
    remove_permission: bool = False


class AttendanceResponse(BaseModel):
    id: str
    user_id: str
    employee_id: str
    name: str
    attendance_date: str
    status: str
    check_in_time: str | None = None
    check_out_time: str | None = None
    scheduled_work_start_time: str | None = None
    scheduled_work_end_time: str | None = None
    marked_by: str | None = None

    # Leave integration fields
    leave_request_id: str | None = None
    leave_day_part: str | None = None
    leave_type_code: str | None = None
    approved_permission: dict[str, Any] | None = None

    attendance_source: str | None = None
    attendance_type: str | None = None
    remarks: str | None = None
    attendance_note: str | None = None
    wfh_schedule_for_date: dict[str, Any] | None = None
    first_punch: datetime | None = None
    last_punch: datetime | None = None
    last_essl_sync_at: datetime | None = None
    first_check_in: str | None = None
    last_check_out: str | None = None
    attendance_state: str | None = None
    working_minutes: int | None = None
    working_duration: str | None = None
    total_duration_minutes: int | None = None
    actual_elapsed_minutes: int | None = None
    total_duration: str | None = None
    permission_total_minutes: int | None = None
    outside_minutes: int | None = None
    outside_duration: str | None = None
    visible_break_minutes: int | None = None
    break_duration: str | None = None
    working_intervals: list[dict[str, Any]] | None = None
    break_intervals: list[dict[str, Any]] | None = None
    wfh_sessions: list[dict[str, Any]] | None = None
    wfh_day_completed: bool | None = None
    wfh_attendance_state: str | None = None
    wfh_manual_pending: bool | None = None
    wfh_manual_rejected: bool | None = None
    wfh_manual: dict[str, Any] | None = None
    half_day_present: str | None = None
    calculated_attendance_status: str | None = None
    half_day_present_side: str | None = None
    first_half_status: str | None = None
    second_half_status: str | None = None
    first_half_check_in_time: str | None = None
    first_half_check_out_time: str | None = None
    second_half_check_in_time: str | None = None
    second_half_check_out_time: str | None = None
    first_half_working_intervals: list[dict[str, Any]] | None = None
    second_half_working_intervals: list[dict[str, Any]] | None = None
    half_day_eligibility: str | None = None
    actual_working_minutes: int | None = None
    half_day_review_required: bool | None = None
    half_day_working_duration: int | None = None
    half_day_working_duration_text: str | None = None
    effective_working_minutes: int | None = None
    has_attendance_issue: bool | None = None
    attendance_issue_details: list[str] | None = None
    early_going_by: str | None = None
    late_going_by: str | None = None
    early_going_by_minutes: int | None = None
    late_going_by_minutes: int | None = None
    check_in_latitude: float | None = None
    check_in_longitude: float | None = None
    check_in_distance: float | None = None
    check_in_accuracy_meters: float | None = None
    check_in_location_timestamp: float | None = None
    check_out_latitude: float | None = None
    check_out_longitude: float | None = None
    check_out_distance: float | None = None
    check_out_accuracy_meters: float | None = None
    check_out_location_timestamp: float | None = None
    face_verification_status: str | None = None
    check_in_location_verified: bool | None = None
    check_in_face_verified: bool | None = None
    check_in_liveness_verified: bool | None = None
    check_in_approved_home_latitude: float | None = None
    check_in_approved_home_longitude: float | None = None
    check_in_approved_radius_meters: float | None = None
    check_in_approved_location_id: str | None = None
    check_in_approved_location_name: str | None = None
    check_in_verified_at: datetime | None = None
    check_out_location_verified: bool | None = None
    check_out_face_verified: bool | None = None
    check_out_liveness_verified: bool | None = None
    check_out_approved_home_latitude: float | None = None
    check_out_approved_home_longitude: float | None = None
    check_out_approved_radius_meters: float | None = None
    check_out_approved_location_id: str | None = None
    check_out_approved_location_name: str | None = None
    check_out_verified_at: datetime | None = None

    created_at: datetime | None = None
    updated_at: datetime | None = None


class WfhSettingsPayload(BaseModel):
    is_wfh_enabled: bool
    gps_track_enabled: bool = False
    home_latitude: float | None = Field(default=None, ge=-90, le=90)
    home_longitude: float | None = Field(default=None, ge=-180, le=180)
    allowed_radius: float = Field(
        default=100,
        ge=WFH_MIN_ALLOWED_RADIUS_METERS,
        le=WFH_MAX_ALLOWED_RADIUS_METERS,
    )
    home_location_accuracy_meters: float | None = Field(default=None, gt=0)
    home_location_timestamp: float | None = Field(default=None, gt=0)
    # Schedule-only updates do not register or modify a location. Keep this
    # optional so WFH permission edits do not fail request-body validation.
    home_location_verification_method: Literal["browser", "manual"] = "manual"
    home_location_manually_verified: bool = False
    wfh_permitted_from: str | None = None
    wfh_permitted_to: str | None = None
    wfh_permitted_start_time: str | None = None
    wfh_permitted_end_time: str | None = None
    wfh_permitted_weekdays: list[str] = Field(default_factory=lambda: list(WEEKDAY_NAMES))
    wfh_allocation_mode: Literal["count", "employee_preference"] = "count"
    wfh_allocation_count: int = Field(default=1, ge=1, le=366)
    wfh_allocation_unit: Literal["day", "week", "month", "year"] = "day"
    wfh_allocation_period: Literal["week", "month", "year"] | None = "week"
    wfh_allocation_weeks: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5])
    wfh_allocation_months: list[int] = Field(default_factory=lambda: list(range(1, 13)))
    wfh_allocation_years: list[int] = Field(default_factory=list)

    @field_validator(
        "home_latitude",
        "home_longitude",
        "allowed_radius",
        "home_location_accuracy_meters",
        "home_location_timestamp",
    )
    @classmethod
    def validate_finite_setting(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("Location and radius values must be finite numbers.")
        return value


class WfhPreferenceDatePayload(BaseModel):
    preference_date: date


class WfhApprovedLocationPayload(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    allowed_radius: float = Field(default=100, ge=WFH_MIN_ALLOWED_RADIUS_METERS, le=WFH_MAX_ALLOWED_RADIUS_METERS)
    verification_method: Literal["browser", "manual"] = "manual"
    accuracy_meters: float | None = Field(default=None, gt=0)
    location_timestamp: float | None = Field(default=None, gt=0)
    manually_verified: bool = False

    @field_validator("name")
    @classmethod
    def validate_approved_location_name(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 2:
            raise ValueError("Approved location name must contain at least two non-space characters.")
        return value

    @field_validator("latitude", "longitude", "allowed_radius", "accuracy_meters", "location_timestamp")
    @classmethod
    def validate_finite_approved_location(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("Approved location values must be finite numbers.")
        return value


class WfhLocationPayload(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy_m: float = Field(gt=0)
    location_timestamp: float = Field(gt=0)
    # Milliseconds between the GPS reading and this request, measured on the
    # device with a monotonic timer. Unlike location_timestamp it does not
    # depend on the device clock matching the server clock.
    location_age_ms: float | None = Field(default=None, ge=0)
    altitude: float | None = None
    speed: float | None = Field(default=None, ge=0)
    browser_timezone: str | None = Field(default=None, max_length=100)

    @field_validator(
        "latitude",
        "longitude",
        "accuracy_m",
        "location_timestamp",
        "location_age_ms",
        "altitude",
        "speed",
    )
    @classmethod
    def validate_finite_location(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("GPS coordinates and accuracy must be finite numbers.")
        return value


class WfhAttemptFields(BaseModel):
    """Lets the server group the requests of one verification attempt.

    Optional, so older app versions keep working (each request then counts as
    its own attempt).
    """

    attempt_id: str | None = Field(default=None, max_length=64)
    # Milliseconds since the employee pressed Continue, from the device.
    client_elapsed_ms: float | None = Field(default=None, ge=0)
    client_platform: str | None = Field(default=None, max_length=20)
    # "guided" (live on-device face guide) or "timed" (fixed-timer capture).
    capture_mode: Literal["guided", "timed"] | None = None


# Face registration challenges: the main template, or the second template
# for the employee's other device type (app.wfh_face_devices).
WFH_REGISTER_PURPOSES = ("register", "register_device")


class WfhChallengePayload(WfhAttemptFields):
    purpose: Literal["register", "register_device", "check_in", "check_out"]
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    accuracy_m: float | None = Field(default=None, gt=0)
    location_timestamp: float | None = Field(default=None, gt=0)
    location_age_ms: float | None = Field(default=None, ge=0)


class WfhFacePayload(WfhAttemptFields):
    challenge_id: str = Field(min_length=20, max_length=100)
    frames: list[str] = Field(min_length=8, max_length=24)


class WfhLocationVerifyPayload(WfhLocationPayload):
    purpose: Literal["check_in", "check_out"]


class WfhAttendancePayload(WfhLocationPayload, WfhAttemptFields):
    challenge_id: str = Field(min_length=20, max_length=100)
    frames: list[str] = Field(min_length=8, max_length=24)
    finish_day: bool = False


class WfhClientAttemptPayload(WfhAttemptFields):
    """A failure that happened on the device and never reached the server."""

    purpose: Literal["register", "register_device", "check_in", "check_out"]
    stage: Literal["gps", "camera", "capture", "network", "timeout", "client_error"]
    reason: str | None = Field(default=None, max_length=300)


# ---------------------------------------------------------------------------
# Indexes
# ---------------------------------------------------------------------------

def ensure_attendance_indexes() -> None:
    """
    Call once from main.py startup.
    """

    attendance_collection.create_index(
        [
            ("user_id", 1),
            ("attendance_date", 1),
        ],
        unique=True,
    )

    attendance_collection.create_index(
        "leave_request_id"
    )
    wfh_punch_security_collection.create_index(
        [("user_id", 1), ("timestamp", -1)],
        name="wfh_punch_security_user_timestamp",
    )
    db["attendance_modification_history"].create_index(
        [("user_id", 1), ("attendance_date", 1), ("modified_at", -1)],
        name="attendance_modification_employee_date_history",
    )
    attendance_remarks_collection.create_index(
        [("user_id", 1), ("attendance_date", 1)],
        unique=True,
    )
    wfh_face_templates_collection.create_index(
        "user_id",
        unique=True,
    )
    wfh_liveness_challenges_collection.create_index(
        "expires_at",
        expireAfterSeconds=0,
    )
    wfh_liveness_challenges_collection.create_index([("user_id", 1), ("purpose", 1)])
    ensure_wfh_face_attempt_indexes()
    ensure_wfh_face_device_indexes()
    wfh_email_tokens_collection.create_index("token_hash", unique=True)
    wfh_email_tokens_collection.create_index("expires_at", expireAfterSeconds=0)
    wfh_email_tokens_collection.create_index([("user_id", 1), ("created_at", -1)])
    wfh_email_sessions_collection.create_index("token_hash", unique=True)
    wfh_email_sessions_collection.create_index("expires_at", expireAfterSeconds=0)
    wfh_date_preferences_collection.create_index(
        [("user_id", 1), ("preference_date", 1)],
        unique=True,
        name="uniq_wfh_employee_preference_date",
    )
    wfh_late_check_in_drafts_collection.create_index("expires_at", expireAfterSeconds=0)
    wfh_late_check_in_drafts_collection.create_index(
        [("user_id", 1), ("attendance_date", 1)], unique=True,
        name="uniq_wfh_late_check_in_draft_per_day",
    )
    # One late check-in request per employee per day, so repeated attempts
    # cannot create duplicate requests/notifications or repeated extensions.
    permission_requests_collection.create_index(
        [("user_id", 1), ("permission_date", 1)],
        unique=True,
        partialFilterExpression={"request_type": WFH_LATE_CHECK_IN_REQUEST_TYPE},
        name="uniq_wfh_late_check_in_per_day",
    )


def _is_automatic_attendance_record(record: dict[str, Any] | None) -> bool:
    """True when no explicit HR/manual decision is stored for the day.

    Automatic (ESSL / WFH) results that HR Admin has not edited, and days with no
    stored record at all, are always derived from the current half-day rules, so
    a stale earlier result (Absent / Half-Day Present) may be replaced. Manual,
    admin-edited and attendance-request records remain authoritative.
    """
    if not record:
        return True
    source = str(record.get("attendance_source") or "").upper()
    return source in {"ESSL", "WFH_FACE_GPS", "WFH_AUTO_ABSENT"} and not record.get("hr_admin_modified")


def _preserve_saved_half_day_status(record: dict[str, Any] | None) -> bool:
    """Preserve explicit HR/manual half-day decisions, not stale automatic results."""
    if not record:
        return False
    source = str(record.get("attendance_source") or "").upper()
    return bool(record.get("hr_admin_modified") or source in {"MANUAL", "ADMIN", "ATTENDANCE_REQUEST", "WFH_AUTO_ABSENT"})



# ---------------------------------------------------------------------------
# Authentication helpers
# ---------------------------------------------------------------------------

def _current_user(
    authorization: str | None,
) -> dict[str, Any]:
    """
    Get the currently authenticated active user.
    """

    if not isinstance(authorization, str) or not authorization:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Authentication required",
        )

    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not token.strip():
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Authentication required")

    user = authenticate_token(token.strip())

    if not user:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Authentication required",
        )

    return user


def _require_hr_admin(
    authorization: str | None,
    message: str,
) -> dict[str, Any]:
    """
    Attendance management is restricted to HR Admin.
    """

    user = _current_user(authorization)

    role = str(
        user.get("role", "")
    ).strip().lower()

    if role not in {"hr admin", "administrator"}:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            message,
        )

    return user


# HRMS stores the HOD role as "HR Manager"; accept the older labels as well.
HOD_ATTENDANCE_ROLES = {"hr manager", "hod", "head of department"}


def _attendance_view_scope(
    authorization: str | None,
    message: str,
) -> tuple[dict[str, Any], set[str] | None]:
    """Who may read Employee Attendance, and for which employees.

    HR Admin / Administrator: every employee (``None``). HOD: only employees
    allocated under their authority, resolved with the same rule as WFH team
    tracking. Everyone else is refused. Export stays HR Admin-only and does
    not use this helper.
    """
    user = _current_user(authorization)
    role = str(user.get("role", "")).strip().lower()
    if role in {"hr admin", "administrator"}:
        return user, None
    if role in HOD_ATTENDANCE_ROLES:
        allowed_ids, _ = wfh_tracking_scope(user)
        return user, set(allowed_ids)
    raise HTTPException(status.HTTP_403_FORBIDDEN, message)


def _require_attendance_viewer(
    authorization: str | None,
    target_user_id: str,
    message: str,
) -> dict[str, Any]:
    """HR Admin, or an HOD viewing an employee allocated to them."""
    user, allowed_ids = _attendance_view_scope(authorization, message)
    if allowed_ids is not None and str(target_user_id) not in allowed_ids:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "You can view attendance only for employees allocated under your authority.",
        )
    return user


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _validate_date(value: str) -> date:
    """
    Validate YYYY-MM-DD date.
    """

    try:
        return datetime.strptime(
            value,
            "%Y-%m-%d",
        ).date()

    except ValueError:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Invalid attendance date. Use YYYY-MM-DD",
        )


def _validate_time(
    value: str,
    label: str,
) -> None:
    """
    Validate HH:MM time.
    """

    try:
        datetime.strptime(
            value,
            "%H:%M",
        )

    except ValueError:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Invalid {label} time. Use HH:MM",
        )


# ---------------------------------------------------------------------------
# Leave integration
# ---------------------------------------------------------------------------

def _leave_covers(
    leave: dict[str, Any],
    date_iso: str,
) -> bool:
    """
    Determine whether a leave actually covers a particular date.

    New leave records contain leave_dates.
    Older leave records may not, so HR-configured weekly offs are excluded.
    """

    dates = leave.get("leave_dates")

    if dates is not None:
        return date_iso in dates

    return (
        date.fromisoformat(date_iso).weekday()
        not in company_weekly_off_weekdays()
    )


def _approved_leaves_for_date(
    date_iso: str,
    user_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    Return approved leave requests covering the specified date.
    """

    query: dict[str, Any] = {
        "status": "approved",
        "from_date": {
            "$lte": date_iso,
        },
        "to_date": {
            "$gte": date_iso,
        },
    }

    if user_id:
        query["user_id"] = user_id

    leaves = list(
        leave_requests_collection.find(query)
    )

    return [
        leave
        for leave in leaves
        if _leave_covers(
            leave,
            date_iso,
        )
    ]


def _get_leave_type_code(
    leave: dict[str, Any],
) -> str | None:
    """
    Resolve the leave type code from leave_types collection.
    """

    leave_type_id = leave.get(
        "leave_type_id"
    )

    if not leave_type_id:
        return None

    if not ObjectId.is_valid(
        str(leave_type_id)
    ):
        return None

    leave_type = leave_types_collection.find_one(
        {
            "_id": ObjectId(
                str(leave_type_id)
            )
        }
    )

    if not leave_type:
        return None

    code = leave_type.get("code")

    if code is None:
        return None

    return str(code)


def _build_leave_attendance_fields(
    leave: dict[str, Any],
    updated_at: datetime,
) -> dict[str, Any]:
    """
    Build the canonical MongoDB attendance fields for Leave.

    The frontend does not control these values.
    """

    return {
        "status": "Leave",
        "check_in_time": None,
        "check_out_time": None,
        "leave_request_id": str(
            leave["_id"]
        ),
        "leave_day_part": leave.get(
            "day_part",
            "full_day",
        ),
        "leave_type_code": _get_leave_type_code(
            leave
        ),
        "updated_at": updated_at,
    }


def _apply_leave_to_date(
    leave: dict[str, Any],
    date_iso: str,
    override_absent: bool,
) -> None:
    """
    Write a Leave attendance record.

    Rules:
    - Present is never overwritten by lazy sync.
    - Holiday is never overwritten by lazy sync.
    - Absent can be replaced during leave approval.
    - Existing Leave is safely refreshed.
    """

    user_id = str(
        leave["user_id"]
    )

    now = datetime.now(timezone.utc)

    user = users_collection.find_one(
        {
            "_id": ObjectId(user_id),
        },
        {
            "employee_id": 1,
            "date_of_joining": 1,
        },
    ) or {}

    # Automated leave sync never creates attendance before the joining date.
    joining = employee_joining_date({"_id": ObjectId(user_id), **user})
    if joining and date_iso < joining.isoformat():
        return

    fields = _build_leave_attendance_fields(
        leave,
        now,
    )

    key = {
        "user_id": user_id,
        "attendance_date": date_iso,
    }

    existing_leave = attendance_collection.find_one(key) or {}
    new_part = str(leave.get("day_part") or "full_day")
    old_part = str(existing_leave.get("leave_day_part") or "")
    if existing_leave.get("status") == "Leave" and new_part in {"first_half", "second_half"} and old_part in {"first_half", "second_half"} and old_part != new_part:
        parts = sorted(set(existing_leave.get("leave_day_parts") or [old_part]) | {new_part})
        fields["leave_day_parts"] = parts
        fields["leave_day_part"] = "both_halves"
        fields["first_half_status"] = "Leave"
        fields["second_half_status"] = "Leave"
    elif new_part in {"first_half", "second_half"}:
        fields["leave_day_parts"] = [new_part]
        fields["first_half_status"] = "Leave" if new_part == "first_half" else existing_leave.get("first_half_status")
        fields["second_half_status"] = "Leave" if new_part == "second_half" else existing_leave.get("second_half_status")

    # During approval, replace Absent or refresh existing Leave.
    if override_absent:
        attendance_collection.update_one(
            {
                **key,
                "status": {
                    "$in": [
                        "Absent",
                        "Leave",
                    ]
                },
            },
            {
                "$set": fields,
            },
        )

    try:
        attendance_collection.update_one(
            key,
            {
                "$setOnInsert": {
                    **fields,
                    "employee_id": user.get(
                        "employee_id",
                        "",
                    ),
                    "marked_by": "leave-system",
                    "created_at": now,
                }
            },
            upsert=True,
        )

    except DuplicateKeyError:
        # Another request created the same attendance
        # record at the same time.
        pass


def sync_leave_for_today(
    leave: dict[str, Any],
) -> bool:
    """
    Called by leave.py after approval.

    Only today's attendance is created.
    Future dates are never created.
    """

    today = company_today().isoformat()

    if (
        leave["from_date"]
        <= today
        <= leave["to_date"]
        and _leave_covers(
            leave,
            today,
        )
    ):
        _apply_leave_to_date(
            leave,
            today,
            override_absent=True,
        )

        return True

    return False


def remove_leave_attendance(
    request_id: str,
) -> None:
    """
    Called by leave.py after leave cancellation.

    Remove Leave attendance records created by that request.
    """

    attendance_collection.delete_many(
        {
            "leave_request_id": request_id,
            "status": "Leave",
        }
    )

    # For half-day leave where HR has already
    # changed attendance to Present, remove only
    # the stale leave metadata.
    attendance_collection.update_many(
        {
            "leave_request_id": request_id,
        },
        {
            "$unset": {
                "leave_request_id": "",
                "leave_day_part": "",
                "leave_type_code": "",
            }
        },
    )


def _sync_leave_for_date(
    date_iso: str,
) -> None:
    """
    Lazy-sync approved leave for one date.

    Future dates are ignored.
    """

    today_iso = company_today().isoformat()

    if date_iso > today_iso:
        return

    leaves = _approved_leaves_for_date(
        date_iso
    )

    for leave in leaves:
        _apply_leave_to_date(
            leave,
            date_iso,
            override_absent=False,
        )


def _sync_leave_for_user_range(
    user_id: str,
    start_iso: str,
    end_iso: str,
) -> None:
    """
    Lazy-sync approved leave for one user.

    Sync stops at today, never at a future date.
    """

    today_iso = company_today().isoformat()

    last = min(
        end_iso,
        today_iso,
    )

    if start_iso > last:
        return

    leaves = leave_requests_collection.find(
        {
            "user_id": user_id,
            "status": "approved",
            "from_date": {
                "$lte": last,
            },
            "to_date": {
                "$gte": start_iso,
            },
        }
    )

    for leave in leaves:

        current = max(
            date.fromisoformat(
                start_iso
            ),
            date.fromisoformat(
                leave["from_date"]
            ),
        )

        stop = min(
            date.fromisoformat(
                last
            ),
            date.fromisoformat(
                leave["to_date"]
            ),
        )

        while current <= stop:

            current_iso = current.isoformat()

            if _leave_covers(
                leave,
                current_iso,
            ):
                _apply_leave_to_date(
                    leave,
                    current_iso,
                    override_absent=False,
                )

            current += timedelta(days=1)


# ---------------------------------------------------------------------------
# Response builder
# ---------------------------------------------------------------------------

def wfh_manual_summary(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """Manual WFH punches of one attendance day, for HR screens.

    A manual check-in/out is made after repeated face verification failures
    (app.wfh_manual_attendance). Returns None when the day has none; else the
    overall status ("pending", "rejected" or "approved"), a short label and
    each manual punch, plus sessions removed because a manual punch was
    rejected.
    """
    if not record:
        return None
    punches: list[dict[str, Any]] = []
    for session in record.get("wfh_sessions") or []:
        if not isinstance(session, dict):
            continue
        for kind in ("check_in", "check_out"):
            if session.get(f"{kind}_verification") != "manual":
                continue
            punches.append({
                "punch": kind,
                "time": str(session.get(f"{kind}_time") or "")[:5] or None,
                "status": session.get(f"{kind}_manual_status") or "pending",
                "request_id": session.get(f"{kind}_manual_request_id"),
                "session_id": session.get("session_id"),
            })
    removed = [
        {
            "session_id": item.get("session_id"),
            "request_id": item.get("request_id"),
            "check_in_time": str(item.get("check_in_time") or "")[:5] or None,
            "check_out_time": str(item.get("check_out_time") or "")[:5] or None,
        }
        for item in record.get("wfh_removed_sessions") or []
        if isinstance(item, dict)
    ]
    if not punches and not removed:
        return None
    if any(item["status"] == "pending" for item in punches):
        status_value = "pending"
    elif removed:
        status_value = "rejected"
    else:
        status_value = "approved"
    words = {"check_in": "check-in", "check_out": "check-out"}
    parts = [f"Manual {words[item['punch']]} {item['time'] or ''}".strip() + f" ({item['status']})" for item in punches]
    if removed:
        parts.append(
            "Absent: manual check-in rejected" if record.get("wfh_manual_rejected")
            else f"{len(removed)} session(s) removed after rejection"
        )
    return {"status": status_value, "label": " · ".join(parts), "punches": punches, "removed_sessions": removed}


def _to_response(
    record: dict[str, Any],
    user: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert MongoDB attendance record to API response.
    """

    return {
        "id": str(
            record["_id"]
        ),
        "user_id": str(
            user["_id"]
        ),
        "employee_id": user.get(
            "employee_id",
            "",
        ),
        "name": user.get(
            "name",
            "",
        ),
        "attendance_date": record.get(
            "attendance_date",
            "",
        ),
        "status": record_effective_status(record) or record.get(
            "status",
            "Absent",
        ),
        "has_attendance_issue": is_attendance_issue_status(record_effective_status(record)),
        "attendance_issue_details": (
            ["Missing check-out time"] if is_attendance_issue_status(record_effective_status(record)) else []
        ),
        "check_in_time": _attendance_clock_hhmm(record.get("check_in_time")),
        "check_out_time": _attendance_clock_hhmm(record.get("check_out_time")),
        "scheduled_work_start_time": _attendance_clock_hhmm(record.get("scheduled_work_start_time")),
        "scheduled_work_end_time": _attendance_clock_hhmm(record.get("scheduled_work_end_time")),
        "marked_by": record.get(
            "marked_by"
        ),
        "leave_request_id": record.get(
            "leave_request_id"
        ),
        "leave_day_part": record.get(
            "leave_day_part"
        ),
        "leave_day_parts": record.get("leave_day_parts"),
        "leave_type_code": record.get(
            "leave_type_code"
        ),
        "approved_permission": ({
            **record["approved_permission"],
            "start_time": _attendance_clock_hhmm(record["approved_permission"].get("start_time")),
            "end_time": _attendance_clock_hhmm(record["approved_permission"].get("end_time")),
        } if isinstance(record.get("approved_permission"), dict) else record.get("approved_permission")),
        "attendance_source": record.get("attendance_source"),
        "attendance_type": record.get("attendance_type"),
        "remarks": record.get("remarks"),
        "attendance_note": record.get("wfh_hybrid_office_message") or record.get("remarks"),
        "wfh_schedule_for_date": record.get("wfh_schedule_for_date"),
        "first_punch": record.get("first_punch"),
        "last_punch": record.get("last_punch"),
        "last_essl_sync_at": record.get("last_essl_sync_at"),
        "first_half_status": record.get("first_half_status"),
        "second_half_status": record.get("second_half_status"),
        "first_half_check_in_time": _attendance_clock_hhmm(record.get("first_half_check_in_time")),
        "first_half_check_out_time": _attendance_clock_hhmm(record.get("first_half_check_out_time")),
        "second_half_check_in_time": _attendance_clock_hhmm(record.get("second_half_check_in_time")),
        "second_half_check_out_time": _attendance_clock_hhmm(record.get("second_half_check_out_time")),
        "first_half_working_intervals": record.get("first_half_working_intervals"),
        "second_half_working_intervals": record.get("second_half_working_intervals"),
        "half_day_present": record.get("half_day_present"),
        "half_day_present_side": record.get("half_day_present_side"),
        "half_day_eligibility": record.get("half_day_eligibility"),
        "half_day_working_duration": record.get("half_day_working_duration"),
        "actual_working_minutes": record.get("actual_working_minutes"),
        "check_in_latitude": record.get("check_in_latitude"),
        "check_in_longitude": record.get("check_in_longitude"),
        "check_in_distance": record.get("check_in_distance"),
        "check_in_accuracy_meters": record.get("check_in_accuracy_meters"),
        "check_in_location_timestamp": record.get("check_in_location_timestamp"),
        "check_out_latitude": record.get("check_out_latitude"),
        "check_out_longitude": record.get("check_out_longitude"),
        "check_out_distance": record.get("check_out_distance"),
        "check_out_accuracy_meters": record.get("check_out_accuracy_meters"),
        "check_out_location_timestamp": record.get("check_out_location_timestamp"),
        "face_verification_status": record.get("face_verification_status"),
        "check_in_location_verified": record.get("check_in_location_verified"),
        "check_in_face_verified": record.get("check_in_face_verified"),
        "check_in_liveness_verified": record.get("check_in_liveness_verified"),
        "check_in_approved_home_latitude": record.get(
            "check_in_approved_home_latitude"
        ),
        "check_in_approved_location_id": record.get("check_in_approved_location_id"),
        "check_in_approved_home_longitude": record.get(
            "check_in_approved_home_longitude"
        ),
        "check_in_approved_radius_meters": record.get(
            "check_in_approved_radius_meters"
        ),
        "check_in_approved_location_name": record.get("check_in_approved_location_name"),
        "check_in_verified_at": record.get("check_in_verified_at"),
        "check_out_location_verified": record.get("check_out_location_verified"),
        "check_out_face_verified": record.get("check_out_face_verified"),
        "check_out_liveness_verified": record.get("check_out_liveness_verified"),
        "check_out_approved_home_latitude": record.get(
            "check_out_approved_home_latitude"
        ),
        "check_out_approved_location_id": record.get("check_out_approved_location_id"),
        "check_out_approved_home_longitude": record.get(
            "check_out_approved_home_longitude"
        ),
        "check_out_approved_radius_meters": record.get(
            "check_out_approved_radius_meters"
        ),
        "check_out_approved_location_name": record.get("check_out_approved_location_name"),
        "check_out_verified_at": record.get("check_out_verified_at"),
        "check_in_at": record.get("check_in_at"),
        "check_out_at": record.get("check_out_at"),
        "wfh_breaks": record.get("wfh_breaks", []),
        "wfh_sessions": record.get("wfh_sessions", []),
        "wfh_day_completed": bool(record.get("wfh_day_completed", bool(record.get("check_out_time")))),
        "wfh_attendance_state": record.get("wfh_attendance_state") or ("Completed" if record.get("check_out_time") else "Working" if record.get("check_in_time") else "Not Checked In"),
        # A manual check-in/out (after failed face verification) awaiting approval.
        "wfh_manual_pending": bool(record.get("wfh_manual_pending")),
        "wfh_manual_rejected": bool(record.get("wfh_manual_rejected")),
        "wfh_manual": wfh_manual_summary(record),
        "created_at": record.get(
            "created_at"
        ),
        "updated_at": record.get(
            "updated_at"
        ),
    }


# ---------------------------------------------------------------------------
# WFH attendance
# ---------------------------------------------------------------------------

def _require_wfh_admin(authorization: str | None) -> dict[str, Any]:
    return _require_hr_admin(
        authorization,
        "Only HR Admin or Administrator can configure WFH attendance.",
    )


def _bearer_token(authorization: str | None) -> str:
    if not isinstance(authorization, str) or not authorization:
        return ""
    return authorization.removeprefix("Bearer ").strip()


def _require_wfh_employee(
    authorization: str | None,
    require_wfh_enabled: bool = True,
) -> dict[str, Any]:
    token = _bearer_token(authorization)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else ""
    email_session = wfh_email_sessions_collection.find_one({"token_hash": token_hash}) if token else None
    if email_session:
        session_expiry = email_session.get("expires_at")
        if session_expiry and session_expiry.tzinfo is None:
            session_expiry = session_expiry.replace(tzinfo=timezone.utc)
        if not session_expiry or session_expiry <= datetime.now(timezone.utc):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "This WFH verification session has expired. Request a new email link.")
        user_id = email_session.get("user_id")
        if not ObjectId.is_valid(user_id):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid WFH verification session.")
        user = users_collection.find_one({"_id": ObjectId(user_id), "is_active": True})
        if not user:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Employee account is not active.")
    else:
        user = _current_user(authorization)
    role = str(user.get("role", "")).strip().lower()
    if role not in {"employee", "hr admin", "hr_admin", "administrator", "admin", "hr manager", "manager"}:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "WFH attendance is not available for this account role.",
        )
    if require_wfh_enabled and user.get("is_wfh_enabled") is not True:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "WFH attendance is not enabled for your account.",
        )
    return user


def _assert_wfh_email_scope(authorization: str | None, purpose: str | None = None) -> None:
    token = _bearer_token(authorization)
    if not token:
        return
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    session = wfh_email_sessions_collection.find_one({"token_hash": token_hash})
    if not session:
        return  # Normal authenticated application session.
    session_expiry = session.get("expires_at")
    if session_expiry and session_expiry.tzinfo is None:
        session_expiry = session_expiry.replace(tzinfo=timezone.utc)
    if not session_expiry or session_expiry <= datetime.now(timezone.utc):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "This WFH verification session has expired. Request a new email link.")
    if session.get("consumed"):
        raise HTTPException(status.HTTP_410_GONE, "This email verification link has already been used. Request a new link.")
    allowed_purpose = session.get("purpose")
    if purpose and allowed_purpose != purpose:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This email link is not authorized for that WFH action.")


def _consume_wfh_email_scope(authorization: str | None, purpose: str) -> None:
    token = _bearer_token(authorization)
    if not token:
        return
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    session = wfh_email_sessions_collection.find_one({"token_hash": token_hash})
    if session:
        if session.get("purpose") != purpose or session.get("consumed"):
            raise HTTPException(status.HTTP_410_GONE, "This WFH verification session is no longer valid.")
        result = wfh_email_sessions_collection.update_one(
            {"_id": session["_id"], "consumed": False},
            {"$set": {"consumed": True, "consumed_at": datetime.now(timezone.utc)}},
        )
        if result.modified_count != 1:
            raise HTTPException(status.HTTP_410_GONE, "This WFH verification session has already been used.")


def _send_wfh_verification_email(recipient: str, employee_name: str, link: str, purpose: str) -> None:
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", "465"))
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", "").strip() or username
    if not host or not sender or not username or not password:
        raise RuntimeError("WFH email verification is not configured. Check SMTP_HOST, SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD and SMTP_FROM in backend .env.")

    action_label = {"register": "face registration", "check_in": "WFH check-in", "check_out": "WFH check-out"}[purpose]
    message = EmailMessage()
    message["Subject"] = f"HRMS secure WFH {action_label} verification"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        f"Hello {employee_name or 'Employee'},\n\n"
        f"You requested a secure fallback for {action_label}. Open this link on the device you want to use for face and live-location verification:\n\n"
        f"{link}\n\nThis link expires in 15 minutes and can be used only once for this action. It does not bypass face, liveness, location-accuracy or geofence checks.\n\n"
        "If you did not request this, ignore this email and contact HR.\n\nHRMS"
    )
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=20) as smtp:
            smtp.login(username, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=20) as smtp:
            smtp.starttls()
            smtp.login(username, password)
            smtp.send_message(message)


def _ensure_wfh_attendance_enabled() -> None:
    if WFH_ATTENDANCE_ENABLED:
        return
    raise HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "Work From Home attendance is temporarily unavailable.",
    )


def _calculate_distance_meters(
    latitude_a: float,
    longitude_a: float,
    latitude_b: float,
    longitude_b: float,
) -> float:
    earth_radius_m = 6_371_000
    lat_a = math.radians(latitude_a)
    lat_b = math.radians(latitude_b)
    lat_delta = math.radians(latitude_b - latitude_a)
    lon_delta = math.radians(longitude_b - longitude_a)
    haversine = (
        math.sin(lat_delta / 2) ** 2
        + math.cos(lat_a) * math.cos(lat_b) * math.sin(lon_delta / 2) ** 2
    )
    return earth_radius_m * 2 * math.asin(math.sqrt(min(1, haversine)))


# Inside/outside decisions use only readings at least this accurate. Worse
# readings (up to WFH_MAX_LOCATION_ACCURACY_METERS) are kept as history.
WFH_DECISION_MAX_ACCURACY_METERS = 50.0
# Faster than this between two readings is a GPS spike, not movement.
WFH_MAX_PLAUSIBLE_SPEED_MPS = 42.0  # about 150 km/h
WFH_CONFIDENT_DECISIONS = ("outside", "within_radius")


def _wfh_decision_accuracy_limit() -> float:
    try:
        value = float(os.getenv("WFH_DECISION_MAX_ACCURACY_METERS", str(WFH_DECISION_MAX_ACCURACY_METERS)))
    except (TypeError, ValueError):
        return WFH_DECISION_MAX_ACCURACY_METERS
    return value if math.isfinite(value) and value > 0 else WFH_DECISION_MAX_ACCURACY_METERS


def _wfh_location_decision(distance_m: float, radius_m: float, accuracy_m: float) -> str:
    """Classify one reading against the approved area, using its accuracy.

    - "outside": outside even if the true position is at the near edge of the
      accuracy circle (distance - accuracy > radius).
    - "within_radius": the reading is inside the approved area. Benefit of the
      doubt: a reading inside the circle is inside, however large its error.
    - "borderline": just outside, but within the GPS error of the boundary.
    - "low_accuracy": too inaccurate to decide anything.
    Only the first two may change the status or count towards an alert.
    """
    accuracy = max(0.0, float(accuracy_m or 0))
    if accuracy > _wfh_decision_accuracy_limit():
        return "low_accuracy"
    if distance_m <= radius_m:
        return "within_radius"
    if distance_m - accuracy > radius_m:
        return "outside"
    return "borderline"


def _wfh_is_implausible_jump(previous_tracking: dict, latitude: float, longitude: float,
                             accuracy_m: float, captured_at: datetime) -> bool:
    """True when reaching this reading from the last accepted one needs an
    impossible speed. Never two in a row: if the last reading was already set
    aside as a jump, this one is accepted, so one bad reference point cannot
    lock out every later reading."""
    if int(previous_tracking.get("rejected_jump_count") or 0) >= 1:
        return False
    prev_lat, prev_lon = previous_tracking.get("current_latitude"), previous_tracking.get("current_longitude")
    prev_time = previous_tracking.get("last_capture_at")
    if prev_lat is None or prev_lon is None or not isinstance(prev_time, datetime):
        return False
    prev_time = prev_time.replace(tzinfo=timezone.utc) if prev_time.tzinfo is None else prev_time
    seconds = (captured_at - prev_time).total_seconds()
    if seconds <= 0:
        return False
    moved = _wfh_distance_m(float(prev_lat), float(prev_lon), float(latitude), float(longitude))
    # Movement within the combined GPS error is never a jump.
    slack = float(accuracy_m or 0) + float(previous_tracking.get("accuracy_m") or 0) + 50.0
    return moved > slack and (moved - slack) / seconds > WFH_MAX_PLAUSIBLE_SPEED_MPS


def _configured_wfh_accuracy_limit() -> float:
    configured_limit = os.getenv(
        "WFH_MAX_LOCATION_ACCURACY_METERS",
        str(WFH_MAX_LOCATION_ACCURACY_METERS),
    )
    try:
        limit = float(configured_limit)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "WFH_MAX_LOCATION_ACCURACY_METERS must be a number greater than 0 and no more than 100."
        ) from exc
    if not math.isfinite(limit) or limit <= 0:
        raise RuntimeError(
            "WFH_MAX_LOCATION_ACCURACY_METERS must be a number greater than 0 and no more than 100."
        )
    return min(limit, WFH_MAX_LOCATION_ACCURACY_METERS)


def _configured_wfh_location_max_age_seconds() -> float:
    configured_age = os.getenv(
        "WFH_MAX_LOCATION_AGE_SECONDS",
        str(WFH_MAX_LOCATION_AGE_SECONDS),
    )
    try:
        max_age = float(configured_age)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "WFH_MAX_LOCATION_AGE_SECONDS must be a number greater than 0."
        ) from exc
    if not math.isfinite(max_age) or max_age <= 0:
        raise RuntimeError(
            "WFH_MAX_LOCATION_AGE_SECONDS must be a number greater than 0."
        )
    return max_age


def _validate_wfh_location_timestamp(
    location_timestamp: float,
    location_age_ms: float | None = None,
) -> None:
    max_age = _configured_wfh_location_max_age_seconds()

    def outdated(age_seconds: float, method: str) -> HTTPException:
        # Coordinates are never logged; only the freshness numbers are.
        logger.warning(
            "WFH location rejected as outdated: age=%.1fs limit=%.0fs method=%s",
            age_seconds, max_age, method,
        )
        return HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Your location information is outdated: the reading was {round(age_seconds)} s old "
            f"when it reached the server (limit {round(max_age)} s). "
            "Please try again to take a fresh reading.",
        )

    if location_age_ms is not None:
        # Preferred: the age was measured on the device itself, so a device or
        # server clock that is a few minutes off cannot reject a fresh reading.
        age_seconds = location_age_ms / 1000
        if age_seconds > max_age:
            raise outdated(age_seconds, "device-timer")
        return
    # Legacy clients: compare the reported timestamp with the server clock.
    # Browsers send epoch milliseconds; tolerate epoch seconds too.
    location_time_seconds = location_timestamp / 1000 if location_timestamp > 1e11 else location_timestamp
    age_seconds = unix_time() - location_time_seconds
    if age_seconds < -WFH_MAX_LOCATION_FUTURE_SKEW_SECONDS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Your device clock appears to be ahead of the server time, so the location reading was rejected. "
            "Set your device date and time to automatic and try again.",
        )
    if age_seconds > max_age:
        raise outdated(age_seconds, "device-clock")


def _validate_wfh_location(
    user: dict[str, Any],
    payload: WfhLocationPayload,
) -> tuple[float, float, str, float, float, str]:
    # Keep precise coordinates out of logs. They are personal location data.
    max_accuracy = _configured_wfh_accuracy_limit()
    if payload.accuracy_m > max_accuracy:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Your device reported location accuracy of ±{round(payload.accuracy_m)} meters, "
            f"which exceeds the allowed {round(max_accuracy)}-meter limit. "
            "Enable location services and browser location permission, then retry. "
            "If this computer cannot obtain a precise location, use an approved GPS-capable mobile device.",
        )
    _validate_wfh_location_timestamp(payload.location_timestamp, payload.location_age_ms)

    candidates: list[dict[str, Any]] = []
    home_latitude = user.get("home_latitude")
    home_longitude = user.get("home_longitude")
    home_radius = user.get("allowed_radius", 100)
    if home_latitude is not None and home_longitude is not None:
        candidates.append({
            "id": "home",
            "name": "Home",
            "latitude": home_latitude,
            "longitude": home_longitude,
            "radius": home_radius,
        })
    for location in user.get("wfh_approved_locations") or []:
        if not isinstance(location, dict) or location.get("active", True) is not True:
            continue
        candidates.append({
            "id": location.get("id") or "approved",
            "name": location.get("name") or "Approved location",
            "latitude": location.get("latitude"),
            "longitude": location.get("longitude"),
            "radius": location.get("allowed_radius", 100),
        })
    valid_candidates: list[tuple[float, float, str, float, float, str]] = []
    for candidate in candidates:
        lat, lon, radius = candidate["latitude"], candidate["longitude"], candidate["radius"]
        if any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in (lat, lon, radius)):
            continue
        if not all(math.isfinite(float(value)) for value in (lat, lon, radius)):
            continue
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and 0 < radius <= WFH_MAX_ALLOWED_RADIUS_METERS):
            continue
        distance = _calculate_distance_meters(payload.latitude, payload.longitude, float(lat), float(lon))
        valid_candidates.append((distance, float(radius), str(candidate["name"]), float(lat), float(lon), str(candidate["id"])))

    if not valid_candidates:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "No valid approved WFH location is configured. Please contact HR Admin.",
        )

    valid_candidates.sort(key=lambda item: item[0])
    nearest_distance, nearest_radius, nearest_name, _, _, _ = valid_candidates[0]
    accepted = next((item for item in valid_candidates if item[0] <= item[1]), None)
    if accepted is None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"You are {round(nearest_distance)} meters from the nearest approved location ({nearest_name}). "
            f"The permitted radius is {round(nearest_radius)} meters. Attendance is allowed only at an approved location.",
        )
    distance, radius, location_name, approved_latitude, approved_longitude, location_id = accepted
    return distance, radius, location_name, approved_latitude, approved_longitude, location_id


def _today_wfh_attendance(user_id: str) -> dict[str, Any] | None:
    return attendance_collection.find_one(
        {
            "user_id": user_id,
            "attendance_date": company_today().isoformat(),
        }
    )


def _wfh_effective_schedule(user: dict[str, Any], attendance_day: date) -> dict[str, Any]:
    """Resolve date-specific WFH hours after approved permissions and half-day leave."""
    user_id = str(user.get("_id") or "")
    employee_schedule = _schedule_fields_for_date(user_id, attendance_day)
    has_time_adjustment = employee_schedule.get("time_adjustment", {}).get("status") == "approved"
    # A manager-approved one-day adjustment takes precedence over the employee's
    # ordinary WFH window for that date only; all other dates retain WFH settings.
    if has_time_adjustment:
        scheduled_start = str(employee_schedule.get("scheduled_work_start_time") or "")
        scheduled_end = str(employee_schedule.get("scheduled_work_end_time") or "")
    else:
        scheduled_start = str(user.get("wfh_permitted_start_time") or employee_schedule.get("scheduled_work_start_time") or "")
        scheduled_end = str(user.get("wfh_permitted_end_time") or employee_schedule.get("scheduled_work_end_time") or "")
    if not scheduled_start or not scheduled_end:
        return {"scheduled_start": scheduled_start, "scheduled_end": scheduled_end,
                "applicable_start": scheduled_start, "applicable_end": scheduled_end,
                "check_in_opens": None, "check_out_opens": None, "adjustments": [],
                "duration_minutes": schedule_duration(scheduled_start, scheduled_end)}
    start_dt = datetime.combine(attendance_day, time.fromisoformat(scheduled_start), tzinfo=COMPANY_TZ)
    end_dt = datetime.combine(attendance_day, time.fromisoformat(scheduled_end), tzinfo=COMPANY_TZ)
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    original_start = str(
        employee_schedule.get("original_scheduled_work_start_time") or scheduled_start
    ) if has_time_adjustment else scheduled_start
    original_end = str(
        employee_schedule.get("original_scheduled_work_end_time") or scheduled_end
    ) if has_time_adjustment else scheduled_end
    base_start_dt = datetime.combine(attendance_day, time.fromisoformat(original_start), tzinfo=COMPANY_TZ)
    effective_start, effective_end = start_dt, end_dt
    adjustments: list[dict[str, Any]] = []
    date_iso = attendance_day.isoformat()
    for item in permission_requests_collection.find({
        "user_id": user_id, "permission_date": date_iso, "status": "approved",
        "request_type": {"$exists": False},
    }):
        try:
            p_start = datetime.combine(attendance_day, time.fromisoformat(str(item.get("start_time"))), tzinfo=COMPANY_TZ)
            p_end = datetime.combine(attendance_day, time.fromisoformat(str(item.get("end_time"))), tzinfo=COMPANY_TZ)
            if p_end <= p_start:
                p_end += timedelta(days=1)
        except (TypeError, ValueError):
            continue
        if p_start <= start_dt < p_end:
            effective_start = max(effective_start, p_end)
            adjustments.append({"type": "permission", "direction": "check_in",
                                "start_time": item.get("start_time"), "end_time": item.get("end_time"),
                                "reason": item.get("reason", "")})
        if p_start < end_dt <= p_end:
            effective_end = min(effective_end, p_start)
            adjustments.append({"type": "permission", "direction": "check_out",
                                "start_time": item.get("start_time"), "end_time": item.get("end_time"),
                                "reason": item.get("reason", "")})
    approved_leaves = _approved_leaves_for_date(date_iso, user_id)
    base_duration = schedule_duration(original_start, original_end)
    half_minutes = int(employee_schedule.get("half_day_working_duration") or base_duration // 2)
    first_half_boundary = None
    for leave in approved_leaves:
        part = str(leave.get("day_part") or "full_day")
        leave_type = _get_leave_type_code(leave) or leave.get("leave_type", "Leave")
        if part == "first_half" and half_minutes > 0:
            first_half_boundary = base_start_dt + timedelta(minutes=half_minutes)
            effective_start = max(effective_start, first_half_boundary)
            adjustments.append({"type": "leave", "direction": "check_in", "leave_type": leave_type, "day_part": part})
        elif part == "second_half" and half_minutes > 0:
            effective_end = min(effective_end, base_start_dt + timedelta(minutes=half_minutes))
            adjustments.append({"type": "leave", "direction": "check_out", "leave_type": leave_type, "day_part": part})
    if effective_end <= effective_start:
        effective_start = effective_end
    return {
        "scheduled_start": scheduled_start, "scheduled_end": scheduled_end,
        "applicable_start": effective_start.strftime("%H:%M"),
        "applicable_end": effective_end.strftime("%H:%M"),
        "check_in_opens": (
            max(start_dt - timedelta(minutes=15), first_half_boundary)
            if first_half_boundary else
            effective_start if effective_start > start_dt else start_dt - timedelta(minutes=15)
        ).strftime("%H:%M"),
        "check_out_opens": (effective_end - timedelta(minutes=15)).strftime("%H:%M"),
        "adjustments": adjustments,
        "time_adjustment": employee_schedule.get("time_adjustment"),
        "duration_minutes": max(0, int((effective_end-effective_start).total_seconds() // 60)),
        "base_duration_minutes": base_duration, "half_day_working_duration": half_minutes,
    }


def _wfh_check_in_deadlines(
    user: dict[str, Any],
    now_local: datetime,
) -> tuple[datetime, datetime, datetime]:
    """Return the effective check-in window for the current date."""
    schedule = _wfh_effective_schedule(user, now_local.date())
    applicable_start = schedule.get("applicable_start")
    applicable_end = schedule.get("applicable_end")
    if not applicable_start or not applicable_end:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "WFH start and end times have not been configured. Please contact HR Admin.")
    effective_start = datetime.combine(now_local.date(), time.fromisoformat(str(applicable_start)), tzinfo=now_local.tzinfo)
    scheduled_start = datetime.combine(now_local.date(), time.fromisoformat(str(schedule["scheduled_start"])), tzinfo=now_local.tzinfo)
    earliest = effective_start if effective_start > scheduled_start else scheduled_start - timedelta(minutes=15)
    effective_end = datetime.combine(now_local.date(), time.fromisoformat(str(applicable_end)), tzinfo=now_local.tzinfo)
    latest_normal = min(effective_start + timedelta(hours=1), effective_end)
    extended = min(latest_normal + WFH_LATE_CHECK_IN_EXTENSION, effective_end)
    return earliest, latest_normal, extended


def _wfh_late_check_in_request(user_id: str, attendance_date: str) -> dict[str, Any] | None:
    return permission_requests_collection.find_one(
        {
            "user_id": user_id,
            "permission_date": attendance_date,
            "request_type": WFH_LATE_CHECK_IN_REQUEST_TYPE,
        }
    )


def _wfh_late_check_in_status(user: dict[str, Any]) -> dict[str, Any] | None:
    """Today's late check-in permission state for the employee WFH page."""
    if not _wfh_effective_schedule(user, company_today()).get("scheduled_start"):
        return None
    now_local = company_now()
    _, latest_normal, extended = _wfh_check_in_deadlines(user, now_local)
    request = _wfh_late_check_in_request(str(user["_id"]), now_local.date().isoformat())
    if request and request.get("end_time"):
        extended = datetime.combine(now_local.date(), time.fromisoformat(str(request["end_time"])), tzinfo=now_local.tzinfo)
    unassigned = bool(request and request.get("routing_problem") and not request.get("approver_id"))
    approver_id = "" if unassigned else str((request.get("approver_id") or request.get("reporting_manager_id")) if request else "")
    approver = users_collection.find_one({"_id": ObjectId(approver_id)}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(approver_id) else None
    decision_user_id = str(request.get("decided_by") or "") if request else ""
    decision_user = users_collection.find_one({"_id": ObjectId(decision_user_id)}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(decision_user_id) else None
    return {
        "attendance_date": now_local.date().isoformat(),
        "normal_deadline": latest_normal.strftime("%H:%M"),
        "extended_deadline": extended.strftime("%H:%M"),
        "is_late": now_local > latest_normal,
        "is_expired": now_local > extended,
        "request_id": str(request["_id"]) if request else None,
        "status": request.get("status") if request else None,
        "approval_stage": (request.get("approval_stage") or "reporting_manager") if request and request.get("status") == "pending" else (request.get("approval_stage") if request else None),
        "approver_name": approver.get("name") if approver else None,
        "approver_employee_id": approver.get("employee_id") if approver else None,
        "decided_by_name": decision_user.get("name") if decision_user else None,
        "decided_by_employee_id": decision_user.get("employee_id") if decision_user else None,
        "approval_chain": request.get("approval_chain") or [] if request else [],
        "approval_history": request.get("approval_history") or [] if request else [],
        "requested_at": request.get("created_at") if request else None,
        "decided_at": request.get("decided_at") if request else None,
        "decision_remarks": request.get("decision_remarks") if request else None,
        "routing_problem": request.get("routing_problem") if unassigned else None,
    }


def _submit_wfh_late_check_in_request(
    user: dict[str, Any],
    now_local: datetime,
    earliest: datetime,
    latest_normal: datetime,
    scheduled_start: datetime,
    extended: datetime,
    click_at: datetime | None = None,
) -> None:
    # Reuse the Leave module's permission workflow so the request appears in the
    # existing approval queue and decision endpoints. Imported lazily because
    # app.leave imports this module.
    from app.leave import _audit, _permission_notify, resolve_wfh_late_check_in_approval_chain

    user_id = str(user["_id"])
    try:
        approval_chain = resolve_wfh_late_check_in_approval_chain(user)
    except HTTPException as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"WFH late check-in permission cannot be routed: {exc.detail}",
        ) from exc
    if not approval_chain:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "WFH late check-in permission requires an active Reporting Manager and an active Line Manager or HOD fallback. Please contact HR Admin.",
        )
    first_step = approval_chain[0]
    manager_id = str(first_step["approver_id"])
    manager = users_collection.find_one({"_id": ObjectId(manager_id), "is_active": True}) if ObjectId.is_valid(manager_id) else None
    if not manager or str(manager["_id"]) == user_id:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "You are outside the normal WFH check-in window. Late check-in needs reporting-manager approval, "
            "but no active reporting manager is assigned to you. Please contact HR Admin.",
        )
    manager_id = str(manager["_id"])
    attendance_date = now_local.date().isoformat()
    attempted_at = (click_at or now_local).strftime("%H:%M")
    window = f"{earliest.strftime('%H:%M')}–{latest_normal.strftime('%H:%M')}"
    permission_minutes = max(0, int((extended - (click_at or now_local)).total_seconds() // 60))
    permission_duration = f"{permission_minutes // 60}h {permission_minutes % 60:02d}m"
    now = now_local.astimezone(timezone.utc)
    record = {
        "user_id": user_id,
        "reporting_manager_id": manager_id,
        "approver_id": manager_id,
        "approval_stage": first_step["stage"],
        "approval_chain": approval_chain,
        "approval_history": [{
            "stage": first_step["stage"],
            "approver_id": manager_id,
            "approver_name": first_step.get("approver_name"),
            "action": "assigned",
            "at": now,
        }],
        "request_type": WFH_LATE_CHECK_IN_REQUEST_TYPE,
        "permission_date": attendance_date,
        "start_time": scheduled_start.strftime("%H:%M"),
        "end_time": extended.strftime("%H:%M"),
        "scheduled_start_time": scheduled_start.strftime("%H:%M"),
        "check_in_button_clicked_at": (click_at or now_local).astimezone(timezone.utc),
        "reason": (
            f"WFH late check-in attempted at {attempted_at}. Normal check-in window: {window}. "
            f"Requested permission duration {permission_duration} until {extended.strftime('%H:%M')}."
        ),
        "status": "pending",
        "check_in_attempted_at": now,
        "created_at": now,
        "updated_at": now,
    }
    try:
        result = permission_requests_collection.insert_one(record)
    except DuplicateKeyError:
        # A concurrent attempt already created (and notified) today's request.
        return
    request_id = str(result.inserted_id)

    employee_master = db["employees"].find_one({"employee_id": str(user.get("employee_id") or "")}) or {}
    employee_details = db["employee_details"].find_one({"user_id": user_id}) or {}
    department = user.get("department") or employee_master.get("department") or employee_details.get("department")
    employee_label = f"{user.get('name') or 'Employee'} ({user.get('employee_id') or 'No employee ID'})"
    message = (
        f"{employee_label}{f', {department}' if department else ''} attempted to check in after the permitted "
        f"WFH attendance window on {datetime.strptime(attendance_date, '%Y-%m-%d').strftime('%A, %d %b %Y')}. Scheduled start: {scheduled_start.strftime('%H:%M')}; "
        f"normal check-in window: {window}; attempted at: {attempted_at}. Requested permission duration: {permission_duration} "
        f"from {scheduled_start.strftime('%H:%M')} until {extended.strftime('%H:%M')} if approved. Please review the request "
        "in Leave > Approval Queue and approve or reject the additional check-in permission."
    )
    try:
        _permission_notify(manager_id, "WFH Late Check-In Approval Required", message, request_id)
    except Exception as exc:
        # Do not leave a pending request the manager was never told about.
        logger.exception("Unable to notify reporting manager about WFH late check-in request %s", request_id)
        permission_requests_collection.delete_one({"_id": result.inserted_id, "status": "pending"})
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Your late check-in request could not be sent to your reporting manager. Please try again.",
        ) from exc
    _audit(user, "WFH_LATE_CHECK_IN_REQUESTED", request_id, {"permission_date": attendance_date, "reporting_manager_id": manager_id})


def _assert_wfh_late_check_in_permitted(
    user: dict[str, Any],
    now_local: datetime,
    earliest: datetime,
    latest_normal: datetime,
    extended: datetime,
) -> None:
    request = _wfh_late_check_in_request(str(user["_id"]), now_local.date().isoformat())
    request_status = request.get("status") if request else None
    if request_status == "approved":
        # Honour the deadline the manager approved for this employee and date.
        approved_until = datetime.combine(now_local.date(), time.fromisoformat(str(request["end_time"])), tzinfo=now_local.tzinfo)
        if now_local <= approved_until:
            return
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"Your approved late WFH check-in permission for today expired at {request['end_time']}.")
    if request_status == "pending":
        stage = str(request.get("approval_stage") or "reporting_manager")
        stage_label = {"reporting_manager": "Reporting Manager", "line_manager": "Line Manager", "hod": "HOD", "hr_admin": "HR Admin"}.get(stage, "final approver")
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"Your late WFH check-in request for today is awaiting {stage_label} approval. Check-in will be available after final approval, until {request.get('end_time')}.")
    if request:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your reporting manager rejected late WFH check-in permission for today. Check-in is not available outside the normal WFH check-in window.")
    if now_local > extended:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"The WFH check-in window closed at {latest_normal.strftime('%H:%M')}, and the late check-in permission period ended at {extended.strftime('%H:%M')}. Please contact HR Admin.")
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Late WFH check-in permission is required. Open the permission form, submit your requested end time, and wait for final approval before checking in.")


def _wfh_allocation_allows_date(user: dict[str, Any], target_day: date) -> tuple[bool, str]:
    """Check the employee's saved WFH allocation rule for a specific date."""
    user_id = str(user.get("_id") or "")
    employee_details = db["employee_details"].find_one({"user_id": user_id}) or {}
    if employee_details.get("working_category") == "Work From Office":
        return False, "WFH is not available for Work From Office employees."
    start_value, end_value = user.get("wfh_permitted_from"), user.get("wfh_permitted_to")
    if not start_value or not end_value:
        return False, "WFH permission dates have not been configured."
    if target_day < date.fromisoformat(str(start_value)[:10]) or target_day > date.fromisoformat(str(end_value)[:10]):
        return False, "The selected date is outside your permitted WFH date range."
    weekdays = {str(value).strip().lower() for value in (user.get("wfh_permitted_weekdays") or list(WEEKDAY_NAMES))}
    if target_day.strftime("%A").lower() not in weekdays:
        return False, f"WFH is not permitted on {target_day.strftime('%A')}."
    if target_day.weekday() in company_weekly_off_weekdays():
        return False, "WFH is not available on a company weekly off."
    date_leaves = _approved_leaves_for_date(target_day.isoformat(), user_id)
    if any(str(item.get("day_part") or "full_day") == "full_day" for item in date_leaves):
        return False, "WFH is not available on an approved full-day leave."
    try:
        from app.leave import _holiday_names
        if _holiday_names(user, target_day, target_day).get(target_day):
            return False, "WFH is not available on a company holiday."
    except Exception:
        logger.exception("Unable to validate holiday for WFH allocation date %s", target_day)
    working_category = employee_details.get("working_category") or (
        "Work From Home" if user.get("is_wfh_enabled") is True or user.get("wfh_permitted_from") else "Work From Office"
    )
    # Count-based allocation and employee-selected dates are Hybrid-only.
    # Existing Work From Home employees retain their permitted-weekday behavior.
    if working_category != "Hybrid":
        return True, ""
    mode = str(user.get("wfh_allocation_mode") or "count")
    if mode == "employee_preference":
        selected = wfh_date_preferences_collection.find_one({
            "user_id": user_id, "preference_date": target_day.isoformat(), "status": "approved",
        })
        return (True, "") if selected else (False, "Select and submit this date as your WFH preference before checking in.")
    unit = str(user.get("wfh_allocation_unit") or "day")
    period = user.get("wfh_allocation_period") or ("week" if unit == "day" else "month" if unit == "week" else "year" if unit == "month" else None)
    count = max(1, int(user.get("wfh_allocation_count") or 1))
    weeks = {int(value) for value in (user.get("wfh_allocation_weeks") or [1, 2, 3, 4, 5])}
    months = {int(value) for value in (user.get("wfh_allocation_months") or list(range(1, 13)))}
    years = {int(value) for value in (user.get("wfh_allocation_years") or [])}
    week_of_month = (target_day.day - 1) // 7 + 1
    if (period == "week" or unit == "week") and week_of_month not in weeks:
        return False, f"WFH is not allocated for week {week_of_month} of this month."
    if (period == "month" or unit == "month") and target_day.month not in months:
        return False, "WFH is not allocated for this month."
    if (period == "year" or unit == "year") and years and target_day.year not in years:
        return False, "WFH is not allocated for this year."

    if unit == "year":
        bucket_start = date(target_day.year, 1, 1)
        bucket_end = date(target_day.year, 12, 31)
    elif period == "week":
        bucket_start = target_day - timedelta(days=target_day.weekday())
        bucket_end = bucket_start + timedelta(days=6)
    elif period == "month":
        bucket_start = target_day.replace(day=1)
        bucket_end = date(target_day.year, target_day.month, calendar.monthrange(target_day.year, target_day.month)[1])
    else:
        bucket_start = date(target_day.year, 1, 1)
        bucket_end = date(target_day.year, 12, 31)
    used_rows = list(attendance_collection.find({
        "user_id": user_id,
        "attendance_date": {"$gte": bucket_start.isoformat(), "$lte": bucket_end.isoformat()},
        "attendance_source": {"$in": ["WFH_FACE_GPS", "WFH_AUTO_ABSENT"]},
    }, {"attendance_date": 1}))
    used_dates = {str(row.get("attendance_date")) for row in used_rows}
    used_dates.discard(target_day.isoformat())
    if unit == "day":
        used = len(used_dates)
        current_period_already_used = False
    elif unit == "week":
        period_keys = {
            date.fromisoformat(value).isocalendar().week if period == "year"
            else (date.fromisoformat(value).day - 1) // 7 + 1
            for value in used_dates
        }
        current_period_key = target_day.isocalendar().week if period == "year" else week_of_month
        used = len(period_keys)
        current_period_already_used = current_period_key in period_keys
    elif unit == "month":
        period_keys = {date.fromisoformat(value).month for value in used_dates}
        used = len(period_keys)
        current_period_already_used = target_day.month in period_keys
    else:
        period_keys = {date.fromisoformat(value).year for value in used_dates}
        used = len(period_keys)
        current_period_already_used = target_day.year in period_keys
    if used >= count and not current_period_already_used:
        label = {"day": "days", "week": "weeks", "month": "months", "year": "years"}[unit]
        return False, f"Your WFH allocation of {count} {label} per {period or 'permitted period'} has already been used."
    return True, ""


@router.get("/wfh/preference-date")
def get_wfh_preference_dates(
    authorization: str | None = Header(default=None),
):
    """Return the authenticated employee's selected WFH preference dates."""
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization)
    user_id = str(user["_id"])
    details = db["employee_details"].find_one({"user_id": user_id}) or {}
    if details.get("working_category") != "Hybrid":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Preference-date selection is available only to Hybrid employees.")
    if str(user.get("wfh_allocation_mode") or "") != "employee_preference":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your WFH allocation does not use employee preference dates.")
    today_iso = company_today().isoformat()
    dates = [
        row.get("preference_date")
        for row in wfh_date_preferences_collection.find(
            {"user_id": user_id, "preference_date": {"$gte": today_iso}, "status": "approved"},
            {"_id": 0, "preference_date": 1},
        ).sort("preference_date", 1).limit(100)
        if row.get("preference_date")
    ]
    return {"items": dates, "preference_dates": dates}


@router.post("/wfh/preference-date")
def submit_wfh_preference_date(
    payload: WfhPreferenceDatePayload,
    authorization: str | None = Header(default=None),
):
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization)
    user_id = str(user["_id"])
    details = db["employee_details"].find_one({"user_id": user_id}) or {}
    if details.get("working_category") != "Hybrid":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Preference-date selection is available only to Hybrid employees.")
    if str(user.get("wfh_allocation_mode") or "") != "employee_preference":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your WFH allocation does not use employee preference dates.")
    if payload.preference_date < company_today():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose today or a future date for your WFH preference.")
    allowed, reason = _wfh_allocation_allows_date(user, payload.preference_date)
    if not allowed and "Select and submit this date" not in reason:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, reason)
    now = datetime.now(timezone.utc)
    wfh_date_preferences_collection.update_one(
        {"user_id": user_id, "preference_date": payload.preference_date.isoformat()},
        {"$set": {"status": "approved", "source": "employee_preference", "updated_at": now},
         "$setOnInsert": {"user_id": user_id, "preference_date": payload.preference_date.isoformat(), "created_at": now}},
        upsert=True,
    )
    return {"preference_date": payload.preference_date.isoformat(), "status": "selected"}


def _is_wfh_resume_session(record: dict[str, Any] | None) -> bool:
    """Return True when a WFH employee is resuming an unfinished day after a break.

    Support both the current per-session schema and older WFH rows that only
    stored the top-level Check-Out plus the Break state. A late first-check-in
    approval applies to starting the workday, never to resuming an already
    verified workday.
    """
    if not record or record.get("attendance_source") != "WFH_FACE_GPS":
        return False
    if record.get("wfh_day_completed") is True:
        return False
    sessions = record.get("wfh_sessions") or []
    if sessions:
        last_session = sessions[-1] or {}
        return bool(last_session.get("check_out_at") or last_session.get("check_out_time"))
    state = str(record.get("wfh_attendance_state") or "").strip().casefold()
    return bool(record.get("check_out_time") or record.get("check_out_at") or state == "break")


def _assert_wfh_action_allowed(
    user: dict[str, Any],
    purpose: str,
    at_local: datetime | None = None,
) -> None:
    """Raise unless the employee may check in/out now.

    ``at_local`` evaluates the check-in window at another moment of today: a
    manual check-in is judged at the employee's first failed verification
    attempt, not at the later moment the request is submitted.
    """
    user_id = str(user["_id"])
    today = company_today()
    permitted_from = user.get("wfh_permitted_from")
    permitted_to = user.get("wfh_permitted_to")
    if not permitted_from or not permitted_to:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "WFH permission dates have not been configured. Please contact HR Admin.")
    if permitted_from and today < date.fromisoformat(str(permitted_from)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"WFH permission starts on {permitted_from}.")
    if permitted_to and today > date.fromisoformat(str(permitted_to)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"WFH permission ended on {permitted_to}.")
    details = db["employee_details"].find_one({"user_id": user_id}) or {}
    working_category = str(
        details.get("working_category")
        or ("Work From Home" if user.get("is_wfh_enabled") is True or user.get("wfh_permitted_from") else "Work From Office")
    )
    if working_category == "Work From Office":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "WFH attendance is not available for Work From Office employees.")
    weekday = today.strftime("%A").lower()
    allowed_weekdays = {
        str(value).strip().lower()
        for value in (user.get("wfh_permitted_weekdays") or list(WEEKDAY_NAMES))
    }
    if weekday not in allowed_weekdays:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"WFH is not permitted on {today.strftime('%A')}.")
    if purpose == "check_in":
        allocation_ok, allocation_reason = _wfh_allocation_allows_date(user, today)
        if not allocation_ok:
            raise HTTPException(status.HTTP_403_FORBIDDEN, allocation_reason)
    schedule = _wfh_effective_schedule(user, today)
    start_time = schedule.get("scheduled_start")
    end_time = schedule.get("scheduled_end")
    if not start_time or not end_time:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "WFH start and end times have not been configured. Please contact HR Admin.")
    late_check_in = False
    now_local = at_local or company_now()
    prior_wfh_record = _today_wfh_attendance(user_id) if purpose == "check_in" else None
    is_resume_session = _is_wfh_resume_session(prior_wfh_record) if purpose == "check_in" else False
    if purpose == "check_in":
        earliest, latest_normal, extended = _wfh_check_in_deadlines(user, now_local)
        applicable_end = schedule.get("applicable_end")
        end_dt = datetime.combine(today, time.fromisoformat(str(applicable_end)), tzinfo=now_local.tzinfo)
        if end_dt <= earliest or now_local >= end_dt:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Your approved permission or leave leaves no WFH working time today.")
        if now_local < earliest and not is_resume_session:
            regular_early_start = datetime.combine(today, time.fromisoformat(str(start_time)), tzinfo=now_local.tzinfo) - timedelta(minutes=15)
            if earliest > regular_early_start:
                raise HTTPException(status.HTTP_403_FORBIDDEN, f"WFH check-in will be available after your approved permission or first-half leave ends at {earliest.strftime('%H:%M')}.")
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"WFH check-in opens 15 minutes before your scheduled start time ({start_time}).")
        late_check_in = now_local > latest_normal and not is_resume_session
    attendance = _today_wfh_attendance(user_id)
    if purpose == "check_in":
        approved_leaves = _approved_leaves_for_date(company_today().isoformat(), user_id)
        if any(str(leave.get("day_part") or "full_day") == "full_day" for leave in approved_leaves):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "You are on approved full-day leave and cannot mark WFH attendance.",
            )
        has_partial_leave = any(
            str(leave.get("day_part") or "full_day") in {"first_half", "second_half"}
            for leave in approved_leaves
        )
        attendance_status = str((attendance or {}).get("status") or "").strip().casefold()
        leave_attendance_can_be_extended = bool(
            attendance
            and attendance_status == "leave"
            and has_partial_leave
            and str(attendance.get("leave_day_part") or "") in {"first_half", "second_half"}
        )
        placeholder_can_be_promoted = attendance_status in {"not marked", "not_marked"}
        if attendance and attendance.get("attendance_source") == "WFH_FACE_GPS":
            sessions = attendance.get("wfh_sessions") or []
            if attendance.get("wfh_day_completed"):
                raise HTTPException(status.HTTP_409_CONFLICT, "Your WFH workday is already completed.")
            if sessions and sessions[-1].get("check_out_at") is None:
                raise HTTPException(status.HTTP_409_CONFLICT, "You are already in an active working session.")
            if (
                attendance.get("check_in_time")
                and attendance.get("wfh_attendance_state") != "Break"
                and attendance.get("check_out_at") is None
                and attendance.get("check_out_time") is None
            ):
                raise HTTPException(status.HTTP_409_CONFLICT, "You are already checked in for WFH today.")
        elif attendance and not (leave_attendance_can_be_extended or placeholder_can_be_promoted):
            raise HTTPException(status.HTTP_409_CONFLICT, "Attendance has already been marked for today. Please contact HR Admin.")
        if late_check_in:
            _assert_wfh_late_check_in_permitted(user, now_local, earliest, latest_normal, extended)
    elif purpose == "check_out":
        if (
            not attendance
            or attendance.get("attendance_source") != "WFH_FACE_GPS"
            or not attendance.get("check_in_time")
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "A valid WFH Check-In is required before Check-Out.",
            )
        sessions = attendance.get("wfh_sessions") or []
        if attendance.get("wfh_day_completed") or (not sessions and attendance.get("check_out_time")):
            raise HTTPException(status.HTTP_409_CONFLICT, "Your WFH workday is already completed.")
        if sessions and sessions[-1].get("check_out_at") is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "There is no active WFH working session to check out.")


def _face_is_registered(user_id: str) -> bool:
    return (
        wfh_face_templates_collection.find_one(
            {"user_id": user_id},
            {"_id": 1},
        )
        is not None
    )


class WfhEmailFallbackRequest(BaseModel):
    purpose: Literal["register", "check_in", "check_out"]


class WfhEmailFallbackRedeem(BaseModel):
    token: str = Field(min_length=32, max_length=200)


@router.post("/wfh/email-fallback/request")
def request_wfh_email_fallback(
    payload: WfhEmailFallbackRequest,
    authorization: str | None = Header(default=None),
    origin: str | None = Header(default=None),
):
    token_value = _bearer_token(authorization)
    if token_value and wfh_email_sessions_collection.find_one({"token_hash": hashlib.sha256(token_value.encode("utf-8")).hexdigest()}):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Request a new fallback link from your signed-in HRMS session.")
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization, payload.purpose)
    user_id = str(user["_id"])
    if payload.purpose == "register" and _face_is_registered(user_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Your face is already registered. Contact HR Admin if it must be reset.")
    if payload.purpose != "register":
        _ensure_wfh_attendance_enabled()
        _assert_wfh_action_allowed(user, payload.purpose)
        if not _face_is_registered(user_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "Register your face before requesting attendance verification.")

    email = str(user.get("work_email", "")).strip()
    if not email or "@" not in email:
        raise HTTPException(status.HTTP_409_CONFLICT, "Your registered work email is missing. Contact HR Admin.")
    now = datetime.now(timezone.utc)
    existing_link = wfh_email_tokens_collection.find_one({
        "user_id": user_id,
        "purpose": payload.purpose,
        "source": {"$ne": "qr"},
        "expires_at": {"$gt": now},
        "used_at": None,
    })
    if existing_link:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "A WFH verification link is already active. Check your work email or wait for it to expire before requesting another.")
    raw_token = secrets.token_urlsafe(40)
    expires_at = now + timedelta(minutes=15)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    wfh_email_tokens_collection.insert_one({
        "token_hash": token_hash,
        "user_id": user_id,
        "purpose": payload.purpose,
        "source": "email",
        "created_at": now,
        "expires_at": expires_at,
        "used_at": None,
    })
    frontend_url = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
    request_origin = (origin or "").strip().rstrip("/")
    # If production has an old localhost FRONTEND_URL configured, prefer the
    # browser's origin so emailed links open the same reachable HRMS frontend.
    configured_host = urlsplit(frontend_url).hostname if frontend_url else None
    origin_parts = urlsplit(request_origin) if request_origin else None
    origin_is_valid = bool(
        origin_parts
        and origin_parts.scheme in {"http", "https"}
        and origin_parts.netloc
        and not origin_parts.username
        and not origin_parts.password
    )
    origin_is_local = origin_parts.hostname in {"localhost", "127.0.0.1"} if origin_is_valid else True
    if (not frontend_url or configured_host in {"localhost", "127.0.0.1"}) and origin_is_valid:
        if configured_host not in {"localhost", "127.0.0.1"} or not origin_is_local:
            frontend_url = request_origin
    if not frontend_url:
        frontend_url = "http://localhost:5173"
    link = f"{frontend_url}/wfh-email-verification?token={quote(raw_token)}"
    try:
        _send_wfh_verification_email(email, str(user.get("name", "Employee")), link, payload.purpose)
    except Exception as exc:
        wfh_email_tokens_collection.delete_one({"token_hash": token_hash})
        logger.exception("Unable to send WFH verification email")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Unable to send the WFH verification email. Check the SMTP configuration and try again.") from exc
    local_part, domain = email.split("@", 1)
    masked_local = (local_part[:1] + "***") if len(local_part) > 1 else "***"
    return {"sent": True, "masked_email": f"{masked_local}@{domain}", "expires_in_minutes": 15, "purpose": payload.purpose}


@router.post("/wfh/qr-fallback/request")
def request_wfh_qr_fallback(
    payload: WfhEmailFallbackRequest,
    authorization: str | None = Header(default=None),
):
    """Create a short-lived, one-time QR session without sending an email."""
    token_value = _bearer_token(authorization)
    if token_value and wfh_email_sessions_collection.find_one({
        "token_hash": hashlib.sha256(token_value.encode("utf-8")).hexdigest()
    }):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "QR verification can only be created from your signed-in HRMS session.",
        )

    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization, payload.purpose)
    user_id = str(user["_id"])
    if payload.purpose == "register" and _face_is_registered(user_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Your face is already registered. Contact HR Admin if it must be reset.")
    if payload.purpose != "register":
        _ensure_wfh_attendance_enabled()
        _assert_wfh_action_allowed(user, payload.purpose)
        if not _face_is_registered(user_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "Register your face before requesting attendance verification.")

    now = datetime.now(timezone.utc)
    # Invalidate any previous unredeemed QR for this same action so the
    # employee can regenerate a code after closing or losing the first one.
    wfh_email_tokens_collection.update_many(
        {
            "user_id": user_id,
            "purpose": payload.purpose,
            "source": "qr",
            "expires_at": {"$gt": now},
            "used_at": None,
        },
        {"$set": {"used_at": now, "invalidated_at": now}},
    )

    raw_token = secrets.token_urlsafe(40)
    expires_at = now + timedelta(minutes=5)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    wfh_email_tokens_collection.insert_one({
        "token_hash": token_hash,
        "user_id": user_id,
        "purpose": payload.purpose,
        "source": "qr",
        "created_at": now,
        "expires_at": expires_at,
        "used_at": None,
    })
    return {
        "token": raw_token,
        "purpose": payload.purpose,
        "expires_in_minutes": 5,
    }


@router.post("/wfh/email-fallback/redeem")
def redeem_wfh_email_fallback(payload: WfhEmailFallbackRedeem):
    token_hash = hashlib.sha256(payload.token.encode("utf-8")).hexdigest()
    now = datetime.now(timezone.utc)
    record = wfh_email_tokens_collection.find_one_and_update(
        {"token_hash": token_hash, "expires_at": {"$gt": now}, "used_at": None},
        {"$set": {"used_at": now}},
        return_document=ReturnDocument.BEFORE,
    )
    if not record:
        raise HTTPException(status.HTTP_410_GONE, "This WFH email link is invalid, expired or already used. Request a new link from HRMS.")
    user_id = record.get("user_id")
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid employee verification link.")
    user = users_collection.find_one({"_id": ObjectId(user_id), "is_active": True})
    if not user or user.get("is_wfh_enabled") is not True:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "WFH access is not enabled for this employee.")
    scoped_token = secrets.token_urlsafe(40)
    scoped_expires_at = now + timedelta(minutes=15)
    wfh_email_sessions_collection.insert_one({
        "token_hash": hashlib.sha256(scoped_token.encode("utf-8")).hexdigest(),
        "user_id": user_id,
        "purpose": record.get("purpose"),
        "source": record.get("source", "email"),
        "created_at": now,
        "expires_at": scoped_expires_at,
        "consumed": False,
    })
    return {"access_token": scoped_token, "purpose": record.get("purpose"), "source": record.get("source", "email"), "expires_in_minutes": 15}


@router.get("/wfh/me")
def get_my_wfh_settings(
    authorization: str | None = Header(default=None),
    purpose: Literal["check_in", "check_out"] | None = Query(default=None),
    response: Response = None,
):
    # server_time_ms must never come from a cached copy of this response.
    if response is not None:
        response.headers["Cache-Control"] = "no-store"
    # Authentication and role are still enforced. Only the employee-level
    # enablement flag is relaxed so the page can show an explicit "not enabled"
    # state instead of a generic error. No WFH details are exposed in that case.
    user = _require_wfh_employee(authorization, require_wfh_enabled=False)
    employee_details_for_category = db["employee_details"].find_one({"user_id": str(user["_id"])}) or {}
    working_category = employee_details_for_category.get("working_category") or ("Work From Home" if user.get("is_wfh_enabled") is True else "Work From Office")
    if user.get("is_wfh_enabled") is not True or working_category == "Work From Office":
        return {
            "is_wfh_enabled": False,
            "working_category": working_category,
            "wfh_company_enabled": bool(WFH_ATTENDANCE_ENABLED),
            "server_time_ms": unix_time() * 1000,
        }
    if purpose is not None:
        _assert_wfh_email_scope(authorization, purpose)
        _assert_wfh_action_allowed(user, purpose)
    else:
        _assert_wfh_email_scope(authorization)
    user_id = str(user["_id"])
    record = _today_wfh_attendance(user_id)
    face_record = wfh_face_templates_collection.find_one(
        {"user_id": user_id}, {"created_at": 1, "photo_encrypted": 1, "device_class": 1}
    )
    today_iso = company_today().isoformat()
    today_leaves = _approved_leaves_for_date(today_iso, user_id)
    today_schedule = _wfh_effective_schedule(user, company_today())
    start_permission = permission_requests_collection.find_one({
        "user_id": user_id,
        "permission_date": today_iso,
        "status": "approved",
        "start_time": {"$lte": str(today_schedule.get("scheduled_start") or "00:00")},
        "end_time": {"$gt": str(today_schedule.get("scheduled_start") or "00:00")},
        "request_type": {"$exists": False},
    })
    effective_check_in_from = None
    if today_schedule.get("scheduled_start") and today_schedule.get("scheduled_end"):
        try:
            effective_check_in_from = _wfh_check_in_deadlines(user, company_now())[0].strftime("%H:%M")
        except (ValueError, TypeError, KeyError):
            effective_check_in_from = None
    leave_summary = []
    for leave_item in today_leaves:
        part = leave_item.get("day_part", "full_day")
        leave_summary.append({
            "id": str(leave_item.get("_id") or ""),
            "day_part": part,
            "day_part_label": {"first_half": "First Half", "second_half": "Second Half", "full_day": "Full Day"}.get(part, str(part).replace("_", " ").title()),
            "leave_type": _get_leave_type_code(leave_item) or leave_item.get("leave_type", "Approved leave"),
            "status": "approved",
            "from_date": str(leave_item.get("from_date") or today_iso)[:10],
            "to_date": str(leave_item.get("to_date") or today_iso)[:10],
            "reason": leave_item.get("reason") or leave_item.get("remarks") or "",
            "start_time": leave_item.get("start_time"),
            "end_time": leave_item.get("end_time"),
            "duration_minutes": leave_item.get("duration_minutes"),
        })
    today_permission_records = list(permission_requests_collection.find({
        "user_id": user_id, "permission_date": today_iso,
        "request_type": {"$exists": False},
    }).sort("created_at", 1))
    permission_summary = [{
        "id": str(item.get("_id") or ""),
        "start_time": item.get("start_time"),
        "end_time": item.get("end_time"),
        "duration_minutes": schedule_duration(item.get("start_time"), item.get("end_time")),
        "duration_text": item.get("duration_text") or format_hours_minutes(schedule_duration(item.get("start_time"), item.get("end_time"))),
        "reason": item.get("reason") or "",
        "status": str(item.get("status") or "pending").lower(),
    } for item in today_permission_records]
    # Resolve the actual calendar status for the WFH Permission "Today" card.
    # Keep this read-only: it must never create or modify attendance/payroll data.
    from app.leave import _holiday_names
    holiday_name = _holiday_names(user, company_today(), company_today()).get(company_today())
    holiday_detail = None
    if holiday_name:
        holiday_day_start = datetime.combine(company_today(), time.min, tzinfo=timezone.utc)
        holiday_day_end = holiday_day_start + timedelta(days=1)
        holiday_detail = holidays_collection.find_one(
            {"holiday_date": {"$gte": holiday_day_start, "$lt": holiday_day_end},
             "holiday_name": holiday_name},
            {"holiday_name": 1, "holiday_type": 1, "type": 1, "holiday_date": 1},
        ) or {}
    today_record = attendance_collection.find_one(
        {"user_id": user_id, "attendance_date": today_iso},
        {"status": 1, "attendance_source": 1, "remarks": 1},
    ) or {}
    configured_wfh_days = {
        str(value).strip().lower()
        for value in (user.get("wfh_permitted_weekdays") or list(WEEKDAY_NAMES))
        if str(value).strip().lower() in WEEKDAY_NAMES
    }
    today_weekday = company_today().strftime("%A").lower()
    schedule_today = _schedule_fields_for_date(user_id, company_today())
    today_leave = leave_summary[0] if leave_summary else None
    record_status = str(today_record.get("status") or "").strip()
    if holiday_name:
        today_status = "Holiday"
        today_reason = holiday_name
    elif today_leave:
        today_status = "Leave"
        today_reason = f'{today_leave.get("leave_type", "Leave")} · {today_leave.get("day_part", "full_day").replace("_", " ").title()}'
    elif record_status.casefold() == "weekly off" or company_today().weekday() in company_weekly_off_weekdays():
        today_status = "Weekly Off"
        today_reason = str(today_record.get("remarks") or "Weekly off according to the company schedule")
    elif today_weekday not in configured_wfh_days:
        today_status = "WFH Not Allowed"
        today_reason = "WFH permission is not configured for this weekday."
    elif user.get("wfh_permitted_from") and today_iso < str(user.get("wfh_permitted_from")):
        today_status = "WFH Not Allowed"
        today_reason = f'WFH permission starts on {user.get("wfh_permitted_from")}.'
    elif user.get("wfh_permitted_to") and today_iso > str(user.get("wfh_permitted_to")):
        today_status = "WFH Not Allowed"
        today_reason = f'WFH permission ended on {user.get("wfh_permitted_to")}.'
    else:
        today_status = "Working Day"
        today_reason = "WFH is permitted for this date."
    allocation_ok, allocation_reason = _wfh_allocation_allows_date(user, company_today())
    if today_status == "Working Day" and not allocation_ok:
        today_status = "WFH Not Allowed"
        today_reason = allocation_reason
    full_day_leave_today = any(
        str(item.get("day_part") or "full_day") == "full_day" for item in today_leaves
    )
    today_wfh_available = bool(
        not holiday_name
        and company_today().weekday() not in company_weekly_off_weekdays()
        and not full_day_leave_today
        and allocation_ok
        and today_schedule.get("duration_minutes", 0) > 0
        and today_weekday in configured_wfh_days
        and (today_status in {"Working Day", "Leave"})
    )
    today_wfh_block_reason = None if today_wfh_available else (
        allocation_reason if not allocation_ok else today_reason
    )
    wfh_day_summary = {
        "date": today_iso,
        "weekday": company_today().strftime("%A"),
        "status": today_status,
        "reason": today_reason,
        "holiday": ({
            "name": holiday_name,
            "type": holiday_detail.get("holiday_type") or holiday_detail.get("type") or "Company Holiday",
            "date": today_iso,
        } if holiday_name else None),
        "leave": today_leave,
        "permissions_today": permission_summary,
        "leaves_today": leave_summary,
        "wfh_permission": {
            "status": "adjusted" if today_schedule.get("adjustments") else "configured",
            "scheduled_start": today_schedule.get("scheduled_start"),
            "scheduled_end": today_schedule.get("scheduled_end"),
            "applicable_start": today_schedule.get("applicable_start"),
            "applicable_end": today_schedule.get("applicable_end"),
            "check_in_opens": today_schedule.get("check_in_opens"),
            "check_out_opens": today_schedule.get("check_out_opens"),
            "weekdays": [
                str(day).strip().lower()
                for day in (user.get("wfh_permitted_weekdays") or list(WEEKDAY_NAMES))
                if str(day).strip().lower() in WEEKDAY_NAMES
            ],
            "adjustments": today_schedule.get("adjustments", []),
            "time_adjustment": today_schedule.get("time_adjustment"),
            "check_in_allowed_today": today_wfh_available,
            "blocked_reason": today_wfh_block_reason,
        },
        "weekly_off": ({
            "status": record_status or "Weekly Off",
            "details": today_reason,
            "date": today_iso,
        } if today_status == "Weekly Off" else None),
        "wfh_allowed": today_wfh_available,
    }
    return {
        # Lets the browser align location timestamps with the server clock so a
        # wrong device clock cannot make a fresh GPS reading look outdated.
        "server_time_ms": unix_time() * 1000,
        "attendance_date": company_today().isoformat(),
        "organization_timezone": str(COMPANY_TZ),
        "is_wfh_enabled": user.get("is_wfh_enabled") is True,
        "gps_track_enabled": user.get("gps_track_enabled") is True,
        "wfh_gps_tracking_globally_enabled": _wfh_gps_tracking_globally_enabled(),
        "wfh_company_enabled": bool(WFH_ATTENDANCE_ENABLED),
        "wfh_permitted_from": user.get("wfh_permitted_from"),
        "wfh_permitted_to": user.get("wfh_permitted_to"),
        "wfh_permitted_start_time": today_schedule.get("scheduled_start"),
        "wfh_permitted_end_time": today_schedule.get("scheduled_end"),
        # The employee WFH page needs the same configured weekday schedule
        # that HR Admin saves; without this field it incorrectly falls back
        # to displaying every weekday as applicable.
        "wfh_permitted_weekdays": [
            str(day).strip().lower()
            for day in (user.get("wfh_permitted_weekdays") or list(WEEKDAY_NAMES))
            if str(day).strip().lower() in WEEKDAY_NAMES
        ],
        "working_category": working_category,
        "wfh_allocation_mode": user.get("wfh_allocation_mode", "count"),
        "wfh_allocation_count": int(user.get("wfh_allocation_count") or 1),
        "wfh_allocation_unit": user.get("wfh_allocation_unit", "day"),
        "wfh_allocation_period": user.get("wfh_allocation_period", "week"),
        "wfh_allocation_weeks": user.get("wfh_allocation_weeks") or [1, 2, 3, 4, 5],
        "wfh_allocation_months": user.get("wfh_allocation_months") or list(range(1, 13)),
        "wfh_allocation_years": user.get("wfh_allocation_years") or [],
        "wfh_preference_dates": [
            row.get("preference_date")
            for row in wfh_date_preferences_collection.find({
                "user_id": user_id, "status": "approved",
                "preference_date": {"$gte": today_iso},
            }).sort("preference_date", 1).limit(100)
        ],
        "home_location_configured": (
            user.get("home_latitude") is not None
            and user.get("home_longitude") is not None
        ),
        "location_registration_required": bool(user.get("wfh_location_registration_required", False)) or user.get("home_latitude") is None or user.get("home_longitude") is None,
        "home_location_accuracy_meters": user.get("home_location_accuracy_meters"),
        "home_location_updated_at": _utc_iso(user.get("home_location_updated_at")),
        "home_location_registered": (user.get("home_latitude") is not None and user.get("home_longitude") is not None and not bool(user.get("wfh_location_registration_required", False))),
        "home_location_registration_method": user.get("home_location_verification_method"),
        "allowed_radius": user.get("allowed_radius", 100),
        "approved_locations": [],
        "max_location_accuracy_meters": _configured_wfh_accuracy_limit(),
        "max_location_age_seconds": _configured_wfh_location_max_age_seconds(),
        # What the camera step asks for today: "blink" or "head_turn".
        "liveness_check": "blink" if _wfh_attendance_liveness_actions(user_id) == ["blink"] else "head_turn",
        "face_registered": face_record is not None,
        "face_registration_details": {
            "registered_at": _utc_iso(face_record.get("created_at")) if face_record else None,
            "photograph_available": bool(face_record and face_record.get("photo_encrypted")),
            # "phone" / "laptop", or None for registrations before 24 Dec 2026.
            "device_class": (face_record or {}).get("device_class"),
            # A second template for the other device type and its status.
            "devices": device_templates_summary(user_id) if face_record else [],
            # Device types where the page offers that second registration.
            "suggested_device_classes": (
                suggested_device_classes(user_id, (face_record or {}).get("device_class")) if face_record else []
            ),
        },
        "attendance": (
            _to_response(record, user)
            if record and record.get("attendance_source") == "WFH_FACE_GPS"
            else None
        ),
        "attendance_already_marked": bool(
            record is not None
            and not (
                (
                    str(record.get("status") or "").strip().casefold() in {"not marked", "not_marked"}
                    or (
                        str(record.get("status") or "").casefold() == "leave"
                        and str(record.get("leave_day_part") or "") in {"first_half", "second_half"}
                    )
                )
            )
        ),
        "approved_leaves_today": leave_summary,
        "wfh_day": wfh_day_summary,
        "approved_start_permission": ({
            "start_time": start_permission.get("start_time"),
            "end_time": start_permission.get("end_time"),
        } if start_permission else None),
        "effective_check_in_from": effective_check_in_from,
        "wfh_breaks": (record or {}).get("wfh_breaks", []),
        "late_check_in_permission": _wfh_late_check_in_status(user),
    }


def _late_permission_month_summary(user_id: str) -> dict[str, Any]:
    # Imported lazily because app.leave imports this module.
    from app.leave import wfh_late_permission_month_summary
    return wfh_late_permission_month_summary(user_id)


def _wfh_late_check_in_monthly_count(user_id: str, today: date) -> int:
    month_start = today.replace(day=1)
    next_month = date(today.year + (1 if today.month == 12 else 0), 1 if today.month == 12 else today.month + 1, 1)
    records = attendance_collection.find({
        "user_id": user_id,
        "attendance_date": {"$gte": month_start.isoformat(), "$lt": next_month.isoformat()},
        "attendance_source": "WFH_FACE_GPS",
        "check_in_time": {"$exists": True, "$nin": [None, ""]},
    })
    count = 0
    for record in records:
        day_value = str(record.get("attendance_date") or "")
        try:
            day_date = date.fromisoformat(day_value)
            schedule = _wfh_effective_schedule(users_collection.find_one({"_id": ObjectId(user_id)}), day_date)
            scheduled = str(schedule.get("scheduled_start") or "")
            actual = str(record.get("check_in_time") or "")[:5]
            if scheduled and actual and actual > scheduled:
                count += 1
        except (TypeError, ValueError):
            continue
    return count


@router.post("/wfh/late-check-in/preview")
async def preview_wfh_late_check_in(
    request: Request,
    authorization: str | None = Header(default=None),
):
    """Create a short-lived server-timestamped draft before the employee submits."""
    _ensure_wfh_attendance_enabled()
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization)
    now_local = company_now()
    existing_attendance = _today_wfh_attendance(str(user["_id"]))
    if existing_attendance:
        attendance_status = str(existing_attendance.get("status") or "").strip().casefold()
        approved_leaves = _approved_leaves_for_date(now_local.date().isoformat(), str(user["_id"]))
        has_partial_leave = any(str(item.get("day_part") or "full_day") in {"first_half", "second_half"} for item in approved_leaves)
        leave_attendance_can_be_extended = bool(
            attendance_status == "leave" and has_partial_leave
            and str(existing_attendance.get("leave_day_part") or "") in {"first_half", "second_half"}
        )
        placeholder_can_be_promoted = attendance_status in {"not marked", "not_marked"}
        already_wfh_checked_in = bool(
            existing_attendance.get("attendance_source") == "WFH_FACE_GPS"
            and existing_attendance.get("check_in_time")
        )
        if already_wfh_checked_in or not (placeholder_can_be_promoted or leave_attendance_can_be_extended):
            raise HTTPException(status.HTTP_409_CONFLICT, "WFH attendance is already marked for today.")
    schedule = _wfh_effective_schedule(user, now_local.date())
    scheduled_start_value = schedule.get("scheduled_start")
    if not scheduled_start_value:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your scheduled WFH start time is not configured for today.")
    scheduled_start = datetime.combine(
        now_local.date(), time.fromisoformat(str(scheduled_start_value)), tzinfo=now_local.tzinfo,
    )
    # Permission End Time = the minute the employee clicked Check-In + 1 hour,
    # so the form reads e.g. "clicked 12:34 -> ends 13:34" (exactly one hour).
    minimum_end = now_local.replace(second=0, microsecond=0) + timedelta(minutes=60)
    # A late request is an approval request, not an employee-granted extension.
    # Do not block the employee from submitting it merely because the normal
    # two-hour self-service window has elapsed; the configured approvers decide
    # whether the one-hour requested permission may be granted.
    maximum_end = minimum_end
    draft_id = secrets.token_urlsafe(32)
    attendance_date = now_local.date().isoformat()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
    wfh_late_check_in_drafts_collection.update_one(
        {"user_id": str(user["_id"]), "attendance_date": attendance_date},
        {"$set": {
            "draft_id_hash": hashlib.sha256(draft_id.encode()).hexdigest(),
            "user_id": str(user["_id"]), "attendance_date": attendance_date,
            "clicked_at": now_local.astimezone(timezone.utc),
            "scheduled_start_time": scheduled_start.strftime("%H:%M"),
            "expires_at": expires_at,
        }},
        upsert=True,
    )
    return {
        "draft_id": draft_id,
        "attendance_date": attendance_date,
        "permission_start_time": scheduled_start.strftime("%H:%M"),
        "check_in_clicked_time": now_local.strftime("%H:%M"),
        "scheduled_check_out_time": str(schedule.get("scheduled_end") or ""),
        "permission_end_time": minimum_end.strftime("%H:%M"),
        "minimum_end_time": minimum_end.strftime("%H:%M"),
        "maximum_end_time": minimum_end.strftime("%H:%M"),
        "permission_duration_minutes": 60,
        "monthly_late_check_in_count": _wfh_late_check_in_monthly_count(str(user["_id"]), now_local.date()),
        # Same count as the Permission page and the approval views.
        "late_permission_month_summary": _late_permission_month_summary(str(user["_id"])),
        "organization_timezone": ORG_TIMEZONE_NAME,
    }


@router.post("/wfh/late-check-in/request", status_code=status.HTTP_201_CREATED)
async def submit_wfh_late_check_in(
    request: Request,
    authorization: str | None = Header(default=None),
):
    _ensure_wfh_attendance_enabled()
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization)
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Invalid late check-in permission request.")
    # The browser intentionally submits only the opaque draft token. The
    # authoritative click timestamp and one-hour permission deadline are kept
    # server-side so stale/locale-formatted UI values cannot cause HTTP 422.
    draft_id = str(payload.get("draft_id") or "").strip()
    if not draft_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Late check-in draft is missing. Reopen the permission form and try again.")
    now_local = company_now()
    attendance_date = now_local.date().isoformat()
    draft = wfh_late_check_in_drafts_collection.find_one({
        "user_id": str(user["_id"]), "attendance_date": attendance_date,
        "draft_id_hash": hashlib.sha256(draft_id.encode()).hexdigest(),
        "expires_at": {"$gt": datetime.now(timezone.utc)},
    })
    if not draft:
        raise HTTPException(status.HTTP_410_GONE, "Your late check-in permission form expired. Reopen it and try again.")
    schedule = _wfh_effective_schedule(user, now_local.date())
    scheduled_value = str(schedule.get("scheduled_start") or "")
    if not scheduled_value:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Your scheduled WFH start time is not configured for today.")
    scheduled_start = datetime.combine(now_local.date(), time.fromisoformat(scheduled_value), tzinfo=now_local.tzinfo)
    clicked_at = draft["clicked_at"]
    # MongoDB returns naive UTC datetimes. astimezone() on a naive value treats
    # it as the server machine's local time, which shifted the click (and the
    # one-hour permission end) by the host UTC offset and made a genuine late
    # request fail with "must be later than the scheduled start time".
    if clicked_at.tzinfo is None:
        clicked_at = clicked_at.replace(tzinfo=timezone.utc)
    click_at = clicked_at.astimezone(now_local.tzinfo)
    minimum_end = click_at.replace(second=0, microsecond=0) + timedelta(minutes=60)
    # Approval workflow owns the decision for late requests beyond the normal
    # two-hour schedule window. Keep the requested duration fixed at one hour
    # from the employee's click time, but do not reject the request here.
    maximum_end = minimum_end
    # The draft's server-side click timestamp is authoritative. The browser may
    # submit a rounded HH:MM value that differs by a minute because of seconds,
    # rendering delay, or a stale form state; do not reject an otherwise valid
    # request on that client-side display value.
    requested_end = minimum_end
    if requested_end <= scheduled_start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Permission End Time must be later than the scheduled start time.")
    existing = _wfh_late_check_in_request(str(user["_id"]), attendance_date)
    if existing:
        raise HTTPException(status.HTTP_409_CONFLICT, f"A WFH late check-in request already exists with status {existing.get('status', 'pending')}.")
    earliest, latest_normal, _ = _wfh_check_in_deadlines(user, now_local)
    _submit_wfh_late_check_in_request(
        user, now_local, earliest, latest_normal, scheduled_start, requested_end, click_at,
    )
    wfh_late_check_in_drafts_collection.delete_one({"_id": draft["_id"]})
    created = _wfh_late_check_in_request(str(user["_id"]), attendance_date)
    return _wfh_late_check_in_status(user) | {"request_id": str(created["_id"]) if created else None}


@router.post("/wfh/break/start")
def start_wfh_break(
    authorization: str | None = Header(default=None),
):
    """Start a break for the authenticated employee's active WFH attendance."""
    _ensure_wfh_attendance_enabled()
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization)
    user_id = str(user["_id"])
    date_iso = company_today().isoformat()
    now_local = company_now()
    now_utc = datetime.now(timezone.utc)
    result = attendance_collection.update_one(
        {
            "user_id": user_id,
            "attendance_date": date_iso,
            "attendance_source": "WFH_FACE_GPS",
            "check_in_time": {"$ne": None},
            "check_out_time": None,
            "wfh_breaks": {"$not": {"$elemMatch": {"ended_at": None}}},
        },
        {
            "$push": {
                "wfh_breaks": {
                    "started_at": now_utc,
                    "ended_at": None,
                    "start_time": now_local.strftime("%H:%M:%S"),
                    "end_time": None,
                    "duration_minutes": None,
                }
            },
            "$set": {"updated_at": now_utc},
        },
    )
    if result.modified_count != 1:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "A checked-in WFH attendance is required, and no other break may be active.",
        )
    record = attendance_collection.find_one({"user_id": user_id, "attendance_date": date_iso})
    return {"attendance": _to_response(record, user), "wfh_breaks": record.get("wfh_breaks", [])}


@router.post("/wfh/break/end")
def end_wfh_break(
    authorization: str | None = Header(default=None),
):
    """End the employee's currently active WFH break."""
    _ensure_wfh_attendance_enabled()
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization)
    user_id = str(user["_id"])
    date_iso = company_today().isoformat()
    now_local = company_now()
    now_utc = datetime.now(timezone.utc)
    record = attendance_collection.find_one({
        "user_id": user_id,
        "attendance_date": date_iso,
        "attendance_source": "WFH_FACE_GPS",
        "check_out_time": None,
        "wfh_breaks": {"$elemMatch": {"ended_at": None}},
    })
    if not record:
        raise HTTPException(status.HTTP_409_CONFLICT, "There is no active WFH break to end.")
    active_break = next(
        (item for item in reversed(record.get("wfh_breaks", []))
         if isinstance(item, dict) and not item.get("ended_at")),
        None,
    )
    if not active_break or not isinstance(active_break.get("started_at"), datetime):
        raise HTTPException(status.HTTP_409_CONFLICT, "The active WFH break could not be validated.")
    started_at = active_break["started_at"]
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    duration_minutes = max(0, int((now_utc - started_at).total_seconds() // 60))
    result = attendance_collection.update_one(
        {
            "_id": record["_id"],
            "wfh_breaks": {"$elemMatch": {"ended_at": None, "started_at": active_break["started_at"]}},
        },
        {
            "$set": {
                "wfh_breaks.$[active].ended_at": now_utc,
                "wfh_breaks.$[active].end_time": now_local.strftime("%H:%M:%S"),
                "wfh_breaks.$[active].duration_minutes": duration_minutes,
                "updated_at": now_utc,
            }
        },
        array_filters=[{"active.ended_at": None, "active.started_at": active_break["started_at"]}],
    )
    if result.modified_count != 1:
        raise HTTPException(status.HTTP_409_CONFLICT, "The WFH break was already ended. Refresh and try again.")
    updated = attendance_collection.find_one({"_id": record["_id"]})
    return {"attendance": _to_response(updated, user), "wfh_breaks": updated.get("wfh_breaks", [])}


def generate_due_wfh_absences(now: datetime | None = None) -> dict[str, int]:
    """Create missing WFH Absent records once each permitted day's end time has passed.

    Existing attendance (including holidays, weekly offs, leave and manual entries)
    is authoritative. Finalized payroll periods are never changed.
    """
    now_value = now or company_now()
    # Treat naive test/maintenance timestamps as organization-local rather than
    # letting the host server timezone silently shift the WFH deadline.
    now_local = (
        now_value.replace(tzinfo=COMPANY_TZ)
        if now_value.tzinfo is None
        else now_value.astimezone(COMPANY_TZ)
    )
    today = now_local.date()
    created = skipped = 0
    employees = users_collection.find({
        "is_active": True,
        "is_wfh_enabled": True,
        "wfh_permitted_from": {"$ne": None},
        "wfh_permitted_to": {"$ne": None},
    })
    for employee in employees:
        user_id = str(employee.get("_id"))
        employee_id = str(employee.get("employee_id") or "")
        try:
            permitted_from = date.fromisoformat(str(employee.get("wfh_permitted_from"))[:10])
            permitted_to = date.fromisoformat(str(employee.get("wfh_permitted_to"))[:10])
        except (TypeError, ValueError):
            logger.warning("Skipping WFH auto-absence for employee %s: invalid permission dates", user_id)
            continue
        weekdays = employee.get("wfh_permitted_weekdays") or list(WEEKDAY_NAMES)
        valid_weekdays = {WEEKDAY_NAMES.index(day) for day in weekdays if day in WEEKDAY_NAMES}
        if not valid_weekdays:
            continue
        # Catch up dates missed while the backend was offline, but never write future dates.
        cursor = max(permitted_from, employee_joining_date(employee) or permitted_from)
        last = min(permitted_to, today)
        while cursor <= last:
            if cursor.weekday() not in valid_weekdays:
                cursor += timedelta(days=1)
                continue
            date_iso = cursor.isoformat()
            # A manager-approved late check-in permission is date-specific and
            # its approved end_time is the real deadline for automatic Absent.
            # Without an approved extension, retain the employee's configured
            # WFH end time as the fallback deadline.
            allocation_ok, _allocation_reason = _wfh_allocation_allows_date(employee, cursor)
            if not allocation_ok:
                cursor += timedelta(days=1)
                continue
            date_schedule = _wfh_effective_schedule(employee, cursor)
            effective_end_clock = date_schedule.get("applicable_end")
            if not effective_end_clock or int(date_schedule.get("duration_minutes") or 0) <= 0:
                cursor += timedelta(days=1)
                continue
            late_permission = _wfh_late_check_in_request(user_id, date_iso)
            absence_end_clock = time.fromisoformat(str(effective_end_clock))
            if late_permission and str(late_permission.get("status") or "").lower() == "approved":
                approved_end = late_permission.get("end_time")
                if approved_end:
                    try:
                        absence_end_clock = time.fromisoformat(str(approved_end))
                    except (TypeError, ValueError):
                        logger.warning("Skipping invalid approved late WFH check-in end time for %s on %s", user_id, date_iso)
                        cursor += timedelta(days=1)
                        continue
            deadline = datetime.combine(cursor, absence_end_clock, tzinfo=COMPANY_TZ)
            if now_local < deadline:
                cursor += timedelta(days=1)
                continue
            period = cursor.strftime("%Y-%m")
            payroll = db["monthly_payroll_records"].find_one(
                {"employee_id": employee_id, "period": period}, {"status": 1}
            ) if employee_id else None
            if str((payroll or {}).get("status") or "").strip().lower() in {"approved", "processed", "paid"}:
                skipped += 1
                cursor += timedelta(days=1)
                continue
            # Scheduled WFH days do not supersede company weekly-offs or approved leave.
            date_leaves = _approved_leaves_for_date(date_iso, user_id)
            if cursor.weekday() in company_weekly_off_weekdays() or any(
                str(item.get("day_part") or "full_day") == "full_day" for item in date_leaves
            ):
                skipped += 1
                cursor += timedelta(days=1)
                continue
            try:
                from app.leave import _holiday_names
                if _holiday_names(employee, cursor, cursor).get(cursor):
                    skipped += 1
                    cursor += timedelta(days=1)
                    continue
            except Exception:
                logger.exception("Unable to verify holiday before WFH absence for %s on %s", user_id, date_iso)
            key = {"user_id": user_id, "attendance_date": date_iso}
            # A date may already have a placeholder attendance row (Not Marked).
            # Promote only that placeholder to WFH_AUTO_ABSENT; never overwrite a
            # real Present/Leave/Holiday/Weekly Off/manual attendance decision.
            absent_fields = {
                "status": "Absent",
                "attendance_type": "WFH",
                "attendance_source": "WFH_AUTO_ABSENT",
                "wfh_auto_absent": True,
                "wfh_scheduled_end_time": absence_end_clock.strftime("%H:%M"),
                "wfh_schedule_for_date": date_schedule,
                "remarks": (
                    "If you are going to the office on this day, please wait for your office attendance upload."
                    if (db["employee_details"].find_one({"user_id": user_id}) or {}).get("working_category") == "Hybrid"
                    else None
                ),
                "wfh_hybrid_office_message": (
                    "If you are going to the office on this day, please wait for your office attendance upload."
                    if (db["employee_details"].find_one({"user_id": user_id}) or {}).get("working_category") == "Hybrid"
                    else None
                ),
                "marked_by": "system",
                "updated_at": now_local.astimezone(timezone.utc),
            }
            try:
                promoted = attendance_collection.update_one(
                    {**key, "status": {"$in": ["Not Marked", "not marked", "not_marked"]}},
                    {"$set": absent_fields},
                    upsert=False,
                )
                if promoted.modified_count:
                    created += 1
                else:
                    result = attendance_collection.update_one(
                        key,
                        {"$setOnInsert": {
                            "user_id": user_id,
                            "employee_id": employee_id,
                            "attendance_date": date_iso,
                            **absent_fields,
                            "check_in_time": None,
                            "check_out_time": None,
                            "created_at": now_local.astimezone(timezone.utc),
                        }},
                        upsert=True,
                    )
                    if result.upserted_id:
                        created += 1
            except DuplicateKeyError:
                skipped += 1
            cursor += timedelta(days=1)
    return {"created": created, "skipped": skipped}


def mark_attendance_issues(now: datetime | None = None) -> dict[str, int]:
    """Persist 'Attendance Issue' once the scheduled work end time has passed with a Check-In but no Check-Out.

    Only Present records are converted. Leave/holiday/weekly-off/half-day/manual
    Absent records and finalized payroll months are never changed. The original
    status is kept so the issue can be cleared again.
    """
    now_local = (now or company_now()).astimezone(COMPANY_TZ)
    today_iso = now_local.date().isoformat()
    marked = skipped = 0
    candidates = attendance_collection.find({
        "status": "Present",
        # Today is included: a shift whose scheduled end time has passed is evaluated below.
        "attendance_date": {"$lte": today_iso},
        "check_in_time": {"$nin": [None, ""]},
        "$or": [{"check_out_time": None}, {"check_out_time": ""}],
    })
    payroll_cache: dict[tuple[str, str], bool] = {}
    for record in candidates:
        scheduled_start = record.get("scheduled_work_start_time")
        scheduled_end = record.get("scheduled_work_end_time")
        if not scheduled_end:
            scheduled_start, scheduled_end = _record_schedule_times(record)
        if not missing_checkout_issue(
            status=record.get("status"),
            check_in=record.get("check_in_time"),
            check_out=record.get("check_out_time"),
            attendance_date=record.get("attendance_date"),
            now=now_local,
            scheduled_start=scheduled_start,
            scheduled_end=scheduled_end,
        ):
            continue
        # ESSL days may have a later raw punch that the daily row has not absorbed yet.
        if record.get("attendance_source") == "ESSL" and record.get("last_punch"):
            continue
        employee_id = str(record.get("employee_id") or "")
        period = str(record.get("attendance_date"))[:7]
        locked = payroll_cache.get((employee_id, period))
        if locked is None:
            payroll = db["monthly_payroll_records"].find_one(
                {"employee_id": employee_id, "period": period}, {"status": 1}
            ) if employee_id else None
            locked = str((payroll or {}).get("status") or "").strip().lower() in {
                "approved", "finalized", "finalised", "processed", "paid", "complete", "completed",
            }
            payroll_cache[(employee_id, period)] = locked
        if locked:
            skipped += 1
            continue
        result = attendance_collection.update_one(
            {"_id": record["_id"], "status": "Present", "check_out_time": record.get("check_out_time")},
            {"$set": {
                "status": ATTENDANCE_ISSUE_STATUS,
                "attendance_issue": True,
                "attendance_issue_original_status": "Present",
                "attendance_issue_reason": "Missing check-out time",
                "attendance_issue_marked_at": now_local.astimezone(timezone.utc),
                "updated_at": now_local.astimezone(timezone.utc),
            }},
        )
        marked += int(result.modified_count)
    return {"marked": marked, "skipped": skipped}


@router.get("/wfh/admin/employees")
def list_wfh_employee_settings(
    authorization: str | None = Header(default=None),
):
    _require_wfh_admin(authorization)
    employees = users_collection.find(
        {"role": {"$regex": "^employee$", "$options": "i"}}
    ).sort("name", 1)
    result = []
    for employee in employees:
        user_id = str(employee["_id"])
        details = db["employee_details"].find_one({"user_id": user_id}) or {}
        category = details.get("working_category")
        if category not in {"Work From Office", "Work From Home", "Hybrid"}:
            category = (
                "Work From Home"
                if employee.get("is_wfh_enabled") is True or employee.get("wfh_permitted_from")
                else "Work From Office"
            )
        if category == "Work From Office":
            continue
        try:
            default_schedule_date = date.fromisoformat(str(employee.get("wfh_permitted_from"))[:10]) if employee.get("wfh_permitted_from") else company_today()
        except ValueError:
            default_schedule_date = company_today()
        effective = applicable_schedule(user_id, default_schedule_date, details=details)
        default_start = effective.get("scheduled_work_start_time") or ""
        default_end = effective.get("scheduled_work_end_time") or ""
        result.append({
            "user_id": user_id,
            "employee_id": employee.get("employee_id", ""),
            "name": employee.get("name", ""),
            "work_email": employee.get("work_email", ""),
            "is_active": bool(employee.get("is_active", False)),
            "role": employee.get("role", "Employee"),
            "working_category": category,
            "schedule_start_time": default_start,
            "schedule_end_time": default_end,
            "is_wfh_enabled": employee.get("is_wfh_enabled") is True,
            "gps_track_enabled": employee.get("gps_track_enabled") is True,
            "wfh_permitted_from": employee.get("wfh_permitted_from"),
            "wfh_permitted_to": employee.get("wfh_permitted_to"),
            "wfh_permitted_start_time": employee.get("wfh_permitted_start_time") or default_start,
            "wfh_permitted_end_time": employee.get("wfh_permitted_end_time") or default_end,
            "wfh_permitted_weekdays": employee.get("wfh_permitted_weekdays") or list(WEEKDAY_NAMES),
            "wfh_allocation_mode": (employee.get("wfh_allocation_mode") or "count") if category == "Hybrid" else "count",
            "wfh_allocation_count": int(employee.get("wfh_allocation_count") or 1),
            "wfh_allocation_unit": employee.get("wfh_allocation_unit") or "day",
            "wfh_allocation_period": employee.get("wfh_allocation_period") or "week",
            "wfh_allocation_weeks": employee.get("wfh_allocation_weeks") or [1, 2, 3, 4, 5],
            "wfh_allocation_months": employee.get("wfh_allocation_months") or list(range(1, 13)),
            "wfh_allocation_years": employee.get("wfh_allocation_years") or [],
            "home_latitude": employee.get("home_latitude"),
            "home_longitude": employee.get("home_longitude"),
            "allowed_radius": employee.get("allowed_radius", 100),
            "approved_locations": [
                {
                    "id": item.get("id"), "name": item.get("name", "Approved location"),
                    "latitude": item.get("latitude"), "longitude": item.get("longitude"),
                    "allowed_radius": item.get("allowed_radius", 100),
                    "active": item.get("active", True),
                    "verification_method": item.get("verification_method", "manual"),
                }
                for item in (employee.get("wfh_approved_locations") or []) if isinstance(item, dict)
            ],
            "location_registration_required": bool(employee.get("wfh_location_registration_required", False)) or employee.get("home_latitude") is None or employee.get("home_longitude") is None,
            "home_location_accuracy_meters": employee.get("home_location_accuracy_meters"),
            "home_location_timestamp": employee.get("home_location_timestamp"),
            "home_location_updated_by": employee.get("home_location_updated_by"),
            "home_location_updated_at": _utc_iso(employee.get("home_location_updated_at")),
            "home_location_verification_method": employee.get("home_location_verification_method"),
            "home_location_manually_verified": employee.get("home_location_manually_verified", False),
            "home_location_capture": (
                {"accuracy": employee.get("home_location_accuracy_meters"), "timestamp": employee.get("home_location_timestamp")}
                if employee.get("home_location_accuracy_meters") is not None and employee.get("home_location_timestamp") is not None else None
            ),
            "face_registered": _face_is_registered(user_id),
        })
    return result


@router.put("/wfh/admin/employees/{user_id}")
def update_wfh_employee_settings(
    user_id: str,
    payload: WfhSettingsPayload,
    authorization: str | None = Header(default=None),
):
    admin = _require_wfh_admin(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one(
        {
            "_id": ObjectId(user_id),
            "role": {"$regex": "^employee$", "$options": "i"},
        }
    )
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Employee not found.")
    employee_details = db["employee_details"].find_one({"user_id": user_id}) or {}
    working_category = employee_details.get("working_category") or "Work From Home"
    if working_category == "Work From Office":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "WFH permission cannot be allocated to a Work From Office employee.")
    if payload.wfh_allocation_mode == "employee_preference" and working_category != "Hybrid":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Employee preference-date allocation is available only for Hybrid employees.")
    has_home_latitude = payload.home_latitude is not None
    has_home_longitude = payload.home_longitude is not None
    if has_home_latitude != has_home_longitude:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Home latitude and longitude must either both be set or both be empty.",
        )
    has_home_location = has_home_latitude and has_home_longitude
    has_approved_location = any(
        isinstance(item, dict)
        and item.get("active", True) is True
        and all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
            for value in (
                item.get("latitude"),
                item.get("longitude"),
                item.get("allowed_radius", 100),
            )
        )
        and -90 <= item.get("latitude", 999) <= 90
        and -180 <= item.get("longitude", 999) <= 180
        and 0 < item.get("allowed_radius", 100) <= WFH_MAX_ALLOWED_RADIUS_METERS
        for item in (employee.get("wfh_approved_locations") or [])
    )

    if (
        payload.home_location_accuracy_meters is not None
        and payload.home_location_accuracy_meters
        > _configured_wfh_accuracy_limit()
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "The captured location is not accurate enough to save. Please retry or manually verify and correct the approved coordinates.",
        )
    if (payload.home_location_accuracy_meters is None) != (
        payload.home_location_timestamp is None
    ):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Captured location accuracy and timestamp must be provided together.",
        )
    if has_home_location:
        if payload.home_location_verification_method == "browser":
            if payload.home_location_accuracy_meters is None or payload.home_location_timestamp is None:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "Browser-captured coordinates must include measured accuracy and capture time.",
                )
            if payload.home_location_manually_verified:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "Browser-captured coordinates cannot be marked as manually verified.",
                )
        else:
            if not payload.home_location_manually_verified:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "Confirm that the manually entered coordinates were checked against a trusted map.",
                )
            if payload.home_location_accuracy_meters is not None or payload.home_location_timestamp is not None:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    "Manual coordinates must not be assigned fabricated browser accuracy or capture timestamps.",
                )
    elif payload.home_location_accuracy_meters is not None or payload.home_location_timestamp is not None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Location accuracy and capture time cannot be saved without home coordinates.",
        )
    today = company_today()
    if payload.is_wfh_enabled and (not payload.wfh_permitted_from or not payload.wfh_permitted_to):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select both WFH permitted from and until dates before enabling WFH.")
    if payload.is_wfh_enabled and (not payload.wfh_permitted_start_time or not payload.wfh_permitted_end_time):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "WFH start time and end time are mandatory.")
    for label, value in (("start", payload.wfh_permitted_from), ("end", payload.wfh_permitted_to)):
        if value:
            try:
                parsed = date.fromisoformat(value)
            except ValueError as exc:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"WFH {label} date must use YYYY-MM-DD format.") from exc
            if parsed < today:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "WFH permission dates must be today or in the future.")
    if payload.wfh_permitted_from and payload.wfh_permitted_to and payload.wfh_permitted_to < payload.wfh_permitted_from:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "WFH end date must be on or after the start date.")
    if payload.wfh_permitted_start_time and payload.wfh_permitted_end_time and payload.wfh_permitted_end_time <= payload.wfh_permitted_start_time:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "WFH end time must be later than start time.")
    selected_weekdays = [str(day).strip().lower() for day in payload.wfh_permitted_weekdays]
    if payload.is_wfh_enabled and not selected_weekdays:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select at least one permitted WFH weekday.")
    if len(set(selected_weekdays)) != len(selected_weekdays) or any(day not in WEEKDAY_NAMES for day in selected_weekdays):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select valid WFH weekdays.")
    if working_category == "Hybrid" and payload.wfh_allocation_mode == "count":
        if payload.wfh_allocation_unit == "year":
            if payload.wfh_allocation_period is not None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Year allocation does not require a period field.")
        else:
            allowed_periods = {"day": {"week", "month", "year"}, "week": {"month", "year"}, "month": {"year"}}
            if payload.wfh_allocation_period not in allowed_periods[payload.wfh_allocation_unit]:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The selected allocation period is not valid for this allocation unit.")
        if payload.wfh_allocation_period == "week" or payload.wfh_allocation_unit == "week":
            if not payload.wfh_allocation_weeks or any(int(value) not in range(1, 6) for value in payload.wfh_allocation_weeks):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select one or more valid week numbers (1–5).")
        if payload.wfh_allocation_period == "month" or payload.wfh_allocation_unit == "month":
            if not payload.wfh_allocation_months or any(int(value) not in range(1, 13) for value in payload.wfh_allocation_months):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Select one or more valid months.")
        permit_start = date.fromisoformat(payload.wfh_permitted_from) if payload.wfh_permitted_from else today
        permit_end = date.fromisoformat(payload.wfh_permitted_to) if payload.wfh_permitted_to else today
        permit_years = list(range(permit_start.year, permit_end.year + 1))
        if payload.wfh_allocation_period == "year" or payload.wfh_allocation_unit == "year":
            if not payload.wfh_allocation_years or any(int(value) not in permit_years for value in payload.wfh_allocation_years):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Only years within the permitted WFH date range can be selected.")
        permit_duration_years = max(1, math.ceil((permit_end - permit_start).days / 365))
        if payload.wfh_allocation_unit == "year" and payload.wfh_allocation_count > permit_duration_years:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Year count cannot exceed the permitted duration ({permit_duration_years} year(s)).")
        if payload.wfh_allocation_unit == "year" and len(set(payload.wfh_allocation_years)) > payload.wfh_allocation_count:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The number of selected permitted years cannot exceed the Year count.")
        if payload.wfh_allocation_unit == "day" and payload.wfh_allocation_period == "week" and payload.wfh_allocation_count > len(selected_weekdays):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Daily WFH count cannot exceed the number of permitted weekdays.")
        if payload.wfh_allocation_unit == "day" and payload.wfh_allocation_period == "month" and payload.wfh_allocation_count > 31:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Daily WFH count per month cannot exceed 31 days.")
        if payload.wfh_allocation_unit == "day" and payload.wfh_allocation_period == "year" and payload.wfh_allocation_count > 366:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Daily WFH count per year cannot exceed 366 days.")
        if payload.wfh_allocation_unit == "week" and payload.wfh_allocation_period == "month" and payload.wfh_allocation_count > len(set(payload.wfh_allocation_weeks)):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Week count per month cannot exceed the selected permitted week numbers.")
        if payload.wfh_allocation_unit == "week" and payload.wfh_allocation_period == "year" and payload.wfh_allocation_count > 53:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Week count per year cannot exceed 53 weeks.")
        if payload.wfh_allocation_unit == "month" and payload.wfh_allocation_period == "year" and payload.wfh_allocation_count > len(set(payload.wfh_allocation_months)):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Month count per year cannot exceed the selected permitted months.")
    if os.getenv("HRMS_ENV", "development").lower() == "development":
        logger.info("WFH admin settings updated for employee %s", user_id)
    now = datetime.now(timezone.utc)
    users_collection.update_one(
        {"_id": employee["_id"]},
        {
            "$set": {
                "is_wfh_enabled": payload.is_wfh_enabled,
                "gps_track_enabled": payload.gps_track_enabled,
                "wfh_permitted_from": payload.wfh_permitted_from,
                "wfh_permitted_to": payload.wfh_permitted_to,
                "wfh_permitted_start_time": payload.wfh_permitted_start_time,
                "wfh_permitted_end_time": payload.wfh_permitted_end_time,
                "wfh_permitted_weekdays": selected_weekdays,
                "wfh_allocation_mode": payload.wfh_allocation_mode,
                "wfh_allocation_count": payload.wfh_allocation_count,
                "wfh_allocation_unit": payload.wfh_allocation_unit,
                "wfh_allocation_period": payload.wfh_allocation_period,
                "wfh_allocation_weeks": sorted(set(payload.wfh_allocation_weeks)),
                "wfh_allocation_months": sorted(set(payload.wfh_allocation_months)),
                "wfh_allocation_years": sorted(set(payload.wfh_allocation_years)),
                "allowed_radius": payload.allowed_radius,
                "updated_at": now,
            }
        },
    )
    if payload.is_wfh_enabled:
        try:
            # Reuse the existing general notification infrastructure so the
            # employee receives the standard read/star/delete controls.
            from app.notifications import create_system_notification
            employee_name = str(employee.get("name") or employee.get("employee_id") or "Employee").strip()
            start_label = datetime.strptime(payload.wfh_permitted_start_time, "%H:%M").strftime("%I:%M %p")
            end_label = datetime.strptime(payload.wfh_permitted_end_time, "%H:%M").strftime("%I:%M %p")
            create_system_notification(
                title="Work From Home Approved",
                message=(f"Hello! {employee_name}, your work from home is accepted from "
                         f"{payload.wfh_permitted_from} to {payload.wfh_permitted_to} and from "
                         f"{start_label} to {end_label}."),
                validity=timedelta(days=365),
                event_key=f"wfh-schedule:{user_id}:{payload.wfh_permitted_from}:{payload.wfh_permitted_to}:{payload.wfh_permitted_start_time}:{payload.wfh_permitted_end_time}:{now.isoformat()}",
                user_ids=[user_id],
                notification_kind="leave",
            )
        except Exception:
            # Settings are already saved; log notification failure without
            # falsely reporting that the schedule itself failed.
            logger.exception("WFH settings saved but employee notification could not be created for %s", user_id)
    return {
        "user_id": user_id,
        "is_wfh_enabled": payload.is_wfh_enabled,
        "gps_track_enabled": payload.gps_track_enabled,
        "wfh_permitted_from": payload.wfh_permitted_from,
        "wfh_permitted_to": payload.wfh_permitted_to,
        "wfh_permitted_start_time": payload.wfh_permitted_start_time,
        "wfh_permitted_end_time": payload.wfh_permitted_end_time,
        "wfh_permitted_weekdays": selected_weekdays,
        "wfh_allocation_mode": payload.wfh_allocation_mode,
        "wfh_allocation_count": payload.wfh_allocation_count,
        "wfh_allocation_unit": payload.wfh_allocation_unit,
        "wfh_allocation_period": payload.wfh_allocation_period,
        "wfh_allocation_weeks": sorted(set(payload.wfh_allocation_weeks)),
        "wfh_allocation_months": sorted(set(payload.wfh_allocation_months)),
        "wfh_allocation_years": sorted(set(payload.wfh_allocation_years)),
        "home_latitude": employee.get("home_latitude"),
        "home_longitude": employee.get("home_longitude"),
        "allowed_radius": payload.allowed_radius,
        "home_location_accuracy_meters": employee.get("home_location_accuracy_meters"),
        "home_location_timestamp": employee.get("home_location_timestamp"),
        "home_location_verification_method": employee.get("home_location_verification_method"),
        "home_location_manually_verified": employee.get("home_location_manually_verified", False),
        "home_location_updated_by": employee.get("home_location_updated_by"),
        "home_location_updated_at": _utc_iso(employee.get("home_location_updated_at")),
        "home_location_capture": (
            {
                "accuracy": payload.home_location_accuracy_meters,
                "timestamp": payload.home_location_timestamp,
            }
            if payload.home_location_accuracy_meters is not None
            and payload.home_location_timestamp is not None
            else None
        ),
        "face_registered": _face_is_registered(user_id),
    }


class WfhLocationSample(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy_m: float = Field(gt=0)


class WfhLocationRegisterPayload(WfhLocationPayload):
    # Several readings taken a few seconds apart; their weighted average is
    # registered. Older apps send only the single reading above.
    samples: list[WfhLocationSample] = Field(default_factory=list, max_length=10)


def _wfh_registration_accuracy_limit() -> float:
    try:
        value = float(os.getenv("WFH_REGISTRATION_MAX_ACCURACY_METERS", str(WFH_REGISTRATION_MAX_ACCURACY_METERS)))
    except (TypeError, ValueError):
        return WFH_REGISTRATION_MAX_ACCURACY_METERS
    return value if math.isfinite(value) and value > 0 else WFH_REGISTRATION_MAX_ACCURACY_METERS


def _average_wfh_location(readings: list[tuple[float, float, float]]) -> tuple[float, float, float]:
    """Weighted average of (latitude, longitude, accuracy) readings.

    More accurate readings weigh more (1 / accuracy squared). The reported
    accuracy is the larger of the statistical error and how far the readings
    lie from the average, so scattered readings never look precise.
    """
    weights = [1.0 / max(1.0, accuracy) ** 2 for _lat, _lon, accuracy in readings]
    total = sum(weights)
    latitude = sum(w * lat for w, (lat, _lon, _acc) in zip(weights, readings)) / total
    longitude = sum(w * lon for w, (_lat, lon, _acc) in zip(weights, readings)) / total
    statistical = 1.0 / math.sqrt(total)
    spread = max(_wfh_distance_m(latitude, longitude, lat, lon) for lat, lon, _acc in readings)
    return latitude, longitude, round(max(statistical, spread, 1.0), 1)


@router.post("/wfh/location/register")
def register_my_wfh_location(
    payload: WfhLocationRegisterPayload,
    authorization: str | None = Header(default=None),
):
    """Register the authenticated user's current home/WFH location from their own device."""
    user = _require_wfh_employee(authorization)
    if user.get("is_wfh_enabled") is not True:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "WFH is not enabled for your account.")
    if user.get("home_latitude") is not None and user.get("home_longitude") is not None and not user.get("wfh_location_registration_required", False):
        raise HTTPException(status.HTTP_409_CONFLICT, "Your WFH location is already registered. Contact HR Admin to reset it before registering a new location.")
    _validate_wfh_location_timestamp(payload.location_timestamp, payload.location_age_ms)
    if payload.accuracy_m > _configured_wfh_accuracy_limit():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Location accuracy must be within ±{round(_configured_wfh_accuracy_limit())} metres. Please retry from your phone with location services enabled.")
    readings = [(payload.latitude, payload.longitude, payload.accuracy_m)]
    readings += [
        (sample.latitude, sample.longitude, sample.accuracy_m)
        for sample in payload.samples
        if sample.accuracy_m <= _configured_wfh_accuracy_limit()
    ]
    latitude, longitude, accuracy = _average_wfh_location(readings)
    registration_limit = _wfh_registration_accuracy_limit()
    if accuracy > registration_limit:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"The GPS readings were not precise enough (±{round(accuracy)} m; ±{round(registration_limit)} m is needed). "
            "Stand where you work, near a window or outdoors, wait a minute and try again.",
        )
    now = datetime.now(timezone.utc)
    users_collection.update_one(
        {"_id": user["_id"]},
        {"$set": {
            "home_latitude": latitude,
            "home_longitude": longitude,
            "home_location_accuracy_meters": accuracy,
            "home_location_sample_count": len(readings),
            "home_location_timestamp": payload.location_timestamp,
            "home_location_verification_method": "browser",
            "home_location_manually_verified": False,
            "home_location_updated_at": now,
            "home_location_updated_by": str(user["_id"]),
            "wfh_location_registration_required": False,
            "updated_at": now,
        }},
    )
    return {"location_registered": True, "latitude": latitude, "longitude": longitude, "accuracy_meters": accuracy, "sample_count": len(readings), "registered_at": _utc_iso(now)}


@router.delete("/wfh/admin/employees/{user_id}/location")
def reset_wfh_employee_location(
    user_id: str,
    authorization: str | None = Header(default=None),
):
    _require_wfh_admin(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    result = users_collection.update_one(
        {"_id": ObjectId(user_id), "role": {"$regex": "^(employee|hr admin|hr_admin|administrator|admin|hr manager|manager)$", "$options": "i"}},
        {"$unset": {"home_latitude": "", "home_longitude": "", "home_location_accuracy_meters": "", "home_location_sample_count": "", "home_location_timestamp": "", "home_location_verification_method": "", "home_location_manually_verified": "", "home_location_updated_at": "", "home_location_updated_by": "", "wfh_approved_locations": ""}, "$set": {"wfh_location_registration_required": True, "updated_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count != 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found.")
    return {"location_registered": False, "location_registration_required": True}


@router.post("/wfh/admin/employees/{user_id}/approved-locations")
def add_wfh_approved_location(
    user_id: str,
    payload: WfhApprovedLocationPayload,
    authorization: str | None = Header(default=None),
):
    admin = _require_wfh_admin(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one({"_id": ObjectId(user_id), "role": {"$regex": "^employee$", "$options": "i"}})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Employee not found.")
    if payload.verification_method == "browser":
        if payload.accuracy_meters is None or payload.location_timestamp is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Browser-captured coordinates must include accuracy and timestamp.")
        if payload.accuracy_meters > _configured_wfh_accuracy_limit():
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Location accuracy is too low to approve this place.")
        _validate_wfh_location_timestamp(payload.location_timestamp)
        if payload.manually_verified:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Browser-captured locations cannot be marked as manually verified.")
    else:
        if not payload.manually_verified:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Confirm that these coordinates were checked against a trusted map or physically verified.")
        if payload.accuracy_meters is not None or payload.location_timestamp is not None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Do not assign browser accuracy to manually entered coordinates.")
    location = {
        "id": secrets.token_urlsafe(12),
        "name": payload.name.strip(),
        "latitude": payload.latitude,
        "longitude": payload.longitude,
        "allowed_radius": payload.allowed_radius,
        "verification_method": payload.verification_method,
        "accuracy_meters": payload.accuracy_meters,
        "location_timestamp": payload.location_timestamp,
        "manually_verified": payload.manually_verified,
        "active": True,
        "approved_by": str(admin["_id"]),
        "approved_at": datetime.now(timezone.utc),
    }
    users_collection.update_one({"_id": employee["_id"]}, {"$push": {"wfh_approved_locations": location}, "$set": {"updated_at": datetime.now(timezone.utc)}})
    return {key: location.get(key) for key in ("id", "name", "latitude", "longitude", "allowed_radius", "verification_method", "active")}


@router.delete("/wfh/admin/employees/{user_id}/approved-locations/{location_id}")
def remove_wfh_approved_location(
    user_id: str,
    location_id: str,
    authorization: str | None = Header(default=None),
):
    _require_wfh_admin(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    result = users_collection.update_one(
        {"_id": ObjectId(user_id), "role": {"$regex": "^employee$", "$options": "i"}},
        {"$pull": {"wfh_approved_locations": {"id": location_id}}, "$set": {"updated_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count != 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Employee not found.")
    return {"removed": True, "location_id": location_id}


@router.get("/wfh/admin/employees/{user_id}/face")
def get_wfh_employee_face_details(
    user_id: str,
    authorization: str | None = Header(default=None),
):
    """Return face registration details and an optional stored photograph to HR Admins."""
    _require_wfh_admin(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one(
        {
            "_id": ObjectId(user_id),
            "role": {"$regex": "^(employee|hr admin|hr_admin|administrator|admin|hr manager|manager)$", "$options": "i"},
        },
        {"name": 1, "employee_id": 1, "role": 1},
    )
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found.")

    face_record = wfh_face_templates_collection.find_one(
        {"user_id": user_id},
        {"template_encrypted": 1, "photo_encrypted": 1, "created_at": 1, "device_class": 1},
    )
    if not face_record:
        return {
            "face_registered": False,
            "employee": {
                "name": employee.get("name", ""),
                "employee_id": employee.get("employee_id", ""),
                "role": employee.get("role", "Employee"),
            },
            "registered_at": None,
            "photograph_available": False,
            "photograph_data_url": None,
        }

    photo_data_url = None
    encrypted_photo = face_record.get("photo_encrypted")
    if encrypted_photo:
        try:
            photo_bytes = decrypt_face_photo(encrypted_photo)
            photo_data_url = "data:image/jpeg;base64," + base64.b64encode(photo_bytes).decode("ascii")
        except (RuntimeError, ValueError) as exc:
            logger.warning("Unable to load stored WFH face photograph for user %s: %s", user_id, exc)
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "The stored face photograph could not be opened.",
            ) from exc

    return {
        "face_registered": True,
        "employee": {
            "name": employee.get("name", ""),
            "employee_id": employee.get("employee_id", ""),
            "role": employee.get("role", "Employee"),
        },
        "registered_at": _utc_iso(face_record.get("created_at")),
        "photograph_available": photo_data_url is not None,
        "photograph_data_url": photo_data_url,
        "primary_device_class": face_record.get("device_class"),
        "device_registrations": device_templates_for_admin(user_id),
    }


@router.delete("/wfh/admin/employees/{user_id}/face")
def reset_wfh_employee_face(
    user_id: str,
    authorization: str | None = Header(default=None),
):
    _require_wfh_admin(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one(
        {
            "_id": ObjectId(user_id),
            "role": {"$regex": "^(employee|hr admin|hr_admin|administrator|admin|hr manager|manager)$", "$options": "i"},
        },
        {"_id": 1},
    )
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Account not found.")
    wfh_face_templates_collection.delete_one({"user_id": user_id})
    # Device templates were approved against the main registration.
    delete_device_templates(user_id)
    return {"face_registered": False}


@router.post("/wfh/location/verify")
def verify_wfh_location(
    payload: WfhLocationVerifyPayload,
    authorization: str | None = Header(default=None),
):
    _ensure_wfh_attendance_enabled()
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization, payload.purpose)
    # This is a read-only readiness check, not an attendance action. Allow
    # employees to verify their approved location before the check-in window;
    # the actual check-in endpoint still enforces all date/time/attendance rules.
    distance, radius, location_name, approved_latitude, approved_longitude, location_id = _validate_wfh_location(user, payload)
    return {
        "verified": True,
        "distance_meters": round(distance, 1),
        "allowed_radius": radius,
        "approved_location_name": location_name,
        "approved_location_id": location_id,
        "approved_location_latitude": approved_latitude,
        "approved_location_longitude": approved_longitude,
        "max_location_accuracy_meters": _configured_wfh_accuracy_limit(),
    }


def _record_wfh_attempt(user: dict[str, Any], purpose: str, payload: Any, **event: Any) -> None:
    _record_wfh_attempt_event(
        user=user,
        purpose=purpose,
        attempt_id=getattr(payload, "attempt_id", None),
        client_elapsed_ms=getattr(payload, "client_elapsed_ms", None),
        client_platform=getattr(payload, "client_platform", None),
        capture_mode=getattr(payload, "capture_mode", None),
        **event,
    )


@contextmanager
def _tracked_wfh_attempt(
    user: dict[str, Any],
    purpose: str,
    payload: Any,
    *,
    record_success: bool,
):
    """Record why a verification step failed, or that the attempt passed.

    The body moves ``tracker["stage"]`` forward as it goes, so an
    HTTPException is filed under the step that raised it. Face checks attach
    their own stage and match distances to the exception.
    """
    tracker: dict[str, Any] = {"stage": "eligibility", "metrics": None}
    try:
        yield tracker
    except HTTPException as exc:
        _record_wfh_attempt(
            user, purpose, payload,
            result="failed",
            stage=getattr(exc, "wfh_stage", None) or tracker["stage"],
            reason=exc.detail if isinstance(exc.detail, str) else None,
            metrics=getattr(exc, "wfh_metrics", None),
        )
        raise
    except Exception:
        _record_wfh_attempt(
            user, purpose, payload,
            result="failed", stage="server", reason="Unexpected server error.",
        )
        raise
    else:
        if record_success:
            _record_wfh_attempt(
                user, purpose, payload,
                result="success", stage="verified", metrics=tracker.get("metrics"),
            )


@router.post("/wfh/face/challenge")
def create_wfh_face_challenge(
    payload: WfhChallengePayload,
    authorization: str | None = Header(default=None),
):
    if payload.purpose not in WFH_REGISTER_PURPOSES:
        _ensure_wfh_attendance_enabled()
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization, payload.purpose)
    with _tracked_wfh_attempt(user, payload.purpose, payload, record_success=False) as tracker:
        return _create_wfh_face_challenge(user, payload, tracker)


def _create_wfh_face_challenge(
    user: dict[str, Any],
    payload: WfhChallengePayload,
    tracker: dict[str, Any],
) -> dict[str, Any]:
    user_id = str(user["_id"])
    if payload.purpose == "register" and _face_is_registered(user_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Your face is already registered. Contact HR Admin if it must be reset.",
        )
    if payload.purpose == "register_device" and not _face_is_registered(user_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "Register your face first.")
    location_result: dict[str, Any] = {}
    if payload.purpose not in WFH_REGISTER_PURPOSES:
        _assert_wfh_action_allowed(user, payload.purpose)
        tracker["stage"] = "location"
        if (
            payload.latitude is None
            or payload.longitude is None
            or payload.accuracy_m is None
            or payload.location_timestamp is None
        ):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "A fresh location is required before face verification can start.",
            )
        location = WfhLocationPayload(
            latitude=payload.latitude,
            longitude=payload.longitude,
            accuracy_m=payload.accuracy_m,
            location_timestamp=payload.location_timestamp,
            location_age_ms=payload.location_age_ms,
        )
        distance, radius, location_name, *_ = _validate_wfh_location(user, location)
        # The same checks as /wfh/location/verify. Returning the result here
        # lets the client skip that separate round trip before the camera step.
        location_result = {
            "distance_meters": round(distance, 1),
            "allowed_radius": radius,
            "approved_location_name": location_name,
        }
        tracker["stage"] = "eligibility"
        if not _face_is_registered(user_id):
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Face registration is required before WFH attendance can be taken.",
            )
    tracker["stage"] = "server"

    # Registration requires both head turns; attendance verification asks
    # for one quick action chosen by HR Admin's liveness setting.
    actions = (
        ["turn_left", "turn_right"]
        if payload.purpose in WFH_REGISTER_PURPOSES
        else _wfh_attendance_liveness_actions(user_id)
    )
    challenge_id = secrets.token_urlsafe(32)
    # Give employees enough time to position their face and complete the
    # head-turn instructions, especially on slower mobile devices.
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    # One verification attempt at a time: a new challenge cancels any earlier
    # unused one, so a second tab or a double tap cannot submit in parallel.
    wfh_liveness_challenges_collection.delete_many(
        {"user_id": user_id, "purpose": payload.purpose}
    )
    wfh_liveness_challenges_collection.insert_one(
        {
            "challenge_id": challenge_id,
            "user_id": user_id,
            "purpose": payload.purpose,
            "actions": actions,
            "created_at": datetime.now(timezone.utc),
            "expires_at": expires_at,
        }
    )
    return {
        "challenge_id": challenge_id,
        "actions": actions,
        "expires_at": expires_at,
        **location_result,
    }


def _wfh_event_time(challenge: dict[str, Any]) -> datetime:
    """Company-local time at which the verified attempt started.

    Face matching and the camera capture can take a couple of minutes; the
    employee's attendance time is when they started, not when the server
    finished processing. Falls back to the current time for older challenges.
    """
    now = company_now()
    started = challenge.get("created_at")
    if isinstance(started, datetime):
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        started = started.astimezone(COMPANY_TZ)
        if timedelta(0) <= now - started <= timedelta(minutes=5):
            return started
    return now


def _consume_wfh_face_challenge(
    user_id: str,
    challenge_id: str,
    purpose: str,
) -> dict[str, Any]:
    challenge = wfh_liveness_challenges_collection.find_one_and_delete(
        {
            "challenge_id": challenge_id,
            "user_id": user_id,
            "purpose": purpose,
            "expires_at": {"$gt": datetime.now(timezone.utc)},
        }
    )
    if not challenge:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Camera verification expired. Please start again.",
        )
    return challenge


def _decode_and_verify_face(
    encoded_frames: list[str],
    actions: list[str],
    user_id: str,
    tracker: dict[str, Any] | None = None,
    device_class: str | None = None,
) -> list[float] | None:
    try:
        frames = decode_frames(encoded_frames)
        valid_registration = actions in (["turn_left", "turn_right"], ["turn_right", "turn_left"])
        valid_verification = len(actions) == 1 and actions[0] in {"turn_left", "turn_right", "blink"}
        if not (valid_registration or valid_verification):
            raise RuntimeError("The camera liveness challenge is invalid.")
        if user_id:
            template = wfh_face_templates_collection.find_one(
                {"user_id": user_id},
                {"template_encrypted": 1},
            )
            if not template:
                raise ValueError(
                    "Your face is not registered. Please contact HR Admin."
                )
            # The main template, plus the approved template for this device
            # type if the employee has one (app.wfh_face_devices).
            templates = [("primary", template["template_encrypted"])]
            device_template = active_device_template(user_id, device_class)
            if device_template:
                templates.insert(0, (f"device:{device_class}", device_template))
            metrics = verify_face_templates(templates, frames, actions)
            if tracker is not None and isinstance(metrics, dict):
                tracker["metrics"] = metrics
            return None
        return create_face_template(frames, actions)
    except ValueError as exc:
        http_exc = HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
        http_exc.wfh_stage = exc.stage if isinstance(exc, FaceCheckError) else "capture"
        http_exc.wfh_metrics = exc.metrics if isinstance(exc, FaceCheckError) else None
        raise http_exc from exc
    except RuntimeError as exc:
        http_exc = HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))
        http_exc.wfh_stage = "server"
        raise http_exc from exc


@router.post("/wfh/face/register")
def register_wfh_face(
    payload: WfhFacePayload,
    authorization: str | None = Header(default=None),
):
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization, "register")
    with _tracked_wfh_attempt(user, "register", payload, record_success=True) as tracker:
        result = _register_wfh_face(user, payload, tracker)
    _consume_wfh_email_scope(authorization, "register")
    return result


def _register_wfh_face(
    user: dict[str, Any],
    payload: WfhFacePayload,
    tracker: dict[str, Any],
) -> dict[str, Any]:
    user_id = str(user["_id"])
    if _face_is_registered(user_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Your face is already registered. Contact HR Admin if it must be reset.",
        )
    tracker["stage"] = "challenge_expired"
    challenge = _consume_wfh_face_challenge(
        user_id,
        payload.challenge_id,
        "register",
    )
    tracker["stage"] = "server"
    template = _decode_and_verify_face(
        payload.frames,
        challenge["actions"],
        "",
    )
    if template is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Face registration failed. Please try again.",
        )
    try:
        encrypted_template = encrypt_face_template(template)
        # Retain one frame from the successful liveness capture for the HR Admin
        # face-details view. The photograph is encrypted at rest with the same
        # server-managed biometric key; raw frames are never returned to the client.
        registration_frames = decode_frames(payload.frames)
        encrypted_photo = encrypt_face_photo(registration_frames[-1])
        registered_at = datetime.now(timezone.utc)
        wfh_face_templates_collection.insert_one(
            {
                "user_id": user_id,
                "template_encrypted": encrypted_template,
                "photo_encrypted": encrypted_photo,
                # Which kind of device it was registered on, so the employee
                # can add a template for the other kind.
                "device_class": device_class_for(payload.client_platform),
                "created_at": registered_at,
            }
        )
    except DuplicateKeyError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "A face is already registered. Contact HR Admin if it must be reset.",
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    return {"face_registered": True}


def _wfh_client_ip(request: Request) -> str | None:
    """Return the socket peer unless X-Forwarded-For came from a trusted proxy."""
    peer = request.client.host if request.client else None
    trusted = {
        item.strip()
        for item in os.getenv("WFH_TRUSTED_PROXY_IPS", "").split(",")
        if item.strip()
    }
    if peer and peer in trusted:
        forwarded = request.headers.get("x-forwarded-for", "")
        candidate = forwarded.split(",", 1)[0].strip()
        # Avoid accepting malformed or arbitrary header text as an IP address.
        import ipaddress
        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            return peer
    return peer


def _record_wfh_punch_security(
    user_id: str,
    purpose: str,
    payload: WfhAttendancePayload,
    distance_meters: float,
    request: Request,
    timestamp: datetime,
) -> dict[str, Any]:
    """Persist location evidence and flag exact coordinate repetition as a risk signal."""
    previous = wfh_punch_security_collection.find_one(
        {"user_id": user_id},
        sort=[("timestamp", -1)],
        projection={"latitude": 1, "longitude": 1, "timestamp": 1},
    )
    identical_previous = bool(
        previous
        and previous.get("latitude") == payload.latitude
        and previous.get("longitude") == payload.longitude
    )
    record = {
        "user_id": user_id,
        "purpose": purpose,
        "timestamp": timestamp,
        "latitude": payload.latitude,
        "longitude": payload.longitude,
        "accuracy_meters": payload.accuracy_m,
        "altitude": payload.altitude,
        "speed": payload.speed,
        "browser_timezone": payload.browser_timezone,
        "distance_meters": round(distance_meters, 1),
        "ip_address": _wfh_client_ip(request),
        "flagged_spoof_risk": identical_previous,
        "risk_reasons": ["coordinates_identical_to_previous_punch"] if identical_previous else [],
    }
    try:
        wfh_punch_security_collection.insert_one(record)
    except Exception:
        # Security auditing must never turn a successfully validated punch into
        # a failed attendance response; retain the warning in server logs.
        logger.exception("Unable to persist WFH punch security audit for user %s", user_id)
    return {
        "flagged_spoof_risk": identical_previous,
        "ip_address": record["ip_address"],
    }


def _validate_wfh_biometric_attendance(
    user: dict[str, Any],
    payload: WfhAttendancePayload,
    purpose: str,
    record_success: bool = True,
) -> tuple[float, float, str, float, float, str, dict[str, Any]]:
    """Location, challenge and face checks for a WFH punch.

    Failures are recorded on the attempt. The check-in/out endpoints pass
    ``record_success=False`` and record the success themselves once the punch
    is saved (_save_tracked_wfh_punch), so a punch that passes verification
    but cannot be saved is not reported as a success. The face match metrics
    are returned on the challenge as ``_face_metrics``.
    """
    user_id = str(user["_id"])
    with _tracked_wfh_attempt(user, purpose, payload, record_success=record_success) as tracker:
        _assert_wfh_action_allowed(user, purpose)
        tracker["stage"] = "location"
        distance, radius, location_name, approved_latitude, approved_longitude, location_id = _validate_wfh_location(user, payload)
        tracker["stage"] = "challenge_expired"
        challenge = _consume_wfh_face_challenge(
            user_id,
            payload.challenge_id,
            purpose,
        )
        tracker["stage"] = "server"
        _decode_and_verify_face(
            payload.frames,
            challenge["actions"],
            user_id,
            tracker,
            device_class_for(getattr(payload, "client_platform", None)),
        )
    challenge = {**challenge, "_face_metrics": tracker.get("metrics")}
    return distance, radius, location_name, approved_latitude, approved_longitude, location_id, challenge


def _save_tracked_wfh_punch(user: dict[str, Any], purpose: str, payload: Any, challenge: dict[str, Any], save: Any) -> Any:
    """Save a verified punch and record the attempt's real outcome."""
    metrics = challenge.get("_face_metrics")
    try:
        result = save()
    except HTTPException as exc:
        _record_wfh_attempt(user, purpose, payload, result="failed", stage="save",
                            reason=exc.detail if isinstance(exc.detail, str) else None, metrics=metrics)
        raise
    except Exception:
        _record_wfh_attempt(user, purpose, payload, result="failed", stage="server",
                            reason="The verified punch could not be saved.", metrics=metrics)
        raise
    _record_wfh_attempt(user, purpose, payload, result="success", stage="verified", metrics=metrics)
    return result


@router.post("/wfh/face-attempts/client-event", status_code=status.HTTP_202_ACCEPTED)
def report_wfh_client_attempt_failure(
    payload: WfhClientAttemptPayload,
    authorization: str | None = Header(default=None),
):
    """Record a verification failure that happened on the device (GPS,
    camera, network) and so never reached the server."""
    user = _require_wfh_employee(authorization, require_wfh_enabled=False)
    _assert_wfh_email_scope(authorization, payload.purpose)
    user_id = str(user["_id"])
    # A cap so a misbehaving client cannot fill the collection.
    if wfh_attempt_client_events_today(user_id, company_today()) >= WFH_ATTEMPT_MAX_CLIENT_EVENTS_PER_DAY:
        return {"recorded": False}
    if payload.stage not in WFH_ATTEMPT_CLIENT_STAGES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown verification step.")
    _record_wfh_attempt(
        user, payload.purpose, payload,
        result="failed", stage=payload.stage, reason=payload.reason, source="client",
    )
    return {"recorded": True}


def _wfh_attempt_report_range(date_from: str | None, date_to: str | None) -> tuple[str, str]:
    today = company_today()
    try:
        end = date.fromisoformat(date_to) if date_to else today
        start = date.fromisoformat(date_from) if date_from else end
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Dates must be YYYY-MM-DD.") from exc
    if start > end:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The start date must be on or before the end date.")
    if (end - start).days > 92:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose a range of at most 93 days.")
    return start.isoformat(), end.isoformat()


@router.get("/wfh/admin/face-attempts")
def get_wfh_face_attempt_report(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    purpose: Literal["check_in", "check_out", "register", "register_device"] | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    """Face verification attempts per employee, for HR Admin."""
    _require_wfh_admin(authorization)
    start, end = _wfh_attempt_report_range(date_from, date_to)
    query: dict[str, Any] = {"attendance_date": {"$gte": start, "$lte": end}}
    if purpose:
        query["purpose"] = purpose
    attempts = list(wfh_face_attempts_collection.find(query, {"events": 0}))
    report = wfh_summarize_attempts(attempts)
    ids = [ObjectId(row["user_id"]) for row in report["employees"] if ObjectId.is_valid(row["user_id"])]
    names = {
        str(item["_id"]): item
        for item in users_collection.find({"_id": {"$in": ids}}, {"name": 1, "employee_id": 1})
    }
    for row in report["employees"]:
        person = names.get(row["user_id"]) or {}
        row["name"] = person.get("name", "")
        row["employee_id"] = person.get("employee_id") or row.get("employee_id", "")
    return {"date_from": start, "date_to": end, "purpose": purpose, **report}


@router.get("/wfh/admin/face-attempts/{user_id}")
def get_wfh_employee_face_attempts(
    user_id: str,
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    """Every attempt of one employee, newest first, for HR Admin."""
    _require_wfh_admin(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Employee not found.")
    start, end = _wfh_attempt_report_range(date_from, date_to)
    person = users_collection.find_one({"_id": ObjectId(user_id)}, {"name": 1, "employee_id": 1}) or {}
    attempts = wfh_face_attempts_collection.find(
        {"user_id": user_id, "attendance_date": {"$gte": start, "$lte": end}}
    ).sort("started_at", -1).limit(500)
    return {
        "employee": {"user_id": user_id, "name": person.get("name", ""), "employee_id": person.get("employee_id", "")},
        "date_from": start,
        "date_to": end,
        "attempts": [wfh_attempt_detail(item) for item in attempts],
    }


def _apply_wfh_check_in(
    user: dict[str, Any],
    payload: WfhLocationPayload,
    request: Request,
    now: datetime,
    location: tuple[float, float, str, float, float, str],
    verification: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str]:
    """Save a WFH Check-In once the employee has been verified.

    Shared by face verification and the manual check-in request. ``now`` is
    the company-local check-in time; ``verification`` overrides how the
    check-in was verified ("record" fields on a new record, "session" fields
    on the session). Returns the saved record and the session id.
    """
    user_id = str(user["_id"])
    distance, radius, approved_location_name, approved_latitude, approved_longitude, approved_location_id = location
    verified_at = now.astimezone(timezone.utc)
    # GPS tracking starts when the punch is saved. The check-in time can be
    # earlier (when verification started; for a manual check-in up to an hour
    # earlier): counting the GPS-outage grace from it would send employees and
    # managers "no GPS" alerts before the phone's first reading could arrive.
    tracking_started_at = max(verified_at, datetime.now(timezone.utc))
    date_iso = now.date().isoformat()
    # Link the approved late permission that authorised this check-in (audit trail).
    late_permission = None
    prior_record = _today_wfh_attendance(user_id)
    is_resume_session = _is_wfh_resume_session(prior_record)
    if now > _wfh_check_in_deadlines(user, now)[1] and not is_resume_session:
        late_permission = _wfh_late_check_in_request(user_id, date_iso)
    date_schedule = _wfh_effective_schedule(user, now.date())
    attendance_fields = {
        "user_id": user_id,
        "employee_id": user.get("employee_id", ""),
        "attendance_date": date_iso,
        "status": "Present",
        "check_in_time": now.strftime("%H:%M"),
        "check_in_at": verified_at,
        "check_out_time": None,
        "wfh_breaks": [],
        "attendance_type": "WFH",
        "attendance_source": "WFH_FACE_GPS",
        "scheduled_work_start_time": date_schedule.get("applicable_start"),
        "scheduled_work_end_time": date_schedule.get("applicable_end"),
        "wfh_schedule_for_date": date_schedule,
        "check_in_latitude": payload.latitude,
        "check_in_longitude": payload.longitude,
        "check_in_distance": round(distance, 1),
        "check_in_accuracy_meters": payload.accuracy_m,
        "check_in_location_timestamp": payload.location_timestamp,
        "face_verification_status": "verified",
        "check_in_location_verified": True,
        "check_in_face_verified": True,
        "check_in_liveness_verified": True,
        **(verification or {}).get("record", {}),
        "check_in_approved_home_latitude": approved_latitude,
        "check_in_approved_home_longitude": approved_longitude,
        "check_in_approved_location_id": approved_location_id,
        "check_in_approved_radius_meters": radius,
        "check_in_approved_location_name": approved_location_name,
        "check_in_verified_at": verified_at,
        "late_check_in_permission_request_id": (
            str(late_permission["_id"])
            if late_permission and late_permission.get("status") == "approved"
            else None
        ),
        "marked_by": user_id,
        "updated_at": verified_at,
    }
    existing_record = attendance_collection.find_one({
        "user_id": user_id,
        "attendance_date": date_iso,
    })
    session_entry = {
        "session_id": str(ObjectId()),
        "check_in_at": verified_at,
        "check_in_time": now.strftime("%H:%M:%S"),
        "check_out_at": None,
        "check_out_time": None,
        "tracking_state": "active",
        "tracking_started_at": tracking_started_at,
        "last_location_update_at": tracking_started_at,
        "check_in_latitude": payload.latitude,
        "check_in_longitude": payload.longitude,
        "check_in_distance": round(distance, 1),
        "check_in_accuracy_meters": payload.accuracy_m,
        "approved_radius_meters": radius,
        "approved_location_id": approved_location_id,
        "approved_home_latitude": approved_latitude,
        "approved_home_longitude": approved_longitude,
        **(verification or {}).get("session", {}),
    }
    if existing_record and existing_record.get("attendance_source") == "WFH_FACE_GPS":
        # Older WFH records may have a valid top-level Check-Out but no
        # wfh_sessions array. Do not index an empty array when resuming one of
        # those legacy breaks.
        previous_sessions = [
            item for item in (existing_record.get("wfh_sessions") or [])
            if isinstance(item, dict)
        ]
        last_session = previous_sessions[-1] if previous_sessions else None
        previous_checkout = (
            (last_session.get("check_out_at") or existing_record.get("check_out_at"))
            if last_session
            else existing_record.get("check_out_at")
        )
        previous_checkout_time = (
            (last_session or {}).get("check_out_time")
            or existing_record.get("check_out_time")
        )
        if previous_checkout is None and previous_checkout_time:
            # Some legacy records persisted only the local Check-Out string.
            # Reconstruct its instant using the attendance date and company TZ.
            try:
                previous_checkout_dt = datetime.combine(
                    date.fromisoformat(date_iso),
                    time.fromisoformat(str(previous_checkout_time)),
                    tzinfo=COMPANY_TZ,
                ).astimezone(timezone.utc)
            except (TypeError, ValueError):
                raise HTTPException(status.HTTP_409_CONFLICT, "The previous WFH break time could not be validated. Refresh and contact HR Admin if the issue continues.")
        else:
            previous_checkout_dt = previous_checkout
        if previous_checkout_dt:
            if not isinstance(previous_checkout_dt, datetime):
                raise HTTPException(status.HTTP_409_CONFLICT, "The previous WFH break time could not be validated. Refresh and contact HR Admin if the issue continues.")
            if previous_checkout_dt.tzinfo is None:
                previous_checkout_dt = previous_checkout_dt.replace(tzinfo=timezone.utc)
            gap_minutes = max(0, int((verified_at - previous_checkout_dt).total_seconds() // 60))
            previous_checkout_time = (
                previous_checkout_time
                or (previous_checkout_dt.astimezone(COMPANY_TZ).strftime("%H:%M:%S"))
            )
            break_item = {
                "started_at": previous_checkout_dt, "ended_at": verified_at,
                "start_time": previous_checkout_time,
                "end_time": now.strftime("%H:%M:%S"), "duration_minutes": gap_minutes,
                "source": "automatic_session_gap",
            }
            resume_filter = {
                "_id": existing_record["_id"],
                "wfh_day_completed": {"$ne": True},
            }
            if last_session:
                session_id = last_session.get("session_id")
                if session_id:
                    resume_filter["wfh_sessions"] = {
                        "$elemMatch": {
                            "session_id": session_id,
                            "$or": [
                                {"check_out_at": {"$ne": None}},
                                {"check_out_time": {"$ne": None}},
                            ],
                        }
                    }
                else:
                    # Match the exact observed array so a concurrent punch
                    # cannot silently append against a changed session list.
                    resume_filter["wfh_sessions"] = previous_sessions
            else:
                resume_filter["$or"] = [
                    {"wfh_sessions": {"$exists": False}},
                    {"wfh_sessions": []},
                    {"wfh_sessions": None},
                ]
                if existing_record.get("check_out_at") is not None:
                    resume_filter["check_out_at"] = existing_record["check_out_at"]
                else:
                    resume_filter["check_out_time"] = existing_record.get("check_out_time")
            append_result = attendance_collection.update_one(
                resume_filter,
                {
                    "$push": {"wfh_breaks": break_item, "wfh_sessions": session_entry},
                    "$set": {"updated_at": verified_at, "wfh_attendance_state": "Working", "check_out_time": None, "check_out_at": None},
                },
            )
            if append_result.modified_count != 1:
                raise HTTPException(status.HTTP_409_CONFLICT, "The attendance session changed while checking in. Refresh and try again.")
            record_id = existing_record["_id"]
        else:
            raise HTTPException(status.HTTP_409_CONFLICT, "The previous working session is still active or the day is completed.")
    else:
        attendance_fields["wfh_sessions"] = [session_entry]
        attendance_fields["wfh_day_completed"] = False
        attendance_fields["wfh_attendance_state"] = "Working"
    existing_status = str((existing_record or {}).get("status") or "").strip().casefold()
    can_promote_existing = bool(
        existing_record
        and (
            existing_status in {"not marked", "not_marked"}
            or (
                existing_status == "leave"
                and str(existing_record.get("leave_day_part") or "") in {"first_half", "second_half"}
            )
        )
    )
    if existing_record and existing_record.get("attendance_source") == "WFH_FACE_GPS":
        pass  # The new verified session was appended atomically above.
    elif can_promote_existing:
        result = attendance_collection.update_one(
            {
                "_id": existing_record["_id"],
                "$or": [
                    {"status": {"$in": ["Not Marked", "not marked", "not_marked"]}},
                    {"status": "Leave", "leave_day_part": {"$in": ["first_half", "second_half"]}},
                ],
            },
            {"$set": attendance_fields},
        )
        if result.matched_count != 1:
            raise HTTPException(status.HTTP_409_CONFLICT, "The approved half-day leave attendance changed. Refresh and try again.")
        record_id = existing_record["_id"]
    else:
        try:
            insert_result = attendance_collection.insert_one({
                **attendance_fields,
                "created_at": verified_at,
            })
            record_id = insert_result.inserted_id
        except DuplicateKeyError as exc:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Attendance has already been marked for today.",
            ) from exc
    security = _record_wfh_punch_security(
        user_id, "check_in", payload, distance, request, verified_at
    )
    attendance_collection.update_one(
        {"_id": record_id},
        {"$set": {
            "check_in_ip_address": security["ip_address"],
            "check_in_flagged_spoof_risk": security["flagged_spoof_risk"],
            "check_in_altitude": payload.altitude,
            "check_in_speed": payload.speed,
            "check_in_browser_timezone": payload.browser_timezone,
        }},
    )
    record = attendance_collection.find_one({"_id": record_id})
    if not record:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "WFH Check-In was saved but could not be loaded.",
        )
    # Create a server-side tracking session immediately after a verified
    # Check-In. If the browser never supplies its first GPS fix, the outage
    # monitor can still escalate after the configured grace period. Employees
    # without GPS Track send no location, so they get no tracking session.
    if session_entry.get("session_id") and _wfh_gps_tracking_enabled(user):
        tracking_key = {
            "user_id": user_id,
            "attendance_date": date_iso,
            "session_id": session_entry["session_id"],
        }
        wfh_tracking_collection.update_one(
            tracking_key,
            {"$setOnInsert": {
                **tracking_key,
                "session_number": len(record.get("wfh_sessions") or [session_entry]),
                "registered_latitude": approved_latitude,
                "registered_longitude": approved_longitude,
                "radius_m": radius,
                "tracking_status": "gps_unavailable",
                "gps_track_enabled": True,
                "started_at": tracking_started_at,
                "gps_unavailable_since": tracking_started_at,
                "gps_outage_cycle": 1,
                "gps_unavailable_notified_stages": [],
                "gps_unavailable_notified_keys": [],
                "gps_unavailable_recipients": {},
            }},
            upsert=True,
        )
    return record, session_entry["session_id"]


@router.post("/wfh/check-in")
def wfh_check_in(
    payload: WfhAttendancePayload,
    request: Request,
    authorization: str | None = Header(default=None),
):
    _ensure_wfh_attendance_enabled()
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization, "check_in")
    user_id = str(user["_id"])
    assert_on_or_after_joining(user, company_today())
    distance, radius, approved_location_name, approved_latitude, approved_longitude, approved_location_id, challenge = _validate_wfh_biometric_attendance(
        user,
        payload,
        "check_in",
        record_success=False,
    )
    now = _wfh_event_time(challenge)
    record, _ = _save_tracked_wfh_punch(user, "check_in", payload, challenge, lambda: _apply_wfh_check_in(
        user, payload, request, now,
        (distance, radius, approved_location_name, approved_latitude, approved_longitude, approved_location_id),
    ))
    _consume_wfh_email_scope(authorization, "check_in")
    return _to_response(record, user)


def _apply_wfh_check_out(
    user: dict[str, Any],
    payload: WfhLocationPayload,
    request: Request,
    now: datetime,
    location: tuple[float, float, str, float, float, str],
    verification: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Save a WFH Check-Out once the employee has been verified.

    Shared by face verification and the manual check-out request; see
    _apply_wfh_check_in. ``payload.finish_day`` ends the workday. Returns
    the saved record and the id of the session that was closed.
    """
    user_id = str(user["_id"])
    distance, radius, approved_location_name, approved_latitude, approved_longitude, approved_location_id = location
    verified_at = now.astimezone(timezone.utc)
    date_iso = now.date().isoformat()
    active_record = attendance_collection.find_one({
        "user_id": user_id, "attendance_date": date_iso,
        "attendance_source": "WFH_FACE_GPS", "wfh_day_completed": {"$ne": True},
    })
    sessions = (active_record or {}).get("wfh_sessions") or []
    if sessions and sessions[-1].get("check_out_at") is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "There is no active WFH working session to check out.")
    if sessions:
        active_session_id = sessions[-1].get("session_id")
        session_filter = {"wfh_sessions": {"$elemMatch": {"session_id": active_session_id, "check_out_at": None}}}
    else:
        active_session_id = None
        session_filter = {"check_out_time": None}
    update_fields = {
                "check_out_time": now.strftime("%H:%M"),
                "check_out_at": verified_at,
                "wfh_attendance_state": "Completed" if payload.finish_day else "Break",
                "wfh_day_completed": bool(payload.finish_day),
                "attendance_type": "WFH",
                "check_out_latitude": payload.latitude,
                "check_out_longitude": payload.longitude,
                "check_out_distance": round(distance, 1),
                "check_out_accuracy_meters": payload.accuracy_m,
                "check_out_location_timestamp": payload.location_timestamp,
                "face_verification_status": "verified",
                "check_out_location_verified": True,
                "check_out_face_verified": True,
                "check_out_liveness_verified": True,
                "check_out_approved_home_latitude": approved_latitude,
                "check_out_approved_home_longitude": approved_longitude,
                "check_out_approved_location_id": approved_location_id,
                "check_out_approved_radius_meters": radius,
                "check_out_approved_location_name": approved_location_name,
                "check_out_verified_at": verified_at,
                "updated_at": verified_at,
                **(verification or {}).get("record", {}),
            }
    if sessions:
        update_fields["wfh_sessions.$[active].check_out_at"] = verified_at
        update_fields["wfh_sessions.$[active].check_out_time"] = now.strftime("%H:%M:%S")
        update_fields["wfh_sessions.$[active].tracking_state"] = "stopped"
        update_fields["wfh_sessions.$[active].tracking_stopped_at"] = verified_at
        # Preserve the verified device GPS coordinate for this exact session.
        update_fields["wfh_sessions.$[active].check_out_latitude"] = payload.latitude
        update_fields["wfh_sessions.$[active].check_out_longitude"] = payload.longitude
        update_fields["wfh_sessions.$[active].check_out_accuracy_meters"] = payload.accuracy_m
        for key, value in (verification or {}).get("session", {}).items():
            update_fields[f"wfh_sessions.$[active].{key}"] = value
    result = attendance_collection.update_one(
        {"user_id": user_id, "attendance_date": date_iso, "attendance_source": "WFH_FACE_GPS", "wfh_day_completed": {"$ne": True}, **session_filter},
        {"$set": update_fields},
        **({"array_filters": [{"active.session_id": active_session_id, "active.check_out_at": None}]} if sessions else {}),
    )
    if result.matched_count != 1:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "A valid WFH Check-In is required before Check-Out, or you have already checked out.",
        )
    if active_session_id:
        wfh_tracking_collection.update_one(
            {"user_id": user_id, "attendance_date": date_iso, "session_id": active_session_id},
            {"$set": {
                "tracking_status": "stopped",
                "stopped_at": verified_at,
                "stop_reason": "break" if not payload.finish_day else "checkout",
            }},
        )
        # Release the single-device GPS ownership lock at the same successful
        # Check-Out boundary so the next Check-In can register its own device.
        _release_wfh_tracking_device_lock(user_id, active_session_id, verified_at)
        wfh_location_incidents_collection.update_many(
            {"user_id": user_id, "session_id": active_session_id, "status": "active"},
            {"$set": {"status": "ended_at_checkout", "ended_at": verified_at}},
        )
    security = _record_wfh_punch_security(
        user_id, "check_out", payload, distance, request, verified_at
    )
    attendance_collection.update_one(
        {"user_id": user_id, "attendance_date": date_iso, "attendance_source": "WFH_FACE_GPS"},
        {"$set": {
            "check_out_ip_address": security["ip_address"],
            "check_out_flagged_spoof_risk": security["flagged_spoof_risk"],
            "check_out_altitude": payload.altitude,
            "check_out_speed": payload.speed,
            "check_out_browser_timezone": payload.browser_timezone,
        }},
    )
    record = attendance_collection.find_one(
        {"user_id": user_id, "attendance_date": date_iso}
    )
    if not record:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "WFH Check-Out was saved but could not be loaded.",
        )
    return record, active_session_id


@router.post("/wfh/check-out")
def wfh_check_out(
    payload: WfhAttendancePayload,
    request: Request,
    authorization: str | None = Header(default=None),
):
    _ensure_wfh_attendance_enabled()
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization, "check_out")
    user_id = str(user["_id"])
    assert_on_or_after_joining(user, company_today())
    distance, radius, approved_location_name, approved_latitude, approved_longitude, approved_location_id, challenge = _validate_wfh_biometric_attendance(
        user,
        payload,
        "check_out",
        record_success=False,
    )
    now = _wfh_event_time(challenge)
    record, _ = _save_tracked_wfh_punch(user, "check_out", payload, challenge, lambda: _apply_wfh_check_out(
        user, payload, request, now,
        (distance, radius, approved_location_name, approved_latitude, approved_longitude, approved_location_id),
    ))
    _consume_wfh_email_scope(authorization, "check_out")
    return _to_response(record, user)


# ---------------------------------------------------------------------------
# GET /api/attendance
# ---------------------------------------------------------------------------

@router.get(
    "",
    response_model=list[AttendanceResponse],
)
def list_attendance(
    attendance_date: str = Query(...),
    authorization: str | None = Header(
        default=None
    ),
):
    """
    Get attendance for a particular date.

    Leave is lazily synchronized before records are returned.
    """

    _require_hr_admin(
        authorization,
        "Only HR Admin or Administrator can manage attendance",
    )

    selected = _validate_date(
        attendance_date
    )

    today = company_today()

    # Future dates never show attendance or leave.
    if selected > today:
        return []

    # Automatically create approved Leave attendance
    # for the selected date if necessary.
    _sync_leave_for_date(
        attendance_date
    )

    records = list(
        attendance_collection.find(
            {
                "attendance_date": attendance_date,
            }
        ).sort(
            "created_at",
            -1,
        )
    )

    object_ids = [
        ObjectId(r["user_id"])
        for r in records
        if ObjectId.is_valid(
            r.get("user_id", "")
        )
    ]

    users = {
        str(u["_id"]): u
        for u in users_collection.find(
            {
                "_id": {
                    "$in": object_ids
                }
            }
        )
    }

    response_rows = []
    for record in records:
        record_user_id = record.get("user_id")
        if record_user_id not in users:
            continue
        row = _to_response(record, users[record_user_id])
        # Attach the same shared interval calculation used by the detailed views.
        daily = _calculate_daily_attendance(
            record_user_id,
            selected,
            users[record_user_id],
        )
        row.update(daily)
        # The daily calculation echoes the stored status; keep the effective one
        # (Present without a Check-Out is an Attendance Issue).
        row["status"] = record_effective_status(record) or row.get("status")
        permission_map = _collect_permissions(record_user_id, selected.isoformat(), (selected + timedelta(days=1)).isoformat(), {selected.isoformat(): record})
        permission_entries = permission_map.get(selected.isoformat(), [])
        permission_minutes = _union_minutes([entry["_interval"] for entry in permission_entries])
        check_in = daily.get("first_check_in") or record.get("check_in_time")
        check_out = daily.get("last_check_out") or record.get("check_out_time")
        # Add only approved permission minutes outside the actual check-in/out
        # span. Permission already covered by the attendance duration must not
        # be counted a second time.
        permission_additional = permission_minutes_outside_total_duration(
            [entry["_interval"] for entry in permission_entries],
            check_in,
            check_out,
        )
        effective_minutes = effective_working_minutes(
            daily.get("working_minutes"), permission_additional
        )
        completed = bool(selected < company_today() or (check_out and daily.get("attendance_state") != "In Progress"))
        half = classify_half_day(
            total_duration_minutes=_attendance_qualifying_duration(daily),
            permission_intervals=[entry["_interval"] for entry in permission_entries],
            recalculated_base=_is_automatic_attendance_record(record),
            half_day_threshold_minutes=int(daily.get("half_day_working_duration") or 0),
            scheduled_start=daily.get("scheduled_work_start_time"),
            scheduled_end=daily.get("scheduled_work_end_time"),
            check_in=check_in, check_out=check_out, day_completed=completed,
            base_status=record.get("status") or "Not Marked",
            leave_day_part=record.get("leave_day_part"),
            leave_is_full_day=bool(record.get("status") == "Leave" and (record.get("leave_day_part") or "full_day") == "full_day"),
            working_intervals=daily.get("working_intervals") or [],
        )
        if record.get("first_half_status") and record.get("second_half_status") and _preserve_saved_half_day_status(record):
            half.update(combine_half_day_statuses(record["first_half_status"], record["second_half_status"]))
            half["half_day_eligibility"] = record.get("half_day_eligibility")
            half["actual_working_minutes"] = record.get("actual_working_minutes", effective_minutes)
        issue = attendance_issue(
            check_in, check_out, daily.get("working_intervals") or [],
            attendance_date=selected, now=company_now(),
            scheduled_start=daily.get("scheduled_work_start_time"),
            scheduled_end=daily.get("scheduled_work_end_time"),
        )
        early, late = _going_by_minutes(check_out, daily.get("scheduled_work_end_time"))
        row.update({**half, **issue,
            "actual_elapsed_minutes": int(daily.get("elapsed_minutes") or 0),
            "total_duration_minutes": int(daily.get("elapsed_minutes") or 0),
            "total_duration": _format_duration(int(daily.get("elapsed_minutes") or 0)),
            "effective_working_minutes": effective_minutes,
            "permission_total_minutes": permission_minutes,
            "early_going_by_minutes": early, "late_going_by_minutes": late,
            "early_going_by": _format_duration(early) if early is not None else "—",
            "late_going_by": _format_duration(late) if late is not None else "—",
        })
        calculated_status = row.get("status") or "Not Marked"
        _status_override = half_day_status_override(
            half,
            total_duration_minutes=_attendance_qualifying_duration(daily),
            half_day_threshold_minutes=int(daily.get("half_day_working_duration") or 0),
            check_in=check_in, check_out=check_out, day_completed=completed,
            current_status=calculated_status,
            recalculated=_is_automatic_attendance_record(record),
        )
        if _status_override:
            calculated_status = _status_override
        row["calculated_attendance_status"] = calculated_status
        response_rows.append(row)
    return response_rows


# ---------------------------------------------------------------------------
# POST /api/attendance
# ---------------------------------------------------------------------------

@router.post(
    "",
    response_model=AttendanceResponse,
)
def save_attendance(
    payload: AttendanceCreate,
    authorization: str | None = Header(
        default=None
    ),
):
    """
    Create/update attendance.

    Supported statuses:
        Present
        Absent
        Holiday
        Leave

    Leave is special:
        - It must correspond to an approved leave.
        - Leave metadata is resolved from MongoDB.
        - Frontend cannot fake leave information.
        - Full-day approved leave cannot be changed to another status.
        - Saving Leave itself is idempotent and succeeds.
    """

    admin = _require_hr_admin(
        authorization,
        "Only HR Admin or Administrator can mark attendance",
    )

    attendance_status = (
        payload.status.strip().capitalize()
    )

    # ------------------------------------------------------------------
    # Validate status
    # ------------------------------------------------------------------

    if attendance_status not in {
        "Present",
        "Absent",
        "Holiday",
        "Leave",
    }:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Status must be Present, Absent, Holiday or Leave",
        )

    # ------------------------------------------------------------------
    # Validate date
    # ------------------------------------------------------------------

    selected = _validate_date(
        payload.attendance_date
    )

    today = company_today()

    if selected != today:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "The Daily Attendance page can modify the current date only. Use Historical Attendance Modification for eligible previous months.",
        )

    # ------------------------------------------------------------------
    # Validate user
    # ------------------------------------------------------------------

    if not ObjectId.is_valid(
        payload.user_id
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Invalid user ID",
        )

    user = users_collection.find_one(
        {
            "_id": ObjectId(
                payload.user_id
            )
        }
    )

    if not user:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "User not found",
        )

    user_id = str(user["_id"])
    employee_id_for_lock = str(user.get("employee_id") or "")
    payroll_row = db["monthly_payroll_records"].find_one({"employee_id": employee_id_for_lock, "period": selected.strftime("%Y-%m")}, {"status": 1}) if employee_id_for_lock else None
    payroll_status = (payroll_row or {}).get("status")
    if payroll_status in {"Approved", "Processed", "Paid"}:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Attendance editing is unavailable because payroll for {selected.strftime('%B %Y')} has already reached {payroll_status} status.")

    assert_on_or_after_joining(user, selected)
    if not payload.remove_permission and (payload.permission_start_time or payload.permission_end_time):
        if not payload.permission_start_time or not payload.permission_end_time:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Both Permission start and end times are required.")
        _validate_time(payload.permission_start_time, "Permission start")
        _validate_time(payload.permission_end_time, "Permission end")
        if payload.permission_end_time <= payload.permission_start_time:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Permission end time must be later than start time.")

    # ------------------------------------------------------------------
    # Find approved leave for this employee/date
    # ------------------------------------------------------------------

    approved_leaves = _approved_leaves_for_date(
        payload.attendance_date,
        user_id,
    )

    # There should normally be one approved leave.
    # Use the first valid approved request.
    approved_leave = (
        approved_leaves[0]
        if approved_leaves
        else None
    )

    # ------------------------------------------------------------------
    # LEAVE SAVE
    # ------------------------------------------------------------------

    if attendance_status == "Leave":

        # IMPORTANT:
        # Leave cannot be created manually without an approved
        # leave request in the Leave module.
        if not approved_leave:

            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "No approved leave exists for this employee on the selected date.",
            )

        now = datetime.now(
            timezone.utc
        )

        marked_by = str(
            admin["_id"]
        )

        key = {
            "user_id": user_id,
            "attendance_date": payload.attendance_date,
        }

        leave_fields = (
            _build_leave_attendance_fields(
                approved_leave,
                now,
            )
        )

        # Keep HR admin as the person who explicitly saved it.
        leave_fields["marked_by"] = marked_by
        existing_leave_attendance = attendance_collection.find_one(key)
        leave_fields["attendance_source"] = "MANUAL"
        leave_fields["attendance_type"] = "OFFICE"

        try:
            attendance_collection.update_one(
                key,
                {
                    "$set": leave_fields,
                    "$setOnInsert": {
                        "employee_id": user.get(
                            "employee_id",
                            "",
                        ),
                        "created_at": now,
                    },
                    **(
                        {
                            "$unset": {
                                "first_punch": "",
                                "last_punch": "",
                                "last_essl_sync_at": "",
                                "last_essl_sync_id": "",
                            }
                        }
                        if existing_leave_attendance
                        and existing_leave_attendance.get("attendance_source") == "ESSL"
                        else {}
                    ),
                },
                upsert=True,
            )

        except DuplicateKeyError:
            # Safe retry in case two requests arrive together.
            attendance_collection.update_one(
                key,
                {
                    "$set": leave_fields,
                    **(
                        {
                            "$unset": {
                                "first_punch": "",
                                "last_punch": "",
                                "last_essl_sync_at": "",
                                "last_essl_sync_id": "",
                            }
                        }
                        if existing_leave_attendance
                        and existing_leave_attendance.get("attendance_source") == "ESSL"
                        else {}
                    ),
                },
            )

        if (
            existing_leave_attendance
            and existing_leave_attendance.get("attendance_source") == "ESSL"
        ):
            audit_logs_collection.insert_one(
                {
                    "user_id": marked_by,
                    "action": "attendance.manual_override",
                    "old_value": {
                        "attendance_id": str(existing_leave_attendance["_id"]),
                        "user_id": user_id,
                        "attendance_date": payload.attendance_date,
                        "status": existing_leave_attendance.get("status"),
                        "check_in_time": existing_leave_attendance.get("check_in_time"),
                        "check_out_time": existing_leave_attendance.get("check_out_time"),
                        "attendance_source": "ESSL",
                    },
                    "new_value": {
                        "attendance_date": payload.attendance_date,
                        "status": "Leave",
                        "attendance_source": "MANUAL",
                    },
                    "timestamp": now,
                }
            )

        record = attendance_collection.find_one(
            key
        )

        if not record:
            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Unable to save Leave attendance.",
            )

        old_leave_status = (existing_leave_attendance or {}).get("status")
        old_leave_type = (existing_leave_attendance or {}).get("leave_type_code")
        if old_leave_status != "Leave" or old_leave_type != record.get("leave_type_code"):
            try:
                change_details = {"status": {"before": old_leave_status or "Not Marked", "after": "Leave"}}
                if old_leave_type != record.get("leave_type_code"):
                    change_details["leave_type"] = {"before": old_leave_type, "after": record.get("leave_type_code")}
                db["attendance_modification_history"].insert_one({
                    "user_id": user_id, "employee_id": user.get("employee_id", ""), "employee_name": user.get("name", ""),
                    "attendance_date": payload.attendance_date, "changes": change_details,
                    "reason": (payload.modification_reason or "Attendance leave correction by HR Admin").strip(),
                    "modified_by": marked_by, "modified_by_name": admin.get("name") or admin.get("work_email") or "HR Admin",
                    "modified_by_role": str(admin.get("role") or ""), "modified_at": now,
                })
                from app.notifications import create_system_notification
                create_system_notification(
                    title="Employee Attendance Modified",
                    message=f"Your attendance record for {payload.attendance_date} was changed from {old_leave_status or 'Not Marked'} to Leave by HR Admin. Leave type: {record.get('leave_type_code') or 'Approved Leave'}. Reason: {(payload.modification_reason or 'Attendance leave correction').strip()}",
                    validity=timedelta(days=90), event_key=f"attendance-admin-leave-edit:{user_id}:{payload.attendance_date}:{now.isoformat()}",
                    user_ids=[user_id],
                )
            except Exception:
                logger.exception("Leave attendance was saved but its audit/notification could not be created")

        return _to_response(record, user)

    # ------------------------------------------------------------------
    # FULL-DAY LEAVE LOCK
    # ------------------------------------------------------------------

    if approved_leave:

        day_part = approved_leave.get(
            "day_part",
            "full_day",
        )

        if day_part == "full_day":

            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Employee is on approved full-day leave. Cancel the leave to change attendance.",
            )

    # ------------------------------------------------------------------
    # Present validation
    # ------------------------------------------------------------------

    check_in_time = None
    check_out_time = None

    if attendance_status == "Present":

        if not payload.check_in_time:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Check-in time is required for Present attendance",
            )

        _validate_time(
            payload.check_in_time,
            "check-in",
        )

        check_in_time = (
            payload.check_in_time
        )

        if payload.check_out_time:

            _validate_time(
                payload.check_out_time,
                "check-out",
            )

            if (
                payload.check_out_time
                < payload.check_in_time
            ):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "Check-out time cannot be earlier than check-in time",
                )

            check_out_time = (
                payload.check_out_time
            )

        # Today cannot contain future attendance times.
        if selected == today:

            current_time = (
                company_now().strftime(
                    "%H:%M"
                )
            )

            if (
                payload.check_in_time
                > current_time
            ):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "Check-in time cannot be in the future",
                )

            if (
                payload.check_out_time
                and payload.check_out_time
                > current_time
            ):
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST,
                    "Check-out time cannot be in the future",
                )

    # ------------------------------------------------------------------
    # Absent / Holiday
    # ------------------------------------------------------------------

    if attendance_status in {
        "Absent",
        "Holiday",
    }:
        check_in_time = None
        check_out_time = None

    # ------------------------------------------------------------------
    # Save normal attendance
    # ------------------------------------------------------------------

    now = datetime.now(
        timezone.utc
    )

    marked_by = str(
        admin["_id"]
    )

    key = {
        "user_id": user_id,
        "attendance_date": payload.attendance_date,
    }

    existing_attendance = attendance_collection.find_one(key)
    values = {
        "status": attendance_status,
        "check_in_time": check_in_time,
        "check_out_time": check_out_time,
        "marked_by": marked_by,
        "attendance_source": "MANUAL",
        "attendance_type": (existing_attendance or {}).get("attendance_type") or "OFFICE",
        "updated_at": now,
    }
    permission_before = (existing_attendance or {}).get("approved_permission")
    if payload.remove_permission:
        values["approved_permission"] = None
    elif payload.permission_start_time and payload.permission_end_time:
        requested_permission = {
            "start_time": payload.permission_start_time,
            "end_time": payload.permission_end_time,
            "reason": (payload.permission_reason or "Updated by HR Admin").strip(),
        }
        current_permission = permission_before or {}
        if any(current_permission.get(field) != value for field, value in requested_permission.items()):
            values["approved_permission"] = {
                **requested_permission,
                "approved_by": marked_by,
                "approved_at": now,
                "source": "HR_ADMIN_ATTENDANCE_EDIT",
            }

    # If an approved half-day leave previously created a Leave
    # record and HR changes it to Present/Absent/Holiday,
    # remove the old leave metadata.
    if approved_leave:
        values.update(
            {
                "leave_request_id": None,
                "leave_day_part": None,
                "leave_type_code": None,
            }
        )

    try:

        attendance_collection.update_one(
            key,
            {
                "$set": values,
                "$setOnInsert": {
                    "employee_id": user.get(
                        "employee_id",
                        "",
                    ),
                    "created_at": now,
                },
                **(
                    {
                        "$unset": {
                            "first_punch": "",
                            "last_punch": "",
                            "last_essl_sync_at": "",
                            "last_essl_sync_id": "",
                        }
                    }
                    if existing_attendance
                    and existing_attendance.get("attendance_source") == "ESSL"
                    else {}
                ),
            },
            upsert=True,
        )

    except DuplicateKeyError:

        update_values = {"$set": values}
        if existing_attendance and existing_attendance.get("attendance_source") == "ESSL":
            update_values["$unset"] = {
                "first_punch": "",
                "last_punch": "",
                "last_essl_sync_at": "",
                "last_essl_sync_id": "",
            }
        attendance_collection.update_one(key, update_values)

    # Preserve an immutable before/after record for every HR Admin correction.
    changed_fields = {}
    before_values = existing_attendance or {}
    for field, new_value in (("status", attendance_status), ("check_in_time", check_in_time), ("check_out_time", check_out_time)):
        old_value = before_values.get(field)
        if old_value != new_value:
            changed_fields[field] = {"before": old_value, "after": new_value}
    if permission_before != values.get("approved_permission", permission_before):
        changed_fields["permission"] = {"before": permission_before, "after": values.get("approved_permission")}
    if changed_fields:
        try:
            db["attendance_modification_history"].insert_one({
                "user_id": user_id, "employee_id": user.get("employee_id", ""),
                "employee_name": user.get("name", ""), "attendance_date": payload.attendance_date,
                "changes": changed_fields, "reason": (payload.modification_reason or payload.permission_reason or "Attendance correction by HR Admin").strip(),
                "modified_by": marked_by, "modified_by_name": admin.get("name") or admin.get("work_email") or "HR Admin",
                "modified_by_role": str(admin.get("role") or ""), "modified_at": now,
            })
            audit_logs_collection.insert_one({
                "user_id": marked_by, "action": "attendance.admin_modified",
                "old_value": {"user_id": user_id, "attendance_date": payload.attendance_date, "changes": {k: v["before"] for k, v in changed_fields.items()}},
                "new_value": {"user_id": user_id, "attendance_date": payload.attendance_date, "changes": {k: v["after"] for k, v in changed_fields.items()}},
                "timestamp": now,
            })
            from app.notifications import create_system_notification
            lines = []
            for field, change in changed_fields.items():
                if field == "permission":
                    before = change["before"] or {}
                    after = change["after"] or {}
                    before_text = f"{before.get('start_time', '')}–{before.get('end_time', '')}" if before else "None"
                    after_text = f"{after.get('start_time', '')}–{after.get('end_time', '')}" if after else "None (removed)"
                    lines.append(f"Permission: {before_text} → {after_text}")
                else:
                    lines.append(f"{field.replace('_', ' ').title()}: {change['before'] or '—'} → {change['after'] or '—'}")
            create_system_notification(
                title="Employee Attendance Modified",
                message=f"Your attendance record for {payload.attendance_date} was modified by HR Admin.\n" + "\n".join(lines) + f"\nReason: {(payload.modification_reason or payload.permission_reason or 'Attendance correction').strip()}",
                validity=timedelta(days=90), event_key=f"attendance-admin-edit:{user_id}:{payload.attendance_date}:{now.isoformat()}",
                user_ids=[user_id],
            )
        except Exception:
            logger.exception("Attendance was saved but audit/notification creation failed for %s %s", user_id, payload.attendance_date)

    # A calculated payroll is a draft; mark it outdated so it must be recalculated before approval.
    if payroll_status == "Calculated" and employee_id_for_lock:
        db["monthly_payroll_records"].update_one(
            {"employee_id": employee_id_for_lock, "period": selected.strftime("%Y-%m"), "status": "Calculated"},
            {"$set": {"attendance_outdated": True, "attendance_outdated_at": now, "attendance_outdated_reason": "Attendance was modified by HR Admin."}, "$addToSet": {"attendance_outdated_dates": payload.attendance_date}},
        )

    if existing_attendance and existing_attendance.get("attendance_source") == "ESSL":
        audit_logs_collection.insert_one(
            {
                "user_id": marked_by,
                "action": "attendance.manual_override",
                "old_value": {
                    "attendance_id": str(existing_attendance["_id"]),
                    "user_id": user_id,
                    "attendance_date": payload.attendance_date,
                    "status": existing_attendance.get("status"),
                    "check_in_time": existing_attendance.get("check_in_time"),
                    "check_out_time": existing_attendance.get("check_out_time"),
                    "attendance_source": existing_attendance.get(
                        "attendance_source"
                    ),
                },
                "new_value": {
                    "attendance_date": payload.attendance_date,
                    "status": attendance_status,
                    "check_in_time": check_in_time,
                    "check_out_time": check_out_time,
                    "attendance_source": "MANUAL",
                },
                "timestamp": now,
            }
        )

    # ------------------------------------------------------------------
    # Return saved MongoDB record
    # ------------------------------------------------------------------

    record = attendance_collection.find_one(
        key
    )

    if not record:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "Unable to save attendance.",
        )

    return _to_response(
        record,
        user,
    )


# ---------------------------------------------------------------------------
# Historical attendance: read from joining month; modify previous three completed months and prior dates in the current month
# ---------------------------------------------------------------------------

class HistoricalAttendanceUpdate(BaseModel):
    user_id: str
    attendance_date: str
    status: str
    check_in_time: str | None = None
    check_out_time: str | None = None
    first_half_status: str | None = None
    second_half_status: str | None = None
    first_half_check_in_time: str | None = None
    first_half_check_out_time: str | None = None
    second_half_check_in_time: str | None = None
    second_half_check_out_time: str | None = None
    permission_start_time: str | None = None
    permission_end_time: str | None = None
    permission_reason: str | None = None
    modification_reason: str = Field(min_length=3, max_length=500)
    expected_updated_at: datetime | None = None
    remove_permission: bool = False


def _historical_month_window(today: date) -> tuple[date, date]:
    current_start = date(today.year, today.month, 1)
    month_index = today.year * 12 + today.month - 1 - 3
    allowed_start = date(month_index // 12, month_index % 12 + 1, 1)
    return allowed_start, current_start


def _validate_historical_read_month(user: dict[str, Any], year: int, month: int) -> tuple[date, date]:
    today = company_today()
    if month < 1 or month > 12 or year < 2000:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid month or year.")
    selected_start = date(year, month, 1)
    current_start = date(today.year, today.month, 1)
    joining_value = user.get("joining_date")
    if isinstance(joining_value, datetime):
        joining_value = joining_value.date()
    elif isinstance(joining_value, str):
        try:
            joining_value = date.fromisoformat(joining_value[:10])
        except ValueError:
            joining_value = None
    if selected_start > current_start or (joining_value and selected_start < date(joining_value.year, joining_value.month, 1)):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a month between the employee's joining month and the current month.")
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return selected_start, end


def _require_historical_attendance_permission(authorization: str | None) -> dict[str, Any]:
    """Require an explicit role permission; HR Admin role alone is not sufficient."""
    actor = _require_hr_admin(
        authorization,
        "Only an authorized HR Admin or Administrator can modify historical attendance.",
    )
    role_id = str(actor.get("role_id") or str(actor.get("role") or "").strip().lower().replace(" ", "_"))
    permission_names = {
        "attendance.historical.modify",
        "historical_attendance.modify",
        "attendance_modify_historical",
    }
    assigned = False
    if role_id:
        assigned = db["permissions"].find_one({
            "role_id": role_id,
            "permission": {"$in": list(permission_names)},
        }) is not None
    user_permissions = actor.get("permissions") or []
    if isinstance(user_permissions, dict):
        assigned = assigned or bool(user_permissions.get("attendance.historical.modify"))
    elif isinstance(user_permissions, list):
        assigned = assigned or bool(permission_names.intersection({str(x) for x in user_permissions}))
    if not assigned:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Historical attendance modification permission is not assigned to your role. Ask the system administrator to grant attendance.historical.modify.",
        )
    return actor


def _validate_historical_month(year: int, month: int) -> tuple[date, date]:
    today = company_today()
    if month < 1 or month > 12 or year < 2000:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid month or year.")
    start, current_start = _historical_month_window(today)
    selected_start = date(year, month, 1)
    if selected_start < start or selected_start > current_start:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Attendance modification is available for previous dates in the current month and the previous three completed months. Today and future dates are view-only.",
        )
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return selected_start, end


@router.get("/historical/user/{user_id}")
def get_historical_attendance_month(
    user_id: str,
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(default=None),
):
    _require_historical_attendance_permission(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one({"_id": ObjectId(user_id), "is_active": True})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active employee not found.")
    start, end = _validate_historical_read_month(employee, year, month)
    employee_id = str(employee.get("employee_id") or "")
    payroll = db["monthly_payroll_records"].find_one(
        {"employee_id": employee_id, "period": f"{year:04d}-{month:02d}"}, {"status": 1}
    ) if employee_id else None
    payroll_status = (payroll or {}).get("status")
    payroll_locked = payroll_status in {"Approved", "Processed", "Paid"}
    if not payroll_locked:
        _sync_leave_for_user_range(user_id, start.isoformat(), (end - timedelta(days=1)).isoformat())
    records = {
        str(item.get("attendance_date", ""))[:10]: item
        for item in attendance_collection.find({
            "user_id": user_id,
            "attendance_date": {"$gte": start.isoformat(), "$lt": end.isoformat()},
        })
    }
    # Reuse the Leave module's canonical holiday calendar and company weekly-off policy.
    from app.leave import _holiday_dates
    holidays = _holiday_dates(employee, start, end - timedelta(days=1))
    rows = []
    modifiable_start, current_month_start = _historical_month_window(company_today())
    month_in_edit_window = modifiable_start <= start <= current_month_start
    today = company_today()
    cursor = start
    while cursor < end and cursor <= today:
        date_iso = cursor.isoformat()
        record = records.get(date_iso) or {}
        details = _calculate_daily_attendance(user_id, cursor, employee)
        permission = record.get("approved_permission") or {}
        day_check_in = details.get("first_check_in") or record.get("check_in_time")
        day_check_out = details.get("last_check_out") or record.get("check_out_time")
        permission_map = _collect_permissions(
            user_id, date_iso, (cursor + timedelta(days=1)).isoformat(), {date_iso: record}
        )
        permission_entries = permission_map.get(date_iso, [])
        permission_additional_minutes = permission_minutes_outside_total_duration(
            [entry["_interval"] for entry in permission_entries], day_check_in, day_check_out
        )
        effective_minutes = effective_working_minutes(
            int(details.get("working_minutes") or 0), permission_additional_minutes
        )
        half = classify_half_day(
            total_duration_minutes=_attendance_qualifying_duration(details),
            permission_intervals=[entry["_interval"] for entry in permission_entries],
            recalculated_base=_is_automatic_attendance_record(record),
            half_day_threshold_minutes=int(details.get("half_day_working_duration") or 0),
            scheduled_start=details.get("scheduled_work_start_time"),
            scheduled_end=details.get("scheduled_work_end_time"),
            check_in=day_check_in,
            check_out=day_check_out,
            day_completed=cursor < today or bool(day_check_out and details.get("attendance_state") != "In Progress"),
            base_status=record.get("status") or details.get("status") or "Not Marked",
            leave_day_part=record.get("leave_day_part"),
            leave_is_full_day=bool(record.get("status") == "Leave" and (record.get("leave_day_part") or "full_day") == "full_day"),
            working_intervals=details.get("working_intervals") or [],
        )
        if record.get("first_half_status") and record.get("second_half_status") and _preserve_saved_half_day_status(record):
            half.update(combine_half_day_statuses(record["first_half_status"], record["second_half_status"]))
            half["half_day_eligibility"] = record.get("half_day_eligibility")
        if record.get("first_half_status") and record.get("second_half_status") and _preserve_saved_half_day_status(record):
            status_value = record.get("status") or half.get("status") or "Not Marked"
        elif record.get("status") in {"Leave", "Medical Leave", "Holiday", "Weekly Off", "Permission", "Not Applicable"}:
            status_value = record["status"]
        elif cursor in holidays:
            status_value = "Holiday"
        else:
            status_value = record.get("status") or details.get("status") or "Not Marked"
            _status_override = half_day_status_override(
                half,
                total_duration_minutes=_attendance_qualifying_duration(details),
                half_day_threshold_minutes=int(details.get("half_day_working_duration") or 0),
                check_in=day_check_in, check_out=day_check_out,
                day_completed=cursor < today or bool(day_check_out and details.get("attendance_state") != "In Progress"),
                current_status=status_value,
                recalculated=_is_automatic_attendance_record(record),
            )
            if _status_override:
                status_value = _status_override

        # Historical ESSL/WFH attendance is recalculated with the same current
        # half-day classifier used by daily attendance. Persist only automatic,
        # non-admin-modified records and never touch payroll-finalized months.
        # Manual/approved attendance remains authoritative.
        if (
            not payroll_locked
            and record
            and record.get("attendance_source") in {"ESSL", "WFH_FACE_GPS", "WFH_AUTO_ABSENT"}
            and not record.get("hr_admin_modified")
            and status_value not in {"Leave", "Medical Leave", "Holiday", "Weekly Off", "Permission", "Not Applicable"}
        ):
            recalc_fields = {
                "status": status_value,
                "half_day_present": half.get("half_day_present"),
                "half_day_present_side": half.get("half_day_present_side"),
                "half_day_eligibility": half.get("half_day_eligibility"),
                "first_half_status": half.get("first_half_status"),
                "second_half_status": half.get("second_half_status"),
                "actual_working_minutes": int(details.get("working_minutes") or 0),
                "half_day_working_duration": int(details.get("half_day_working_duration") or 0),
                "attendance_calculation_updated_at": datetime.now(timezone.utc),
                "attendance_calculation_version": "current",
                "updated_at": datetime.now(timezone.utc),
            }
            attendance_collection.update_one(
                {"_id": record["_id"], "user_id": user_id, "attendance_date": date_iso,
                 "attendance_source": record.get("attendance_source"), "hr_admin_modified": {"$ne": True}},
                {"$set": recalc_fields},
            )
            record.update(recalc_fields)

        rows.append({
            "attendance_date": date_iso,
            "status": (
                "Casual Leave (CL)" if record.get("leave_type_code") == "CL"
                else "Medical Leave (ML)" if record.get("leave_type_code") == "ML"
                else status_value
            ),
            "check_in_time": _attendance_clock_hhmm(record.get("check_in_time") or details.get("first_check_in")),
            "check_out_time": _attendance_clock_hhmm(record.get("check_out_time") or details.get("last_check_out")),
            **half,
            "first_half_check_in_time": _attendance_clock_hhmm(record.get("first_half_check_in_time")),
            "first_half_check_out_time": _attendance_clock_hhmm(record.get("first_half_check_out_time")),
            "second_half_check_in_time": _attendance_clock_hhmm(record.get("second_half_check_in_time")),
            "second_half_check_out_time": _attendance_clock_hhmm(record.get("second_half_check_out_time")),
            # Same current calculation as the daily and monthly views. Payroll-locked
            # months are displayed with it too but are never written (see above).
            "first_half_status": half.get("first_half_status"),
            "second_half_status": half.get("second_half_status"),
            "half_day_present": half.get("half_day_present"),
            "half_day_present_side": half.get("half_day_present_side"),
            "half_day_eligibility": half.get("half_day_eligibility", record.get("half_day_eligibility")),
            "half_day_review_required": bool(half.get("half_day_review_required")),
            "actual_working_minutes": record.get("actual_working_minutes", details.get("working_minutes")),
            "attendance_source": record.get("attendance_source"),
            "wfh_manual": wfh_manual_summary(record),
            "attendance_type": record.get("attendance_type"),
            "permission_start_time": _attendance_clock_hhmm(permission.get("start_time")),
            "permission_end_time": _attendance_clock_hhmm(permission.get("end_time")),
            "permission_reason": permission.get("reason"),
            "working_duration": details.get("working_duration") or details.get("total_working_duration") or "0h 00m",
            "working_minutes": int(details.get("working_minutes") or 0),
            "total_duration": _format_duration(int(details.get("elapsed_minutes") or ((details.get("working_minutes") or 0) + (details.get("outside_minutes") or 0)))),
            "scheduled_work_start_time": details.get("scheduled_work_start_time") or "",
            "scheduled_work_end_time": details.get("scheduled_work_end_time") or "",
            "half_day_working_duration_text": details.get("half_day_working_duration_text") or "",
            "half_day_threshold_met": bool(details.get("half_day_working_duration") and _attendance_qualifying_duration(details) >= int(details.get("half_day_working_duration") or 0)),
            "break_duration": details.get("break_duration") or "0h 00m",
            "outside_duration": details.get("outside_duration") or "0h 00m",
            "working_intervals": details.get("working_intervals") or [],
            "break_intervals": details.get("break_intervals") or [],
            "attendance_state": details.get("attendance_state"),
            "updated_at": record.get("updated_at"),
            "is_before_joining": bool(employee.get("joining_date") and date_iso < str(employee.get("joining_date"))[:10]),
            "payroll_status": payroll_status,
            "payroll_locked": payroll_locked,
            "can_modify": bool(month_in_edit_window and not payroll_locked and cursor <= today and not (employee.get("joining_date") and date_iso < str(employee.get("joining_date"))[:10])),
        })
        cursor += timedelta(days=1)
    return {
        "employee": {"user_id": user_id, "employee_id": employee.get("employee_id", ""), "name": employee.get("name", "")},
        "year": year,
        "month": month,
        "records": rows,
    }


@router.get("/historical/user/{user_id}/leave-balance")
def get_historical_leave_balance(
    user_id: str,
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(default=None),
):
    _require_historical_attendance_permission(authorization)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one({"_id": ObjectId(user_id), "is_active": True})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active employee not found.")
    _validate_historical_read_month(employee, year, month)
    from app import leave as leave_module
    cl_type = db["leave_types"].find_one({"code": "CL", "is_active": True})
    ml_type = db["leave_types"].find_one({"code": "ML", "is_active": True})
    cl_entitlement = cl_used = cl_pending = 0.0
    if cl_type:
        policy = leave_module._get_policy(str(cl_type["_id"])) or {}
        cl_entitlement = min(float(policy.get("monthly_entitlement", 0) or 0), 1.0)
        cl_used, cl_pending = leave_module._monthly_leave_usage(user_id, str(cl_type["_id"]), year, month)
        start = date(year, month, 1)
        end = date(year + (month == 12), month % 12 + 1, 1)
        cl_used += attendance_collection.count_documents({
            "user_id": user_id, "attendance_date": {"$gte": start.isoformat(), "$lt": end.isoformat()},
            "leave_type_code": "CL", "attendance_source": {"$in": ["HISTORICAL_ATTENDANCE_CORRECTION", "ATTENDANCE_REQUEST"]},
        })
    ml = leave_module._ml_cycle_balance(employee, company_today())
    ml_attendance_used = attendance_collection.count_documents({
        "user_id": user_id, "attendance_date": {"$gte": ml["cycle_start"], "$lt": ml["cycle_end"]},
        "leave_type_code": "ML", "attendance_source": {"$in": ["HISTORICAL_ATTENDANCE_CORRECTION", "ATTENDANCE_REQUEST"]},
    })
    cl_request_pending = sum(
        1 for req in db["attendance_requests"].find({"user_id": user_id, "status": {"$in": ["pending", "processing"]}, "periods": f"{year:04d}-{month:02d}"}, {"dates": 1})
        for item in req.get("dates", []) if str(item.get("attendance_date", "")).startswith(f"{year:04d}-{month:02d}") and item.get("requested_status") == "Casual Leave"
    )
    ml_request_pending = sum(
        1 for req in db["attendance_requests"].find({"user_id": user_id, "status": {"$in": ["pending", "processing"]}}, {"dates": 1})
        for item in req.get("dates", []) if ml["cycle_start"] <= str(item.get("attendance_date", "")) < ml["cycle_end"] and item.get("requested_status") == "Medical Leave"
    )
    return {
        "cl": {"entitlement": cl_entitlement, "used": round(cl_used, 2), "pending": round(cl_pending, 2),
               "available": round(max(cl_entitlement - cl_used - cl_pending - cl_request_pending, 0), 2), "year": year, "month": month},
        "ml": {"credited": ml["credited"], "used": round(ml["used"] + ml_attendance_used, 2), "pending": round(ml["pending"] + ml_request_pending, 2),
               "available": round(max(ml["available"] - ml_attendance_used - ml_request_pending, 0), 2),
               "cycle_start": ml["cycle_start"], "cycle_end": ml["cycle_end_display"]},
    }


@router.get("/historical/user/{user_id}/history")
def get_historical_attendance_audit_history(
    user_id: str,
    attendance_date: str = Query(...),
    authorization: str | None = Header(default=None),
):
    _require_historical_attendance_permission(authorization)
    selected = _validate_date(attendance_date)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one({"_id": ObjectId(user_id), "is_active": True})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active employee not found.")
    _validate_historical_read_month(employee, selected.year, selected.month)
    rows = list(db["attendance_modification_history"].find({
        "user_id": user_id,
        "attendance_date": selected.isoformat(),
    }).sort("modified_at", -1))
    # Resolve display names for the actors and permission approvers so the UI
    # never has to show raw user ids. Leave-correction rows were saved without
    # the actor's name.
    def permission_pairs(changes: Any):
        permission = changes.get("permission") if isinstance(changes, dict) else None
        for side in ("before", "after"):
            value = permission.get(side) if isinstance(permission, dict) else None
            if isinstance(value, dict):
                yield value

    wanted_ids = set()
    for row in rows:
        if not row.get("modified_by_name") and row.get("modified_by"):
            wanted_ids.add(str(row["modified_by"]))
        for permission in permission_pairs(row.get("changes")):
            if permission.get("approved_by"):
                wanted_ids.add(str(permission["approved_by"]))
    user_names = {
        str(item["_id"]): item.get("name") or item.get("work_email") or ""
        for item in users_collection.find(
            {"_id": {"$in": [ObjectId(value) for value in wanted_ids if ObjectId.is_valid(value)]}},
            {"name": 1, "work_email": 1},
        )
    } if wanted_ids else {}
    result = []
    for row in rows:
        modified_by = str(row.get("modified_by", "") or "")
        changes = _utc_iso(row.get("changes", {}))
        for permission in permission_pairs(changes):
            approver = str(permission.get("approved_by") or "")
            permission["approved_by_name"] = user_names.get(approver, "") if approver else ""
        modified_at_value = row.get("modified_at")
        if isinstance(modified_at_value, datetime):
            if modified_at_value.tzinfo is None:
                modified_at_value = modified_at_value.replace(tzinfo=timezone.utc)
            modified_at_org = modified_at_value.astimezone(COMPANY_TZ).strftime("%d %b %Y, %I:%M:%S %p %Z")
        else:
            modified_at_org = ""
        result.append({
            "id": str(row.get("_id")),
            "changes": changes,
            "reason": row.get("reason", ""),
            "modified_by": modified_by,
            "modified_by_name": row.get("modified_by_name") or user_names.get(modified_by, ""),
            # Stored as UTC (``datetime.now(timezone.utc)``) but PyMongo returns
            # it naive. Send an explicit offset so clients convert it exactly once.
            "modified_at": _utc_iso(row.get("modified_at")),
            "modified_at_ist": modified_at_org,
        })
    return result




class GenerateWeeklyOffPreviewPayload(BaseModel):
    user_id: str
    year: int = Field(ge=2000, le=2100)
    month: int = Field(ge=1, le=12)


class GenerateWeeklyOffApprovalPayload(BaseModel):
    user_id: str
    year: int = Field(ge=2000, le=2100)
    month: int = Field(ge=1, le=12)
    attendance_dates: list[str] = Field(min_length=1, max_length=4)
    expected_updated_at: dict[str, str | None] = Field(default_factory=dict)


_PAYROLL_LOCKED_STATUSES = {"Approved", "Processed", "Paid"}


def _weekly_off_month_facts(employee: dict[str, Any], year: int, month: int) -> dict[str, Any]:
    """Month-level facts shared by preview and approve (no candidate scan).

    Weekly Off generation works for any month from the employee's joining month
    through the current month; it is not limited to the HR correction window and
    does not need company Weekly Off weekdays. Payroll-finalized months are
    protected.
    """
    _validate_historical_read_month(employee, year, month)
    employee_id = str(employee.get("employee_id") or "")
    period = f"{year:04d}-{month:02d}"
    payroll = db["monthly_payroll_records"].find_one(
        {"employee_id": employee_id, "period": period}, {"status": 1}
    ) if employee_id else None
    payroll_status = (payroll or {}).get("status")
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    policy = db["leave_policies"].find_one({"leave_type_id": "__company_policy__"},
                                           {"weekly_offs_per_month": 1}) or {}
    try:
        policy_limit = int(policy.get("weekly_offs_per_month", MAX_WEEKLY_OFFS_PER_MONTH))
    except (TypeError, ValueError):
        policy_limit = MAX_WEEKLY_OFFS_PER_MONTH
    monthly_limit = min(MAX_WEEKLY_OFFS_PER_MONTH, max(0, policy_limit))
    return {
        "first": first, "last": last, "period": period, "payroll_status": payroll_status,
        "payroll_locked": payroll_status in _PAYROLL_LOCKED_STATUSES, "monthly_limit": monthly_limit,
    }


def _count_month_weekly_offs(user_id: str, first: date, last: date) -> int:
    return attendance_collection.count_documents({
        "user_id": user_id, "attendance_date": {"$gte": first.isoformat(), "$lte": last.isoformat()},
        "status": "Weekly Off",
    })


def _weekly_off_candidate_analysis(employee: dict[str, Any], year: int, month: int) -> dict[str, Any]:
    """Find the ``Not Marked`` dates that can safely become Weekly Off and suggest up to four.

    A date is a candidate only when it is in the selected month, not in the
    future, on/after joining, has no attendance status or punches, is not a
    holiday, approved leave or pending attendance request, and was not touched
    by HR Admin. Present/Absent/Leave/Holiday/Weekly Off/etc. are never candidates.
    """
    facts = _weekly_off_month_facts(employee, year, month)
    first, last = facts["first"], facts["last"]
    base = {"eligible_dates": [], "suggested_dates": [], "payroll_status": facts["payroll_status"],
            "payroll_locked": facts["payroll_locked"], "monthly_limit": facts["monthly_limit"],
            "existing_weekly_offs": 0, "remaining_limit": 0, "limit_reached": False,
            "can_generate": False, "suggested_weekdays": []}
    if facts["payroll_locked"]:
        return {**base, "reason": f"Payroll is {facts['payroll_status']}; attendance is protected."}

    user_id = str(employee["_id"])
    monthly_limit = facts["monthly_limit"]
    existing_weekly = _count_month_weekly_offs(user_id, first, last)
    remaining = max(0, monthly_limit - existing_weekly)
    base.update({"existing_weekly_offs": existing_weekly, "remaining_limit": remaining})
    if remaining == 0:
        return {**base, "limit_reached": True,
                "reason": f"All {monthly_limit} Weekly Off days already exist for this month."}

    from app.leave import _holiday_dates
    today = company_today()
    joining = employee_joining_date(employee)
    scan_end = min(last, today)
    scan_start = max(first, joining) if joining else first
    if scan_start > scan_end:
        return {**base, "reason": "No attendance dates are available in this month yet."}

    holidays = _holiday_dates(employee, scan_start, scan_end)
    existing = {str(row.get("attendance_date"))[:10]: row for row in attendance_collection.find({
        "user_id": user_id, "attendance_date": {"$gte": scan_start.isoformat(), "$lte": scan_end.isoformat()}
    })}
    pending_claims: set[str] = set()
    for request in db["attendance_requests"].find(
            {"user_id": user_id, "status": {"$in": ["pending", "processing"]}}, {"dates.attendance_date": 1}):
        for item in request.get("dates") or []:
            if item.get("attendance_date"):
                pending_claims.add(str(item["attendance_date"])[:10])

    punch_keys = ("check_in_time", "check_out_time", "first_half_check_in_time", "second_half_check_in_time",
                  "first_punch", "last_punch", "check_in_at", "check_out_at")
    candidates: list[date] = []
    meta: dict[str, dict[str, Any]] = {}
    cursor = scan_start
    while cursor <= scan_end:
        iso = cursor.isoformat()
        row = existing.get(iso) or {}
        status_text = str(row.get("status") or "Not Marked").strip().casefold()
        valid = (
            status_text in {"", "not marked"}
            and not any(row.get(key) for key in punch_keys)
            and not row.get("hr_admin_modified") and not row.get("leave_request_id")
            and cursor not in holidays and iso not in pending_claims
            and not _approved_leaves_for_date(iso, user_id)
        )
        if valid:
            # Raw device punches may exist without an attendance record; such a day is not "Not Marked".
            try:
                details = _calculate_daily_attendance(user_id, cursor, employee)
                has_punches = bool(details.get("first_check_in") or details.get("last_check_out")
                                   or int(details.get("working_minutes") or 0) > 0)
            except Exception:  # Cannot prove the day is empty, so never offer it.
                logger.exception("Weekly Off scan could not evaluate %s for %s", iso, user_id)
                has_punches = True
            valid = not has_punches
        if valid:
            candidates.append(cursor)
            meta[iso] = {
                "attendance_date": iso, "day": cursor.strftime("%A"),
                "current_status": row.get("status") or "Not Marked",
                "expected_updated_at": _utc_iso(row.get("updated_at")) if row.get("updated_at") else None,
            }
        cursor += timedelta(days=1)

    configured = company_weekly_off_weekdays()  # Optional hint only; never required.
    suggested = suggest_weekly_off_dates(candidates, remaining, configured)
    ranked = rank_weekdays(candidates, configured)
    reason = None if candidates else "No Not Marked dates are available for Weekly Off in this month."
    return {**base, "eligible_dates": [meta[item.isoformat()] for item in candidates],
            "suggested_dates": [item.isoformat() for item in suggested],
            "suggested_weekdays": [WEEKDAY_NAMES[day].capitalize() for day in ranked],
            "can_generate": bool(candidates), "reason": reason}


@router.post("/historical/weekly-off-preview")
def preview_historical_weekly_off(payload: GenerateWeeklyOffPreviewPayload,
                                  authorization: str | None = Header(default=None)):
    _require_historical_attendance_permission(authorization)
    if not ObjectId.is_valid(payload.user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one({"_id": ObjectId(payload.user_id), "is_active": True})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active employee not found.")
    result = _weekly_off_candidate_analysis(employee, payload.year, payload.month)
    return {
        "employee": {"user_id": payload.user_id, "employee_id": employee.get("employee_id", ""),
                     "name": employee.get("name", ""), "department": employee.get("department_name") or employee.get("department", "")},
        "year": payload.year, "month": payload.month, **result,
        "total_eligible": len(result["eligible_dates"]),
    }


@router.post("/historical/weekly-off-approve")
def approve_historical_weekly_off(payload: GenerateWeeklyOffApprovalPayload,
                                  authorization: str | None = Header(default=None)):
    actor = _require_historical_attendance_permission(authorization)
    if not ObjectId.is_valid(payload.user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one({"_id": ObjectId(payload.user_id), "is_active": True})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active employee not found.")
    for value in payload.attendance_dates:
        try:
            parsed = date.fromisoformat(value)
        except (TypeError, ValueError):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid date: {value!r}.")
        if parsed.isoformat() != value or (parsed.year, parsed.month) != (payload.year, payload.month):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{value} is not in the selected month.")

    # Everything is re-derived here; nothing the browser sends is trusted.
    analysis = _weekly_off_candidate_analysis(employee, payload.year, payload.month)
    if analysis.get("payroll_locked"):
        raise HTTPException(status.HTTP_409_CONFLICT, analysis.get("reason") or "Payroll is finalized.")
    problems = validate_weekly_off_selection(
        payload.attendance_dates, [item["attendance_date"] for item in analysis["eligible_dates"]],
        analysis["existing_weekly_offs"], analysis["monthly_limit"],
    )
    if problems:
        raise HTTPException(status.HTTP_409_CONFLICT, " ".join(problems) + " Refresh the preview and try again.")
    eligible_by_date = {item["attendance_date"]: item for item in analysis["eligible_dates"]}
    first, last = date(payload.year, payload.month, 1), date(payload.year, payload.month, calendar.monthrange(payload.year, payload.month)[1])
    employee_id = str(employee.get("employee_id") or "")
    actor_name = actor.get("name") or actor.get("work_email") or "HR Admin"

    now = datetime.now(timezone.utc)
    created, skipped = [], []
    for iso in sorted(payload.attendance_dates):
        if _count_month_weekly_offs(payload.user_id, first, last) >= analysis["monthly_limit"]:
            skipped.append({"attendance_date": iso, "reason": "The monthly Weekly Off limit was reached by another change."})
            continue
        expected = payload.expected_updated_at.get(iso, eligible_by_date[iso]["expected_updated_at"])
        current = attendance_collection.find_one({"user_id": payload.user_id, "attendance_date": iso})
        current_updated = _utc_iso(current.get("updated_at")) if current and current.get("updated_at") else None
        if current_updated != expected:
            skipped.append({"attendance_date": iso, "reason": "Attendance changed after preview; refresh and review this date."})
            continue
        update = {
            "employee_id": employee_id, "status": "Weekly Off",
            "attendance_source": "MANUAL_WEEKLY_OFF", "is_auto_generated_weekly_off": False,
            "weekly_off_generated_by": str(actor["_id"]), "weekly_off_generated_at": now,
            "marked_by": str(actor["_id"]), "updated_at": now,
        }
        if current:
            result = attendance_collection.update_one(
                {"_id": current["_id"], "status": current.get("status"), "updated_at": current.get("updated_at")},
                {"$set": update},
            )
            if not result.modified_count:
                skipped.append({"attendance_date": iso, "reason": "Attendance changed during approval; record was not overwritten."})
                continue
            old_status = current.get("status") or "Not Marked"
            old_source = current.get("attendance_source")
        else:
            try:
                attendance_collection.insert_one({"user_id": payload.user_id, "attendance_date": iso,
                                                  "created_at": now, **update})
            except DuplicateKeyError:
                skipped.append({"attendance_date": iso, "reason": "An attendance record was created concurrently."})
                continue
            old_status, old_source = "Not Marked", None
        db["attendance_modification_history"].insert_one({
            "modification_id": secrets.token_hex(12),
            "user_id": payload.user_id, "employee_id": employee_id,
            "employee_name": employee.get("name", ""), "attendance_date": iso,
            "changes": {
                "status": {"before": old_status, "after": "Weekly Off"},
                "attendance_source": {"before": old_source, "after": "MANUAL_WEEKLY_OFF"},
            },
            "reason": "Weekly Off generated by HR Admin.",
            "modified_by": str(actor["_id"]), "modified_by_name": actor_name,
            "modified_by_role": str(actor.get("role") or actor.get("role_name") or "HR Admin"),
            "action": "MANUAL_WEEKLY_OFF_GENERATED", "old_status": old_status, "new_status": "Weekly Off",
            "operation_type": "WEEKLY_OFF_APPROVAL", "approved_at": now, "modified_at": now,
        })
        audit_logs_collection.insert_one({
            "user_id": str(actor["_id"]), "action": "attendance.weekly_off_manually_generated",
            "old_value": {"employee_user_id": payload.user_id, "attendance_date": iso, "status": old_status},
            "new_value": {"employee_user_id": payload.user_id, "attendance_date": iso, "status": "Weekly Off"},
            "timestamp": now,
        })
        created.append(iso)

    if created and analysis.get("payroll_status") == "Calculated" and employee_id:
        db["monthly_payroll_records"].update_one(
            {"employee_id": employee_id, "period": f"{payload.year:04d}-{payload.month:02d}", "status": "Calculated"},
            {"$set": {"attendance_outdated": True, "attendance_outdated_at": now,
                      "attendance_outdated_reason": "Weekly Off was generated by HR Admin."},
             "$addToSet": {"attendance_outdated_dates": {"$each": created}}},
        )
    weekly_total = _count_month_weekly_offs(payload.user_id, first, last)
    return {"message": f"Generated {len(created)} Weekly Off date(s)." if created else "No Weekly Off dates were generated.",
            "generated_dates": created, "skipped_dates": skipped, "failed_dates": [], "payroll_locked_dates": [],
            "total_generated": len(created), "total_skipped": len(skipped),
            "weekly_off_total": weekly_total, "monthly_limit": analysis["monthly_limit"]}


class LegacyGenerateWeeklyOffPayload(BaseModel):
    user_id: str
    attendance_date: str


@router.post("/historical/generate-weekly-off")
def legacy_generate_historical_weekly_off(payload: LegacyGenerateWeeklyOffPayload,
                                           authorization: str | None = Header(default=None)):
    """Backward-compatible request shape; returns preview only, never writes without approval."""
    selected = _validate_date(payload.attendance_date)
    if not ObjectId.is_valid(payload.user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one({"_id": ObjectId(payload.user_id), "is_active": True})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active employee not found.")
    _require_historical_attendance_permission(authorization)
    result = _weekly_off_candidate_analysis(employee, selected.year, selected.month)
    return {
        "employee": {"user_id": payload.user_id, "employee_id": employee.get("employee_id", ""),
                     "name": employee.get("name", ""), "department": employee.get("department_name") or employee.get("department", "")},
        "year": selected.year, "month": selected.month, **result,
        "total_eligible": len(result["eligible_dates"]),
    }


@router.post("/historical/modify")
def modify_historical_attendance(
    payload: HistoricalAttendanceUpdate,
    authorization: str | None = Header(default=None),
):
    actor = _require_historical_attendance_permission(authorization)
    selected = _validate_date(payload.attendance_date)
    _validate_historical_month(selected.year, selected.month)
    if selected > company_today():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Future attendance dates cannot be modified.")
    if not ObjectId.is_valid(payload.user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one({"_id": ObjectId(payload.user_id), "is_active": True})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active employee not found.")
    assert_on_or_after_joining(employee, selected)
    status_value = payload.status.strip().title()
    status_value = {"Casual Leave (Cl)": "Casual Leave (CL)", "Medical Leave (Ml)": "Medical Leave (ML)"}.get(status_value, status_value)
    allowed_statuses = {"Present", "Half-Day Present", "Absent", "Holiday", "Leave", "Casual Leave (CL)", "Medical Leave (ML)", "Weekly Off", "Medical Leave", "Permission", "Not Applicable", "Not Marked"}
    if status_value not in allowed_statuses:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unsupported attendance status.")
    employee_id = str(employee.get("employee_id") or "")
    payroll = db["monthly_payroll_records"].find_one({"employee_id": employee_id, "period": selected.strftime("%Y-%m")}, {"status": 1}) if employee_id else None
    payroll_status = (payroll or {}).get("status")
    if payroll_status in {"Approved", "Processed", "Paid"}:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Attendance is locked because payroll is {payroll_status}.")
    # A missing Check-Out is corrected only through an Attendance Request that HR Admin
    # approves with the Check-Out time, never by marking the issue date Present directly.
    existing_for_issue = attendance_collection.find_one(
        {"user_id": payload.user_id, "attendance_date": selected.isoformat()}
    )
    if (
        existing_for_issue
        and is_attendance_issue_status(record_effective_status(existing_for_issue))
        and status_value in {"Present", "Half-Day Present"}
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This date is an Attendance Issue (check-in without check-out). The employee must submit an "
            "Attendance Request and HR Admin must approve it with the missing check-out time.",
        )
    if payload.permission_start_time or payload.permission_end_time:
        if not payload.permission_start_time or not payload.permission_end_time:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Both permission start and end times are required.")
        _validate_time(payload.permission_start_time, "Permission start")
        _validate_time(payload.permission_end_time, "Permission end")
        if payload.permission_end_time <= payload.permission_start_time:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Permission end time must be later than start time.")
    half_fields = (
        "first_half_status", "second_half_status",
        "first_half_check_in_time", "first_half_check_out_time",
        "second_half_check_in_time", "second_half_check_out_time",
        "first_half_working_intervals", "second_half_working_intervals",
        "working_intervals",
        "half_day_present", "half_day_present_side", "half_day_eligibility",
        "half_day_working_duration", "actual_working_minutes",
    )
    half_values: dict[str, Any] = {}
    if status_value == "Half-Day Present":
        half_statuses = {
            "first": (payload.first_half_status or "").strip().title(),
            "second": (payload.second_half_status or "").strip().title(),
        }
        schedule = applicable_schedule(payload.user_id, selected)
        threshold = int(schedule.get("half_day_working_duration") or 0)
        time_fields = (
            (payload.first_half_check_in_time, payload.first_half_check_out_time),
            (payload.second_half_check_in_time, payload.second_half_check_out_time),
        )
        for side, values_for_side in zip(("First", "Second"), time_fields):
            if half_statuses[side.casefold()] == "Present":
                for value, label in zip(values_for_side, ("check-in", "check-out")):
                    if value:
                        _validate_time(value, f"{side} Half {label}")
        try:
            half_values = calculate_half_day_portions(
                first_half_status=half_statuses["first"],
                second_half_status=half_statuses["second"],
                first_half_check_in_time=payload.first_half_check_in_time,
                first_half_check_out_time=payload.first_half_check_out_time,
                second_half_check_in_time=payload.second_half_check_in_time,
                second_half_check_out_time=payload.second_half_check_out_time,
                half_day_threshold_minutes=threshold,
                scheduled_start=schedule.get("scheduled_work_start_time"),
                scheduled_end=schedule.get("scheduled_work_end_time"),
            )
        except ValueError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

        approved_leave = _approved_leaves_for_date(selected.isoformat(), payload.user_id)
        full_day_leave = next((item for item in approved_leave if item.get("day_part", "full_day") == "full_day"), None)
        if full_day_leave:
            raise HTTPException(status.HTTP_409_CONFLICT, "Approved full-day leave locks this attendance date. Cancel the leave first.")
        leave_side = next((side for side, value in half_statuses.items() if value in {"Leave", "Medical Leave"}), None)
        leave_record = None
        if leave_side:
            expected_part = f"{leave_side}_half"
            leave_record = next(
                (item for item in approved_leave if item.get("day_part") == expected_part),
                None,
            )
            if not leave_record:
                raise HTTPException(status.HTTP_409_CONFLICT, f"Approved {leave_side}-half leave is required to record this leave status.")
            if half_statuses[leave_side] == "Medical Leave" and not leave_record.get("medical_leave"):
                raise HTTPException(status.HTTP_409_CONFLICT, "An approved Medical Leave is required for this half.")

        present_times = [pair for pair in time_fields if pair[0] and pair[1]]
        check_in = min((item[0] for item in present_times), default=None)
        check_out = max((item[1] for item in present_times), default=None)
        if leave_record:
            half_values.update({
                "leave_request_id": str(leave_record.get("_id")),
                "leave_day_part": f"{leave_side}_half",
                "leave_type_code": leave_record.get("leave_type_code"),
                "medical_leave": bool(leave_record.get("medical_leave")),
            })
    else:
        check_in = payload.check_in_time if status_value == "Present" else None
        check_out = payload.check_out_time if status_value == "Present" else None
    if status_value == "Permission" and not (payload.permission_start_time and payload.permission_end_time):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Permission status requires permission start and end times.")
    if status_value == "Present":
        if not check_in:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Check-in time is required for this attendance status.")
        _validate_time(check_in, "Check-in")
        if check_out:
            _validate_time(check_out, "Check-out")
            if check_out < check_in:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Check-out time cannot be earlier than check-in time.")
    key = {"user_id": payload.user_id, "attendance_date": selected.isoformat()}
    previous = attendance_collection.find_one(key) or {}
    if payload.expected_updated_at is not None:
        expected = payload.expected_updated_at
        actual = previous.get("updated_at")
        if actual is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "This attendance record changed after it was loaded. Refresh the history and try again.")
        if actual.tzinfo is None:
            actual = actual.replace(tzinfo=timezone.utc)
        if expected.tzinfo is None:
            expected = expected.replace(tzinfo=timezone.utc)
        if actual != expected:
            raise HTTPException(status.HTTP_409_CONFLICT, "This attendance record was modified by someone else. Refresh the history before making another change.")
    leave_code_for_edit = {"Casual Leave (CL)": "CL", "Medical Leave (ML)": "ML"}.get(status_value)
    if leave_code_for_edit:
        if _approved_leaves_for_date(selected.isoformat(), payload.user_id):
            raise HTTPException(status.HTTP_409_CONFLICT, "An approved Leave Management request already covers this date.")
        from app import leave as leave_module
        leave_type = db["leave_types"].find_one({"code": leave_code_for_edit, "is_active": True})
        if not leave_type:
            raise HTTPException(status.HTTP_409_CONFLICT, f"{leave_code_for_edit} is not configured in Leave Management.")
        # Existing correction on this exact date is excluded so editing a CL/ML
        # record does not reserve or deduct the same day twice.
        cycle_start = cycle_end = None
        if leave_code_for_edit == "CL":
            policy = leave_module._get_policy(str(leave_type["_id"])) or {}
            entitlement = min(float(policy.get("monthly_entitlement", 0) or 0), 1.0)
            used, pending = leave_module._monthly_leave_usage(payload.user_id, str(leave_type["_id"]), selected.year, selected.month)
            attendance_used = attendance_collection.count_documents({
                "user_id": payload.user_id,
                "attendance_date": {"$gte": selected.replace(day=1).isoformat(), "$lt": date(selected.year + (selected.month == 12), selected.month % 12 + 1, 1).isoformat(), "$ne": selected.isoformat()},
                "leave_type_code": "CL", "attendance_source": {"$in": ["HISTORICAL_ATTENDANCE_CORRECTION", "ATTENDANCE_REQUEST"]},
            })
            attendance_request_pending = sum(
                1 for req in db["attendance_requests"].find({"user_id": payload.user_id, "status": {"$in": ["pending", "processing"]}, "periods": selected.strftime("%Y-%m")}, {"dates": 1})
                for item in req.get("dates", []) if str(item.get("attendance_date", "")).startswith(selected.strftime("%Y-%m")) and item.get("requested_status") == "Casual Leave"
            )
            if used + pending + attendance_used + attendance_request_pending >= entitlement:
                remaining = max(entitlement-used-pending-attendance_used-attendance_request_pending, 0)
                raise HTTPException(status.HTTP_409_CONFLICT, f"Casual Leave is unavailable: {remaining:g} day(s) remain for {selected.strftime('%B %Y')}.")
        else:
            ml = leave_module._ml_cycle_balance(employee, company_today())
            cycle_start, cycle_end = ml["cycle_start"], ml["cycle_end"]
            attendance_used = attendance_collection.count_documents({
                "user_id": payload.user_id, "attendance_date": {"$gte": cycle_start, "$lt": cycle_end, "$ne": selected.isoformat()},
                "leave_type_code": "ML", "attendance_source": {"$in": ["HISTORICAL_ATTENDANCE_CORRECTION", "ATTENDANCE_REQUEST"]},
            })
            attendance_request_pending = sum(
                1 for req in db["attendance_requests"].find({"user_id": payload.user_id, "status": {"$in": ["pending", "processing"]}}, {"dates": 1})
                for item in req.get("dates", []) if cycle_start <= str(item.get("attendance_date", "")) < cycle_end and item.get("requested_status") == "Medical Leave"
            )
            available = max(float(ml.get("available", 0) or 0) - attendance_used - attendance_request_pending, 0.0)
            if available < 1:
                raise HTTPException(status.HTTP_409_CONFLICT, f"Medical Leave is unavailable: {available:g} day(s) remain in the current six-month cycle ({cycle_start} to {cycle_end}).")
    approved_leave = _approved_leaves_for_date(selected.isoformat(), payload.user_id)
    if approved_leave and approved_leave[0].get("day_part", "full_day") == "full_day" and status_value not in {"Leave", "Casual Leave (CL)", "Medical Leave (ML)"}:
        raise HTTPException(status.HTTP_409_CONFLICT, "Approved full-day leave locks this attendance date. Cancel the leave first.")
    if status_value == "Leave":
        if not approved_leave:
            raise HTTPException(status.HTTP_409_CONFLICT, "No approved leave exists for this employee on the selected date.")
        values = _build_leave_attendance_fields(approved_leave[0], datetime.now(timezone.utc))
        values["attendance_source"] = "MANUAL"
        values["attendance_type"] = (previous or {}).get("attendance_type") or "OFFICE"
    else:
        values = {
            "status": half_values.get("status", status_value),
            "check_in_time": check_in,
            "check_out_time": check_out,
            "attendance_source": "MANUAL",
            "attendance_type": previous.get("attendance_type") or "OFFICE",
            "marked_by": str(actor["_id"]),
            "updated_at": datetime.now(timezone.utc),
            "leave_request_id": None,
            "leave_day_part": None,
            "leave_type_code": None,
        }
        values.update(half_values)
        if leave_code_for_edit:
            values.update({
                "status": "Leave",
                "leave_type_code": leave_code_for_edit,
                "leave_day_part": "full_day",
                "leave_request_id": None,
                "medical_leave": leave_code_for_edit == "ML",
                "attendance_source": "HISTORICAL_ATTENDANCE_CORRECTION",
            })
        if status_value == "Not Marked":
            values["check_in_time"] = None
            values["check_out_time"] = None
        if payload.remove_permission:
            values["approved_permission"] = None
        elif payload.permission_start_time and payload.permission_end_time:
            values["approved_permission"] = {
                "start_time": payload.permission_start_time,
                "end_time": payload.permission_end_time,
                "reason": (payload.permission_reason or "Historical attendance correction").strip(),
                "approved_by": str(actor["_id"]),
                "approved_at": datetime.now(timezone.utc),
                "source": "HISTORICAL_ATTENDANCE_EDIT",
            }
    now = datetime.now(timezone.utc)
    values["marked_by"] = str(actor["_id"])
    values["updated_at"] = now
    update_query = dict(key)
    if payload.expected_updated_at is not None and previous.get("updated_at") is not None:
        update_query["updated_at"] = previous.get("updated_at")
    try:
        update_result = attendance_collection.update_one(
            update_query,
            {
                "$set": values,
                "$setOnInsert": {"employee_id": employee_id, "created_at": now},
                **({"$unset": {field: "" for field in half_fields}} if status_value != "Half-Day Present" else {}),
            },
            upsert=not bool(previous),
        )
    except DuplicateKeyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "This attendance record was modified concurrently. Refresh the history and try again.") from exc
    if previous and update_result.matched_count == 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "This attendance record was modified concurrently. Refresh the history and try again.")
    saved = attendance_collection.find_one(key) or {}
    permission_before = previous.get("approved_permission") or None
    permission_after = saved.get("approved_permission") or None
    before_after = {
        "status": {"before": previous.get("status") or "Not Marked", "after": saved.get("status") or status_value},
        "check_in_time": {"before": previous.get("check_in_time"), "after": saved.get("check_in_time")},
        "check_out_time": {"before": previous.get("check_out_time"), "after": saved.get("check_out_time")},
        "first_half_status": {"before": previous.get("first_half_status"), "after": saved.get("first_half_status")},
        "second_half_status": {"before": previous.get("second_half_status"), "after": saved.get("second_half_status")},
        "first_half_check_in_time": {"before": previous.get("first_half_check_in_time"), "after": saved.get("first_half_check_in_time")},
        "first_half_check_out_time": {"before": previous.get("first_half_check_out_time"), "after": saved.get("first_half_check_out_time")},
        "second_half_check_in_time": {"before": previous.get("second_half_check_in_time"), "after": saved.get("second_half_check_in_time")},
        "second_half_check_out_time": {"before": previous.get("second_half_check_out_time"), "after": saved.get("second_half_check_out_time")},
        "half_day_present": {"before": previous.get("half_day_present"), "after": saved.get("half_day_present")},
        "half_day_present_side": {"before": previous.get("half_day_present_side"), "after": saved.get("half_day_present_side")},
        "actual_working_minutes": {"before": previous.get("actual_working_minutes"), "after": saved.get("actual_working_minutes")},
        "attendance_source": {"before": previous.get("attendance_source"), "after": saved.get("attendance_source")},
        "permission": {"before": permission_before, "after": permission_after},
    }
    changes = {name: values_pair for name, values_pair in before_after.items() if values_pair["before"] != values_pair["after"]}
    if not changes:
        return {"message": "No attendance changes were detected.", "record": _to_response(saved, employee), "changed": False}
    modification_id = secrets.token_hex(12)
    actor_name = actor.get("name") or actor.get("work_email") or "HR Admin"
    db["attendance_modification_history"].insert_one({
        "modification_id": modification_id,
        "user_id": payload.user_id,
        "employee_id": employee_id,
        "employee_name": employee.get("name", ""),
        "attendance_date": selected.isoformat(),
        "changes": changes,
        "reason": payload.modification_reason.strip(),
        "modified_by": str(actor["_id"]),
        "modified_by_name": actor_name,
        "modified_by_role": str(actor.get("role") or ""),
        "modified_at": now,
    })
    audit_logs_collection.insert_one({
        "user_id": str(actor["_id"]),
        "action": "attendance.historical_modified",
        "old_value": {"user_id": payload.user_id, "attendance_date": selected.isoformat(), "changes": {k: v["before"] for k, v in changes.items()}},
        "new_value": {"user_id": payload.user_id, "attendance_date": selected.isoformat(), "changes": {k: v["after"] for k, v in changes.items()}, "reason": payload.modification_reason.strip()},
        "timestamp": now,
    })
    try:
        modified_at_org = now.astimezone(COMPANY_TZ).strftime("%d %b %Y, %I:%M %p %Z")
        modified_at_org = modified_at_org.replace(" AM ", " am ").replace(" PM ", " pm ")
        def display(value):
            if value is None or value == "":
                return "—"
            if isinstance(value, dict):
                return f"{value.get('start_time', '—')}–{value.get('end_time', '—')}"
            return str(value)
        details = "\n".join(
            f"{field.replace('_', ' ').title()}: {display(pair['before'])} → {display(pair['after'])}"
            for field, pair in changes.items()
        )
        # Historical attendance modifications are delivered only to the
        # Leave Management inbox, not the global notification bell.
        leave_inbox = db["leave_notifications"]
        event_key = f"attendance-historical-modify:{modification_id}"
        if not leave_inbox.find_one({"event_key": event_key}, {"_id": 1}):
            sequence = db["notification_sequences"].find_one_and_update(
                {"_id": "leave_notification"}, {"$inc": {"value": 1}},
                upsert=True, return_document=ReturnDocument.AFTER,
            )
            leave_inbox.insert_one({
                "leave_notification_id": f"L{int(sequence['value']):03d}",
                "recipient_user_id": payload.user_id,
                "employee_name": employee.get("name"),
                "employee_id": employee.get("employee_id"),
                "leave_request_id": None,
                "related_user_id": payload.user_id,
                "related_user_name": employee.get("name"),
                "approver_user_id": str(actor["_id"]),
                "approver_name": actor_name,
                "notification_type": "attendance",
                "title": "Historical Attendance Modified",
                "message": f"Hello {employee.get('name', 'Employee')}, your attendance for {selected.strftime('%d %b %Y')} was modified by {actor_name}.\n{details}\nReason: {payload.modification_reason.strip()}\nModified at: {modified_at_org}",
                "event_key": event_key,
                "is_read": False, "is_starred": False, "is_deleted": False,
                "created_at": now, "expires_at": now + timedelta(days=90),
                "read_at": None, "deleted_at": None,
            })
    except Exception:
        logger.exception("Historical attendance saved and audited, but employee notification failed for %s %s", payload.user_id, selected.isoformat())
    if payroll_status == "Calculated" and employee_id:
        db["monthly_payroll_records"].update_one(
            {"employee_id": employee_id, "period": selected.strftime("%Y-%m"), "status": "Calculated"},
            {"$set": {"attendance_outdated": True, "attendance_outdated_at": now, "attendance_outdated_reason": "Historical attendance was modified by HR Admin."}, "$addToSet": {"attendance_outdated_dates": selected.isoformat()}},
        )
    return {"message": "Historical attendance updated successfully.", "record": _to_response(saved, employee), "changed": True, "modification_id": modification_id}


# ---------------------------------------------------------------------------
# GET /api/attendance/my
# ---------------------------------------------------------------------------

@router.get(
    "/my",
    response_model=list[AttendanceResponse],
)
def get_my_attendance(
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(
        default=None
    ),
):
    """
    Employee's own attendance.

    Approved leave is synchronized only up to today.
    Future leave dates are never displayed as attendance.
    """

    user = _current_user(
        authorization
    )

    user_id = str(
        user["_id"]
    )

    # Joining month through the 90-day calendar window, as on My Attendance.
    validate_calendar_month(
        year,
        month,
        employee_joining_date(user),
        company_today(),
    )

    start_date = (
        f"{year:04d}-{month:02d}-01"
    )

    end_date = (
        f"{year + 1:04d}-01-01"
        if month == 12
        else f"{year:04d}-{month + 1:02d}-01"
    )

    # Last calendar day of selected month.
    last_day_of_month = (
        date.fromisoformat(
            end_date
        )
        - timedelta(days=1)
    ).isoformat()

    # Lazy-sync approved leave only until today.
    _sync_leave_for_user_range(
        user_id,
        start_date,
        last_day_of_month,
    )

    records = (
        attendance_collection.find(
            {
                "user_id": user_id,
                "attendance_date": {
                    "$gte": start_date,
                    "$lt": end_date,
                },
            }
        )
        .sort(
            "attendance_date",
            1,
        )
    )

    response_rows = []
    for record in records:
        row = _to_response(record, user)
        # A stored Absent status is authoritative even when the employee has no
        # punches (for example, an HR-approved correction). Not Marked is used
        # only when no attendance record exists for the date.
        response_rows.append(row)
    return response_rows

# ---------------------------------------------------------------------------
# GET /api/attendance/employees  (HR Admin / Administrator)
# ---------------------------------------------------------------------------

@router.get("/employees")
def list_attendance_employees(
    authorization: str | None = Header(default=None),
):
    """
    Light employee list for the "Employee Attendance" picker.
    """

    _require_hr_admin(
        authorization,
        "Only HR Admin or Administrator can view employee attendance",
    )

    rows = []

    for user in users_collection.find({"is_active": True}):
        employee_id = str(user.get("employee_id") or "").strip()

        if not employee_id:
            continue

        rows.append(
            {
                "user_id": str(user["_id"]),
                "employee_id": employee_id,
                "name": user.get("name", ""),
                "email": user.get("work_email", ""),
                "role": user.get("role", ""),
            }
        )

    rows.sort(key=lambda row: row["name"].casefold())

    return rows




def _utc_iso(value: Any) -> Any:
    """Serialize datetimes as explicit-UTC ISO strings (recursively).

    PyMongo returns naive datetimes for values stored in UTC. Naive ISO strings
    are ambiguous for clients, so attach the UTC offset before sending them.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, dict):
        return {key: _utc_iso(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_utc_iso(item) for item in value]
    return value


def _department_key(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace("\u2013", "-").replace("\u2014", "-")).strip().casefold()


def _department_directory() -> tuple[dict[str, str], dict[str, set[str]], dict[str, str]]:
    """Department master: ``({id: name}, {normalised alias: {ids}}, {any id: canonical id})``.

    Aliases cover the full name ("IT - Information Technology") and its two
    halves ("IT", "Information Technology"), because employee records store
    the department as free text, as a display name or as an id. Departments
    with the same name in several companies collapse into one entry.
    A record that has no ``is_active`` flag is treated as active.
    """
    names: dict[str, str] = {}
    canonical: dict[str, str] = {}
    by_name: dict[str, str] = {}
    aliases: dict[str, set[str]] = {}
    for record in db["departments"].find({"is_active": {"$ne": False}}):
        record_id = str(record["_id"])
        configured_id = str(record.get("department_id") or "").strip()
        name = str(record.get("department_name") or record.get("name") or "").strip()
        if not name:
            continue
        name_key = _department_key(name)
        department_id = by_name.setdefault(name_key, record_id)
        canonical[record_id] = department_id
        if configured_id:
            canonical[configured_id] = department_id
        if department_id != record_id:
            continue
        names[department_id] = name
        keys = {name_key}
        for separator in (" - ", " \u2013 ", " \u2014 "):
            if separator in name:
                head, tail = name.split(separator, 1)
                keys.update({_department_key(head), _department_key(tail)})
        for key in keys:
            if key:
                aliases.setdefault(key, set()).add(department_id)
    return names, aliases, canonical


def _resolve_department_id(
    candidates: list[Any],
    names: dict[str, str],
    aliases: dict[str, set[str]],
    canonical: dict[str, str] | None = None,
) -> str:
    """First candidate (reference ids before display names) that maps to exactly one department."""
    canonical = canonical or {}
    for raw in candidates:
        if isinstance(raw, dict):
            raw = raw.get("id") or raw.get("_id") or raw.get("department_id") or raw.get("department_name") or raw.get("name")
        text = str(raw or "").strip()
        if not text:
            continue
        if text in canonical:
            return canonical[text]
        if text in names:
            return text
        matches = aliases.get(_department_key(text), set())
        if len(matches) == 1:
            return next(iter(matches))
    return ""


def _load_department_employees(include_inactive: bool = False) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Every active employee resolved to a department, plus the full department list.

    Departments come from the Department master (Organization Setup) *and* from
    the department text on employee records. Employee Details accepts free-text
    departments, so departments that were never created in the master would
    otherwise be invisible. Those are listed under a ``name:<text>`` id.
    """
    names, aliases, canonical = _department_directory()
    users = list(users_collection.find({} if include_inactive else {"is_active": {"$ne": False}}))
    employee_codes = [str(user.get("employee_id") or "").strip() for user in users if user.get("employee_id")]
    master_by_code = {
        str(item.get("employee_id") or "").strip().casefold(): item
        for item in db["employees"].find({"employee_id": {"$in": employee_codes}})
    } if employee_codes else {}
    details_by_user = {
        str(item.get("user_id")): item
        for item in db["employee_details"].find({"user_id": {"$in": [str(user["_id"]) for user in users]}})
    } if users else {}

    departments = dict(names)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for user in users:
        user_id = str(user["_id"])
        if user_id in seen:
            continue
        seen.add(user_id)
        code = str(user.get("employee_id") or "").strip()
        master = master_by_code.get(code.casefold(), {})
        details = details_by_user.get(user_id, {})
        resolved_id = _resolve_department_id(
            [
                user.get("department_id"), details.get("department_id"), master.get("department_id"),
                user.get("department"), details.get("department"), master.get("department"),
                user.get("department_name"), details.get("department_name"), master.get("department_name"),
                user.get("department_ref"), details.get("department_ref"), master.get("department_ref"),
            ],
            names, aliases, canonical,
        )
        if not resolved_id:
            raw_text = next(
                (re.sub(r"\s+", " ", value).strip() for value in (user.get("department"), details.get("department"), master.get("department"))
                 if isinstance(value, str) and value.strip() and not ObjectId.is_valid(value.strip())),
                "",
            )
            if raw_text:
                resolved_id = f"name:{_department_key(raw_text)}"
                departments.setdefault(resolved_id, raw_text)
        joining = employee_joining_date({"date_of_joining": user.get("date_of_joining") if user.get("date_of_joining") is not None else details.get("date_of_joining")})
        rows.append({
            "id": user_id,
            "user_id": user_id,
            "employee_id": code,
            "name": str(user.get("name") or master.get("employee_name") or "").strip(),
            "email": user.get("work_email", ""),
            "role": user.get("role", ""),
            "department_id": resolved_id,
            "department_name": departments.get(resolved_id, ""),
            "joining_date": joining.isoformat() if joining else None,
            "relieving_date": next((str(user.get(key) or details.get(key) or "")[:10] for key in ("date_of_leaving", "relieving_date", "resignation_date", "last_working_date") if user.get(key) or details.get(key)), None),
            "is_active": user.get("is_active") is not False,
        })
    return departments, rows


@router.get("/departments")
def list_attendance_departments(
    authorization: str | None = Header(default=None),
):
    """Complete department list for the attendance filters (HR Admin / Administrator).

    ``/api/departments`` only returns the Department master, which can hold a
    single department while employees carry others as free text. This merges
    both so the dropdown shows every department that really exists.
    """
    _, allowed_ids = _attendance_view_scope(
        authorization,
        "Only HR Admin, Administrator or HOD can view employee attendance",
    )
    departments, rows = _load_department_employees()
    if allowed_ids is not None:
        rows = [row for row in rows if row["user_id"] in allowed_ids]
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["department_id"]] = counts.get(row["department_id"], 0) + 1
    result = [
        {
            "id": department_id,
            "department_name": name,
            "name": name,
            "source": "master" if not department_id.startswith("name:") else "employee_records",
            "employee_count": counts.get(department_id, 0),
        }
        for department_id, name in departments.items()
        # An HOD sees only the departments of their allocated employees.
        if allowed_ids is None or counts.get(department_id)
    ]
    result.sort(key=lambda item: (item["department_name"].casefold(), item["id"]))
    return result


@router.get("/department-employees")
def list_department_employees(
    department_id: str = Query(default="all"),
    search: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    """Active employees, each resolved to a department id, optionally for one department."""
    _, allowed_ids = _attendance_view_scope(
        authorization,
        "Only HR Admin, Administrator or HOD can view employee attendance",
    )
    departments, rows = _load_department_employees()
    if allowed_ids is not None:
        rows = [row for row in rows if row["user_id"] in allowed_ids]
    wanted = (department_id or "all").strip()
    if wanted.lower() != "all" and wanted not in departments:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Department not found.")
    query = _department_key(search)
    result = [
        row for row in rows
        if (wanted.lower() == "all" or row["department_id"] == wanted)
        and (not query or query in _department_key(row["name"]) or query in _department_key(row["employee_id"]))
    ]
    result.sort(key=lambda row: (row["name"].casefold(), row["employee_id"]))
    return result


@router.get("/payroll-locks")
def get_attendance_payroll_locks(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    authorization: str | None = Header(default=None),
):
    """Return employee-specific payroll statuses for the selected attendance month."""
    _require_hr_admin(authorization, "Only HR Admin or Administrator can view attendance payroll locks.")
    period = f"{year:04d}-{month:02d}"
    return [
        {"employee_id": row.get("employee_id"), "status": row.get("status")}
        for row in db["monthly_payroll_records"].find({"period": period}, {"employee_id": 1, "status": 1})
        if row.get("employee_id")
    ]


# ---------------------------------------------------------------------------
# GET /api/attendance/user/{user_id}  (HR Admin / Administrator)
# ---------------------------------------------------------------------------

@router.get(
    "/user/{user_id}",
    response_model=list[AttendanceResponse],
)
def get_user_attendance(
    user_id: str,
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(default=None),
):
    """
    Monthly attendance of one employee, read-only, for HR Admin /
    Administrator. Same data and leave-sync rules as /my, so the view
    matches what the employee sees under Profile -> Attendance.
    """

    _require_hr_admin(
        authorization,
        "Only HR Admin or Administrator can view employee attendance",
    )

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Invalid employee",
        )

    employee = users_collection.find_one(
        {"_id": ObjectId(user_id)}
    )

    if not employee:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Employee not found",
        )

    today = company_today()

    if month < 1 or month > 12:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Invalid month",
        )

    if year < 2000 or (year, month) > (today.year, today.month):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Future months cannot be viewed",
        )

    start_date = f"{year:04d}-{month:02d}-01"

    end_date = (
        f"{year + 1:04d}-01-01"
        if month == 12
        else f"{year:04d}-{month + 1:02d}-01"
    )

    last_day_of_month = (
        date.fromisoformat(end_date) - timedelta(days=1)
    ).isoformat()

    # Lazy-sync approved leave only until today (same as /my).
    _sync_leave_for_user_range(
        user_id,
        start_date,
        last_day_of_month,
    )

    records = attendance_collection.find(
        {
            "user_id": user_id,
            "attendance_date": {
                "$gte": start_date,
                "$lt": end_date,
            },
        }
    ).sort("attendance_date", 1)

    return [_to_response(record, employee) for record in records]


# ---------------------------------------------------------------------------
# GET /api/attendance/day/{user_id}
# Shared daily attendance calculation for Employee, Team Leader and HR Admin
# ---------------------------------------------------------------------------

def _duration_minutes(start: datetime, end: datetime) -> int:
    return max(0, int((end - start).total_seconds() // 60))


def _format_duration(total_minutes: int) -> str:
    total_minutes = max(0, int(total_minutes))
    return f"{total_minutes // 60}h {total_minutes % 60:02d}m"


def _local_punch(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(COMPANY_TZ)


def _calculate_daily_attendance(
    user_id: str,
    selected_date: date,
    user: dict[str, Any],
) -> dict[str, Any]:
    date_iso = selected_date.isoformat()
    record = attendance_collection.find_one({
        "user_id": user_id,
        "attendance_date": date_iso,
    })

    start = datetime.combine(selected_date, time.min, tzinfo=COMPANY_TZ)
    end = start + timedelta(days=1)
    # For an overnight employee schedule, include the following morning's
    # punches in this attendance date. The cutoff is four hours after the
    # scheduled end so a late checkout is retained without absorbing the
    # next day's normal shift.
    scheduled = applicable_schedule(user_id, selected_date)
    # Attendance records may already contain a schedule snapshot from an earlier
    # automatic calculation. Prefer the effective employee schedule, but use the
    # saved day snapshot when legacy employee history is incomplete.
    if record:
        snapshot = {}
        for field in (
            "working_type", "scheduled_work_start_time", "scheduled_work_end_time",
            "scheduled_work_duration", "half_day_working_duration",
        ):
            if record.get(field) not in (None, "") and scheduled.get(field) in (None, "", 0):
                snapshot[field] = record[field]
        if snapshot:
            scheduled = {**scheduled, **snapshot}
            threshold = int(scheduled.get("half_day_working_duration") or 0)
            scheduled["half_day_working_duration_text"] = (
                format_hours_minutes(threshold) if threshold else ""
            )
    schedule_start = _hhmm_minutes(scheduled.get("scheduled_work_start_time"))
    schedule_end = _hhmm_minutes(scheduled.get("scheduled_work_end_time"))
    if schedule_start is not None and schedule_end is not None and schedule_end <= schedule_start:
        end = datetime.combine(
            selected_date + timedelta(days=1),
            time(schedule_end // 60, schedule_end % 60),
            tzinfo=COMPANY_TZ,
        ) + timedelta(hours=4)
    raw_records = list(essl_raw_punches_collection.find(
        {
            "user_id": user_id,
            "punch_at": {
                "$gte": start.astimezone(timezone.utc),
                "$lt": end.astimezone(timezone.utc),
            },
        },
        {"punch_at": 1, "punch_key": 1},
    ).sort("punch_at", 1))

    punch_times: list[datetime] = []
    seen: set[datetime] = set()
    for item in raw_records:
        local_time = _local_punch(item.get("punch_at"))
        if local_time is not None and local_time not in seen:
            seen.add(local_time)
            punch_times.append(local_time)
    punch_times.sort()

    source = (record or {}).get("attendance_source")
    attendance_type = (record or {}).get("attendance_type")
    is_essl = source == "ESSL" or attendance_type == "OFFICE"
    # An HR-approved attendance-request correction replaces the day's raw
    # punches; show the approved check-in/check-out instead.
    if source in {"ATTENDANCE_REQUEST", "MANUAL", "ADMIN"}:
        # Explicit HR/manual corrections supersede imported raw biometric punches.
        punch_times = []

    # ESSL raw punches are the source of truth for office intervals.
    # For legacy/manual and WFH records, preserve their existing check-in/out.
    if not punch_times and record and record.get("attendance_source") != "WFH_FACE_GPS":
        if record.get("first_half_status") or record.get("second_half_status"):
            for side in ("first", "second"):
                if record.get(f"{side}_half_status") != "Present":
                    continue
                half_in = record.get(f"{side}_half_check_in_time")
                half_out = record.get(f"{side}_half_check_out_time")
                if not half_in or not half_out:
                    continue
                try:
                    in_hour, in_minute = map(int, str(half_in).split(":")[:2])
                    out_hour, out_minute = map(int, str(half_out).split(":")[:2])
                    punch_times.extend([
                        datetime.combine(selected_date, time(in_hour, in_minute), tzinfo=COMPANY_TZ),
                        datetime.combine(selected_date, time(out_hour, out_minute), tzinfo=COMPANY_TZ),
                    ])
                except (TypeError, ValueError):
                    continue
        check_in = record.get("check_in_time")
        check_out = record.get("check_out_time")
        # Half-day records already contributed their present-half punches above;
        # otherwise use the record's own Check-In and Check-Out (approved
        # attendance-request / manual corrections store exactly these two times).
        _record_punches_only = not punch_times
        if _record_punches_only and isinstance(check_in, str) and check_in:
            try:
                h, m = map(int, check_in.split(":")[:2])
                punch_times.append(datetime.combine(selected_date, time(h, m), tzinfo=COMPANY_TZ))
            except (ValueError, TypeError):
                pass
        if _record_punches_only and isinstance(check_out, str) and check_out:
            try:
                h, m = map(int, check_out.split(":")[:2])
                out_time = datetime.combine(selected_date, time(h, m), tzinfo=COMPANY_TZ)
                if punch_times and out_time < punch_times[0]:
                    out_time += timedelta(days=1)
                punch_times.append(out_time)
            except (ValueError, TypeError):
                pass
        punch_times.sort()

    now = company_now()

    # WFH attendance has explicit timestamped break events. Use those events
    # directly instead of treating its single daily check-in/out as ESSL punches.
    if record and record.get("attendance_source") == "WFH_FACE_GPS":
        def _wfh_event_time(value: Any, fallback_clock: Any = None) -> datetime | None:
            parsed = _local_punch(value)
            if parsed is not None:
                return parsed
            if isinstance(fallback_clock, str) and fallback_clock:
                try:
                    hour, minute, *rest = map(int, fallback_clock.split(":"))
                    second = rest[0] if rest else 0
                    return datetime.combine(
                        selected_date, time(hour, minute, second), tzinfo=COMPANY_TZ
                    )
                except (TypeError, ValueError):
                    return None
            return None

        first_in = _wfh_event_time(record.get("check_in_at"), record.get("check_in_time"))
        last_out = _wfh_event_time(record.get("check_out_at"), record.get("check_out_time"))
        is_today = selected_date == company_today()
        is_open = bool(first_in and last_out is None and is_today)
        end_of_day = now if is_open else last_out

        raw_breaks = record.get("wfh_breaks") or []
        normalized_breaks: list[tuple[datetime, datetime | None]] = []
        for item in raw_breaks:
            if not isinstance(item, dict):
                continue
            break_start = _wfh_event_time(item.get("started_at"), item.get("start_time"))
            break_end = _wfh_event_time(item.get("ended_at"), item.get("end_time"))
            if break_start is None or (break_end is not None and break_end <= break_start):
                continue
            if first_in and break_start < first_in:
                continue
            if last_out and break_start >= last_out:
                continue
            normalized_breaks.append((break_start, break_end))
        normalized_breaks.sort(key=lambda pair: pair[0])
        # Merge overlapping WFH break events so a duplicated/overlapping
        # interval is never subtracted from work or counted twice.
        merged_breaks: list[tuple[datetime, datetime | None]] = []
        for break_start, break_end in normalized_breaks:
            if not merged_breaks:
                merged_breaks.append((break_start, break_end))
                continue
            previous_start, previous_end = merged_breaks[-1]
            if previous_end is None or break_start <= previous_end:
                merged_end = None if previous_end is None or break_end is None else max(previous_end, break_end)
                merged_breaks[-1] = (previous_start, merged_end)
            else:
                merged_breaks.append((break_start, break_end))
        normalized_breaks = merged_breaks

        working_intervals: list[dict[str, Any]] = []
        break_intervals: list[dict[str, Any]] = []
        working_minutes = 0
        cursor = first_in
        active_break = False

        def _append_work_interval(interval_start: datetime, interval_end: datetime, status_text: str = "Completed") -> None:
            nonlocal working_minutes
            if interval_end <= interval_start:
                return
            minutes = _duration_minutes(interval_start, interval_end)
            if minutes <= 0:
                return
            working_minutes += minutes
            working_intervals.append({
                "from_time": interval_start.isoformat(),
                "to_time": interval_end.isoformat(),
                "duration_minutes": minutes,
                "duration": _format_duration(minutes),
                "status": status_text,
            })

        if cursor is not None:
            for break_start, break_end in normalized_breaks:
                if end_of_day is not None and break_start >= end_of_day:
                    continue
                if break_start > cursor:
                    _append_work_interval(cursor, break_start)
                actual_break_end = break_end
                if actual_break_end is None:
                    active_break = True
                    current_break_minutes = _duration_minutes(break_start, now) if now > break_start else 0
                    if current_break_minutes > 0:
                        break_intervals.append({
                            "name": str(item.get("name") or item.get("break_name") or item.get("type") or "Break"),
                            "from_time": break_start.isoformat(),
                            "to_time": now.isoformat(),
                            "duration_minutes": current_break_minutes,
                            "duration": _format_duration(current_break_minutes),
                            "status": "In Progress",
                        })
                    cursor = None
                    break
                if end_of_day is not None:
                    actual_break_end = min(actual_break_end, end_of_day)
                break_minutes = _duration_minutes(break_start, actual_break_end)
                if break_minutes > 0:
                    break_intervals.append({
                        "name": str(item.get("name") or item.get("break_name") or item.get("type") or "Break"),
                        "from_time": break_start.isoformat(),
                        "to_time": actual_break_end.isoformat(),
                        "duration_minutes": break_minutes,
                        "duration": _format_duration(break_minutes),
                    })
                cursor = max(cursor, actual_break_end)

            if cursor is not None and end_of_day is not None and end_of_day > cursor:
                _append_work_interval(cursor, end_of_day, "In Progress" if is_open else "Completed")

        elapsed_minutes = (
            _duration_minutes(first_in, end_of_day)
            if first_in is not None and end_of_day is not None and end_of_day > first_in
            else 0
        )
        outside_minutes = max(0, elapsed_minutes - working_minutes)
        visible_break_minutes = sum(item["duration_minutes"] for item in break_intervals)

        return {
            "user_id": user_id,
            "employee_id": user.get("employee_id", ""),
            "name": user.get("name", ""),
            "attendance_date": date_iso,
            "status": record.get("status", "Present"),
            "attendance_source": record.get("attendance_source"),
            "attendance_type": record.get("attendance_type"),
            "first_check_in": first_in.isoformat() if first_in else None,
            "last_check_out": last_out.isoformat() if last_out else None,
            "attendance_state": "In Progress" if is_open else ("Completed" if first_in else "Not Marked"),
            "working_minutes": working_minutes,
            "working_duration": _format_duration(working_minutes),
            "elapsed_minutes": elapsed_minutes,
            "total_duration_minutes": elapsed_minutes,
            "total_duration": _format_duration(elapsed_minutes),
            **_schedule_fields_for_date(user_id, selected_date),
            "outside_minutes": outside_minutes,
            "outside_duration": _format_duration(outside_minutes),
            "visible_break_minutes": max(0, elapsed_minutes - working_minutes),
            "break_minutes": max(0, elapsed_minutes - working_minutes),
            "break_duration": _format_duration(max(0, elapsed_minutes - working_minutes)),
            "working_intervals": working_intervals,
            "break_intervals": break_intervals,
            "event_count": 1 + len(normalized_breaks) * 2 + (1 if last_out else 0),
        }

    # Do not turn an incomplete historical day into a live interval.
    is_today = selected_date == company_today()
    open_interval = bool(is_today and punch_times and len(punch_times) % 2 == 1)
    first_in = punch_times[0] if punch_times else None
    last_out = punch_times[-1] if punch_times and not open_interval else None

    working_intervals: list[dict[str, Any]] = []
    break_intervals: list[dict[str, Any]] = []
    all_gap_minutes = 0
    working_minutes = 0

    for index in range(0, len(punch_times) - 1, 2):
        check_in = punch_times[index]
        check_out = punch_times[index + 1]
        if check_out <= check_in:
            continue
        minutes = _duration_minutes(check_in, check_out)
        working_minutes += minutes
        working_intervals.append({
            "from_time": check_in.isoformat(),
            "to_time": check_out.isoformat(),
            "duration_minutes": minutes,
            "duration": _format_duration(minutes),
            "status": "Completed",
        })

    # Every checkout-to-next-check-in gap is outside time. All gaps are
    # excluded from net work, but only gaps strictly greater than 10 minutes
    # are surfaced as named breaks.
    for index in range(1, len(punch_times) - 1, 2):
        check_out = punch_times[index]
        next_check_in = punch_times[index + 1]
        if next_check_in <= check_out:
            continue
        minutes = _duration_minutes(check_out, next_check_in)
        all_gap_minutes += minutes
        if minutes > 0:
            break_intervals.append({
                "name": f"Break {len(break_intervals) + 1}",
                "from_time": check_out.isoformat(),
                "to_time": next_check_in.isoformat(),
                "duration_minutes": minutes,
                "duration": _format_duration(minutes),
            })

    if open_interval and punch_times:
        current_in = punch_times[-1]
        if now > current_in:
            minutes = _duration_minutes(current_in, now)
            working_minutes += minutes
            working_intervals.append({
                "from_time": current_in.isoformat(),
                "to_time": now.isoformat(),
                "duration_minutes": minutes,
                "duration": _format_duration(minutes),
                "status": "In Progress",
            })

    elapsed_minutes = (
        _duration_minutes(first_in, now if open_interval else last_out)
        if first_in and (open_interval or last_out)
        else 0
    )
    # For a day with a closed final checkout, total outside time is elapsed
    # span minus the actual paired work intervals. For a live day, also
    # account for all known gaps; incomplete gaps are not assumed.
    if first_in and (open_interval or last_out):
        outside_minutes = max(0, elapsed_minutes - working_minutes)
    else:
        outside_minutes = all_gap_minutes

    return {
        "user_id": user_id,
        "employee_id": user.get("employee_id", ""),
        "name": user.get("name", ""),
        "attendance_date": date_iso,
        "status": (record or {}).get("status", "Not Marked"),
        "attendance_source": source,
        "attendance_type": attendance_type,
        "first_check_in": first_in.isoformat() if first_in else None,
        "last_check_out": last_out.isoformat() if last_out else None,
        "attendance_state": "In Progress" if open_interval else ("Completed" if punch_times else "Not Marked"),
        "working_minutes": working_minutes,
        "working_duration": _format_duration(working_minutes),
        "elapsed_minutes": elapsed_minutes,
        "total_duration_minutes": elapsed_minutes,
        "total_duration": _format_duration(elapsed_minutes),
        **_schedule_fields_for_date(user_id, selected_date),
        "outside_minutes": outside_minutes,
        "outside_duration": _format_duration(outside_minutes),
        "visible_break_minutes": max(0, elapsed_minutes - working_minutes),
        "break_minutes": max(0, elapsed_minutes - working_minutes),
        "break_duration": _format_duration(max(0, elapsed_minutes - working_minutes)),
        "working_intervals": working_intervals,
        "break_intervals": break_intervals,
        "event_count": len(punch_times),
    }


def refresh_automatic_attendance_calculation(user_id: str, selected_date: date) -> bool:
    """Persist the current canonical calculation for an unlocked automatic attendance day.

    Only ESSL/WFH-generated records are eligible. Manual/admin-approved records and
    finalized payroll months are intentionally immutable here.
    """
    record = attendance_collection.find_one({"user_id": user_id, "attendance_date": selected_date.isoformat()})
    if not record or record.get("attendance_source") not in {"ESSL", "WFH_FACE_GPS", "WFH_AUTO_ABSENT"} or record.get("hr_admin_modified"):
        return False
    employee_id = str(record.get("employee_id") or "")
    if not employee_id:
        user = users_collection.find_one({"_id": ObjectId(user_id)}, {"employee_id": 1}) if ObjectId.is_valid(user_id) else None
        employee_id = str((user or {}).get("employee_id") or "")
    payroll = db["monthly_payroll_records"].find_one(
        {"employee_id": employee_id, "period": selected_date.strftime("%Y-%m")}, {"status": 1}
    ) if employee_id else None
    if (payroll or {}).get("status") in {"Approved", "Processed", "Paid"}:
        return False
    employee = users_collection.find_one({"_id": ObjectId(user_id), "is_active": True}) if ObjectId.is_valid(user_id) else None
    if not employee:
        return False
    details = _calculate_daily_attendance(user_id, selected_date, employee)
    check_in = details.get("first_check_in") or record.get("check_in_time")
    check_out = details.get("last_check_out") or record.get("check_out_time")
    permission_map = _collect_permissions(
        user_id, selected_date.isoformat(), (selected_date + timedelta(days=1)).isoformat(),
        {selected_date.isoformat(): record},
    )
    permission_entries = permission_map.get(selected_date.isoformat(), [])
    permission_extra = permission_minutes_outside_total_duration(
        [entry["_interval"] for entry in permission_entries], check_in, check_out
    )
    effective_minutes = effective_working_minutes(int(details.get("working_minutes") or 0), permission_extra)
    half = classify_half_day(
        total_duration_minutes=_attendance_qualifying_duration(details),
        permission_intervals=[entry["_interval"] for entry in permission_entries],
        recalculated_base=_is_automatic_attendance_record(record),
        half_day_threshold_minutes=int(details.get("half_day_working_duration") or 0),
        scheduled_start=details.get("scheduled_work_start_time"),
        scheduled_end=details.get("scheduled_work_end_time"),
        check_in=check_in, check_out=check_out,
        day_completed=selected_date < company_today() or bool(check_out and details.get("attendance_state") != "In Progress"),
        base_status=record.get("status") or "Not Marked",
        leave_day_part=record.get("leave_day_part"),
        leave_is_full_day=bool(record.get("status") == "Leave" and (record.get("leave_day_part") or "full_day") == "full_day"),
        working_intervals=details.get("working_intervals") or [],
    )
    status_value = record.get("status") or "Not Marked"
    if status_value not in {"Leave", "Medical Leave", "Holiday", "Weekly Off", "Permission", "Not Applicable"}:
        _status_override = half_day_status_override(
            half,
            total_duration_minutes=_attendance_qualifying_duration(details),
            half_day_threshold_minutes=int(details.get("half_day_working_duration") or 0),
            check_in=check_in, check_out=check_out,
            day_completed=selected_date < company_today() or bool(check_out and details.get("attendance_state") != "In Progress"),
            current_status=status_value, recalculated=True,
        )
        if _status_override:
            status_value = _status_override
    now = datetime.now(timezone.utc)
    values = {
        "status": status_value,
        "half_day_present": half.get("half_day_present"),
        "half_day_present_side": half.get("half_day_present_side"),
        "half_day_eligibility": half.get("half_day_eligibility"),
        "first_half_status": half.get("first_half_status"),
        "second_half_status": half.get("second_half_status"),
        "actual_working_minutes": int(details.get("working_minutes") or 0),
        "half_day_working_duration": int(details.get("half_day_working_duration") or 0),
        # Preserve the schedule used for this day's calculation so later
        # employee schedule edits cannot erase historical attendance context.
        "working_type": details.get("working_type") or "",
        "scheduled_work_start_time": details.get("scheduled_work_start_time") or "",
        "scheduled_work_end_time": details.get("scheduled_work_end_time") or "",
        "scheduled_work_duration": int(details.get("scheduled_work_duration") or 0),
        "attendance_calculation_updated_at": now,
        "attendance_calculation_version": "current",
        "updated_at": now,
    }
    result = attendance_collection.update_one(
        {"_id": record["_id"], "attendance_source": record.get("attendance_source"),
         "hr_admin_modified": {"$ne": True}},
        {"$set": values},
    )
    return bool(result.modified_count)


@router.get("/day/{user_id}")
def get_daily_attendance_breakdown(
    user_id: str,
    attendance_date: str = Query(..., description="Attendance date in YYYY-MM-DD format"),
    authorization: str | None = Header(default=None),
):
    """Return calculated work/break intervals with role-scoped employee access."""
    requester = _current_user(authorization)
    role = str(requester.get("role", "")).strip().casefold()
    selected = _validate_date(attendance_date)
    if selected > company_today():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Future attendance dates cannot be viewed.")

    if user_id == "me":
        target = requester
    else:
        if not ObjectId.is_valid(user_id):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
        target = users_collection.find_one({"_id": ObjectId(user_id), "is_active": True})
        if not target:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Employee not found.")

    target_id = str(target["_id"])
    requester_id = str(requester["_id"])
    if target_id != requester_id:
        if role in {"hr admin", "administrator"}:
            pass
        else:
            # Match the Team Members hierarchy: a manager may view any active
            # descendant (direct or indirect) whose reporting chain leads back
            # to the authenticated manager. Do not trust a client-supplied
            # manager ID or role label for this authorization decision.
            target_details = employee_details_collection.find_one({"user_id": target_id}) or {}
            current_manager_id = str(
                target.get("reporting_manager_id")
                or target_details.get("reporting_manager_id")
                or ""
            )
            seen_manager_ids = {target_id}
            authorized_descendant = False
            depth = 0
            while ObjectId.is_valid(current_manager_id) and current_manager_id not in seen_manager_ids and depth < 100:
                if current_manager_id == requester_id:
                    authorized_descendant = True
                    break
                seen_manager_ids.add(current_manager_id)
                parent_manager = users_collection.find_one(
                    {"_id": ObjectId(current_manager_id), "is_active": True},
                    {"_id": 1, "reporting_manager_id": 1},
                )
                if not parent_manager:
                    break
                parent_details = employee_details_collection.find_one({"user_id": current_manager_id}) or {}
                current_manager_id = str(
                    parent_manager.get("reporting_manager_id")
                    or parent_details.get("reporting_manager_id")
                    or ""
                )
                depth += 1
            if not authorized_descendant and role in HOD_ATTENDANCE_ROLES:
                # HODs may also view employees allocated directly to them.
                authorized_descendant = target_id in set(wfh_tracking_scope(requester)[0])
            if not authorized_descendant:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "You can view only your own attendance or authorized team members.")

    daily = _calculate_daily_attendance(target_id, selected, target)
    record = attendance_collection.find_one({"user_id": target_id, "attendance_date": selected.isoformat()}) or {}
    check_in = daily.get("first_check_in") or record.get("check_in_time")
    check_out = daily.get("last_check_out") or record.get("check_out_time")
    total_minutes = int(daily.get("working_minutes") or 0)
    permission_map = _collect_permissions(target_id, selected.isoformat(), (selected + timedelta(days=1)).isoformat(), {selected.isoformat(): record})
    permission_entries = permission_map.get(selected.isoformat(), [])
    permission_minutes = _union_minutes([entry["_interval"] for entry in permission_entries])
    permission_additional_minutes = permission_minutes_outside_total_duration(
        [entry["_interval"] for entry in permission_entries], check_in, check_out
    )
    effective_minutes = effective_working_minutes(total_minutes, permission_additional_minutes)
    day_completed = bool(selected < company_today() or (selected == company_today() and check_out and daily.get("attendance_state") != "In Progress"))
    half_day = classify_half_day(
        total_duration_minutes=_attendance_qualifying_duration(daily),
        permission_intervals=[entry["_interval"] for entry in permission_entries],
        recalculated_base=_is_automatic_attendance_record(record),
        half_day_threshold_minutes=int(daily.get("half_day_working_duration") or 0),
        scheduled_start=daily.get("scheduled_work_start_time"),
        scheduled_end=daily.get("scheduled_work_end_time"),
        check_in=check_in,
        check_out=check_out,
        day_completed=day_completed,
        base_status=record.get("status") or daily.get("status") or "Not Marked",
        leave_day_part=record.get("leave_day_part"),
        leave_is_full_day=bool(record.get("status") == "Leave" and (record.get("leave_day_part") or "full_day") == "full_day"),
        working_intervals=daily.get("working_intervals") or [],
    )
    if record.get("first_half_status") and record.get("second_half_status") and _preserve_saved_half_day_status(record):
        half_day.update(combine_half_day_statuses(record["first_half_status"], record["second_half_status"]))
        half_day["half_day_eligibility"] = record.get("half_day_eligibility")
        half_day["actual_working_minutes"] = record.get("actual_working_minutes", effective_minutes)
    issue = attendance_issue(
        check_in, check_out, daily.get("working_intervals") or [],
        attendance_date=selected, now=company_now(),
        scheduled_start=daily.get("scheduled_work_start_time"),
        scheduled_end=daily.get("scheduled_work_end_time"),
    )
    scheduled_out = daily.get("scheduled_work_end_time")
    early_going_by, late_going_by = _going_by_minutes(check_out, scheduled_out)
    _resolved_day_status = record.get("status") or daily.get("status") or "Not Marked"
    _status_override = half_day_status_override(
        half_day,
        total_duration_minutes=_attendance_qualifying_duration(daily),
        half_day_threshold_minutes=int(daily.get("half_day_working_duration") or 0),
        check_in=check_in, check_out=check_out, day_completed=day_completed,
        current_status=_resolved_day_status,
        recalculated=_is_automatic_attendance_record(record),
    )
    if _status_override:
        _resolved_day_status = _status_override

    # WFH automatic-absence records can already carry both half-day statuses as
    # Absent while their legacy top-level status remains Not Marked. Treat that
    # persisted, completed, punch-free WFH day as a full-day Absent consistently.
    # Manual edits and payroll-locked months are not recalculated by this path.
    payroll_record = db["monthly_payroll_records"].find_one(
        {"employee_id": str(target.get("employee_id") or record.get("employee_id") or ""),
         "period": selected.strftime("%Y-%m")},
        {"status": 1},
    )
    payroll_locked = str((payroll_record or {}).get("status") or "").strip().casefold() in {
        "approved", "processed", "paid",
    }
    saved_wfh_absent = (
        not payroll_locked
        and record.get("attendance_source") == "WFH_AUTO_ABSENT"
        and not check_in and not check_out
        and str(record.get("first_half_status") or "").strip().casefold() == "absent"
        and str(record.get("second_half_status") or "").strip().casefold() == "absent"
        and not record.get("hr_admin_modified")
    )
    if saved_wfh_absent:
        _resolved_day_status = "Absent"
        half_day.update(combine_half_day_statuses("Absent", "Absent"))
        # Reconcile the stale top-level status once so every other consumer
        # (calendar, attendance lists, summaries and payroll) reads the same
        # persisted result. This update is gated above by the payroll lock.
        if str(record.get("status") or "").strip().casefold() != "absent":
            reconciled_at = datetime.now(timezone.utc)
            attendance_collection.update_one(
                {
                    "_id": record["_id"],
                    "attendance_source": "WFH_AUTO_ABSENT",
                    "hr_admin_modified": {"$ne": True},
                },
                {"$set": {
                    "status": "Absent",
                    "first_half_status": "Absent",
                    "second_half_status": "Absent",
                    "half_day_present": "No",
                    "half_day_present_side": None,
                    "attendance_calculation_updated_at": reconciled_at,
                    "updated_at": reconciled_at,
                }},
            )
    return {
        **daily,
        **half_day,
        **issue,
        "wfh_manual": wfh_manual_summary(record),
        "permission_total_minutes": permission_minutes,
        "permission_additional_minutes": permission_additional_minutes,
        "effective_working_minutes": effective_minutes,
        "early_going_by_minutes": early_going_by,
        "late_going_by_minutes": late_going_by,
        "early_going_by": _format_duration(early_going_by) if early_going_by is not None else "—",
        "late_going_by": _format_duration(late_going_by) if late_going_by is not None else "—",
        "status": _resolved_day_status,
        "actual_elapsed_minutes": total_minutes,
         "total_duration_minutes": int(daily.get("elapsed_minutes") or 0),
        "total_duration": _format_duration(int(daily.get("elapsed_minutes") or 0)),
        "effective_working_minutes": effective_minutes,
        "half_day_threshold_met": bool(daily.get("half_day_working_duration") and _attendance_qualifying_duration(daily) >= int(daily.get("half_day_working_duration") or 0)),
    }


# ---------------------------------------------------------------------------
# Self-service attendance remarks (today only)
# ---------------------------------------------------------------------------

class AttendanceRemarkPayload(BaseModel):
    remark: str = Field(min_length=1, max_length=1000)


@router.get("/my/remarks")
def get_my_attendance_remark(
    authorization: str | None = Header(default=None),
):
    user = _current_user(authorization)
    today_iso = company_today().isoformat()
    saved = attendance_remarks_collection.find_one({
        "user_id": str(user["_id"]),
        "attendance_date": today_iso,
    })
    return {"attendance_date": today_iso, "remark": (saved or {}).get("remark", "")}


@router.put("/my/remarks")
def save_my_attendance_remark(
    payload: AttendanceRemarkPayload,
    authorization: str | None = Header(default=None),
):
    user = _current_user(authorization)
    remark = payload.remark.strip()
    if not remark:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Please enter a remark.")
    today_iso = company_today().isoformat()
    now = company_now()
    attendance_remarks_collection.update_one(
        {"user_id": str(user["_id"]), "attendance_date": today_iso},
        {"$set": {
            "user_id": str(user["_id"]),
            "attendance_date": today_iso,
            "remark": remark,
            "updated_at": now,
            "updated_by": str(user["_id"]),
        }, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    return {"attendance_date": today_iso, "remark": remark, "message": "Attendance remark saved."}


# ---------------------------------------------------------------------------
# HR Admin monthly attendance report and Excel export
# ---------------------------------------------------------------------------

def _monthly_report_rows(user_id: str, employee: dict[str, Any], year: int, month: int) -> list[dict[str, Any]]:
    """Build monthly rows from canonical attendance and self-service remarks."""
    today = company_today()
    if month < 1 or month > 12:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid month.")
    if year < 2000 or (year, month) > (today.year, today.month):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Future months cannot be viewed.")

    start_date = f"{year:04d}-{month:02d}-01"
    end_date = (date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)).isoformat()
    last_day = (date.fromisoformat(end_date) - timedelta(days=1)).isoformat()
    employee_id = str(employee.get("employee_id") or "")
    payroll = db["monthly_payroll_records"].find_one(
        {"employee_id": employee_id, "period": f"{year:04d}-{month:02d}"}, {"status": 1}
    ) if employee_id else None
    payroll_locked = (payroll or {}).get("status") in {"Approved", "Processed", "Paid"}
    if not payroll_locked:
        _sync_leave_for_user_range(user_id, start_date, last_day)

    records = list(attendance_collection.find({
        "user_id": user_id,
        "attendance_date": {"$gte": start_date, "$lt": end_date},
    }).sort("attendance_date", 1))
    remarks = list(attendance_remarks_collection.find({
        "user_id": user_id,
        "attendance_date": {"$gte": start_date, "$lt": end_date},
    }))
    record_by_date = {str(r.get("attendance_date", ""))[:10]: r for r in records}
    remark_by_date = {str(r.get("attendance_date", ""))[:10]: r.get("remark", "") for r in remarks}
    dates = sorted(set(record_by_date) | set(remark_by_date))
    rows: list[dict[str, Any]] = []
    for date_iso in dates:
        try:
            selected_date = date.fromisoformat(date_iso[:10])
        except (TypeError, ValueError):
            continue
        if selected_date > today:
            continue
        record = record_by_date.get(date_iso, {})
        details = _calculate_daily_attendance(user_id, selected_date, employee) if record else {}
        calculated_status = (record_effective_status(record) if record else "") or record.get("status") or details.get("status") or "Not Marked"
        if record and not payroll_locked and record.get("attendance_source") in {"ESSL", "WFH_FACE_GPS", "WFH_AUTO_ABSENT"} and not record.get("hr_admin_modified"):
            day_check_in = details.get("first_check_in") or record.get("check_in_time")
            day_check_out = details.get("last_check_out") or record.get("check_out_time")
            permission_map = _collect_permissions(
                user_id, date_iso, (selected_date + timedelta(days=1)).isoformat(), {date_iso: record}
            )
            permission_entries = permission_map.get(date_iso, [])
            permission_extra = permission_minutes_outside_total_duration(
                [entry["_interval"] for entry in permission_entries], day_check_in, day_check_out
            )
            effective_minutes = effective_working_minutes(int(details.get("working_minutes") or 0), permission_extra)
            half = classify_half_day(
                total_duration_minutes=_attendance_qualifying_duration(details),
                permission_intervals=[entry["_interval"] for entry in permission_entries],
                recalculated_base=_is_automatic_attendance_record(record),
                half_day_threshold_minutes=int(details.get("half_day_working_duration") or 0),
                scheduled_start=details.get("scheduled_work_start_time"),
                scheduled_end=details.get("scheduled_work_end_time"),
                check_in=day_check_in, check_out=day_check_out,
                day_completed=selected_date < today or bool(day_check_out and details.get("attendance_state") != "In Progress"),
                base_status=record.get("status") or "Not Marked",
                leave_day_part=record.get("leave_day_part"),
                leave_is_full_day=bool(record.get("status") == "Leave" and (record.get("leave_day_part") or "full_day") == "full_day"),
                working_intervals=details.get("working_intervals") or [],
            )
            _status_override = half_day_status_override(
                half,
                total_duration_minutes=_attendance_qualifying_duration(details),
                half_day_threshold_minutes=int(details.get("half_day_working_duration") or 0),
                check_in=day_check_in, check_out=day_check_out,
                day_completed=selected_date < today or bool(day_check_out and details.get("attendance_state") != "In Progress"),
                current_status=calculated_status, recalculated=True,
            )
            if _status_override:
                calculated_status = _status_override

            saved_wfh_absent = (
                record.get("attendance_source") == "WFH_AUTO_ABSENT"
                and not day_check_in and not day_check_out
                and str(record.get("first_half_status") or "").strip().casefold() == "absent"
                and str(record.get("second_half_status") or "").strip().casefold() == "absent"
                and not record.get("hr_admin_modified")
            )
            if saved_wfh_absent:
                calculated_status = "Absent"
                half.update(combine_half_day_statuses("Absent", "Absent"))
            recalc_values = {
                "status": calculated_status,
                "half_day_present": half.get("half_day_present"),
                "half_day_present_side": half.get("half_day_present_side"),
                "half_day_eligibility": half.get("half_day_eligibility"),
                "first_half_status": half.get("first_half_status"),
                "second_half_status": half.get("second_half_status"),
                "actual_working_minutes": int(details.get("working_minutes") or 0),
                "half_day_working_duration": int(details.get("half_day_working_duration") or 0),
                "attendance_calculation_updated_at": datetime.now(timezone.utc),
                "attendance_calculation_version": "current",
            }
            attendance_collection.update_one(
                {"_id": record["_id"], "attendance_source": record.get("attendance_source"), "hr_admin_modified": {"$ne": True}},
                {"$set": recalc_values},
            )
            record.update(recalc_values)
        break_intervals = details.get("break_intervals") or []
        break_lines = []
        for item in break_intervals:
            start = item.get("from_time")
            end = item.get("to_time")
            duration = item.get("duration") or _format_duration(item.get("duration_minutes", 0))
            try:
                start_text = _local_punch(datetime.fromisoformat(start)).strftime("%I:%M %p") if start else "—"
            except (TypeError, ValueError):
                start_text = "—"
            try:
                end_text = _local_punch(datetime.fromisoformat(end)).strftime("%I:%M %p") if end else "In progress"
            except (TypeError, ValueError):
                end_text = "In progress"
            break_lines.append(f"B{len(break_lines) + 1}: {start_text} – {end_text} ({duration})")

        rows.append({
            "attendance_date": date_iso[:10],
            "status": calculated_status,
            "first_check_in": details.get("first_check_in") if record else None,
            "last_check_out": details.get("last_check_out") if record else None,
            "working_minutes": int(details.get("working_minutes") or 0),
            "working_duration": details.get("working_duration") or "0h 00m",
            "total_duration_minutes": int(details.get("elapsed_minutes") or ((details.get("working_minutes") or 0) + (details.get("outside_minutes") or 0))),
            "total_duration": _format_duration(int(details.get("elapsed_minutes") or ((details.get("working_minutes") or 0) + (details.get("outside_minutes") or 0)))),
            "working_type": details.get("working_type") or _schedule_fields_for_date(user_id, selected_date).get("working_type") or "",
            "scheduled_work_start_time": (details.get("scheduled_work_start_time") or _schedule_fields_for_date(user_id, selected_date).get("scheduled_work_start_time")),
            "scheduled_work_end_time": (details.get("scheduled_work_end_time") or _schedule_fields_for_date(user_id, selected_date).get("scheduled_work_end_time")),
            "scheduled_work_duration": int(details.get("scheduled_work_duration") or _schedule_fields_for_date(user_id, selected_date).get("scheduled_work_duration") or 0),
            "half_day_working_duration": int(details.get("half_day_working_duration") or _schedule_fields_for_date(user_id, selected_date).get("half_day_working_duration") or 0),
            "break_minutes": int(details.get("break_minutes", details.get("visible_break_minutes", 0)) or 0),
            "break_duration": details.get("break_duration") or "0h 00m",
            "break_intervals": break_intervals,
            "break_details": "\n".join(break_lines) if break_lines else "No break intervals recorded",
            "working_intervals": details.get("working_intervals") or [],
            "attendance_type": details.get("attendance_type") or record.get("attendance_type") or (
                "WFH" if record.get("attendance_source") == "WFH_FACE_GPS" else ("Office" if record else "—")
            ),
            "attendance_source": record.get("attendance_source") or "—",
            "leave_type_code": record.get("leave_type_code") or "",
            "remarks": remark_by_date.get(date_iso) or record.get("remarks") or "",
        })
    return rows


def _report_employee(user_id: str, authorization: str | None, allow_hod: bool = False) -> dict[str, Any]:
    if allow_hod:
        # Read-only views: HODs may see employees allocated under their authority.
        _require_attendance_viewer(
            authorization, user_id,
            "Only HR Admin, Administrator or HOD can view employee attendance.",
        )
    else:
        _require_hr_admin(
            authorization,
            "Only HR Admin or Administrator can view and export employee attendance.",
        )
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid employee ID.")
    employee = users_collection.find_one({"_id": ObjectId(user_id), "is_active": True})
    if not employee:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Active employee not found.")

    # Employee Master / Employee Details are the source of department and designation;
    # these fields are not consistently copied onto the login-user document.
    employee_master = db["employees"].find_one({"employee_id": str(employee.get("employee_id") or "")}) or {}
    employee_details = db["employee_details"].find_one({"user_id": str(employee["_id"])}) or {}
    employee["department"] = employee.get("department") or employee_master.get("department") or employee_details.get("department") or ""
    employee["designation"] = employee.get("designation") or employee_master.get("designation") or employee_details.get("designation") or ""
    return employee


# ---------------------------------------------------------------------------
# Complete monthly report: every calendar date, permissions, leave, requests
# ---------------------------------------------------------------------------

SOURCE_LABELS = {
    "ESSL": "ESSL",
    "MANUAL": "Manual",
    "ATTENDANCE_REQUEST": "Attendance Request",
    "WFH_FACE_GPS": "WFH (Face + GPS)",
    "AUTO_WEEKLY_OFF": "Automatic Weekly Off (Historical)",
    "MANUAL_WEEKLY_OFF": "Manual Weekly Off",
}


def _going_by_minutes(check_out: Any, scheduled_out: Any) -> tuple[int | None, int | None]:
    """Return mutually exclusive early/late checkout minutes; None for missing values."""
    actual = _hhmm_minutes(check_out)
    scheduled = _hhmm_minutes(scheduled_out)
    if actual is None or scheduled is None:
        return None, None
    difference = actual - scheduled
    if difference > 720:
        difference -= 1440
    elif difference < -720:
        difference += 1440
    return (abs(difference), 0) if difference < 0 else (0, difference)


def _hhmm_minutes(value: Any) -> int | None:
    raw = str(value or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", raw)
    if match:
        hours, minutes = int(match.group(1)), int(match.group(2))
        return hours * 60 + minutes if hours < 24 and minutes < 60 else None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo:
            parsed = parsed.astimezone(COMPANY_TZ)
        return parsed.hour * 60 + parsed.minute
    except (TypeError, ValueError):
        return None


def _attendance_clock_hhmm(value: Any) -> str | None:
    """Return a company-local attendance clock as HH:mm, without its date."""
    if value is None or value == "":
        return None
    raw = value.isoformat() if isinstance(value, datetime) else str(value).strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::\d{2})?", raw)
    if match:
        hours, minutes = int(match.group(1)), int(match.group(2))
        if hours < 24 and minutes < 60:
            return f"{hours:02d}:{minutes:02d}"
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(COMPANY_TZ).strftime("%H:%M")
    except (TypeError, ValueError):
        return raw


def _clock_text(value: Any) -> str:
    """'14:30' -> '02:30 PM'; ISO timestamps -> company-time clock; blank -> '—'."""
    if not value:
        return "—"
    minutes = _hhmm_minutes(value)
    if minutes is not None:
        return f"{(minutes // 60) % 12 or 12:02d}:{minutes % 60:02d} {'PM' if minutes >= 720 else 'AM'}"
    try:
        parsed = datetime.fromisoformat(str(value))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(COMPANY_TZ).strftime("%I:%M %p")
    except (TypeError, ValueError):
        return str(value)


def _permission_duration_text(total_minutes: int) -> str:
    total_minutes = max(0, int(total_minutes))
    return f"{total_minutes // 60:02d} Hours {total_minutes % 60:02d} Minutes"


def _company_date_text(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(COMPANY_TZ).strftime("%d-%b-%Y")
    return str(value or "")[:10] or "—"


def _union_minutes(intervals: list[tuple[int, int]]) -> int:
    """Total minutes covered by possibly overlapping intervals (nothing counted twice)."""
    total, current_end = 0, None
    for start, end in sorted(intervals):
        if current_end is None or start > current_end:
            total += end - start
            current_end = end
        elif end > current_end:
            total += end - current_end
            current_end = end
    return total


def _permission_entry(
    source: str, start: Any, end: Any, reason: Any, status_text: str, late_permission: bool = False,
) -> dict[str, Any] | None:
    start_minutes, end_minutes = _hhmm_minutes(start), _hhmm_minutes(end)
    if start_minutes is None or end_minutes is None or end_minutes <= start_minutes:
        return None
    duration = end_minutes - start_minutes
    return {
        "permission_type": "late_permission" if late_permission else "permission",
        "label": "Late Permission" if late_permission else "Permission",
        "start_time": str(start)[:5],
        "end_time": str(end)[:5],
        "start_text": _clock_text(start),
        "end_text": _clock_text(end),
        "duration_minutes": duration,
        "duration_text": _permission_duration_text(duration),
        "reason": str(reason or "").strip(),
        "status": status_text,
        "source": source,
        "_interval": (start_minutes, end_minutes),
    }


def _collect_permissions(user_id: str, start_iso: str, end_iso: str, records: dict[str, dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Approved permissions per date from every place the project stores them.

    ``permission_requests`` holds the approval workflow; an approval is also
    copied onto the attendance record (only one per date), and attendance
    corrections / HR edits write ``approved_permission`` directly. Requests are
    the primary source; attendance-only permissions are added when they do not
    duplicate one already listed, so nothing is lost or counted twice.
    Pending, rejected and cancelled requests are never listed as permission.
    """
    result: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, str, str]] = set()
    request_ids: set[str] = set()

    def add(day: str, entry: dict[str, Any] | None) -> None:
        if not entry:
            return
        key = (day, entry["start_time"], entry["end_time"])
        if key in seen:
            return
        seen.add(key)
        result.setdefault(day, []).append(entry)

    for item in permission_requests_collection.find({
        "user_id": user_id, "status": "approved",
        "permission_date": {"$gte": start_iso, "$lt": end_iso},
    }).sort("start_time", 1):
        request_ids.add(str(item["_id"]))
        # Approved WFH Late Permissions keep their interval (calculations are
        # unchanged) but are labelled distinctly from regular Permission.
        is_late = item.get("request_type") == WFH_LATE_CHECK_IN_REQUEST_TYPE
        add(str(item["permission_date"])[:10], _permission_entry(
            "WFH Late Permission" if is_late else "Permission Request",
            item.get("start_time"), item.get("end_time"), item.get("reason"), "Approved",
            late_permission=is_late))
    for day, record in records.items():
        permission = record.get("approved_permission")
        if not isinstance(permission, dict):
            continue
        if str(permission.get("request_id") or "") in request_ids:
            continue
        origin = "Attendance Request" if permission.get("source") == "ATTENDANCE_REQUEST" else "Attendance Correction"
        add(day, _permission_entry(origin, permission.get("start_time"), permission.get("end_time"), permission.get("reason"), "Approved"))
    for entries in result.values():
        entries.sort(key=lambda entry: entry["_interval"])
    return result


def _collect_requests(user_id: str, period: str, start_iso: str, end_iso: str) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """Pending requests per date, plus each date's latest request status.

    Read-only: requests are displayed, never applied to attendance.
    """
    from app import leave as leave_module

    pending: dict[str, list[dict[str, Any]]] = {}
    latest: dict[str, tuple[Any, str]] = {}
    seen: set[tuple[str, str, str]] = set()

    def note_status(day: str, when: Any, label: str) -> None:
        stamp = when if isinstance(when, datetime) else datetime.min
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
        if day not in latest or stamp >= latest[day][0]:
            latest[day] = (stamp, label)

    for request in db["attendance_requests"].find({"user_id": user_id, "periods": period}):
        active = request.get("status") in ("pending", "processing")
        submitted = request.get("submitted_at") or request.get("created_at")
        for item in request.get("dates", []):
            day = str(item.get("attendance_date") or "")[:10]
            if not (start_iso <= day < end_iso):
                continue
            decision = item.get("decision")
            if decision == "approve":
                label = "Approved"
            elif decision == "reject":
                label = "Rejected"
            elif request.get("status") == "cancelled":
                label = "Cancelled"
            elif active:
                label = "Pending" if request.get("status") == "pending" else "Under Review"
            else:
                continue
            note_status(day, submitted, label)
            key = ("attendance", str(request["_id"]), day)
            if not active or decision or key in seen:
                continue
            seen.add(key)
            requested = item.get("requested_status") or ""
            check_in, check_out = item.get("requested_check_in_time"), item.get("requested_check_out_time")
            pending.setdefault(day, []).append({
                "request_type": "Attendance Request",
                "request_number": request.get("request_number") or "",
                "request_date": _company_date_text(submitted),
                "attendance_date": day,
                "requested_status": requested,
                "requested_check_in": _clock_text(check_in) if check_in else "",
                "requested_check_out": _clock_text(check_out) if check_out else "",
                "permission_start": _clock_text(item.get("requested_permission_start_time")) if item.get("requested_permission_start_time") else "",
                "permission_end": _clock_text(item.get("requested_permission_end_time")) if item.get("requested_permission_end_time") else "",
                "reason": (item.get("requested_permission_reason") if requested == "Permission" else None) or request.get("employee_remarks") or "",
                "status": label,
                "approver": "HR Admin",
                "approval_stage": "HR Admin Review",
            })

    approver_ids = set()
    permission_items = list(permission_requests_collection.find({
        "user_id": user_id, "permission_date": {"$gte": start_iso, "$lt": end_iso},
    }))
    for item in permission_items:
        if item.get("status") == "pending" and ObjectId.is_valid(str(item.get("approver_id") or "")):
            approver_ids.add(str(item["approver_id"]))
    approver_names = {
        str(user["_id"]): user.get("name") or ""
        for user in users_collection.find({"_id": {"$in": [ObjectId(value) for value in approver_ids]}}, {"name": 1})
    } if approver_ids else {}
    for item in permission_items:
        day = str(item.get("permission_date") or "")[:10]
        raw = str(item.get("status") or "")
        label = {"pending": "Pending", "approved": "Approved", "rejected": "Rejected", "cancelled": "Cancelled"}.get(raw, raw.title())
        note_status(day, item.get("created_at"), label)
        key = ("permission", str(item["_id"]), day)
        if raw != "pending" or key in seen:
            continue
        seen.add(key)
        stage = item.get("approval_stage") or "reporting_manager"
        stage_label = leave_module.APPROVAL_STAGES.get(stage, (None, None, stage))[2]
        is_late = item.get("request_type") == WFH_LATE_CHECK_IN_REQUEST_TYPE
        pending.setdefault(day, []).append({
            "request_type": "WFH Late Permission Request" if is_late else "Permission Request",
            "request_number": "",
            "request_date": _company_date_text(item.get("created_at")),
            "attendance_date": day,
            "requested_status": "Late Permission" if is_late else "Permission",
            "requested_check_in": "",
            "requested_check_out": "",
            "permission_start": _clock_text(item.get("start_time")),
            "permission_end": _clock_text(item.get("end_time")),
            "reason": item.get("reason") or "",
            "status": label,
            "approver": approver_names.get(str(item.get("approver_id") or ""), ""),
            "approval_stage": f"{stage_label} Approval",
        })
    for entries in pending.values():
        entries.sort(key=lambda entry: (entry["request_type"], entry["permission_start"], entry["request_number"]))
    return pending, {day: label for day, (_, label) in latest.items()}


def _pending_request_text(entries: list[dict[str, Any]]) -> str:
    lines = []
    for entry in entries:
        parts = [entry["request_type"] + (f" {entry['request_number']}" if entry["request_number"] else ""), f"Status: {entry['status']}"]
        if entry["requested_status"]:
            parts.append(f"Requested: {entry['requested_status']}")
        if entry["requested_check_in"] or entry["requested_check_out"]:
            parts.append(f"Check-in/out: {entry['requested_check_in'] or '—'} – {entry['requested_check_out'] or '—'}")
        if entry["permission_start"] or entry["permission_end"]:
            parts.append(f"Permission: {entry['permission_start'] or '—'} – {entry['permission_end'] or '—'}")
        if entry["reason"]:
            parts.append(f"Reason: {entry['reason']}")
        parts.append(f"Requested on: {entry['request_date']}")
        if entry["approver"] or entry["approval_stage"]:
            parts.append(f"Awaiting: {entry['approval_stage']}" + (f" ({entry['approver']})" if entry["approver"] else ""))
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def _complete_monthly_report(user_id: str, employee: dict[str, Any], year: int, month: int, legacy: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Every calendar date of the month, resolved with the existing attendance logic.

    ``_monthly_report_rows`` (unchanged) supplies working-time and break data for
    dates that have attendance. The Attendance Request calendar supplies the
    resolved status of *every* date (record, holiday, weekly off, approved
    leave, not marked, ...), so dates without a record are no longer dropped.
    """
    # Imported here: attendance_requests imports this module at load time.
    from app import leave as leave_module
    from app.attendance_requests import _build_calendar, _medical_leave_types

    legacy_rows = {row["attendance_date"]: row for row in (legacy if legacy is not None else _monthly_report_rows(user_id, employee, year, month))}
    calendar = _build_calendar(employee, year, month)
    start_iso = f"{year:04d}-{month:02d}-01"
    end_iso = (date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)).isoformat()
    period = f"{year:04d}-{month:02d}"

    records = {
        str(item.get("attendance_date", ""))[:10]: item
        for item in attendance_collection.find({"user_id": user_id, "attendance_date": {"$gte": start_iso, "$lt": end_iso}})
    }
    approved_overtime_by_date = {
        str(item.get("attendance_date") or "")[:10]: item
        for item in db["overtime_requests"].find({
            "employee_user_id": user_id, "attendance_date": {"$gte": start_iso, "$lt": end_iso},
            "status": "approved", "time_adjustment_request_id": {"$exists": True},
        })
    }
    permissions = _collect_permissions(user_id, start_iso, end_iso, records)
    pending, request_status = _collect_requests(user_id, period, start_iso, end_iso)

    # Derive HR Admin Edited strictly from the append-only modification audit trail.
    # Older audit rows without an actor role are resolved against the current user record.
    audit_rows = list(db["attendance_modification_history"].find(
        {"user_id": user_id, "attendance_date": {"$gte": start_iso, "$lt": end_iso}},
        {"modified_by": 1, "modified_by_role": 1, "attendance_date": 1},
    ))
    actor_ids = {str(item.get("modified_by")) for item in audit_rows if item.get("modified_by")}
    actor_roles = {
        str(item["_id"]): str(item.get("role") or "")
        for item in users_collection.find(
            {"_id": {"$in": [ObjectId(value) for value in actor_ids if ObjectId.is_valid(value)]}},
            {"role": 1},
        )
    } if actor_ids else {}
    hr_admin_edited_dates = set()
    for audit in audit_rows:
        role_name = str(audit.get("modified_by_role") or actor_roles.get(str(audit.get("modified_by") or ""), "")).strip().casefold()
        if role_name == "hr admin":
            day_value = str(audit.get("attendance_date") or "")[:10]
            if day_value:
                hr_admin_edited_dates.add(day_value)

    # Medical Leave is identified from the configured leave types (code ML / leave type id),
    # never by display name, so Normal Leave is not counted as Medical Leave.
    medical_by_id = _medical_leave_types()
    medical_codes = set(medical_by_id.values()) or {leave_module.MEDICAL_LEAVE_CODE}
    leave_type_docs = list(leave_types_collection.find({}, {"code": 1, "name": 1}))
    type_name_by_code = {str(item.get("code") or "").strip().upper(): item.get("name") or "" for item in leave_type_docs}
    type_by_id = {str(item["_id"]): item for item in leave_type_docs}
    leave_request_ids = [ObjectId(str(r["leave_request_id"])) for r in records.values() if ObjectId.is_valid(str(r.get("leave_request_id") or ""))]
    leave_type_by_request = {
        str(item["_id"]): str(item.get("leave_type_id") or "")
        for item in db["leave_requests"].find({"_id": {"$in": leave_request_ids}}, {"leave_type_id": 1})
    } if leave_request_ids else {}

    def leave_details(day: dict[str, Any], record: dict[str, Any] | None) -> dict[str, Any] | None:
        upcoming = day.get("upcoming_leave") or {}
        if not ((record and (record.get("status") == "Leave" or record.get("leave_request_id"))) or upcoming):
            return None
        code = str((record or {}).get("leave_type_code") or upcoming.get("leave_type_code") or "").strip().upper()
        type_id = leave_type_by_request.get(str((record or {}).get("leave_request_id") or ""), "")
        if type_id in type_by_id and not code:
            code = str(type_by_id[type_id].get("code") or "").strip().upper()
        is_medical = bool((record or {}).get("medical_leave")) or code in medical_codes or type_id in medical_by_id
        name = type_name_by_code.get(code) or upcoming.get("leave_type_name") or ("Medical Leave" if is_medical else "")
        part = str((record or {}).get("leave_day_part") or upcoming.get("day_part") or "full_day")
        part_label = {
            "full_day": "Full Day",
            "first_half": "First Half",
            "second_half": "Second Half",
            "both_halves": "Both Halves",
        }.get(part, part.replace("_", " ").title())
        label = f"{name} ({code})" if name and code else (name or code or "Leave")
        return {
            "leave_type_code": code,
            "leave_type_name": name,
            "leave_type": label,
            "is_medical": is_medical,
            "day_part": part,
            "day_part_label": part_label,
            "days": 1.0 if part in {"full_day", "both_halves"} else 0.5,
            "details": f"{label} · {part_label}",
        }

    rows: list[dict[str, Any]] = []
    all_permission_intervals = 0
    permission_count = 0
    medical_days = normal_days = 0.0
    for day in calendar["days"]:
        iso = day["attendance_date"]
        record = records.get(iso)
        legacy = legacy_rows.get(iso)
        selected = date.fromisoformat(iso)
        entries = permissions.get(iso, [])
        day_permission_minutes = _union_minutes([entry["_interval"] for entry in entries])
        all_permission_intervals += day_permission_minutes
        permission_count += len(entries)
        leave_info = leave_details(day, record)
        if leave_info:
            if leave_info["is_medical"]:
                medical_days += leave_info["days"]
            else:
                normal_days += leave_info["days"]
        base = legacy or {
            "attendance_date": iso,
            "first_check_in": None, "last_check_out": None,
            "working_minutes": 0, "working_duration": "0h 00m",
            "break_minutes": 0, "break_duration": "0h 00m", "break_intervals": [],
            "break_details": "No break intervals recorded",
            "attendance_type": (record or {}).get("attendance_type") or "—",
            "attendance_source": (record or {}).get("attendance_source") or "—",
            "leave_type_code": (record or {}).get("leave_type_code") or "",
            "remarks": (record or {}).get("remarks") or "",
        }
        # Use the same daily calculation for every date, including punch-only days
        # and dates without a persisted attendance document.
        day_metrics = _calculate_daily_attendance(user_id, selected, employee)
        check_in = base.get("first_check_in") or day_metrics.get("first_check_in") or day.get("check_in_time")
        check_out = base.get("last_check_out") or day_metrics.get("last_check_out") or day.get("check_out_time")
        source = base.get("attendance_source") or day_metrics.get("attendance_source") or "—"
        status_text = day.get("status_label") or day.get("status") or "Not Marked"
        if status_text == "Not Marked" and day_metrics.get("first_check_in") and day_metrics.get("last_check_out"):
            status_text = "Present"
        schedule = _schedule_fields_for_date(user_id, selected)
        approved_overtime = approved_overtime_by_date.get(iso) or {}
        time_adjustment_summary = schedule.get("time_adjustment") or {}
        approved_overtime_minutes = 0
        if approved_overtime and day_metrics.get("attendance_state") == "Completed":
            overtime_baseline = int(
                schedule.get("original_scheduled_work_duration")
                or schedule.get("scheduled_work_duration") or 0
            )
            approved_overtime_minutes = min(
                int(approved_overtime.get("duration_minutes") or 0),
                max(0, int(day_metrics.get("working_minutes") or 0) - overtime_baseline),
            )
        total_duration_minutes = int(
            base.get("total_duration_minutes")
            if base.get("total_duration_minutes") is not None
            else day_metrics.get("elapsed_minutes") or day_metrics.get("total_duration_minutes") or 0
        )
        attendance_state = day_metrics.get("attendance_state") or "Not Marked"
        today_for_completion = company_today()
        day_completed = bool(selected < today_for_completion or (selected == today_for_completion and check_out and attendance_state != "In Progress"))
        effective_permission_minutes = permission_minutes_outside_total_duration(
            [entry["_interval"] for entry in entries], check_in, check_out
        )
        effective_minutes = effective_working_minutes(
            total_duration_minutes, effective_permission_minutes,
            permission_already_included=bool(base.get("permission_included_in_working_duration")),
        )
        qualifying_total_duration_minutes = total_duration_minutes + max(0, int((schedule.get("time_adjustment") or {}).get("compensatory_time_deducted_minutes") or 0))
        half_day = classify_half_day(
            total_duration_minutes=qualifying_total_duration_minutes,
            half_day_threshold_minutes=int(schedule.get("half_day_working_duration") or 0),
            permission_intervals=[entry["_interval"] for entry in entries],
            recalculated_base=_is_automatic_attendance_record(record),
            scheduled_start=schedule.get("scheduled_work_start_time"),
            scheduled_end=schedule.get("scheduled_work_end_time"),
            check_in=check_in,
            check_out=check_out,
            day_completed=day_completed,
            base_status=status_text,
            leave_day_part=(leave_info or {}).get("day_part"),
            leave_is_full_day=bool(leave_info and (leave_info.get("day_part") or "full_day") == "full_day"),
            working_intervals=(base.get("working_intervals") if legacy is not None else day_metrics.get("working_intervals")) or [],
        )
        if record and record.get("first_half_status") and record.get("second_half_status") and _preserve_saved_half_day_status(record):
            half_day.update(combine_half_day_statuses(record["first_half_status"], record["second_half_status"]))
            half_day["half_day_eligibility"] = record.get("half_day_eligibility")
            half_day["actual_working_minutes"] = record.get("actual_working_minutes", effective_minutes)
        if is_attendance_issue_status(status_text):
            # Attendance Issue days are neither Present nor Absent in any count.
            half_day.update(first_half_status=ATTENDANCE_ISSUE_STATUS, second_half_status=ATTENDANCE_ISSUE_STATUS,
                            half_day_present="No", half_day_present_side=None)
        effective_break_intervals = base.get("break_intervals") if legacy is not None else (day_metrics.get("break_intervals") or [])
        effective_break_minutes = int(base.get("break_minutes") or 0) if legacy is not None else int(day_metrics.get("break_minutes", day_metrics.get("visible_break_minutes", 0)) or 0)
        if legacy is not None:
            effective_break_details = base.get("break_details") or "No break intervals recorded"
        else:
            break_lines = []
            for index, interval in enumerate(effective_break_intervals, 1):
                break_lines.append(
                    f"B{index}: {_clock_text(interval.get('from_time'))} – {_clock_text(interval.get('to_time'))} ({interval.get('duration') or _format_duration(interval.get('duration_minutes') or 0)})"
                )
            effective_break_details = "\n".join(break_lines) if break_lines else "No break intervals recorded"
        resolved_status = status_text
        protected_statuses = {"holiday", "weekly off", "leave", "medical leave", "not applicable", "before joining"}
        # Preserve a persisted Absent result regardless of punch availability.
        # Dates without a stored attendance record are already resolved as Not Marked.
        if status_text.casefold() not in protected_statuses:
            _status_override = half_day_status_override(
                half_day,
                total_duration_minutes=qualifying_total_duration_minutes,
                half_day_threshold_minutes=int(schedule.get("half_day_working_duration") or 0),
                check_in=check_in, check_out=check_out, day_completed=day_completed,
                current_status=status_text,
                recalculated=_is_automatic_attendance_record(record),
            )
            if _status_override:
                resolved_status = _status_override
            # No record means Not Marked. A persisted Absent status remains
            # authoritative when no punches are expected for that decision.
        rows.append({
            **{key: value for key, value in base.items() if key not in {"status"}},
            **schedule,
            "overtime_minutes": approved_overtime_minutes,
            "overtime_status": approved_overtime.get("status") or time_adjustment_summary.get("overtime_request_status") or "",
            "overtime_reason": approved_overtime.get("reason") or "",
            "compensatory_time_due_minutes": int(time_adjustment_summary.get("compensatory_time_due_minutes") or 0),
            "compensatory_time_earned_minutes": int(time_adjustment_summary.get("compensatory_time_earned_minutes") or 0),
            "compensatory_time_settled_minutes": int(time_adjustment_summary.get("compensatory_time_settled_minutes") or 0),
            "compensatory_time_pending_minutes": int(time_adjustment_summary.get("compensatory_time_pending_minutes") or 0),
            "compensatory_time_due_status": time_adjustment_summary.get("compensatory_time_due_status") or "",
            "working_type": schedule.get("working_type") or base.get("working_type") or "",
            "working_minutes": int(base.get("working_minutes") if legacy is not None else day_metrics.get("working_minutes") or 0),
            "working_duration": base.get("working_duration") if legacy is not None else (day_metrics.get("working_duration") or "0h 00m"),
            "break_minutes": effective_break_minutes,
            "break_duration": base.get("break_duration") if legacy is not None else (day_metrics.get("break_duration") or "0h 00m"),
            "break_intervals": effective_break_intervals,
            "break_details": effective_break_details,
             "actual_elapsed_minutes": total_duration_minutes,
            "total_duration_minutes": total_duration_minutes,
            "total_duration": _format_duration(total_duration_minutes),
            "effective_working_minutes": effective_minutes,
            "half_day_threshold_met": bool(schedule.get("half_day_working_duration") and total_duration_minutes >= int(schedule.get("half_day_working_duration") or 0)),
            "working_intervals": (base.get("working_intervals") if legacy is not None else day_metrics.get("working_intervals")) or [],
            **attendance_issue(
                check_in, check_out,
                (base.get("working_intervals") if legacy is not None else day_metrics.get("working_intervals")) or [],
                attendance_date=selected, now=company_now(),
                scheduled_start=schedule.get("scheduled_work_start_time"),
                scheduled_end=schedule.get("scheduled_work_end_time"),
            ),
            "early_going_by_minutes": _going_by_minutes(check_out, schedule.get("scheduled_work_end_time"))[0],
            "late_going_by_minutes": _going_by_minutes(check_out, schedule.get("scheduled_work_end_time"))[1],
            "early_going_by": _format_duration(_going_by_minutes(check_out, schedule.get("scheduled_work_end_time"))[0]) if _going_by_minutes(check_out, schedule.get("scheduled_work_end_time"))[0] is not None else "—",
            "late_going_by": _format_duration(_going_by_minutes(check_out, schedule.get("scheduled_work_end_time"))[1]) if _going_by_minutes(check_out, schedule.get("scheduled_work_end_time"))[1] is not None else "—",
            **half_day,
            "attendance_state": attendance_state,
            "day": selected.strftime("%A"),
            "status": resolved_status,
            "check_in_text": _clock_text(check_in),
            "check_out_text": _clock_text(check_out),
            "attendance_category": day.get("attendance_category") or "—",
            "attendance_source_label": SOURCE_LABELS.get(str(source), str(source)),
            "wfh_manual": wfh_manual_summary(record),
            "holiday_name": day.get("holiday_name") or "",
            "permissions": [{k: v for k, v in entry.items() if not k.startswith("_")} for entry in entries],
            "permission_total_minutes": day_permission_minutes,
            "permission_total_text": _permission_duration_text(day_permission_minutes) if entries else "",
            "leave": leave_info,
            "pending_requests": pending.get(iso, []),
            "request_status": request_status.get(iso, ""),
            "hr_admin_edited": iso in hr_admin_edited_dates,
            # Dates that existed in the original report; its metrics only cover these.
            "in_legacy": legacy is not None,
        })

    first_half_present_days = sum(1 for item in rows if str(item.get("half_day_present") or "").endswith("First Half"))
    second_half_present_days = sum(1 for item in rows if str(item.get("half_day_present") or "").endswith("Second Half"))
    half_day_present_days = sum(1 for item in rows if str(item.get("half_day_present") or "No").startswith("Yes"))
    half_status_counts = {
        "Present": 0.0, "Absent": 0.0, "Leave": 0.0,
        "Medical Leave": 0.0, "Holiday": 0.0, "Weekly Off": 0.0,
        ATTENDANCE_ISSUE_STATUS: 0.0,
    }
    for item in rows:
        for key in ("first_half_status", "second_half_status"):
            half_status = str(item.get(key) or "").strip().casefold()
            if half_status == "leave" and item.get("leave", {}).get("is_medical"):
                half_status_counts["Medical Leave"] += 0.5
                continue
            for label in half_status_counts:
                if half_status == label.casefold():
                    half_status_counts[label] += 0.5
                    break
    return {
        "rows": rows,
        "summary": {
            "total_days": len(rows),
            "present_days": half_status_counts["Present"],
            "absent_days": half_status_counts["Absent"],
            "attendance_issue_days": half_status_counts[ATTENDANCE_ISSUE_STATUS],
            "leave_days": half_status_counts["Leave"],
            "holiday_days": half_status_counts["Holiday"],
            "weekly_off_days": half_status_counts["Weekly Off"],
            "half_day_present_days": half_day_present_days,
            "first_half_present_days": first_half_present_days,
            "second_half_present_days": second_half_present_days,
            "total_working_minutes": sum(int(item.get("working_minutes") or 0) for item in rows),
            "total_working_duration": _format_duration(sum(int(item.get("working_minutes") or 0) for item in rows)),
            "total_break_minutes": sum(int(item.get("break_minutes") or 0) for item in rows),
            "total_break_duration": _format_duration(sum(int(item.get("break_minutes") or 0) for item in rows)),
            "total_elapsed_minutes": sum(int(item.get("total_duration_minutes") or 0) for item in rows),
            "total_elapsed_duration": _format_duration(sum(int(item.get("total_duration_minutes") or 0) for item in rows)),
            "total_overtime_minutes": sum(int(item.get("overtime_minutes") or 0) for item in rows),
            "total_overtime_duration": _format_duration(sum(int(item.get("overtime_minutes") or 0) for item in rows)),
            "total_compensatory_time_due_minutes": sum(int(item.get("compensatory_time_due_minutes") or 0) for item in rows),
            "total_compensatory_time_earned_minutes": sum(int(item.get("compensatory_time_earned_minutes") or 0) for item in rows),
            "total_compensatory_time_settled_minutes": sum(int(item.get("compensatory_time_settled_minutes") or 0) for item in rows),
            "total_compensatory_time_pending_minutes": sum(int(item.get("compensatory_time_pending_minutes") or 0) for item in rows),
            "permission_count": permission_count,
            # Approved WFH Late Permissions (already included in permission_count).
            "late_permission_count": sum(
                1 for item in rows for entry in (item.get("permissions") or [])
                if entry.get("permission_type") == "late_permission"
            ),
            "permission_total_minutes": all_permission_intervals,
            "permission_total_text": _permission_duration_text(all_permission_intervals),
            "medical_leave_days": medical_days,
            "normal_leave_days": normal_days,
            "pending_request_count": sum(len(items) for items in pending.values()),
            "hr_admin_edited_count": len(hr_admin_edited_dates),
            "hr_admin_edited_dates": sorted(hr_admin_edited_dates),
        },
    }


@router.get("/user/{user_id}/monthly-details")
def get_user_monthly_attendance_details(
    user_id: str,
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(default=None),
):
    """Monthly table data including shared working-time and break calculations."""
    employee = _report_employee(user_id, authorization, allow_hod=True)
    rows = _monthly_report_rows(user_id, employee, year, month)
    complete = _complete_monthly_report(user_id, employee, year, month, rows)
    return {
        "employee": {
            "user_id": str(employee["_id"]),
            "employee_id": employee.get("employee_id", ""),
            "name": employee.get("name", ""),
            "department": employee.get("department", ""),
            "designation": employee.get("designation", ""),
        },
        "year": year,
        "month": month,
        # Recorded dates only (unchanged, kept for existing consumers).
        "records": rows,
        # Every calendar date of the month, plus permission / leave / request details.
        "days": complete["rows"],
        "summary": complete["summary"],
    }


@router.get("/user/{user_id}/export.xlsx")
def export_user_monthly_attendance(
    user_id: str,
    year: int = Query(...),
    month: int = Query(...),
    authorization: str | None = Header(default=None),
):
    """Create a professionally formatted two-worksheet monthly attendance workbook."""
    employee = _report_employee(user_id, authorization)
    legacy_rows = _monthly_report_rows(user_id, employee, year, month)
    complete = _complete_monthly_report(user_id, employee, year, month, legacy_rows)
    # Daily sheet: every calendar date. Attendance Metrics: the original recorded rows only.
    all_rows = complete["rows"]
    rows = [row for row in all_rows if row.get("in_legacy")]
    report_summary = complete["summary"]

    month_name = date(year, month, 1).strftime("%B")
    employee_id = str(employee.get("employee_id") or user_id)
    employee_name = str(employee.get("name") or "Employee")

    workbook = Workbook()
    summary = workbook.active
    summary.title = "Monthly Summary"
    detail = workbook.create_sheet("Daily Attendance")

    navy = "17365D"
    blue = "D9EAF7"
    light_blue = "EAF2F8"
    green = "E2F0D9"
    orange = "FCE4D6"
    white = "FFFFFF"
    thin_grey = Side(style="thin", color="D9E1F2")

    summary.merge_cells("A1:E1")
    summary["A1"] = "EMPLOYEE MONTHLY ATTENDANCE REPORT"
    summary["A1"].font = Font(name="Aptos Display", size=16, bold=True, color=white)
    summary["A1"].fill = PatternFill("solid", fgColor=navy)
    summary["A1"].alignment = Alignment(horizontal="center", vertical="center")
    summary.row_dimensions[1].height = 30

    meta = [
        ("Employee Name", employee_name, "Employee ID", employee_id),
        ("Department", employee.get("department") or "—", "Designation", employee.get("designation") or "—"),
        ("Reporting Month", f"{month_name} {year}", "Generated On", company_now().strftime("%d-%b-%Y %I:%M %p")),
    ]
    for r, values in enumerate(meta, start=3):
        for c, value in enumerate(values, start=1):
            cell = summary.cell(r, c, value)
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if c in (1, 3):
                cell.font = Font(bold=True, color=navy)
                cell.fill = PatternFill("solid", fgColor=blue)
            else:
                cell.fill = PatternFill("solid", fgColor="F7F9FB")
        summary.row_dimensions[r].height = 24

    employee_schedule = _schedule_fields_for_date(user_id, date(year, month, 1))
    schedule_text = f"{employee_schedule.get('scheduled_work_start_time') or '—'} - {employee_schedule.get('scheduled_work_end_time') or '—'}"
    working_meta = [
        (1, "Half Day Time"), (2, format_hours_minutes(employee_schedule.get("half_day_working_duration") or 0)),
        (3, "Scheduled In / Out"), (4, schedule_text), (5, "Working Type"),
        (6, employee_schedule.get("working_type") or "—"),
    ]
    for column, value in working_meta:
        cell = summary.cell(6, column, value)
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        if column in (1, 3, 5):
            cell.font = Font(bold=True, color=navy)
            cell.fill = PatternFill("solid", fgColor=blue)
        else:
            cell.fill = PatternFill("solid", fgColor="F7F9FB")
    summary.row_dimensions[6].height = 24

    counts: dict[str, int] = {}
    for row in rows:
        status_name = str(row.get("status") or "Not Marked")
        counts[status_name] = counts.get(status_name, 0) + 1
    total_work_minutes = sum(int(row.get("working_minutes") or 0) for row in rows)
    total_break_minutes = sum(int(row.get("break_minutes") or 0) for row in rows)
    summary["A7"] = "Attendance Metric"
    summary["B7"] = "Value"
    for cell in summary[7][:2]:
        cell.font = Font(bold=True, color=white)
        cell.fill = PatternFill("solid", fgColor=navy)
        cell.alignment = Alignment(horizontal="center")
    metrics = [
        ("Total Days in Month", calendar.monthrange(year, month)[1]),
        ("Recorded Attendance Days", len(rows)),
        ("Present", sum(v for k, v in counts.items() if k.casefold() == "present")),
        ("Absent", sum(v for k, v in counts.items() if k.casefold() == "absent")),
        ("Attendance Issue", sum(v for k, v in counts.items() if k.casefold() == "attendance issue")),
        ("Leave", sum(v for k, v in counts.items() if k.casefold() == "leave")),
        ("Medical Leave", sum(v for k, v in counts.items() if k.casefold() == "medical leave")),
        ("Holiday", sum(v for k, v in counts.items() if k.casefold() == "holiday")),
        ("Weekly Off", sum(v for k, v in counts.items() if k.casefold() == "weekly off")),
        ("Not Applicable (LOP)", sum(v for k, v in counts.items() if k.casefold() == "not applicable")),
        ("Not Marked", sum(v for k, v in counts.items() if k.casefold() == "not marked")),
        ("Total Net Working Time", _format_duration(total_work_minutes)),
        ("Approved OT", report_summary.get("total_overtime_duration") or "0h 00m"),
        ("Compensatory Time Due", _format_duration(report_summary.get("total_compensatory_time_due_minutes") or 0)),
        ("Compensatory Time Earned", _format_duration(report_summary.get("total_compensatory_time_earned_minutes") or 0)),
        ("Compensatory Time Settled", _format_duration(report_summary.get("total_compensatory_time_settled_minutes") or 0)),
        ("Compensatory Time Pending", _format_duration(report_summary.get("total_compensatory_time_pending_minutes") or 0)),
        ("Total Qualifying Break Time", _format_duration(total_break_minutes)),
        ("Pending Attendance / Permission Requests", report_summary["pending_request_count"]),
    ]
    for r, (label, value) in enumerate(metrics, start=8):
        summary.cell(r, 1, label)
        summary.cell(r, 2, value)
        summary.cell(r, 1).font = Font(bold=True, color=navy)
        summary.cell(r, 1).fill = PatternFill("solid", fgColor=light_blue)
        summary.cell(r, 2).fill = PatternFill("solid", fgColor="F7F9FB")
        for cell in summary[r][:2]:
            cell.border = Border(bottom=thin_grey)
            cell.alignment = Alignment(vertical="center")
    # Four clear monthly-summary groups to the right of the attendance metrics.
    summary.merge_cells("D7:K7")
    summary["D7"] = "MONTHLY ATTENDANCE SUMMARY"
    summary["D7"].font = Font(bold=True, color=white)
    summary["D7"].fill = PatternFill("solid", fgColor=navy)
    summary["D7"].alignment = Alignment(horizontal="center", vertical="center")
    summary_groups = [
        [("Net Working Time", report_summary["total_working_duration"]),
         ("Break Time", report_summary["total_break_duration"]),
         ("Total Duration", report_summary["total_elapsed_duration"])],
        [("Present Days", report_summary["present_days"]),
         ("Absent Days", report_summary["absent_days"]),
         ("Leave Days", report_summary["leave_days"]),
         ("Holidays", report_summary["holiday_days"])],
        [("Weekly Off", report_summary["weekly_off_days"]),
         ("Medical Leave", report_summary["medical_leave_days"]),
         ("Permission Count", report_summary["permission_count"]),
         ("Permission Duration", report_summary["permission_total_text"])],
        [("Half-Day Present", report_summary["half_day_present_days"]),
         ("First Half Present", report_summary["first_half_present_days"]),
         ("Second Half Present", report_summary["second_half_present_days"]),
         ("Attendance Issue", report_summary["attendance_issue_days"]),
         ("Manual WFH Punch Days", manual_punch_days(all_rows))],
    ]
    for group_index, group in enumerate(summary_groups):
        group_col = 4 + group_index * 2
        for offset, (label, value) in enumerate(group, start=1):
            row_number = 7 + offset
            label_cell = summary.cell(row_number, group_col, label)
            value_cell = summary.cell(row_number, group_col + 1, value)
            label_cell.font = Font(bold=True, color=navy)
            label_cell.fill = PatternFill("solid", fgColor=light_blue)
            value_cell.fill = PatternFill("solid", fgColor="F7F9FB")
            for cell in (label_cell, value_cell):
                cell.border = Border(bottom=thin_grey)
                cell.alignment = Alignment(vertical="center", horizontal="left" if cell is label_cell else "center", wrap_text=True)
    summary.row_dimensions[8].height = 26
    summary.row_dimensions[9].height = 26
    summary.row_dimensions[10].height = 26
    summary.row_dimensions[11].height = 26
    summary.row_dimensions[12].height = 26
    edited_dates = report_summary.get("hr_admin_edited_dates", [])
    # Below the metrics list (it used to start at a fixed row 22 and covered
    # the last metrics once the list grew past it).
    edited_header_row = max(22, 8 + len(metrics) + 1)
    for col, text in ((1, "HR Admin Edited Attendance Summary"), (2, "Value")):
        cell = summary.cell(edited_header_row, col, text)
        cell.font = Font(bold=True, color=white)
        cell.fill = PatternFill("solid", fgColor=navy)
        cell.alignment = Alignment(horizontal="center")
    edited_summary_rows = [
        ("Total HR Admin Edited Attendance", len(edited_dates)),
        ("HR Admin Edited Dates", ", ".join(date_text[8:10] for date_text in edited_dates) if edited_dates else "No HR Admin edited attendance dates"),
    ]
    for row_number, (label, value) in enumerate(edited_summary_rows, start=edited_header_row + 1):
        summary.cell(row_number, 1, label)
        summary.cell(row_number, 2, value)
        summary.cell(row_number, 1).font = Font(bold=True, color=navy)
        summary.cell(row_number, 1).fill = PatternFill("solid", fgColor=light_blue)
        summary.cell(row_number, 2).fill = PatternFill("solid", fgColor="F7F9FB")
        for cell in summary[row_number][:2]:
            cell.border = Border(bottom=thin_grey)
            cell.alignment = Alignment(vertical="center", wrap_text=True)
    if not rows:
        summary["A16"] = "No attendance records were found for this employee and month."
        summary["A16"].font = Font(italic=True, color="666666")

    summary.column_dimensions["A"].width = 36
    summary.column_dimensions["B"].width = 28
    summary.column_dimensions["C"].width = 20
    summary.column_dimensions["D"].width = 36
    summary.column_dimensions["E"].width = 30
    for col_letter in ("F", "H", "J"):
        summary.column_dimensions[col_letter].width = 24
    for col_letter in ("G", "I", "K"):
        summary.column_dimensions[col_letter].width = 16
    summary.freeze_panes = "A7"
    summary.sheet_view.showGridLines = False
    summary.page_setup.orientation = "portrait"
    summary.page_setup.fitToWidth = 1
    summary.sheet_properties.pageSetUpPr.fitToPage = True
    summary.print_area = f"A1:K{edited_header_row + len(edited_summary_rows)}"

    headers = [
        "Attendance Date", "Day", "Status", "First Check-In", "Last Check-Out",
        "Break Duration", "Working Intervals", "Break Details", "Net Working Duration",
        "Early Going By", "Late Going By", "Attendance Type", "Source", "Leave Type", "Remarks",
        "Permission Start Time", "Permission End Time", "Permission Duration", "Permission Reason",
        "Leave Details", "Request Status", "Pending Request Details", "HR Admin Edited",
        "OT Duration", "OT Reason", "Compensatory Time Due", "Compensatory Time Earned",
        "Compensatory Time Settled", "Compensatory Time Pending", "Manual WFH Punch",
    ]
    manual_col = len(headers)
    last_letter = get_column_letter(len(headers))
    detail.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))
    title_cell = detail.cell(1, 1, f"{employee_name} — Daily Attendance — {month_name} {year}")
    title_cell.font = Font(size=14, bold=True, color=white)
    title_cell.fill = PatternFill("solid", fgColor=navy)
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    detail.row_dimensions[1].height = 28
    for col, header in enumerate(headers, start=1):
        cell = detail.cell(3, col, header)
        cell.font = Font(bold=True, color=white)
        cell.fill = PatternFill("solid", fgColor=navy)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(bottom=thin_grey)
    detail.row_dimensions[3].height = 34

    def local_clock(value: Any) -> str:
        if not value:
            return "—"
        try:
            parsed = datetime.fromisoformat(str(value))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(COMPANY_TZ).strftime("%I:%M %p")
        except (TypeError, ValueError):
            return str(value)

    for idx, row in enumerate(all_rows, start=4):
        attendance_date = date.fromisoformat(row["attendance_date"])
        permission_items = row.get("permissions", [])
        permission_duration_text = "\n".join(entry["duration_text"] for entry in permission_items) or "—"
        if permission_items:
            permission_duration_text += f"\nPermission Count: {len(permission_items)}"
        working_interval_text = "\n".join(
            f"WI{interval_index}: {local_clock(item.get('from_time'))} - {local_clock(item.get('to_time'))} "
            f"({item.get('duration') or _format_duration(item.get('duration_minutes') or 0)})"
            for interval_index, item in enumerate((row.get("working_intervals") or []), 1)
            if item.get("from_time") or item.get("to_time")
        ) or "—"
        date_value = attendance_date.strftime("%d-%b-%Y") + (" ⚠" if row.get("has_attendance_issue") else "")
        break_details_text = "\n".join(
            line for line in str(row.get("break_details") or "No qualifying breaks recorded").splitlines()
            if "total break duration:" not in line.casefold()
        ) or "No qualifying breaks recorded"
        values = [
            date_value,
            attendance_date.strftime("%A"),
            row.get("status") or "Not Marked",
            row.get("check_in_text") or "—",
            row.get("check_out_text") or "—",
            row.get("break_duration") or "0h 00m",
            working_interval_text,
            break_details_text,
            row.get("working_duration") or "0h 00m",
            row.get("early_going_by") or "—",
            row.get("late_going_by") or "—",
            row.get("attendance_category") if row.get("attendance_category") not in (None, "—") else (
                {"WFH": "Work From Home", "OFFICE": "Office", "Office": "Office"}.get(str(row.get("attendance_type")), row.get("attendance_type") or "—")
            ),
            row.get("attendance_source_label") or row.get("attendance_source") or "—",
            (row.get("leave") or {}).get("leave_type") or "—",
            row.get("remarks") or "—",
            "\n".join(entry["start_text"] for entry in permission_items) or "—",
            "\n".join(entry["end_text"] for entry in permission_items) or "—",
            permission_duration_text,
            "\n".join(entry["reason"] or "—" for entry in permission_items) or "—",
            (row.get("leave") or {}).get("details") or "—",
            row.get("request_status") or "—",
            _pending_request_text(row.get("pending_requests", [])) or "—",
            "Yes" if row.get("hr_admin_edited") else "No",
            _format_duration(row.get("overtime_minutes") or 0),
            row.get("overtime_reason") or "—",
            _format_duration(row.get("compensatory_time_due_minutes") or 0),
            _format_duration(row.get("compensatory_time_earned_minutes") or 0),
            _format_duration(row.get("compensatory_time_settled_minutes") or 0),
            _format_duration(row.get("compensatory_time_pending_minutes") or 0),
            manual_punch_text(row.get("wfh_manual")),
        ]
        for col, value in enumerate(values, start=1):
            cell = detail.cell(idx, col, value)
            cell.alignment = Alignment(
                vertical="top",
                wrap_text=col in (7, 8, 15, 18, 19, 20, 22, 25, manual_col),
                horizontal="left" if col in (7, 8, 15, 19, 20, 22, 25, manual_col) else "center",
            )
            cell.border = Border(bottom=thin_grey)
            if idx % 2 == 0:
                cell.fill = PatternFill("solid", fgColor="F7F9FB")
            if col == 1:
                cell.number_format = "DD-MMM-YYYY"
            if col == 3:
                normalized = str(value).casefold()
                if normalized == "half-day present":
                    cell.fill = PatternFill("solid", fgColor="DDEBF7")
                elif normalized == "present":
                    cell.fill = PatternFill("solid", fgColor=green)
                elif normalized == "absent":
                    cell.fill = PatternFill("solid", fgColor="F4CCCC")
                elif normalized == "attendance issue":
                    cell.fill = PatternFill("solid", fgColor="FFE699")
                elif normalized in {"leave", "medical leave"}:
                    cell.fill = PatternFill("solid", fgColor=orange)
                elif normalized == "holiday":
                    cell.fill = PatternFill("solid", fgColor=blue)
                elif normalized == "weekly off":
                    cell.fill = PatternFill("solid", fgColor="EDEDED")
                elif normalized == "not marked":
                    cell.fill = PatternFill("solid", fgColor="FFF2CC")
            if col == 21 and str(value).casefold() in {"pending", "under review"}:
                cell.fill = PatternFill("solid", fgColor="FFF2CC")
            if col == manual_col and manual_punch_fill(row.get("wfh_manual")):
                cell.fill = PatternFill("solid", fgColor=manual_punch_fill(row.get("wfh_manual")))
        # Size each row for BOTH the break list and the complete remark.
        # Excel does not always auto-fit row heights in generated workbooks,
        # so estimate wrapped lines using the configured column widths.
        break_text = str(row.get("break_details") or "No qualifying breaks recorded")
        remark_text = str(row.get("remarks") or "—")

        def _wrapped_line_count(value: str, width: int) -> int:
            # Count explicit newlines and estimate lines caused by wrapping.
            return sum(
                max(1, math.ceil(max(1, len(line)) / width))
                for line in value.splitlines() or [""]
            )

        estimated_lines = max(
            _wrapped_line_count(str(values[6]), 38),
            _wrapped_line_count(break_text, 22),
            _wrapped_line_count(remark_text, 43),
            _wrapped_line_count(str(values[21]), 60),
            _wrapped_line_count(str(values[17]), 26),
            len(row.get("permissions", [])),
        )
        # Keep ordinary rows compact while allowing long remarks to expand.
        detail.row_dimensions[idx].height = min(300, max(24, 15 * estimated_lines + 6))

    if all_rows:
        table = Table(displayName="MonthlyAttendance", ref=f"A3:{last_letter}{3 + len(all_rows)}")
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showFirstColumn=False, showLastColumn=False, showRowStripes=True, showColumnStripes=False)
        detail.add_table(table)
    else:
        detail.cell(4, 1, "No attendance records were found for this employee and month.")
        detail.merge_cells(f"A4:{last_letter}4")
        detail["A4"].font = Font(italic=True, color="666666")

    # A wider Remarks column plus wrapped text and dynamic row heights keeps
    # long employee remarks readable without truncating the exported value.
    widths = [17, 15, 18, 18, 18, 18, 38, 22, 32, 17, 17, 22, 20, 22, 45, 20, 20, 26, 30, 30, 16, 60, 18,
              16, 30, 22, 22, 22, 22, 36]
    for idx, width in enumerate(widths, start=1):
        detail.column_dimensions[get_column_letter(idx)].width = width
    detail.freeze_panes = "A4"
    detail.auto_filter.ref = f"A3:{last_letter}{max(3, 3 + len(all_rows))}"
    detail.sheet_view.showGridLines = False
    detail.page_setup.orientation = "landscape"
    detail.page_setup.fitToWidth = 1
    detail.page_setup.fitToHeight = 0
    detail.sheet_properties.pageSetUpPr.fitToPage = True
    detail.print_title_rows = "1:3"
    detail.sheet_properties.pageSetUpPr.autoPageBreaks = False
    detail.page_margins.left = 0.25
    detail.page_margins.right = 0.25
    detail.page_margins.top = 0.5
    detail.page_margins.bottom = 0.5
    detail.print_area = f"A1:{last_letter}{max(4, 3 + len(all_rows))}"

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "_", employee_id).strip("_") or "employee"
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", employee_name).strip("_") or "employee"
    filename = f"Attendance_{safe_name}_{safe_id}_{month_name}_{year}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# Multi-employee monthly attendance export (HR Admin / Administrator)
# ---------------------------------------------------------------------------

def _export_employee_directory() -> list[dict[str, Any]]:
    _, rows = _load_department_employees(include_inactive=True)
    by_id = {str(row["user_id"]): row for row in rows}
    users = list(users_collection.find({}))
    result = []
    for user in users:
        user_id = str(user.get("_id") or "")
        row = by_id.get(user_id)
        if not row:
            continue
        details = db["employee_details"].find_one({"user_id": user_id}) or {}
        master = db["employees"].find_one({"employee_id": str(user.get("employee_id") or "")}) or {}
        row = {
            **row,
            "name": str(user.get("name") or master.get("employee_name") or "").strip(),
            "employee_id": str(user.get("employee_id") or ""),
            "employee_code": str(user.get("essl_employee_id") or ""),
            "department_id": row.get("department_id") or "",
            "department_name": row.get("department_name") or str(user.get("department") or details.get("department") or ""),
            "joining_date": row.get("joining_date") or str(details.get("date_of_joining") or user.get("date_of_joining") or "")[:10] or None,
            "relieving_date": row.get("relieving_date") or next((str(details.get(key) or user.get(key) or "")[:10] for key in ("date_of_leaving", "relieving_date", "resignation_date", "last_working_date") if details.get(key) or user.get(key)), None),
            "is_active": user.get("is_active") is not False,
        }
        result.append(row)
    result.sort(key=lambda item: (str(item.get("name") or "").casefold(), str(item.get("employee_id") or "")))
    return result


def _export_month_window(year: int, month: int) -> tuple[date, date]:
    if month < 1 or month > 12 or year < 2000 or year > 2100:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a valid attendance month and year.")
    today = company_today()
    if (year, month) > (today.year, today.month):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Future attendance months cannot be exported.")
    start = date(year, month, 1)
    end = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
    return start, end


def _employee_month_eligibility(employee: dict[str, Any], start: date, end: date) -> tuple[bool, str]:
    joining = date.fromisoformat(str(employee["joining_date"])[:10]) if employee.get("joining_date") else None
    leaving = date.fromisoformat(str(employee["relieving_date"])[:10]) if employee.get("relieving_date") else None
    if joining and joining > end:
        return False, "Joined after the selected month."
    if leaving and leaving < start:
        return False, "Employment ended before the selected month."
    if not joining:
        # Legacy records with no joining date remain selectable; attendance is still
        # constrained by actual attendance data and existing project rules.
        return True, "Joining date not recorded."
    return True, ""


@router.get("/export-options")
def get_attendance_export_options(
    year: int = Query(..., ge=2000, le=2100),
    month: int = Query(..., ge=1, le=12),
    department_id: str = Query(default="all"),
    authorization: str | None = Header(default=None),
):
    _require_hr_admin(authorization, "Only HR Admin or Administrator can export employee attendance.")
    start, end = _export_month_window(year, month)
    _, all_departments = _load_department_employees(include_inactive=True)
    employees = _export_employee_directory()
    if department_id and department_id != "all":
        employees = [item for item in employees if str(item.get("department_id") or "") == department_id]
    result = []
    for employee in employees:
        eligible, reason = _employee_month_eligibility(employee, start, end)
        result.append({
            "user_id": employee["user_id"],
            "employee_id": employee.get("employee_id") or "",
            "employee_code": employee.get("employee_code") or "",
            "name": employee.get("name") or "",
            "department_id": employee.get("department_id") or "",
            "department_name": employee.get("department_name") or "",
            "joining_date": employee.get("joining_date"),
            "relieving_date": employee.get("relieving_date"),
            "is_active": bool(employee.get("is_active")),
            "eligible": eligible,
            "eligibility_message": reason,
        })
    return {
        "year": year,
        "month": month,
        "employees": result,
        "selected_count": sum(1 for item in result if item["eligible"]),
    }




@router.post("/export.xlsx")
def export_multiple_employee_attendance(
    payload: dict[str, Any],
    authorization: str | None = Header(default=None),
):
    _require_hr_admin(authorization, "Only HR Admin or Administrator can export employee attendance.")
    try:
        year = int(payload.get("year"))
        month = int(payload.get("month"))
    except (TypeError, ValueError):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select a valid attendance month and year.")
    start, end = _export_month_window(year, month)
    employee_ids = list(dict.fromkeys(str(value).strip() for value in (payload.get("employee_ids") or []) if str(value).strip()))
    department_id = str(payload.get("department_id") or "all")
    if not employee_ids:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select at least one eligible employee.")
    if len(employee_ids) > 500:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Select no more than 500 employees per export.")
    if any(not ObjectId.is_valid(value) for value in employee_ids):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "One or more selected employee IDs are invalid.")

    directory = {item["user_id"]: item for item in _export_employee_directory()}
    _, dept_rows = _load_department_employees(include_inactive=True)
    dept_by_user = {str(item["user_id"]): item.get("department_id") or "" for item in dept_rows}
    selected = []
    for user_id in employee_ids:
        employee_info = directory.get(user_id)
        if not employee_info:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Employee {user_id} was not found.")
        eligible, reason = _employee_month_eligibility(employee_info, start, end)
        if not eligible:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{employee_info.get('name') or user_id}: {reason}")
        if department_id != "all" and dept_by_user.get(user_id) != department_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"{employee_info.get('name') or user_id} does not belong to the selected department.")
        user = users_collection.find_one({"_id": ObjectId(user_id)})
        if not user:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"Employee {user_id} was not found.")
        master = db["employees"].find_one({"employee_id": str(user.get("employee_id") or "")}) or {}
        details = db["employee_details"].find_one({"user_id": user_id}) or {}
        employee = {
            **user,
            "department": employee_info.get("department_name") or details.get("department") or master.get("department") or "",
            "designation": details.get("designation") or master.get("designation") or user.get("designation") or "",
            "date_of_joining": employee_info.get("joining_date"),
            "date_of_leaving": employee_info.get("relieving_date"),
        }
        selected.append((employee_info, employee, details))

    month_name = date(year, month, 1).strftime("%B")
    company = db["companies"].find_one({"is_active": {"$ne": False}}, {"company_name": 1, "name": 1}) or {}
    company_name = company.get("company_name") or company.get("name") or "HRMS"
    generated_on = company_now().strftime("%d-%b-%Y %I:%M %p")

    employee_reports = []
    for info, employee, working_details in selected:
        legacy_rows = _monthly_report_rows(str(employee["_id"]), employee, year, month)
        complete = _complete_monthly_report(str(employee["_id"]), employee, year, month, legacy_rows)
        rows = complete["rows"]
        joining = date.fromisoformat(str(info["joining_date"])[:10]) if info.get("joining_date") else None
        leaving = date.fromisoformat(str(info["relieving_date"])[:10]) if info.get("relieving_date") else None
        rows = [
            item for item in rows
            if (not joining or date.fromisoformat(item["attendance_date"]) >= joining)
            and (not leaving or date.fromisoformat(item["attendance_date"]) <= leaving)
        ]
        employee_reports.append({"info": info, "employee": employee, "working_details": working_details, "rows": rows})

    output = build_multi_employee_attendance_workbook(
        employee_reports,
        company_name=company_name,
        month=month,
        year=year,
        generated_on=generated_on,
    )
    filename = f"Daily_Attendance_Report_{month_name}_{year}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# WFH live GPS tracking and location-compliance monitoring
# ---------------------------------------------------------------------------

wfh_tracking_collection = db["wfh_gps_tracking_sessions"]
wfh_tracking_device_locks_collection = db["wfh_gps_tracking_device_locks"]
wfh_location_incidents_collection = db["wfh_location_violations"]
wfh_gps_points_collection = db["wfh_gps_tracking_points"]
wfh_tracking_settings_collection = db["wfh_gps_tracking_settings"]


def _wfh_gps_tracking_globally_enabled() -> bool:
    config = wfh_tracking_settings_collection.find_one({"_id": "organization"}) or {}
    return config.get("gps_track_enabled") is True


def _wfh_gps_tracking_enabled(user: dict[str, Any]) -> bool:
    return _wfh_gps_tracking_globally_enabled() and user.get("gps_track_enabled") is True


def _wfh_gps_tracked_user_check() -> Callable[[str], bool]:
    """Return a check of whether GPS Track is on for a user id.

    GPS alerts are only for employees HR Admin has GPS Track switched on for.
    The organization switch and each employee are read once per returned check,
    so one background sweep stays cheap.
    """
    globally_enabled = _wfh_gps_tracking_globally_enabled()
    known: dict[str, bool] = {}

    def is_tracked(user_id: str) -> bool:
        if not globally_enabled:
            return False
        if user_id not in known:
            user = users_collection.find_one(
                {"_id": ObjectId(user_id)}, {"gps_track_enabled": 1},
            ) if ObjectId.is_valid(user_id) else None
            known[user_id] = (user or {}).get("gps_track_enabled") is True
        return known[user_id]

    return is_tracked


def _end_incident_gps_track_off(incident: dict[str, Any], ended_at: datetime) -> None:
    """Close an open incident because GPS Track was switched off.

    Left open, it would alert the whole chain at once if tracking came back on.
    """
    wfh_location_incidents_collection.update_one(
        {"_id": incident["_id"], "status": "active"},
        {"$set": {"status": "ended_gps_track_off", "ended_at": ended_at}},
    )


# Liveness check for WFH check-in/out, chosen by HR Admin:
# "head_turn" (default) - turn the head to one side and back;
# "blink" - look straight and blink once. Registration always uses both
# head turns. In blink mode an employee with a location tamper incident
# today (mock location, location off, permission revoked) gets the head turn.
WFH_LIVENESS_MODES = ("head_turn", "blink")
WFH_TAMPER_INCIDENT_TYPES = ("mock_location", "location_disabled", "permission_revoked")


def _wfh_liveness_mode() -> str:
    config = wfh_tracking_settings_collection.find_one({"_id": "organization"}, {"liveness_mode": 1}) or {}
    mode = config.get("liveness_mode")
    return mode if mode in WFH_LIVENESS_MODES else "head_turn"


def _wfh_has_tamper_incident_today(user_id: str) -> bool:
    return wfh_location_incidents_collection.count_documents({
        "user_id": user_id,
        "attendance_date": company_today().isoformat(),
        "incident_type": {"$in": list(WFH_TAMPER_INCIDENT_TYPES)},
    }, limit=1) > 0


def _wfh_attendance_liveness_actions(user_id: str) -> list[str]:
    if _wfh_liveness_mode() == "blink" and not _wfh_has_tamper_incident_today(user_id):
        return ["blink"]
    return [secrets.choice(("turn_left", "turn_right"))]


@router.get("/wfh/liveness/settings")
def get_wfh_liveness_settings(authorization: str | None = Header(default=None)):
    _require_wfh_admin(authorization)
    return {"liveness_mode": _wfh_liveness_mode()}


class WfhLivenessSettingsPayload(BaseModel):
    liveness_mode: Literal["head_turn", "blink"]


@router.put("/wfh/liveness/settings")
def update_wfh_liveness_settings(payload: WfhLivenessSettingsPayload, authorization: str | None = Header(default=None)):
    admin = _require_wfh_admin(authorization)
    now = datetime.now(timezone.utc)
    previous = _wfh_liveness_mode()
    wfh_tracking_settings_collection.update_one(
        {"_id": "organization"},
        {"$set": {"liveness_mode": payload.liveness_mode, "liveness_mode_updated_at": now,
                  "liveness_mode_updated_by": str(admin["_id"])}},
        upsert=True,
    )
    if previous != payload.liveness_mode:
        try:
            audit_logs_collection.insert_one({
                "user_id": str(admin["_id"]), "action": "WFH_LIVENESS_MODE_CHANGED",
                "details": {"from": previous, "to": payload.liveness_mode}, "timestamp": now,
            })
        except Exception:  # noqa: BLE001 - the setting itself is saved
            logger.exception("Could not audit the WFH liveness mode change")
    return {"liveness_mode": payload.liveness_mode}


@router.get("/wfh/tracking/settings")
def get_wfh_tracking_settings(authorization: str | None = Header(default=None)):
    _require_wfh_admin(authorization)
    return {"gps_track_enabled": _wfh_gps_tracking_globally_enabled()}


@router.put("/wfh/tracking/settings")
def update_wfh_tracking_settings(payload: dict[str, Any], authorization: str | None = Header(default=None)):
    admin = _require_wfh_admin(authorization)
    enabled = payload.get("gps_track_enabled") is True
    now = datetime.now(timezone.utc)
    wfh_tracking_settings_collection.update_one(
        {"_id": "organization"},
        {"$set": {"gps_track_enabled": enabled, "updated_at": now, "updated_by": str(admin["_id"])}},
        upsert=True,
    )
    return {"gps_track_enabled": enabled}


class WfhTrackingUpdatePayload(WfhLocationPayload):
    session_id: str = Field(min_length=8, max_length=100)
    device_id: str | None = Field(default=None, min_length=16, max_length=128)
    device_token: str | None = Field(default=None, min_length=32, max_length=256)
    client_event_id: str | None = Field(default=None, min_length=8, max_length=100)
    offline_sync: bool = False
    attendance_date: str | None = None
    device_source: str | None = Field(default=None, max_length=40)


class WfhTrackingSessionPayload(BaseModel):
    session_id: str = Field(min_length=8, max_length=100)
    device_id: str | None = Field(default=None, min_length=16, max_length=128)
    device_token: str | None = Field(default=None, min_length=32, max_length=256)
    device_name: str | None = Field(default=None, max_length=120)
    device_type: str | None = Field(default=None, max_length=40)


def ensure_wfh_tracking_indexes() -> None:
    wfh_tracking_collection.create_index([("user_id", 1), ("attendance_date", 1), ("session_id", 1)], unique=True)
    wfh_tracking_collection.create_index([("tracking_status", 1), ("last_update_at", 1)])
    wfh_tracking_device_locks_collection.create_index("user_id", unique=True, name="uq_wfh_tracking_device_user")
    wfh_tracking_device_locks_collection.create_index("last_seen_at", expireAfterSeconds=60 * 60 * 24, name="ttl_wfh_tracking_device_lock")
    wfh_location_incidents_collection.create_index([("incident_id", 1)], unique=True)
    wfh_location_incidents_collection.create_index([("status", 1), ("started_at", 1)])
    # One active incident per session *and type*: a fake-GPS or location-off
    # incident can be open while an outside-area incident is open.
    try:
        wfh_location_incidents_collection.drop_index("one_active_wfh_location_incident_per_session")
    except Exception:
        pass
    wfh_location_incidents_collection.create_index(
        [("user_id", 1), ("session_id", 1), ("incident_type", 1)], unique=True,
        partialFilterExpression={"status": "active"},
        name="one_active_wfh_incident_per_session_type",
    )
    wfh_location_incidents_collection.create_index([("attendance_date", -1), ("user_id", 1)])
    wfh_gps_points_collection.create_index([("user_id", 1), ("attendance_date", 1), ("session_id", 1), ("captured_at", -1)])
    wfh_gps_points_collection.create_index(
        [("user_id", 1), ("session_id", 1), ("client_event_id", 1)],
        unique=True,
        partialFilterExpression={"client_event_id": {"$type": "string"}},
        name="uq_wfh_gps_points_client_event",
    )
    wfh_gps_points_collection.create_index("expire_at", expireAfterSeconds=0)



def _wfh_aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def compute_wfh_compliance(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
    from app.wfh_incidents import compute_compliance
    return compute_compliance(*args, **kwargs)


def _wfh_utc_iso(value: Any) -> Any:
    if not isinstance(value, datetime):
        return value
    normalized = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    return normalized.astimezone(timezone.utc).isoformat()


def _wfh_distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2-lat1), math.radians(lon2-lon1)
    a = math.sin(dp/2)**2 + math.cos(p1)*math.cos(p2)*math.sin(dl/2)**2
    return radius * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1-a)))


def _release_wfh_tracking_device_lock(user_id: str, session_id: str, released_at: datetime | None = None) -> None:
    wfh_tracking_device_locks_collection.update_one(
        {"user_id": str(user_id), "session_id": str(session_id)},
        {"$set": {"released_at": released_at or datetime.now(timezone.utc)}},
    )


def _stop_wfh_tracking_session(user_id: str, attendance_date: str, session_id: str, reason: str) -> None:
    now = datetime.now(timezone.utc)
    tracking_key = {
        "user_id": user_id,
        "attendance_date": attendance_date,
        "session_id": session_id,
    }
    wfh_tracking_collection.update_one(
        tracking_key,
        {"$set": {"tracking_status": "stopped", "stopped_at": now, "stop_reason": reason}},
    )
    _release_wfh_tracking_device_lock(user_id, session_id, now)
    wfh_location_incidents_collection.update_many(
        {"user_id": user_id, "session_id": session_id, "status": "active"},
        {"$set": {"status": f"ended_{reason}", "ended_at": now}},
    )


def stop_active_wfh_tracking_for_user(user_id: str) -> None:
    today = company_today().isoformat()
    attendance = attendance_collection.find(
        {
            "user_id": str(user_id),
            "attendance_date": today,
            "attendance_source": "WFH_FACE_GPS",
            "wfh_day_completed": {"$ne": True},
        },
        {"_id": 0, "attendance_date": 1, "wfh_sessions": 1},
    )
    for record in attendance:
        for session in record.get("wfh_sessions") or []:
            if not session.get("check_out_at") and session.get("session_id"):
                _stop_wfh_tracking_session(
                    str(user_id), str(record.get("attendance_date")), str(session["session_id"]), "logout"
                )



def _wfh_escalation_recipients(employee_id: str) -> dict[int, list[str]]:
    """Return only this employee's active, explicitly assigned GPS authorities.

    Stage 0 is the employee; subsequent stages are the explicitly assigned
    Reporting Manager, Line Manager, HOD and HR Admin.
    """
    employee = (
        users_collection.find_one({"_id": ObjectId(employee_id)})
        if ObjectId.is_valid(employee_id) else None
    ) or {}
    details = employee_details_collection.find_one({"user_id": employee_id}) or {}

    def _assignment(field: str) -> str:
        return str(employee.get(field) or details.get(field) or "")

    reporting_manager = _assignment("reporting_manager_id")
    line_manager = _assignment("line_manager_id")
    hod_id = _assignment("hod_id")
    assigned_hr_admin = _assignment("hr_admin_id")

    def _active_user_with_role(user_id: str, role_pattern: str | None = None) -> bool:
        if not ObjectId.is_valid(user_id):
            return False
        query: dict[str, Any] = {"_id": ObjectId(user_id), "is_active": {"$ne": False}}
        if role_pattern:
            query["role"] = {"$regex": role_pattern, "$options": "i"}
        return users_collection.find_one(query, {"_id": 1}) is not None

    assignments = (
        (1, reporting_manager, None),
        (2, line_manager, None),
        # HRMS stores the HOD approver role as "HR Manager".
        (3, hod_id, r"^(hr[ _-]?manager|hod|head[ _-]?of[ _-]?department)$"),
        (4, assigned_hr_admin, r"^(hr[ _-]?admin|administrator)$"),
    )
    result: dict[int, list[str]] = {0: [str(employee_id)] if _active_user_with_role(str(employee_id)) else []}
    used: set[str] = {str(employee_id)}
    for stage, user_id, role_pattern in assignments:
        recipient = str(user_id or "")
        if recipient and recipient not in used and _active_user_with_role(recipient, role_pattern):
            result[stage] = [recipient]
            used.add(recipient)
        else:
            result[stage] = []
    return result


def _wfh_gps_outage_thresholds(employee_id: str) -> dict[int, int]:
    """GPS-unavailable alerts, in seconds after the outage starts (which is
    already WFH_GPS_STALE_AFTER_SECONDS = 5 minutes after the last contact):
    the employee at once, assigned authorities from 10 minutes of silence,
    one minute apart. Geofence alerts keep _wfh_gps_escalation_thresholds."""
    recipients = _wfh_escalation_recipients(employee_id)
    thresholds = {0: 0}
    next_threshold = 300
    for stage in (1, 2, 3, 4):
        if recipients.get(stage):
            thresholds[stage] = next_threshold
            next_threshold += 60
    return thresholds


def _wfh_gps_escalation_thresholds(employee_id: str) -> dict[int, int]:
    """Employee alert at 2 minutes, then one minute per assigned authority."""
    recipients = _wfh_escalation_recipients(employee_id)
    thresholds = {0: 120}
    next_threshold = 180
    for stage in (1, 2, 3, 4):
        if recipients.get(stage):
            thresholds[stage] = next_threshold
            next_threshold += 60
    return thresholds


def _wfh_ist_timestamp(value: Any) -> str:
    """Format persisted GPS event timestamps in Indian Standard Time (UTC+05:30)."""
    if not value:
        return "Unavailable"
    parsed = value if isinstance(value, datetime) else None
    if parsed is None and isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return str(value)
    if parsed is None:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    ist = timezone(timedelta(hours=5, minutes=30))
    return parsed.astimezone(ist).strftime("%d %b %Y, %I:%M:%S %p IST")


def _notify_wfh_location_stage(incident: dict[str, Any], stage: int) -> bool:
    from app.notifications import create_system_notification
    recipients = _wfh_escalation_recipients(str(incident.get("user_id") or "")).get(stage, [])
    recipients = list(dict.fromkeys(value for value in recipients if value))
    if not recipients:
        return False
    employee_id = str(incident.get("user_id") or "")
    employee = users_collection.find_one({"_id": ObjectId(employee_id)}) if ObjectId.is_valid(employee_id) else None
    name = (employee or {}).get("name") or (employee or {}).get("full_name") or "Employee"
    employee_details = employee_details_collection.find_one({"user_id": employee_id}) or {}
    employee_code = employee_details.get("employee_id") or (employee or {}).get("employee_id") or "N/A"
    labels = {0: "Employee", 1: "Reporting Manager", 2: "Line Manager", 3: "HOD", 4: "HR Admin"}
    event_key = f"wfh-geofence:{incident['incident_id']}:outside:{stage}"
    create_system_notification(
        title="Employee Outside Approved Location",
        message=(f"Verified WFH location alert for {name} (Employee ID: {employee_code}). "
                 f"The latest confirmed phone GPS reading is outside the approved WFH area. "
                 f"Attendance date: {incident.get('attendance_date')}; session: {incident.get('session_number')}; "
                 f"first confirmed outside reading: {_wfh_ist_timestamp(incident.get('started_at'))}; "
                 f"latest confirmed reading: {_wfh_ist_timestamp(incident.get('last_verified_location_at') or incident.get('started_at'))}; "
                 f"distance from registered location: {round(float(incident.get('distance_m') or 0))} m; "
                 f"approved radius: {round(float(incident.get('radius_m') or 0))} m; "
                 f"notification stage: {labels[stage]}."),
        validity=timedelta(days=30), event_key=event_key, user_ids=recipients,
        notification_kind="leave",
    )
    # Atomic addToSet makes retries and multi-worker sweeps idempotent.
    wfh_location_incidents_collection.update_one(
        {"incident_id": incident["incident_id"], "notified_stages": {"$ne": stage}},
        {"$addToSet": {"notified_stages": stage}, "$set": {"last_escalation_at": datetime.now(timezone.utc), f"notified_recipients.{stage}": recipients}},
    )
    return True


def _notify_wfh_geofence_recovery(incident: dict[str, Any]) -> int:
    from app.notifications import create_system_notification
    employee_id = str(incident.get("user_id") or "")
    recipients_by_stage = _wfh_escalation_recipients(employee_id)
    saved_recipients = incident.get("notified_recipients") or {}
    employee = users_collection.find_one({"_id": ObjectId(employee_id)}) if ObjectId.is_valid(employee_id) else None
    employee_detail = employee_details_collection.find_one({"user_id": employee_id}) or {}
    employee_name = (employee or {}).get("name") or (employee or {}).get("full_name") or "Employee"
    employee_code = employee_detail.get("employee_id") or (employee or {}).get("employee_id") or "N/A"
    sent = 0
    for stage in sorted(set(incident.get("notified_stages") or [])):
        current_assignees = set(recipients_by_stage.get(int(stage), []))
        saved = saved_recipients.get(str(stage))
        recipients = [value for value in (saved if saved is not None else current_assignees)
                      if value in current_assignees]
        if not recipients:
            continue
        create_system_notification(
            title="Employee Returned to Approved Location",
            message=(f"{employee_name} (Employee ID: {employee_code}) has returned inside the approved WFH area. "
                     f"Attendance date: {incident.get('attendance_date')}; session: {incident.get('session_number')}; "
                     f"violation started: {_wfh_ist_timestamp(incident.get('started_at'))}; returned: {_wfh_ist_timestamp(incident.get('recovered_at'))}."),
            validity=timedelta(days=30),
            event_key=f"wfh-geofence:{incident['incident_id']}:recovered:{stage}",
            user_ids=recipients, notification_kind="leave",
        )
        sent += 1
    return sent


def _notify_wfh_gps_unavailable(tracking: dict[str, Any], stage: int, cycle: int) -> bool:
    from app.notifications import create_system_notification
    recipients = _wfh_escalation_recipients(str(tracking.get("user_id") or "")).get(stage, [])
    recipients = list(dict.fromkeys(value for value in recipients if value))
    if not recipients:
        return False
    labels = {0: "Employee", 1: "Reporting Manager", 2: "Line Manager", 3: "HOD", 4: "HR Admin"}
    user_id = str(tracking.get("user_id") or "")
    user = users_collection.find_one({"_id": ObjectId(user_id)}) if ObjectId.is_valid(user_id) else None
    name = (user or {}).get("name") or (user or {}).get("full_name") or "Employee"
    employee_detail = employee_details_collection.find_one({"user_id": user_id}) or {}
    employee_code = employee_detail.get("employee_id") or (user or {}).get("employee_id") or "N/A"
    event_key = f"wfh-gps-unavailable:{tracking['session_id']}:{cycle}:{stage}"
    create_system_notification(
        title="Employee GPS Unavailable",
        message=(f"HRMS has not received a valid phone GPS update for {name} (Employee ID: {employee_code}) "
                 f"during the active WFH working session. Attendance date: {tracking.get('attendance_date')}; "
                 f"session: {tracking.get('session_number')}; last verified GPS update: "
                 f"{_wfh_ist_timestamp(tracking.get('last_update_at'))}; GPS unavailable since: "
                 f"{_wfh_ist_timestamp(tracking.get('gps_unavailable_since'))}; notification stage: {labels[stage]}. "
                 f"This alert indicates missing or unusable GPS data, not that the employee is outside the approved area."),
        validity=timedelta(days=30), event_key=event_key, user_ids=recipients,
        notification_kind="leave",
    )
    wfh_tracking_collection.update_one(
        {"user_id": tracking.get("user_id"), "attendance_date": tracking.get("attendance_date"), "session_id": tracking["session_id"]},
        {"$set": {f"gps_unavailable_recipients.{stage}": recipients}},
    )
    return True


def _notify_wfh_gps_recovered(tracking: dict[str, Any]) -> int:
    from app.notifications import create_system_notification
    recipients_by_stage = _wfh_escalation_recipients(str(tracking.get("user_id") or ""))
    saved_recipients = tracking.get("gps_unavailable_recipients") or {}
    employee_id = str(tracking.get("user_id") or "")
    employee = users_collection.find_one({"_id": ObjectId(employee_id)}) if ObjectId.is_valid(employee_id) else None
    employee_detail = employee_details_collection.find_one({"user_id": employee_id}) or {}
    employee_name = (employee or {}).get("name") or (employee or {}).get("full_name") or "Employee"
    employee_code = employee_detail.get("employee_id") or (employee or {}).get("employee_id") or "N/A"
    sent = 0
    for stage in sorted(set(tracking.get("gps_unavailable_notified_stages") or [])):
        current_assignees = set(recipients_by_stage.get(int(stage), []))
        saved = saved_recipients.get(str(stage))
        recipients = [value for value in (saved if saved is not None else current_assignees)
                      if value in current_assignees]
        if not recipients:
            continue
        create_system_notification(
            title="GPS Tracking Restored",
            message=(f"GPS tracking is restored for {employee_name} (Employee ID: {employee_code}). Attendance date: "
                     f"{tracking.get('attendance_date')}; session: {tracking.get('session_number')}; "
                     f"restored at: {_wfh_ist_timestamp(tracking.get('gps_recovered_at'))}."),
            validity=timedelta(days=30),
            event_key=f"wfh-gps-recovered:{tracking['session_id']}:{tracking.get('gps_outage_cycle', 1)}:{stage}",
            user_ids=recipients, notification_kind="leave",
        )
        sent += 1
    return sent


def process_wfh_location_escalations() -> dict[str, int]:
    """Backend sweep for confirmed geofence violations and GPS outages."""
    now = datetime.now(timezone.utc)
    sent = 0
    recovered = 0
    is_gps_tracked = _wfh_gps_tracked_user_check()

    # Detect an active WFH session even when the browser never succeeds in
    # sending its first GPS packet (for example, location permission disabled).
    # Check-In already creates the tracking session for tracked employees, so a
    # missing one means GPS Track was switched on mid-session: the outage starts
    # now, not at Check-In. Do not create a coordinate or infer a location.
    today = company_today().isoformat()
    active_wfh_records = attendance_collection.find(
        {"attendance_date": today, "attendance_source": "WFH_FACE_GPS", "wfh_day_completed": {"$ne": True}},
        {"_id": 0, "user_id": 1, "wfh_sessions": 1},
    )
    for record in active_wfh_records:
        user_id = str(record.get("user_id") or "")
        if not is_gps_tracked(user_id):
            continue
        for index, session in enumerate(record.get("wfh_sessions") or [], 1):
            if session.get("check_out_at") or not session.get("session_id"):
                continue
            session_id = str(session.get("session_id"))
            if wfh_tracking_collection.find_one({"user_id": user_id, "attendance_date": today, "session_id": session_id}, {"_id": 1}):
                continue
            checked_in_at = session.get("check_in_at") or session.get("check_in_time")
            if not isinstance(checked_in_at, datetime):
                continue
            if checked_in_at.tzinfo is None:
                checked_in_at = checked_in_at.replace(tzinfo=timezone.utc)
            if (now - checked_in_at).total_seconds() < WFH_GPS_STALE_AFTER_SECONDS:
                continue
            wfh_tracking_collection.update_one(
                {"user_id": user_id, "attendance_date": today, "session_id": session_id},
                {"$setOnInsert": {
                    "user_id": user_id, "attendance_date": today, "session_id": session_id,
                    "session_number": index, "tracking_status": "gps_unavailable",
                    "gps_track_enabled": True,
                    "gps_unavailable_since": now,
                    "tracking_status_since": now,
                    "gps_unavailable_notified_stages": [],
                    "gps_unavailable_recipients": {}, "gps_unavailable_notified_keys": [],
                    "gps_outage_cycle": 1, "started_at": checked_in_at,
                }},
                upsert=True,
            )

    # Only consider sessions that are still open in the attendance record.
    stale_before = now - timedelta(seconds=WFH_GPS_STALE_AFTER_SECONDS)
    stale_sessions = list(wfh_tracking_collection.find(
        {"tracking_status": {"$in": ["within_radius", "outside"]},
         "last_update_at": {"$lt": stale_before},
         "$or": [
             {"last_heartbeat_at": {"$lt": stale_before}},
             {"last_heartbeat_at": {"$exists": False}},
         ]},
    ))
    for tracking in stale_sessions:
        attendance = attendance_collection.find_one({
            "user_id": tracking.get("user_id"),
            "attendance_date": tracking.get("attendance_date"),
            "wfh_sessions.session_id": tracking.get("session_id"),
            "wfh_sessions.check_out_at": None,
        }, {"_id": 0, "wfh_sessions.$": 1})
        if not attendance:
            continue
        last_verified_at = tracking.get("last_update_at") or now
        started = last_verified_at + timedelta(seconds=WFH_GPS_STALE_AFTER_SECONDS)
        wfh_tracking_collection.update_one(
            {"_id": tracking["_id"], "tracking_status": {"$in": ["within_radius", "outside"]}},
            {"$set": {
                "tracking_status": "gps_unavailable",
                "gps_unavailable_since": started,
                "tracking_status_since": started,
                "gps_last_verified_at": last_verified_at,
                "gps_unavailable_notified_stages": [],
                "gps_unavailable_recipients": {},
                "gps_unavailable_notified_keys": [],
                "gps_outage_cycle": int(tracking.get("gps_outage_cycle") or 0) + 1,
                "gps_last_escalation_at": None,
            }},
        )

    # Geofence alerts go to the employee after two confirmed minutes, then
    # assigned authorities at one-minute intervals; missing approvers are skipped.
    for incident in wfh_location_incidents_collection.find({"status": "active", "incident_type": {"$in": [None, "geofence"]}}):
        if not is_gps_tracked(str(incident.get("user_id") or "")):
            _end_incident_gps_track_off(incident, now)
            continue
        current_track = wfh_tracking_collection.find_one(
            {"user_id": incident.get("user_id"), "attendance_date": incident.get("attendance_date"),
             "session_id": incident.get("session_id")},
            {"tracking_status": 1},
        ) or {}
        if current_track.get("tracking_status") == "gps_unavailable":
            continue
        started = incident.get("started_at")
        if not isinstance(started, datetime):
            continue
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        elapsed = (now - started).total_seconds()
        stages = set(incident.get("notified_stages") or [])
        thresholds = _wfh_gps_escalation_thresholds(str(incident.get("user_id") or ""))
        for stage, threshold in thresholds.items():
            if elapsed >= threshold and stage not in stages:
                if _notify_wfh_location_stage(incident, stage):
                    sent += 1

    # Location switched off / permission revoked: employee at once, then one
    # authority a minute until location is restored.
    from app.wfh_incidents import has_active_location_off_incident, process_tamper_escalations
    sent += process_tamper_escalations(now)

    # GPS outage alerts use the same employee-first, one-minute authority
    # escalation. Each recipient is notified once per outage cycle.
    for tracking in wfh_tracking_collection.find({"tracking_status": "gps_unavailable"}):
        # The location-off incident already alerts this chain; don't send a
        # second "GPS unavailable" alert for the same cause.
        if has_active_location_off_incident(str(tracking.get("user_id") or ""), str(tracking.get("session_id") or "")):
            continue
        attendance = attendance_collection.find_one({
            "user_id": tracking.get("user_id"),
            "attendance_date": tracking.get("attendance_date"),
            "wfh_sessions.session_id": tracking.get("session_id"),
            "wfh_sessions.check_out_at": None,
        }, {"_id": 1})
        if not attendance:
            continue
        if not is_gps_tracked(str(tracking.get("user_id") or "")):
            # GPS Track is off: no alert. Keep the outage clock at "now" so
            # switching it back on does not alert everyone for the time it was off,
            # and forget who was already told so a later outage alerts them again.
            changes: dict[str, Any] = {"$set": {"gps_unavailable_since": now}}
            if tracking.get("gps_unavailable_notified_stages"):
                changes["$set"].update({
                    "gps_unavailable_notified_stages": [], "gps_unavailable_recipients": {},
                    "gps_outage_cycle": int(tracking.get("gps_outage_cycle") or 1) + 1,
                })
            wfh_tracking_collection.update_one(
                {"_id": tracking["_id"], "tracking_status": "gps_unavailable"}, changes,
            )
            continue
        heartbeat_at = tracking.get("last_heartbeat_at")
        if isinstance(heartbeat_at, datetime):
            heartbeat_at = heartbeat_at.replace(tzinfo=timezone.utc) if heartbeat_at.tzinfo is None else heartbeat_at
            if (now - heartbeat_at).total_seconds() <= WFH_GPS_STALE_AFTER_SECONDS:
                continue
        unavailable_since = tracking.get("gps_unavailable_since")
        if not isinstance(unavailable_since, datetime):
            continue
        if unavailable_since.tzinfo is None:
            unavailable_since = unavailable_since.replace(tzinfo=timezone.utc)
        elapsed_seconds = max(0, int((now - unavailable_since).total_seconds()))
        notified = set(tracking.get("gps_unavailable_notified_stages") or [])
        thresholds = _wfh_gps_outage_thresholds(str(tracking.get("user_id") or ""))
        for stage, threshold in thresholds.items():
            if elapsed_seconds >= threshold and stage not in notified:
                cycle = max(1, int(tracking.get("gps_outage_cycle") or 1))
                if _notify_wfh_gps_unavailable(tracking, stage, cycle):
                    wfh_tracking_collection.update_one(
                        {"_id": tracking["_id"], "gps_unavailable_notified_stages": {"$ne": stage}},
                        {"$addToSet": {"gps_unavailable_notified_stages": stage},
                         "$set": {"gps_last_escalation_at": now}},
                    )
                    notified.add(stage)
                    sent += 1

    return {"notifications_sent": sent, "recovery_notifications_sent": recovered}


def _device_secret_hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _validate_tracking_device(user_id: str, payload: WfhTrackingUpdatePayload, tracking: dict) -> None:
    device_id = payload.device_id
    device_token = payload.device_token
    expected_hash = str(tracking.get("device_token_hash") or "")
    if not device_id or not device_token:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "GPS update rejected because this request has no registered device credentials.",
        )

    # Location updates are accepted only after /tracking/start has registered
    # the device for this active session. A page opened on a second device can
    # discover the attendance session before it has claimed tracking ownership;
    # that is a session conflict, not a GPS permission failure.
    if not expected_hash or not tracking.get("device_id"):
        active_lock = wfh_tracking_device_locks_collection.find_one({
            "user_id": user_id, "revoked_at": None, "released_at": None,
        })
        if active_lock and str(active_lock.get("device_id") or "") != device_id:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"GPS Tracking is active on another device: {active_lock.get('device_name') or 'authorized device'}. Use that device for GPS tracking.",
            )
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This device has not registered the active WFH tracking session. GPS updates will start only after device authorization succeeds.",
        )

    supplied_hash = _device_secret_hash(device_token)
    active_lock = wfh_tracking_device_locks_collection.find_one({
        "user_id": user_id, "revoked_at": None, "released_at": None,
    })
    if str(tracking.get("device_id") or "") != device_id:
        owner_name = (active_lock or {}).get("device_name") or "registered device"
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"GPS Tracking is active on another device: {owner_name}. Use that device for GPS tracking.",
        )
    lock = wfh_tracking_device_locks_collection.find_one({
        "user_id": user_id, "device_id": device_id, "revoked_at": None,
    })
    if (
        not lock
        or str(tracking.get("device_id") or "") != device_id
        or not hmac.compare_digest(expected_hash, supplied_hash)
        or not hmac.compare_digest(str(lock.get("device_token_hash") or ""), supplied_hash)
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "GPS update rejected: this device credential is not authorized for the active tracking session.",
        )
    now = datetime.now(timezone.utc)
    wfh_tracking_device_locks_collection.update_one(
        {"_id": lock["_id"]}, {"$set": {"last_seen_at": now}}
    )


@router.post("/wfh/tracking/device/revoke")
def revoke_wfh_tracking_device(
    payload: dict,
    authorization: str | None = Header(default=None),
):
    _require_hr_admin(authorization, "Only HR Admin can revoke an employee GPS tracking device.")
    user_id = str(payload.get("user_id") or "").strip()
    if not user_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "user_id is required.")
    lock = wfh_tracking_device_locks_collection.find_one({"user_id": user_id})
    if not lock:
        return {"revoked": False, "message": "No registered GPS tracking device was found."}
    now = datetime.now(timezone.utc)
    wfh_tracking_device_locks_collection.update_one(
        {"_id": lock["_id"]},
        {"$set": {"revoked_at": now, "released_at": now}},
    )
    session_key = {"user_id": user_id, "session_id": lock.get("session_id")}
    # Stop the session only if it is still running. A session that was already
    # checked out keeps its real stop time: that time bounds which queued
    # readings are accepted, so overwriting it would move the cut-off later.
    wfh_tracking_collection.update_one(
        {**session_key, "tracking_status": {"$ne": "stopped"}},
        {"$set": {"tracking_status": "stopped", "stopped_at": now, "stop_reason": "admin_device_revoked"}},
    )
    wfh_tracking_collection.update_one(
        session_key, {"$set": {"device_revoked": True, "revoked_at": now}},
    )
    return {"revoked": True, "device_name": lock.get("device_name"), "message": "The device was revoked. The employee can register a replacement device by starting GPS tracking again."}


@router.post("/wfh/tracking/start")
def start_wfh_tracking(
    payload: WfhTrackingSessionPayload,
    authorization: str | None = Header(default=None),
):
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization)
    if not _wfh_gps_tracking_enabled(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "GPS Tracking is not enabled for this employee by HR Admin.")
    user_id = str(user["_id"])
    today = company_today().isoformat()
    attendance = attendance_collection.find_one({
        "user_id": user_id,
        "attendance_date": today,
        "attendance_source": "WFH_FACE_GPS",
        "wfh_day_completed": {"$ne": True},
    }) or {}
    sessions = attendance.get("wfh_sessions") or []
    active = next((
        item for item in reversed(sessions)
        if item.get("session_id") == payload.session_id and not item.get("check_out_at")
    ), None)
    if not active:
        raise HTTPException(status.HTTP_409_CONFLICT, "This WFH working session is not active.")
    if not payload.device_id or not payload.device_token or not payload.device_name:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A registered device identity and secure device credential are required to start GPS tracking.")
    now = datetime.now(timezone.utc)
    supplied_hash = _device_secret_hash(payload.device_token)
    existing_lock = wfh_tracking_device_locks_collection.find_one({"user_id": user_id})
    # A verified Check-Out releases ownership immediately. Do not make a new
    # Check-In wait for the old device's 12-hour stale-lock recovery window.
    if existing_lock and (existing_lock.get("revoked_at") or existing_lock.get("released_at")):
        wfh_tracking_device_locks_collection.delete_one({"_id": existing_lock["_id"]})
        existing_lock = None
    if existing_lock and existing_lock.get("session_id") != payload.session_id:
        previous_session_tracking = wfh_tracking_collection.find_one({
            "user_id": user_id,
            "session_id": existing_lock.get("session_id"),
            "tracking_status": {"$ne": "stopped"},
        })
        last_seen = existing_lock.get("last_seen_at")
        if isinstance(last_seen, datetime):
            last_seen = last_seen.replace(tzinfo=timezone.utc) if last_seen.tzinfo is None else last_seen
        stale_previous_lock = not isinstance(last_seen, datetime) or (now - last_seen).total_seconds() > 12 * 60 * 60
        if previous_session_tracking and not stale_previous_lock:
            raise HTTPException(status.HTTP_409_CONFLICT, f"GPS Tracking is already active on {existing_lock.get('device_name') or 'the authorized device'} for another WFH session.")
        if previous_session_tracking:
            wfh_tracking_collection.update_one(
                {"_id": previous_session_tracking["_id"]},
                {"$set": {"tracking_status": "stopped", "stopped_at": now, "stop_reason": "stale_device_lock_recovered"}},
            )
    if existing_lock and existing_lock.get("device_id") != payload.device_id:
        last_seen = existing_lock.get("last_seen_at")
        if isinstance(last_seen, datetime):
            last_seen = last_seen.replace(tzinfo=timezone.utc) if last_seen.tzinfo is None else last_seen
        lock_expired = not isinstance(last_seen, datetime) or (now - last_seen).total_seconds() > 12 * 60 * 60
        lock_session = wfh_tracking_collection.find_one({
            "user_id": user_id, "session_id": existing_lock.get("session_id"),
            "tracking_status": {"$ne": "stopped"},
        })
        if not lock_expired and lock_session:
            raise HTTPException(status.HTTP_409_CONFLICT, f"GPS Tracking is active on another device: {existing_lock.get('device_name') or 'Authorized device'}. Please use your authorized tracking device.")
        wfh_tracking_device_locks_collection.delete_one({"_id": existing_lock["_id"]})
    elif existing_lock and existing_lock.get("device_id") == payload.device_id:
        if not hmac.compare_digest(str(existing_lock.get("device_token_hash") or ""), supplied_hash):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "This device credential is invalid. Contact an authorized administrator for device recovery.")
        wfh_tracking_device_locks_collection.update_one(
            {"_id": existing_lock["_id"]},
            {"$set": {"session_id": payload.session_id, "last_seen_at": now, "device_name": payload.device_name[:120], "device_type": (payload.device_type or "unknown")[:40]}},
        )
    else:
        try:
            wfh_tracking_device_locks_collection.insert_one({
                "user_id": user_id, "device_id": payload.device_id,
                "device_token_hash": supplied_hash,
                "device_name": payload.device_name[:120],
                "device_type": (payload.device_type or "unknown")[:40],
                "session_id": payload.session_id, "registered_at": now,
                "last_seen_at": now, "revoked_at": None,
            })
        except DuplicateKeyError:
            raise HTTPException(status.HTTP_409_CONFLICT, "Another device registered for GPS tracking at the same time. Refresh and use the authorized device.")

    tracking_key = {
        "user_id": user_id,
        "attendance_date": today,
        "session_id": payload.session_id,
    }
    now = datetime.now(timezone.utc)
    tracking = {
        **tracking_key,
        "session_number": next((index + 1 for index, item in enumerate(sessions) if item.get("session_id") == payload.session_id), 1),
        "registered_latitude": active.get("approved_home_latitude"),
        "registered_longitude": active.get("approved_home_longitude"),
        "radius_m": active.get("approved_radius_meters", 100),
        "tracking_status": "gps_unavailable",
        "device_id": payload.device_id,
        "device_token_hash": supplied_hash,
        "device_name": payload.device_name[:120],
        "device_type": (payload.device_type or "unknown")[:40],
        "started_at": active.get("check_in_at") or now,
        "gps_unavailable_since": now,
        "gps_outage_cycle": 1,
        "gps_unavailable_notified_stages": [],
        "gps_unavailable_notified_keys": [],
        "gps_unavailable_recipients": {},
    }
    wfh_tracking_collection.update_one(tracking_key, {"$setOnInsert": tracking}, upsert=True)
    wfh_tracking_collection.update_one(
        tracking_key,
        {"$set": {
            "device_id": payload.device_id,
            "device_token_hash": supplied_hash,
            "device_name": payload.device_name[:120],
            "device_type": (payload.device_type or "unknown")[:40],
        }},
    )
    wfh_tracking_collection.update_one(
        {**tracking_key, "tracking_status": "stopped"},
        {"$set": {
            "tracking_status": "gps_unavailable",
            "device_id": payload.device_id,
            "device_token_hash": supplied_hash,
            "device_name": payload.device_name[:120],
            "device_type": (payload.device_type or "unknown")[:40],
            "gps_unavailable_since": now,
            "gps_unavailable_notified_stages": [],
            "gps_unavailable_recipients": {},
            "gps_outage_cycle": 1,
            "restarted_at": now,
        }, "$unset": {"stopped_at": "", "stop_reason": ""}},
    )
    current = wfh_tracking_collection.find_one(tracking_key, {"_id": 0}) or tracking
    return {
        "session_id": payload.session_id,
        "tracking_status": current.get("tracking_status", "gps_unavailable"),
        "started_at": _wfh_utc_iso(current.get("started_at")),
        "last_update_at": _wfh_utc_iso(current.get("last_update_at")),
        "device_name": current.get("device_name") or payload.device_name,
        "device_type": current.get("device_type") or payload.device_type,
        "device_id": payload.device_id,
    }


@router.post("/wfh/tracking/stop")
def stop_wfh_tracking(
    payload: WfhTrackingSessionPayload,
    authorization: str | None = Header(default=None),
):
    user = _require_wfh_employee(authorization, require_wfh_enabled=False)
    _assert_wfh_email_scope(authorization)
    user_id = str(user["_id"])
    today = company_today().isoformat()
    tracking = wfh_tracking_collection.find_one({
        "user_id": user_id,
        "attendance_date": today,
        "session_id": payload.session_id,
    }, {"_id": 1})
    if not tracking:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "WFH tracking session was not found.")
    _stop_wfh_tracking_session(user_id, today, payload.session_id, "logout")
    return {"session_id": payload.session_id, "tracking_status": "stopped"}


@router.get("/wfh/tracking/status/{session_id}")
def get_wfh_tracking_status(
    session_id: str,
    authorization: str | None = Header(default=None),
):
    user = _require_wfh_employee(authorization, require_wfh_enabled=False)
    user_id = str(user["_id"])
    tracking = wfh_tracking_collection.find_one(
        {"user_id": user_id, "session_id": session_id},
        {"_id": 0, "user_id": 0, "registered_latitude": 0, "registered_longitude": 0,
         "current_latitude": 0, "current_longitude": 0, "device_token_hash": 0},
    )
    if not tracking:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "WFH tracking session was not found.")
    for key in ("started_at", "stopped_at", "last_update_at", "gps_unavailable_since", "gps_recovered_at"):
        if isinstance(tracking.get(key), datetime):
            tracking[key] = _wfh_utc_iso(tracking[key])
    return tracking


@router.post("/wfh/tracking/update")
def update_wfh_tracking(payload: WfhTrackingUpdatePayload, authorization: str | None = Header(default=None)):
    user = _require_wfh_employee(authorization)
    _assert_wfh_email_scope(authorization)
    if not _wfh_gps_tracking_enabled(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "GPS Tracking is not enabled for this employee by HR Admin.")
    user_id = str(user["_id"])
    today = company_today().isoformat()
    attendance_date = (
        _validate_date(payload.attendance_date).isoformat()
        if payload.attendance_date
        else today
    )
    tracking_key = {
        "user_id": user_id,
        "attendance_date": attendance_date,
        "session_id": payload.session_id,
    }
    existing_tracking = wfh_tracking_collection.find_one(tracking_key) or {}
    _validate_tracking_device(user_id, payload, existing_tracking)
    attendance = attendance_collection.find_one({
        "user_id": user_id,
        "attendance_date": attendance_date,
        "attendance_source": "WFH_FACE_GPS",
        "wfh_sessions.session_id": payload.session_id,
    }) or {}
    sessions = attendance.get("wfh_sessions") or []
    matching_session = next(
        (item for item in reversed(sessions) if item.get("session_id") == payload.session_id),
        None,
    )
    active = matching_session if matching_session and not matching_session.get("check_out_at") else None
    completed = matching_session if matching_session and matching_session.get("check_out_at") else None
    if not active and (not payload.offline_sync or not completed or not payload.client_event_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "This WFH working session is not active. GPS tracking has stopped.")
    if payload.accuracy_m > WFH_MAX_LOCATION_ACCURACY_METERS:
        return {"tracking_status": "gps_inaccurate", "message": "GPS accuracy is insufficient; location compliance cannot be verified."}
    now = datetime.now(timezone.utc)
    capture_seconds = float(payload.location_timestamp) / 1000
    capture_age_seconds = now.timestamp() - capture_seconds
    if payload.offline_sync:
        try:
            max_offline_age = float(os.getenv(
                "WFH_MAX_OFFLINE_LOCATION_AGE_SECONDS",
                str(WFH_MAX_OFFLINE_LOCATION_AGE_SECONDS),
            ))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("WFH_MAX_OFFLINE_LOCATION_AGE_SECONDS must be a positive number.") from exc
        if not math.isfinite(max_offline_age) or max_offline_age <= 0:
            raise RuntimeError("WFH_MAX_OFFLINE_LOCATION_AGE_SECONDS must be a positive number.")
        max_offline_age = min(max_offline_age, 7 * 24 * 60 * 60)
        if capture_age_seconds > max_offline_age or capture_age_seconds < -WFH_MAX_LOCATION_FUTURE_SKEW_SECONDS:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Offline GPS reading is outside the permitted synchronization window.")
        if payload.location_age_ms is not None and payload.location_age_ms > WFH_MAX_LOCATION_AGE_SECONDS * 1000:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "GPS reading was already outdated when captured.")
    else:
        _validate_wfh_location_timestamp(payload.location_timestamp, payload.location_age_ms)
        if abs((unix_time() * 1000) - float(payload.location_timestamp)) > WFH_MAX_LOCATION_AGE_SECONDS * 1000:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "GPS reading timestamp is stale or invalid.")
    session_record = active or completed
    captured_at = datetime.fromtimestamp(capture_seconds, tz=timezone.utc)
    check_in_at = session_record.get("check_in_at")
    if isinstance(check_in_at, datetime):
        check_in_at = check_in_at.replace(tzinfo=timezone.utc) if check_in_at.tzinfo is None else check_in_at.astimezone(timezone.utc)
        if captured_at < check_in_at:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "GPS reading predates the WFH session.")
    if completed:
        check_out_at = completed.get("check_out_at")
        if not isinstance(check_out_at, datetime):
            raise HTTPException(status.HTTP_409_CONFLICT, "The completed WFH session has no verified check-out time.")
        check_out_at = check_out_at.replace(tzinfo=timezone.utc) if check_out_at.tzinfo is None else check_out_at.astimezone(timezone.utc)
        if captured_at > check_out_at:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "GPS reading occurred after the WFH session ended.")
    # Tracking stopped while the attendance session is still open (sign-out on
    # the tracking device). Readings queued before the stop are kept as history
    # but must not revive the live status; /wfh/tracking/start restarts it.
    tracking_stopped_while_open = bool(active) and existing_tracking.get("tracking_status") == "stopped"
    if tracking_stopped_while_open:
        tracking_stopped_at = _wfh_aware(existing_tracking.get("stopped_at"))
        if not payload.client_event_id:
            raise HTTPException(status.HTTP_409_CONFLICT, "GPS tracking has stopped for this WFH session.")
        if tracking_stopped_at and captured_at > tracking_stopped_at:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "GPS reading occurred after GPS tracking stopped.")
    approved_lat = session_record.get("approved_home_latitude")
    if approved_lat is None:
        approved_lat = attendance.get("check_in_approved_home_latitude")
    approved_lon = session_record.get("approved_home_longitude")
    if approved_lon is None:
        approved_lon = attendance.get("check_in_approved_home_longitude")
    # Session records created by older versions may not duplicate approved coordinates.
    approved_lat = approved_lat if approved_lat is not None else attendance.get("check_in_approved_home_latitude")
    approved_lon = approved_lon if approved_lon is not None else attendance.get("check_in_approved_home_longitude")
    radius_value = session_record.get("approved_radius_meters")
    if radius_value is None:
        radius_value = attendance.get("check_in_approved_radius_meters")
    radius = float(radius_value if radius_value is not None else 100)
    if approved_lat is None or approved_lon is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The approved WFH location is unavailable for this session.")
    distance = _wfh_distance_m(float(approved_lat), float(approved_lon), payload.latitude, payload.longitude)
    decision = _wfh_location_decision(distance, radius, payload.accuracy_m)
    if _wfh_is_implausible_jump(existing_tracking, payload.latitude, payload.longitude, payload.accuracy_m, captured_at):
        decision = "implausible_jump"
    confident = decision in WFH_CONFIDENT_DECISIONS
    previous_status = existing_tracking.get("tracking_status")
    if confident:
        point_status = decision
    elif previous_status in WFH_CONFIDENT_DECISIONS:
        # Not certain enough to change anything: keep the current status.
        point_status = previous_status
    else:
        point_status = "outside" if distance > radius else "within_radius"
    point = {
        "user_id": user_id,
        "attendance_date": attendance_date,
        "session_id": payload.session_id,
        "captured_at": captured_at,
        "received_at": now,
        "latitude": payload.latitude,
        "longitude": payload.longitude,
        "accuracy_m": payload.accuracy_m,
        "distance_m": round(distance, 1),
        "status": point_status,
        "decision": decision,
        "movement_status": "moving" if payload.speed is not None and payload.speed > 0.5 else "stationary_or_unknown",
        "network_status": "offline_sync" if payload.offline_sync else "online",
        "device_source": payload.device_source or "web_browser",
        "offline_sync": payload.offline_sync,
        "expire_at": now + timedelta(days=90),
    }
    client_event_id = payload.client_event_id
    point_key = {
        "user_id": user_id,
        "session_id": payload.session_id,
        "client_event_id": client_event_id,
    } if client_event_id else None
    if point_key is not None:
        point["client_event_id"] = client_event_id
        point["processed"] = False
        try:
            point_result = wfh_gps_points_collection.update_one(
                point_key, {"$setOnInsert": point}, upsert=True
            )
        except DuplicateKeyError:
            point_result = None
        if point_result is None or point_result.upserted_id is None:
            saved_point = wfh_gps_points_collection.find_one(point_key, {"_id": 0}) or point
            if saved_point.get("processed"):
                return {
                    "tracking_status": "stopped" if completed else saved_point.get("status", point_status),
                    "distance_m": saved_point.get("distance_m", round(distance, 1)),
                    "radius_m": radius,
                    "last_update_at": _wfh_utc_iso(saved_point.get("received_at")),
                    "duplicate": True,
                    **({"historical_sync": True} if completed else {}),
                }
            if any(saved_point.get(key) != point.get(key) for key in ("latitude", "longitude", "accuracy_m", "captured_at")):
                raise HTTPException(status.HTTP_409_CONFLICT, "The GPS event identifier was already used for a different location.")
            point = saved_point
            captured_at = point["captured_at"]
            if isinstance(captured_at, datetime) and captured_at.tzinfo is None:
                captured_at = captured_at.replace(tzinfo=timezone.utc)
            distance = float(point["distance_m"])
            point_status = str(point["status"])
            decision = str(point.get("decision") or point_status)
            confident = decision in WFH_CONFIDENT_DECISIONS
    else:
        wfh_gps_points_collection.insert_one(point)

    previous_tracking = wfh_tracking_collection.find_one(tracking_key) or {}
    if completed or tracking_stopped_while_open:
        if point_key is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Historical GPS synchronization requires a client event identifier.")
        wfh_gps_points_collection.update_one(point_key, {"$set": {"processed": True}})
        return {
            "tracking_status": "stopped",
            "distance_m": round(distance, 1),
            "radius_m": radius,
            "last_update_at": _wfh_utc_iso(previous_tracking.get("stopped_at")),
            "historical_sync": True,
        }
    previous_capture = previous_tracking.get("last_capture_at")
    if isinstance(previous_capture, datetime):
        if previous_capture.tzinfo is None:
            previous_capture = previous_capture.replace(tzinfo=timezone.utc)
        if captured_at < previous_capture:
            if point_key is not None:
                wfh_gps_points_collection.update_one(
                    point_key, {"$set": {"processed": True, "out_of_order": True}}
                )
            return {
                "tracking_status": previous_tracking.get("tracking_status", point_status),
                "distance_m": previous_tracking.get("distance_m", round(distance, 1)),
                "radius_m": radius,
                "last_update_at": _wfh_utc_iso(previous_tracking.get("last_update_at")),
                "stored_out_of_order": True,
            }
    session_filter = {"user_id": user_id, "attendance_date": attendance_date, "wfh_sessions.session_id": payload.session_id, "wfh_sessions.check_out_at": None}
    attendance_collection.update_one(session_filter, {"$set": {"wfh_sessions.$.last_location_update_at": captured_at, "wfh_sessions.$.last_location_latitude": payload.latitude, "wfh_sessions.$.last_location_longitude": payload.longitude, "wfh_sessions.$.last_location_accuracy_m": payload.accuracy_m}})
    tracking_doc = {**tracking_key, "session_number": next((i+1 for i,x in enumerate(sessions) if x.get("session_id")==payload.session_id), 1), "registered_latitude": float(approved_lat), "registered_longitude": float(approved_lon), "radius_m": radius, "current_latitude": payload.latitude, "current_longitude": payload.longitude, "accuracy_m": payload.accuracy_m, "distance_m": round(distance, 1), "tracking_status": point_status, "last_update_at": now, "last_capture_at": captured_at, "network_status": "online", "last_decision": decision, "rejected_jump_count": 0}
    if decision == "implausible_jump":
        # A GPS spike: the phone is alive (heartbeat), but the position and
        # distance stay at the last plausible reading.
        for key in ("current_latitude", "current_longitude", "accuracy_m", "distance_m"):
            if previous_tracking.get(key) is not None:
                tracking_doc[key] = previous_tracking[key]
        tracking_doc["rejected_jump_count"] = int(previous_tracking.get("rejected_jump_count") or 0) + 1
    # Persist the beginning of the current geofence state separately from the
    # heartbeat timestamp. last_update_at changes on every GPS packet and must
    # never be used as the status interval's From time.
    previous_status_since = previous_tracking.get("tracking_status_since")
    if isinstance(previous_status_since, datetime) and previous_status_since.tzinfo is None:
        previous_status_since = previous_status_since.replace(tzinfo=timezone.utc)
    tracking_doc["tracking_status_since"] = (
        previous_status_since
        if previous_tracking.get("tracking_status") == point_status and previous_status_since
        else captured_at
    )
    was_gps_unavailable = previous_tracking.get("tracking_status") == "gps_unavailable"
    previous_update = previous_tracking.get("last_update_at")
    if isinstance(previous_update, datetime) and previous_update.tzinfo is None:
        previous_update = previous_update.replace(tzinfo=timezone.utc)
    previous_outside_since = previous_tracking.get("outside_since")
    if isinstance(previous_outside_since, datetime) and previous_outside_since.tzinfo is None:
        previous_outside_since = previous_outside_since.replace(tzinfo=timezone.utc)
    # Consecutive readings are judged by when they were taken, not when they
    # arrived: with the screen off, readings arrive in delayed batches.
    recent_previous = bool(
        isinstance(previous_capture, datetime)
        and 0 <= (captured_at - previous_capture).total_seconds() <= WFH_GPS_STALE_AFTER_SECONDS
    )
    if point_status == "outside":
        outside_since = previous_outside_since if previous_tracking.get("tracking_status") == "outside" and previous_outside_since else captured_at
        tracking_doc["outside_since"] = outside_since
        tracking_doc["inside_since"] = None
        tracking_doc["inside_reading_count"] = 0
        previous_outside_count = int(previous_tracking.get("outside_reading_count") or 0) if previous_tracking.get("tracking_status") == "outside" else 0
        if confident:
            outside_count = previous_outside_count + 1 if previous_outside_count and recent_previous else 1
        else:
            # Borderline / inaccurate / spike: hold the count, never add to it.
            outside_count = previous_outside_count
    else:
        outside_since = None
        tracking_doc["outside_since"] = None
        previous_inside_since = previous_tracking.get("inside_since")
        if isinstance(previous_inside_since, datetime) and previous_inside_since.tzinfo is None:
            previous_inside_since = previous_inside_since.replace(tzinfo=timezone.utc)
        inside_since = previous_inside_since if previous_tracking.get("tracking_status") == "within_radius" and previous_inside_since else captured_at
        tracking_doc["inside_since"] = inside_since
        previous_inside_count = int(previous_tracking.get("inside_reading_count") or 0) if previous_tracking.get("tracking_status") == "within_radius" else 0
        if confident:
            tracking_doc["inside_reading_count"] = previous_inside_count + 1 if previous_inside_count and recent_previous else 1
        else:
            tracking_doc["inside_reading_count"] = previous_inside_count
        outside_count = 0
    tracking_doc["outside_reading_count"] = outside_count
    if was_gps_unavailable:
        tracking_doc["gps_recovered_at"] = now
        tracking_doc["gps_last_unavailable_since"] = previous_tracking.get("gps_unavailable_since")
    wfh_tracking_collection.update_one(tracking_key, {"$set": tracking_doc, "$setOnInsert": {"started_at": active.get("check_in_at") or now}}, upsert=True)
    if was_gps_unavailable:
        _notify_wfh_gps_recovered({**previous_tracking, **tracking_doc})
        wfh_tracking_collection.update_one(tracking_key, {"$set": {"gps_unavailable_notified_stages": []}, "$unset": {"gps_unavailable_since": "", "gps_unavailable_notified_keys": ""}})
    if active:
        from app.wfh_incidents import LOCATION_DISABLED, PERMISSION_REVOKED, resolve_tamper_incidents
        resolve_tamper_incidents(user_id, payload.session_id, (LOCATION_DISABLED, PERMISSION_REVOKED), captured_at)
    active_incident = wfh_location_incidents_collection.find_one({"user_id": user_id, "session_id": payload.session_id, "incident_type": {"$in": [None, "geofence"]}, "status": "active"})
    if point_status == "outside":
        if not active_incident and confident and outside_count >= 2 and isinstance(outside_since, datetime) and (captured_at - outside_since).total_seconds() >= 120:
            active_incident = {"incident_id": str(ObjectId()), "incident_type": "geofence", "user_id": user_id, "attendance_date": attendance_date, "session_id": payload.session_id, "session_number": tracking_doc["session_number"], "started_at": outside_since, "tracking_started_at": active.get("tracking_started_at") or active.get("check_in_at"), "last_verified_location_at": captured_at, "status": "active", "notified_stages": [], "notified_recipients": {}, "distance_m": round(distance, 1), "radius_m": radius}
            try:
                wfh_location_incidents_collection.insert_one(active_incident)
            except DuplicateKeyError:
                active_incident = wfh_location_incidents_collection.find_one({"user_id": user_id, "session_id": payload.session_id, "incident_type": {"$in": [None, "geofence"]}, "status": "active"})
        elif active_incident and confident:
            wfh_location_incidents_collection.update_one({"incident_id": active_incident["incident_id"], "status": "active"}, {"$set": {"distance_m": round(distance, 1), "last_confirmed_at": captured_at, "last_verified_location_at": captured_at}})
    elif active_incident:
        inside_since = tracking_doc.get("inside_since")
        inside_confirmed = (
            int(tracking_doc.get("inside_reading_count") or 0) >= 2
            and isinstance(inside_since, datetime)
            and (captured_at - inside_since).total_seconds() >= 120
        )
        if inside_confirmed:
            wfh_location_incidents_collection.update_one(
                {"incident_id": active_incident["incident_id"], "status": "active"},
                {"$set": {"status": "recovered", "recovered_at": captured_at, "recovery_distance_m": round(distance, 1)}},
            )
            _notify_wfh_geofence_recovery({**active_incident, "recovered_at": captured_at})
    if payload.client_event_id:
        wfh_gps_points_collection.update_one(point_key, {"$set": {"processed": True}})
    return {"tracking_status": tracking_doc["tracking_status"], "distance_m": round(distance, 1), "radius_m": radius, "last_update_at": now.isoformat(), "violation_started_at": active_incident.get("started_at").isoformat() if active_incident and active_incident.get("status") == "active" else None, "violation_confirmation_pending": bool(point_status == "outside" and outside_count < 2), "location_decision": decision}


@router.get("/wfh/tracking/summary")
def get_my_wfh_tracking_summary(
    attendance_date: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    """Return only verified first-in/final-out coordinates and recorded distance for the signed-in employee."""
    user = _require_wfh_employee(authorization, require_wfh_enabled=False)
    _assert_wfh_email_scope(authorization)
    selected_date = _validate_date(attendance_date) if attendance_date else company_today()
    date_iso = selected_date.isoformat()
    user_id = str(user["_id"])
    attendance = attendance_collection.find_one(
        {"user_id": user_id, "attendance_date": date_iso, "attendance_source": "WFH_FACE_GPS"},
        {"_id": 0, "wfh_sessions": 1, "check_in_latitude": 1, "check_in_longitude": 1,
         "check_in_time": 1, "check_out_latitude": 1, "check_out_longitude": 1,
         "check_out_time": 1},
    ) or {}
    sessions = attendance.get("wfh_sessions") or []
    first_session = next((item for item in sessions if item.get("check_in_latitude") is not None and item.get("check_in_longitude") is not None), None)
    last_session = sessions[-1] if sessions else None
    final_session = last_session if last_session and last_session.get("check_out_latitude") is not None and last_session.get("check_out_longitude") is not None and (last_session.get("check_out_at") or last_session.get("check_out_time")) else None

    check_in = None
    if first_session:
        check_in = {"latitude": first_session.get("check_in_latitude"), "longitude": first_session.get("check_in_longitude"), "time": first_session.get("check_in_at") or first_session.get("check_in_time"), "allowed_radius_m": first_session.get("approved_radius_meters"), "approved_latitude": first_session.get("approved_home_latitude"), "approved_longitude": first_session.get("approved_home_longitude")}
    elif attendance.get("check_in_latitude") is not None and attendance.get("check_in_longitude") is not None:
        legacy_in_time = attendance.get("check_in_time")
        try:
            if legacy_in_time and not isinstance(legacy_in_time, datetime):
                legacy_in_time = datetime.combine(selected_date, time.fromisoformat(str(legacy_in_time)), tzinfo=COMPANY_TZ).isoformat()
        except (TypeError, ValueError):
            legacy_in_time = None
        check_in = {"latitude": attendance.get("check_in_latitude"), "longitude": attendance.get("check_in_longitude"), "time": legacy_in_time, "allowed_radius_m": attendance.get("check_in_approved_radius_meters"), "approved_latitude": attendance.get("check_in_approved_home_latitude"), "approved_longitude": attendance.get("check_in_approved_home_longitude")}

    check_out = None
    if final_session:
        check_out = {"latitude": final_session.get("check_out_latitude"), "longitude": final_session.get("check_out_longitude"), "time": final_session.get("check_out_at") or final_session.get("check_out_time")}
    elif attendance.get("check_out_latitude") is not None and attendance.get("check_out_longitude") is not None:
        legacy_out_time = attendance.get("check_out_time")
        try:
            if legacy_out_time and not isinstance(legacy_out_time, datetime):
                legacy_out_time = datetime.combine(selected_date, time.fromisoformat(str(legacy_out_time)), tzinfo=COMPANY_TZ).isoformat()
        except (TypeError, ValueError):
            legacy_out_time = None
        check_out = {"latitude": attendance.get("check_out_latitude"), "longitude": attendance.get("check_out_longitude"), "time": legacy_out_time}

    points = list(wfh_gps_points_collection.find(
        {"user_id": user_id, "attendance_date": date_iso},
        {"_id": 0, "session_id": 1, "latitude": 1, "longitude": 1, "accuracy_m": 1, "captured_at": 1, "status": 1, "decision": 1, "device_source": 1},
    ).sort("captured_at", 1).limit(10000))
    by_session: dict[str, list[dict[str, Any]]] = {}
    for point in points:
        try:
            lat, lon, accuracy = float(point["latitude"]), float(point["longitude"]), float(point.get("accuracy_m") or 0)
            if not (-90 <= lat <= 90 and -180 <= lon <= 180) or accuracy <= 0 or accuracy > WFH_MAX_LOCATION_ACCURACY_METERS:
                continue
            by_session.setdefault(str(point.get("session_id") or ""), []).append(point)
        except (KeyError, TypeError, ValueError):
            continue
    total_distance_m = 0.0
    for session_points in by_session.values():
        for previous, current in zip(session_points, session_points[1:]):
            total_distance_m += _wfh_distance_m(
                float(previous["latitude"]), float(previous["longitude"]),
                float(current["latitude"]), float(current["longitude"]),
            )
    if check_in:
        check_in["time"] = _wfh_utc_iso(check_in.get("time"))
    if check_out:
        check_out["time"] = _wfh_utc_iso(check_out.get("time"))
    verified_map_points = []
    for point in points:
        try:
            latitude = float(point.get("latitude"))
            longitude = float(point.get("longitude"))
            accuracy = float(point.get("accuracy_m") or 0)
            if -90 <= latitude <= 90 and -180 <= longitude <= 180 and 0 < accuracy <= WFH_MAX_LOCATION_ACCURACY_METERS:
                verified_map_points.append({
                    "latitude": latitude, "longitude": longitude,
                    "accuracy_m": accuracy,
                    "captured_at": _wfh_utc_iso(point.get("captured_at")),
                    "session_id": str(point.get("session_id") or ""),
                    "status": point.get("status") or "gps_unavailable",
                    "device_source": point.get("device_source") or "unknown",
                })
        except (TypeError, ValueError):
            continue
    tracking_rows = list(wfh_tracking_collection.find(
        {"user_id": user_id, "attendance_date": date_iso,
         "session_id": {"$in": [str(item.get("session_id") or "") for item in sessions if item.get("session_id")]}},
        {"_id": 0, "session_id": 1, "tracking_status": 1, "last_update_at": 1,
         "distance_m": 1, "inside_since": 1, "outside_since": 1,
         "gps_unavailable_since": 1, "started_at": 1},
    ))
    tracking_by_session = {str(item.get("session_id")): item for item in tracking_rows}
    latest_point_by_session: dict[str, dict[str, Any]] = {}
    for point in points:
        session_key = str(point.get("session_id") or "")
        previous_point = latest_point_by_session.get(session_key)
        if previous_point is None or (point.get("captured_at") and (
            not previous_point.get("captured_at") or point.get("captured_at") > previous_point.get("captured_at")
        )):
            latest_point_by_session[session_key] = point
    session_details = []
    for index, item in enumerate(sessions, 1):
        session_id = str(item.get("session_id") or "")
        track = tracking_by_session.get(session_id, {})
        latest_point = latest_point_by_session.get(session_id)
        status = "stopped" if (item.get("check_out_at") or item.get("check_out_time")) else (track.get("tracking_status") or "waiting_for_gps")
        if latest_point and status in {"gps_unavailable", "waiting_for_gps"}:
            point_time = latest_point.get("captured_at")
            if isinstance(point_time, datetime):
                point_time = point_time.replace(tzinfo=timezone.utc) if point_time.tzinfo is None else point_time.astimezone(timezone.utc)
                if (datetime.now(timezone.utc) - point_time).total_seconds() <= WFH_GPS_STALE_AFTER_SECONDS and latest_point.get("status") in {"within_radius", "outside"}:
                    status = latest_point.get("status")
        session_details.append({
            "session_id": session_id,
            "session_number": item.get("session_number") or index,
            "check_in_at": _wfh_utc_iso(item.get("check_in_at") or item.get("check_in_time")),
            "check_out_at": _wfh_utc_iso(item.get("check_out_at") or item.get("check_out_time")),
            "tracking_status": status,
            "last_update_at": _wfh_utc_iso(track.get("last_update_at") or item.get("last_location_update_at")),
            "distance_m": track.get("distance_m"),
        })
    return {
        "attendance_date": date_iso,
        "sessions": session_details,
        "check_in": check_in,
        "check_out": check_out,
        "total_distance_m": round(total_distance_m, 1),
        "session_count": len(sessions),
        "has_recorded_gps": bool(points),
        # Only fresh-quality, persisted GPS samples belonging to this signed-in
        # employee and attendance date are returned for the attendance map.
        "items": verified_map_points,
    }


@router.get("/wfh/tracking/me")
def get_my_wfh_tracking(authorization: str | None = Header(default=None)):
    user = _require_wfh_employee(authorization, require_wfh_enabled=False)
    today = company_today().isoformat()
    docs = list(wfh_tracking_collection.find({"user_id": str(user["_id"]), "attendance_date": today}, {"_id": 0, "session_id": 1, "session_number": 1, "tracking_status": 1, "distance_m": 1, "radius_m": 1, "last_update_at": 1, "started_at": 1, "stopped_at": 1, "network_status": 1, "gps_unavailable_since": 1, "gps_recovered_at": 1, "device_name": 1, "device_type": 1}).sort("last_update_at", -1))
    for item in docs:
        for key in ("last_update_at", "started_at", "stopped_at", "gps_unavailable_since", "gps_recovered_at"):
            if isinstance(item.get(key), datetime): item[key] = _wfh_utc_iso(item[key])
    return {"items": docs}


@router.get("/wfh/tracking/history/{employee_id}")
def get_wfh_tracking_history(employee_id: str, attendance_date: str | None = Query(default=None), session_id: str | None = Query(default=None), summary_only: bool = Query(default=False), authorization: str | None = Header(default=None)):
    actor = _current_user(authorization)
    actor_id = str(actor["_id"])
    role = str(actor.get("role") or "").strip().lower()
    authorized = role in {"hr admin", "hr_admin", "administrator", "admin"} or employee_id == actor_id
    if not authorized:
        actor_detail = employee_details_collection.find_one({"user_id": actor_id}) or {}
        manager_keys = {actor_id}
        for key in ("employee_id", "staff_id", "employee_code"):
            value = actor_detail.get(key) or actor.get(key)
            if value is not None and str(value).strip():
                manager_keys.add(str(value).strip())
        manager_values = list(manager_keys)
        manager_values.extend(ObjectId(value) for value in manager_keys if ObjectId.is_valid(value))
        direct_query = {"$or": [
            {"reporting_manager_id": {"$in": manager_values}},
            {"line_manager_id": {"$in": manager_values}},
            {"hod_id": {"$in": manager_values}},
        ]}
        direct_ids = {
            str(row.get("user_id")) for row in employee_details_collection.find(direct_query, {"user_id": 1})
            if row.get("user_id")
        }
        direct_ids.discard(actor_id)
        second_values = list(direct_ids)
        second_values.extend(ObjectId(value) for value in direct_ids if ObjectId.is_valid(value))
        second_query = {"$or": [
            {"reporting_manager_id": {"$in": second_values}},
            {"line_manager_id": {"$in": second_values}},
        ]} if second_values else {"user_id": {"$in": []}}
        second_ids = {
            str(row.get("user_id")) for row in employee_details_collection.find(second_query, {"user_id": 1})
            if row.get("user_id")
        }
        authorized = employee_id in direct_ids or employee_id in second_ids
    if not authorized:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not authorized to view this employee's WFH location history.")
    # Always scope history to one organization-timezone attendance date (today
    # when omitted) so records from other dates never appear.
    selected_date = _validate_date(attendance_date) if attendance_date else company_today()
    attendance_date = selected_date.isoformat()
    query = {"user_id": employee_id, "attendance_date": attendance_date}
    if session_id:
        query["session_id"] = session_id
    # Fetch in chronological order so route lines and direction arrows follow
    # the actual capture sequence. The date filter prevents cross-day mixing.
    raw_rows = list(wfh_gps_points_collection.find(query, {"_id": 0, "expire_at": 0}).sort("captured_at", 1).limit(5000))
    rows = []
    seen_points: set[tuple[str, str]] = set()
    for row in raw_rows:
        if isinstance(row.get("captured_at"), datetime):
            captured = row["captured_at"]
            captured = captured.replace(tzinfo=timezone.utc) if captured.tzinfo is None else captured
            row["captured_at"] = captured.isoformat()
        # The same physical reading may have been stored once per upload path
        # (native background service and in-app queue); show it once.
        point_key = (str(row.get("session_id") or ""), str(row.get("captured_at") or "")[:19])
        if point_key in seen_points:
            continue
        seen_points.add(point_key)
        rows.append(row)
    total_distance_m = 0.0
    if summary_only:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for point in rows:
            try:
                lat, lon, accuracy = float(point["latitude"]), float(point["longitude"]), float(point.get("accuracy_m") or 0)
                if -90 <= lat <= 90 and -180 <= lon <= 180 and 0 < accuracy <= WFH_MAX_LOCATION_ACCURACY_METERS:
                    grouped.setdefault(str(point.get("session_id") or ""), []).append(point)
            except (KeyError, TypeError, ValueError):
                continue
        for group in grouped.values():
            for previous, current in zip(group, group[1:]):
                total_distance_m += _wfh_distance_m(float(previous["latitude"]), float(previous["longitude"]), float(current["latitude"]), float(current["longitude"]))
    attendance_query = {"user_id": employee_id, "attendance_date": attendance_date}
    attendance = attendance_collection.find_one(attendance_query, {
        "_id": 0, "wfh_sessions": 1,
        "check_in_latitude": 1, "check_in_longitude": 1, "check_in_time": 1,
        "check_in_approved_radius_meters": 1,
        "check_in_approved_home_latitude": 1, "check_in_approved_home_longitude": 1,
        "check_out_latitude": 1, "check_out_longitude": 1, "check_out_time": 1,
    }) or {}
    sessions = attendance.get("wfh_sessions") or []
    if not sessions and (attendance.get("check_in_latitude") is not None or attendance.get("check_out_latitude") is not None):
        sessions = [{
            "session_id": "legacy", "check_in_time": attendance.get("check_in_time"),
            "check_out_time": attendance.get("check_out_time"),
            "check_in_latitude": attendance.get("check_in_latitude"),
            "check_in_longitude": attendance.get("check_in_longitude"),
            "check_out_latitude": attendance.get("check_out_latitude"),
            "check_out_longitude": attendance.get("check_out_longitude"),
            "approved_radius_meters": attendance.get("check_in_approved_radius_meters"),
            "approved_home_latitude": attendance.get("check_in_approved_home_latitude"),
            "approved_home_longitude": attendance.get("check_in_approved_home_longitude"),
        }]
    if session_id:
        sessions = [item for item in sessions if item.get("session_id") == session_id]
    # Expose only the coordinates and timing required for the authorized map;
    # never serialize unrelated employee profile/address fields from a session.
    allowed_fields = {"session_id", "session_number", "session_name", "session_label", "name", "check_in_at", "check_in_time", "check_out_at", "check_out_time", "check_in_latitude", "check_in_longitude", "check_out_latitude", "check_out_longitude", "approved_radius_meters", "approved_home_latitude", "approved_home_longitude"}
    safe_sessions = [{key: value for key, value in item.items() if key in allowed_fields} for item in sessions]
    history_session_ids = [str(item.get("session_id") or "") for item in safe_sessions if item.get("session_id")]
    history_tracks = list(wfh_tracking_collection.find(
        {"user_id": employee_id, "session_id": {"$in": history_session_ids}},
        {"_id": 0, "session_id": 1, "tracking_status": 1, "last_update_at": 1,
         "tracking_status_since": 1, "inside_since": 1, "outside_since": 1,
         "gps_unavailable_since": 1, "stopped_at": 1, "stop_reason": 1},
    )) if history_session_ids else []
    history_track_by_session = {str(item.get("session_id")): item for item in history_tracks}
    # Only points that belong to this date's attendance sessions are returned.
    if history_session_ids and "legacy" not in history_session_ids:
        allowed_session_ids = set(history_session_ids)
        rows = [row for row in rows if str(row.get("session_id") or "") in allowed_session_ids]
    for index, item in enumerate(safe_sessions, start=1):
        # Preserve the WFH attendance session sequence in the history API.
        # Older attendance rows may not have stored session_number explicitly.
        item["session_number"] = item.get("session_number") or index
        track = history_track_by_session.get(str(item.get("session_id") or ""), {})
        item["tracking_status"] = track.get("tracking_status") or ("stopped" if item.get("check_out_at") or item.get("check_out_time") else "waiting_for_gps")
        item["tracking_stop_reason"] = track.get("stop_reason")
        item["last_update_at"] = _wfh_utc_iso(track.get("last_update_at"))
        status_since = track.get("tracking_status_since")
        if track.get("tracking_status") == "gps_unavailable":
            status_since = status_since or track.get("gps_unavailable_since")
        item["tracking_status_since"] = _wfh_utc_iso(
            status_since or track.get("inside_since") or track.get("outside_since")
        )
        item["inside_since"] = _wfh_utc_iso(track.get("inside_since"))
        item["outside_since"] = _wfh_utc_iso(track.get("outside_since"))
        item["tracking_stopped_at"] = _wfh_utc_iso(track.get("stopped_at"))
        for key in ("check_in_at", "check_out_at"):
            if key in item:
                item[key] = _wfh_utc_iso(item[key])
    if summary_only:
        return {"items": [], "sessions": safe_sessions, "attendance_date": attendance_date, "total_distance_m": round(total_distance_m, 1)}
    # Movement points are returned only to the authorized employee / manager
    # for route rendering; each point is a real persisted GPS reading.
    return {"items": rows, "sessions": safe_sessions, "attendance_date": attendance_date}


def wfh_tracking_scope(actor: dict[str, Any]) -> tuple[list[str], bool]:
    """Return (employee user IDs the actor may monitor, actor is HR Admin).

    HR Admin sees every active employee; Reporting/Line Managers see their
    assigned descendants; HODs also see directly assigned employees. Raises 403
    for anyone who is none of these.
    """
    actor_id = str(actor["_id"])
    role_values = {
        str(actor.get(key) or "").strip().lower().replace("-", "_").replace(" ", "_")
        for key in ("role", "role_id", "user_role", "designation", "access_role")
    }
    role_values.discard("")
    role_values |= {value.replace("_", " ") for value in tuple(role_values)}
    is_hr_admin = bool(role_values & {"hr_admin", "hr admin", "administrator", "admin"})
    is_hod = bool(role_values & {"hod", "head_of_department", "head of department", "hr_manager", "hr manager"})
    is_manager_role = bool(role_values & {
        "reporting_manager", "reporting manager", "line_manager", "line manager"
    })

    # Manager assignments are stored inconsistently across HRMS versions:
    # some records use Mongo user IDs, others use employee/staff codes, and
    # assignments may live on users or employee_details. Resolve all forms.
    actor_detail = employee_details_collection.find_one({"user_id": actor_id}) or {}
    manager_keys = {actor_id}
    for key in ("employee_id", "staff_id", "employee_code"):
        value = actor_detail.get(key) or actor.get(key)
        if value is not None and str(value).strip():
            manager_keys.add(str(value).strip())

    def _assigned_employee_rows(frontier: set[str]) -> list[dict[str, Any]]:
        values: list[Any] = list(frontier)
        object_ids = [ObjectId(value) for value in frontier if ObjectId.is_valid(value)]
        values.extend(object_ids)
        query = {"$or": [
            {"reporting_manager_id": {"$in": values}},
            {"line_manager_id": {"$in": values}},
            {"hod_id": {"$in": values}},
        ]}
        rows = list(employee_details_collection.find(
            query, {"user_id": 1, "employee_id": 1, "staff_id": 1, "employee_code": 1}
        ))
        user_rows = list(users_collection.find(
            query, {"_id": 1, "employee_id": 1, "staff_id": 1, "employee_code": 1, "is_active": 1}
        ))
        # Convert user collection rows to the same small shape used below.
        for row in user_rows:
            row["user_id"] = str(row.get("_id") or "")
            rows.append(row)
        return rows

    assigned_direct = _assigned_employee_rows(manager_keys)
    is_assigned_manager = any(
        str(row.get("user_id") or "") and str(row.get("user_id")) != actor_id
        for row in assigned_direct
    )
    if not (is_hr_admin or is_hod or is_manager_role or is_assigned_manager):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You are not authorized to view WFH team locations.")

    if is_hr_admin:
        allowed_ids = [str(x["_id"]) for x in users_collection.find({"is_active": True}, {"_id": 1})]
    else:
        allowed_set: set[str] = set()
        frontier = set(manager_keys)
        seen_keys = set(manager_keys)
        # Walk both user and employee-details assignment records so that
        # Reporting Manager and Line Manager see their assigned descendants.
        while frontier:
            child_rows = _assigned_employee_rows(frontier)
            next_frontier: set[str] = set()
            for row in child_rows:
                child_id = str(row.get("user_id") or row.get("_id") or "")
                if not child_id or child_id == actor_id:
                    continue
                user_doc = None
                if ObjectId.is_valid(child_id):
                    user_doc = users_collection.find_one(
                        {"_id": ObjectId(child_id), "is_active": True}, {"_id": 1}
                    )
                if user_doc is None:
                    # Ignore inactive/deleted user records and malformed IDs.
                    continue
                if child_id not in allowed_set:
                    allowed_set.add(child_id)
                    next_frontier.add(child_id)
                for key in ("employee_id", "staff_id", "employee_code"):
                    value = row.get(key)
                    if value is not None and str(value).strip():
                        next_frontier.add(str(value).strip())
            next_frontier -= seen_keys
            seen_keys.update(next_frontier)
            frontier = next_frontier

        # HOD assignments are often direct and not part of the manager chain.
        hod_rows = _assigned_employee_rows(manager_keys) if is_hod else []
        for row in hod_rows:
            child_id = str(row.get("user_id") or row.get("_id") or "")
            if child_id and child_id != actor_id and ObjectId.is_valid(child_id):
                if users_collection.find_one({"_id": ObjectId(child_id), "is_active": True}, {"_id": 1}):
                    allowed_set.add(child_id)
        allowed_ids = sorted(allowed_set)
    return allowed_ids, is_hr_admin


@router.get("/wfh/tracking/team")
def get_team_wfh_tracking(
    attendance_date: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    actor = _current_user(authorization)
    selected_day = _validate_date(attendance_date) if attendance_date else company_today()
    selected_date = selected_day.isoformat()
    is_selected_today = selected_day == company_today()
    allowed_ids, _ = wfh_tracking_scope(actor)

    # A valid manager/HOD with no currently assigned employees receives an
    # empty list, not an authorization failure.
    today = selected_date
    attendance_rows = list(attendance_collection.find(
        {"user_id": {"$in": allowed_ids}, "attendance_date": today,
         "attendance_source": "WFH_FACE_GPS"},
        {"_id": 0, "user_id": 1, "attendance_date": 1, "wfh_sessions": 1,
         "check_in_time": 1, "check_out_time": 1,
         "check_out_latitude": 1, "check_out_longitude": 1, "wfh_day_completed": 1},
    ))
    live_by_user: dict[str, dict[str, Any]] = {}
    attendance_rows_by_user = {str(row.get("user_id") or ""): row for row in attendance_rows}
    for record in attendance_rows:
        user_id = str(record.get("user_id") or "")
        all_sessions = list(record.get("wfh_sessions") or [])
        if not all_sessions:
            continue
        session_ids = [str(item.get("session_id") or "") for item in all_sessions if item.get("session_id")]
        tracking_rows = list(wfh_tracking_collection.find(
            {"user_id": user_id, "attendance_date": today, "session_id": {"$in": session_ids}},
            {"_id": 0, "session_id": 1, "tracking_status": 1, "last_update_at": 1,
             "current_latitude": 1, "current_longitude": 1, "accuracy_m": 1,
             "distance_m": 1, "radius_m": 1, "registered_latitude": 1,
             "registered_longitude": 1, "device_name": 1, "device_type": 1,
             "stop_reason": 1, "stopped_at": 1, "tracking_status_since": 1,
             "inside_since": 1, "outside_since": 1, "gps_unavailable_since": 1, "started_at": 1,
             "last_heartbeat_at": 1, "last_battery_pct": 1, "last_battery_at": 1, "last_is_moving": 1},
        ))
        tracking_by_session = {str(item.get("session_id")): item for item in tracking_rows}
        user = users_collection.find_one({"_id": ObjectId(user_id)}, {"name": 1, "full_name": 1, "employee_id": 1}) if ObjectId.is_valid(user_id) else {}
        detail = employee_details_collection.find_one({"user_id": user_id}) or {}
        sessions = []
        open_tracks = []
        final_checkout = None
        for index, session in enumerate(all_sessions, 1):
            session_id = str(session.get("session_id") or "")
            checkout_at = session.get("check_out_at") or session.get("check_out_time")
            is_open = not bool(checkout_at) and is_selected_today
            track = tracking_by_session.get(session_id, {})
            session_status = (track.get("tracking_status") or "waiting_for_gps") if is_open else "stopped"
            checkout_lat = session.get("check_out_latitude")
            checkout_lon = session.get("check_out_longitude")
            # Older sessions may contain the latest verified GPS reading only
            # on the attendance document rather than in the tracking collection.
            approved_lat = session.get("approved_home_latitude")
            approved_lon = session.get("approved_home_longitude")
            radius = session.get("approved_radius_meters")
            sessions.append({
                "session_id": session_id,
                "session_number": session.get("session_number") or index,
                "session_name": session.get("session_name") or session.get("session_label") or session.get("name"),
                "check_in_at": _wfh_utc_iso(session.get("check_in_at") or session.get("check_in_time")),
                "check_out_at": _wfh_utc_iso(checkout_at),
                "check_out_latitude": checkout_lat,
                "check_out_longitude": checkout_lon,
                "approved_latitude": approved_lat if approved_lat is not None else track.get("registered_latitude"),
                "approved_longitude": approved_lon if approved_lon is not None else track.get("registered_longitude"),
                "radius_m": radius if radius is not None else track.get("radius_m"),
                "tracking_status": session_status,
                "tracking_status_since": _wfh_utc_iso(
                    track.get("tracking_status_since") or
                    (track.get("inside_since") if session_status == "within_radius" else
                     track.get("outside_since") if session_status == "outside" else
                     track.get("gps_unavailable_since") if session_status == "gps_unavailable" else
                     track.get("started_at"))
                ),
                "tracking_stop_reason": (
                    "break" if checkout_at and (
                        index < len(all_sessions) - 1 or not attendance_rows_by_user.get(user_id, {}).get("wfh_day_completed", False)
                    ) else (track.get("stop_reason") or ("checkout" if checkout_at else None))
                ),
                "tracking_stopped_at": _wfh_utc_iso(track.get("stopped_at") or session.get("tracking_stopped_at") or checkout_at),
                "last_update_at": _wfh_utc_iso(track.get("last_update_at")),
                "distance_m": track.get("distance_m"),
            })
            if is_open:
                open_tracks.append(track)
            elif checkout_lat is not None and checkout_lon is not None:
                final_checkout = {
                    "latitude": checkout_lat, "longitude": checkout_lon,
                    "time": _wfh_utc_iso(checkout_at),
                    "approved_latitude": approved_lat if approved_lat is not None else track.get("registered_latitude"),
                    "approved_longitude": approved_lon if approved_lon is not None else track.get("registered_longitude"),
                    "radius_m": radius if radius is not None else track.get("radius_m"),
                }

        latest = max(
            (item for item in open_tracks if item),
            key=lambda item: item.get("last_update_at") or datetime.min.replace(tzinfo=timezone.utc),
            default=None,
        )
        is_checked_in = bool(open_tracks)
        # Sum only validated, persisted GPS points, in capture order and within
        # each session. No straight-line estimate is substituted for missing data.
        gps_points = list(wfh_gps_points_collection.find(
            {"user_id": user_id, "attendance_date": today},
            {"_id": 0, "session_id": 1, "latitude": 1, "longitude": 1, "accuracy_m": 1, "captured_at": 1, "status": 1, "decision": 1, "device_source": 1},
        ).sort("captured_at", 1).limit(10000))
        point_groups: dict[str, list[dict[str, Any]]] = {}
        for point in gps_points:
            try:
                lat, lon = float(point["latitude"]), float(point["longitude"])
                accuracy = float(point.get("accuracy_m") or 0)
                if -90 <= lat <= 90 and -180 <= lon <= 180 and 0 < accuracy <= WFH_MAX_LOCATION_ACCURACY_METERS:
                    point_groups.setdefault(str(point.get("session_id") or ""), []).append(point)
            except (KeyError, TypeError, ValueError):
                continue
        latest_point_by_session: dict[str, dict[str, Any]] = {}
        for point in gps_points:
            try:
                lat = float(point["latitude"])
                lon = float(point["longitude"])
                accuracy = float(point.get("accuracy_m") or 0)
                if -90 <= lat <= 90 and -180 <= lon <= 180 and 0 < accuracy <= WFH_MAX_LOCATION_ACCURACY_METERS:
                    session_key = str(point.get("session_id") or "")
                    previous_point = latest_point_by_session.get(session_key)
                    captured = point.get("captured_at")
                    previous_captured = previous_point.get("captured_at") if previous_point else None
                    if previous_point is None or (captured and (not previous_captured or captured > previous_captured)):
                        latest_point_by_session[session_key] = point
            except (KeyError, TypeError, ValueError):
                continue
        latest_open_point = max(
            (latest_point_by_session.get(str(item.get("session_id") or "")) for item in all_sessions if not (item.get("check_out_at") or item.get("check_out_time"))),
            key=lambda point: (
                point.get("captured_at").replace(tzinfo=timezone.utc).timestamp()
                if point and isinstance(point.get("captured_at"), datetime) and point.get("captured_at").tzinfo is None
                else point.get("captured_at").timestamp()
                if point and isinstance(point.get("captured_at"), datetime)
                else float("-inf")
            ),
            default=None,
        )
        latest_open_point_is_fresh = False
        latest_open_point_status = ""
        if latest_open_point:
            point_time = latest_open_point.get("captured_at")
            if isinstance(point_time, datetime):
                point_time = point_time.replace(tzinfo=timezone.utc) if point_time.tzinfo is None else point_time.astimezone(timezone.utc)
                latest_open_point_is_fresh = (datetime.now(timezone.utc) - point_time).total_seconds() <= WFH_GPS_STALE_AFTER_SECONDS
            latest_open_point_status = str(latest_open_point.get("status") or "").lower()
        # A recent persisted mobile GPS point is authoritative if the tracking
        # heartbeat has not yet updated its summary document. Older points are
        # still shown as last-known coordinates but do not make tracking appear live.
        if latest_open_point_is_fresh and latest_open_point_status in {"within_radius", "outside"}:
            for session_row in sessions:
                point = latest_point_by_session.get(str(session_row.get("session_id") or ""))
                if point is latest_open_point:
                    session_row["tracking_status"] = latest_open_point_status
                    session_row["last_update_at"] = _wfh_utc_iso(point.get("captured_at"))
        effective_tracking_status = ((latest or {}).get("tracking_status") or "waiting_for_gps") if is_checked_in else "stopped"
        if is_checked_in and latest_open_point_is_fresh and latest_open_point_status in {"within_radius", "outside"}:
            effective_tracking_status = latest_open_point_status
        total_distance = 0.0
        for points_for_session in point_groups.values():
            for previous, current in zip(points_for_session, points_for_session[1:]):
                total_distance += _wfh_distance_m(float(previous["latitude"]), float(previous["longitude"]), float(current["latitude"]), float(current["longitude"]))
        # A missing/expired point history is unknown, not zero and not a
        # straight-line estimate. The UI will label it unavailable.
        total_distance_value = round(total_distance, 1) if point_groups else None
        movement_paths = []
        for session_points in point_groups.values():
            path = []
            for point in session_points:
                path.append({
                    "latitude": float(point["latitude"]),
                    "longitude": float(point["longitude"]),
                    "captured_at": _wfh_utc_iso(point.get("captured_at")),
                    # The map drops jittery low-accuracy points and colours
                    # the route by the server's inside/outside decision.
                    "accuracy_m": point.get("accuracy_m"),
                    "status": point.get("status"),
                    "decision": point.get("decision"),
                })
            if len(path) > 1:
                movement_paths.append(path[-500:])
        live_by_user[user_id] = {
            "user_id": user_id,
            "employee_name": (user or {}).get("name") or (user or {}).get("full_name") or "Employee",
            "employee_id": detail.get("employee_id") or (user or {}).get("employee_id") or "",
            "department": detail.get("department") or detail.get("department_name") or "",
            "working_mode": detail.get("working_mode") or detail.get("work_mode") or detail.get("employment_mode") or "WFH",
            "attendance_date": today,
            "tracking_status": effective_tracking_status,
            "tracking_stop_reason": next((item.get("tracking_stop_reason") for item in reversed(sessions) if item.get("tracking_stop_reason")), None),
            "tracking_stopped_at": next((item.get("tracking_stopped_at") for item in reversed(sessions) if item.get("tracking_stopped_at")), None),
            "last_update_at": _wfh_utc_iso((latest or {}).get("last_update_at")) or _wfh_utc_iso((latest_open_point or {}).get("captured_at")) or (final_checkout or {}).get("time"),
            "last_gps_device": (latest_open_point or {}).get("device_source") or "unknown",
            "latitude": ((latest or {}).get("current_latitude") if (latest or {}).get("current_latitude") is not None else
                         ((latest_open_point or {}).get("latitude") if latest_open_point else
                          next((x.get("last_location_latitude") for x in reversed(all_sessions) if x.get("last_location_latitude") is not None), None))) if is_checked_in else None,
            "longitude": ((latest or {}).get("current_longitude") if (latest or {}).get("current_longitude") is not None else
                          ((latest_open_point or {}).get("longitude") if latest_open_point else
                           next((x.get("last_location_longitude") for x in reversed(all_sessions) if x.get("last_location_longitude") is not None), None))) if is_checked_in else None,
            "accuracy_m": (latest or {}).get("accuracy_m") if is_checked_in else (latest_open_point or {}).get("accuracy_m") if latest_open_point else next((x.get("last_location_accuracy_m") for x in reversed(all_sessions) if x.get("last_location_accuracy_m") is not None), None),
            "distance_m": (latest or {}).get("distance_m") if is_checked_in else None,
            "radius_m": (latest or {}).get("radius_m") if is_checked_in else None,
            "approved_latitude": ((latest or {}).get("registered_latitude") if (latest or {}).get("registered_latitude") is not None else next((x.get("approved_home_latitude") for x in reversed(all_sessions) if x.get("approved_home_latitude") is not None), None)) if is_checked_in else None,
            "approved_longitude": ((latest or {}).get("registered_longitude") if (latest or {}).get("registered_longitude") is not None else next((x.get("approved_home_longitude") for x in reversed(all_sessions) if x.get("approved_home_longitude") is not None), None)) if is_checked_in else None,
            "final_check_out": final_checkout,
            "movement_paths": movement_paths,
            "total_distance_m": total_distance_value,
            "sessions": sessions,
            "is_checked_in": is_checked_in,
            # Phone health, so a flat battery or a silent phone is not read as
            # a breach. Battery comes only from the Android background service.
            "battery_pct": (latest or {}).get("last_battery_pct") if is_checked_in else None,
            "battery_at": _wfh_utc_iso((latest or {}).get("last_battery_at")) if is_checked_in else None,
            "is_moving": (latest or {}).get("last_is_moving") if is_checked_in else None,
            # When the phone last delivered a usable GPS fix. With
            # last_contact_at it tells "phone silent" from "GPS weak".
            "last_gps_fix_at": _wfh_utc_iso(_wfh_aware((latest or {}).get("last_capture_at"))) if is_checked_in else None,
            "last_contact_at": _wfh_utc_iso(max(
                (value for value in (
                    _wfh_aware((latest or {}).get("last_heartbeat_at")),
                    _wfh_aware((latest or {}).get("last_update_at")),
                ) if value),
                default=None,
            )) if is_checked_in else None,
            # Information only: never feeds attendance or payroll.
            "compliance": compute_wfh_compliance(
                all_sessions, gps_points, now=datetime.now(timezone.utc), is_today=is_selected_today,
            ),
        }

    # Include GPS-authorized team members even before they create today's
    # attendance session. This lets the UI decide whether the Live Tracking
    # page should be available based on permission, not on today's punch.
    for allowed_user_id in allowed_ids:
        if allowed_user_id in live_by_user or not ObjectId.is_valid(allowed_user_id):
            continue
        user_doc = users_collection.find_one(
            {"_id": ObjectId(allowed_user_id), "is_active": True},
            {"name": 1, "full_name": 1, "employee_id": 1, "is_wfh_enabled": 1, "gps_track_enabled": 1},
        ) or {}
        if not _wfh_gps_tracking_enabled(user_doc):
            continue
        detail_doc = employee_details_collection.find_one({"user_id": allowed_user_id}) or {}
        category = detail_doc.get("working_category") or (
            "Work From Home" if user_doc.get("is_wfh_enabled") is True else "Work From Office"
        )
        if category not in {"Work From Home", "Hybrid"}:
            continue
        live_by_user[allowed_user_id] = {
            "user_id": allowed_user_id,
            "employee_name": user_doc.get("name") or user_doc.get("full_name") or "Employee",
            "employee_id": detail_doc.get("employee_id") or user_doc.get("employee_id") or "",
            "department": detail_doc.get("department") or detail_doc.get("department_name") or "",
            "working_mode": category,
            "attendance_date": today,
            "tracking_status": "stopped",
            "tracking_stop_reason": None,
            "tracking_stopped_at": None,
            "last_update_at": None,
            "last_gps_device": "unknown",
            "latitude": None,
            "longitude": None,
            "accuracy_m": None,
            "distance_m": None,
            "radius_m": None,
            "approved_latitude": None,
            "approved_longitude": None,
            "final_check_out": None,
            "movement_paths": [],
            "total_distance_m": 0,
            "sessions": [],
            "is_checked_in": False,
        }

    eligible_items = []
    for item in live_by_user.values():
        user_doc = users_collection.find_one(
            {"_id": ObjectId(item["user_id"])} if ObjectId.is_valid(item["user_id"]) else {"_id": None},
            {"is_wfh_enabled": 1, "gps_track_enabled": 1},
        ) or {}
        detail_doc = employee_details_collection.find_one({"user_id": item["user_id"]}) or {}
        category = detail_doc.get("working_category") or (
            "Work From Home" if user_doc.get("is_wfh_enabled") is True else "Work From Office"
        )
        if category in {"Work From Home", "Hybrid"} and _wfh_gps_tracking_enabled(user_doc):
            eligible_items.append(item)

    return {
        "items": eligible_items,
        "has_gps_track_team_members": bool(eligible_items),
        "attendance_date": today,
        "organization_timezone": ORG_TIMEZONE_NAME,
        "refresh_interval_seconds": 30,
    }


