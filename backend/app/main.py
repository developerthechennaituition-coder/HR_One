"""FastAPI application entrypoint, middleware and router registration."""

import secrets
import smtplib
import os
import logging
import threading
import hashlib
from datetime import date, datetime, timedelta, timezone

from bson import ObjectId
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import AliasChoices, BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from pymongo.errors import DuplicateKeyError
from app.security import hash_password, verify_password
from app.activation import build_activation_url, hash_activation_token, send_activation_email
from app.password_reset import router as password_reset_router
from app.employee_details import router as employee_details_router
from app.reporting_manager import router as reporting_manager_router
from app.leave import router as leave_router, process_medical_leave_document_deadlines
from app.payroll import router as payroll_router, ensure_payroll_collections
from app.session import ensure_session_indexes
from app.core_routes import (
    ActivationPayload as ActivationPayload,
    AuthMessageResponse as AuthMessageResponse,
    BusinessUnitPayload as BusinessUnitPayload,
    CompanyPayload as CompanyPayload,
    DepartmentPayload as DepartmentPayload,
    DesignationPayload as DesignationPayload,
    EmployeeHolidayCalendarPayload as EmployeeHolidayCalendarPayload,
    EmployeeHolidayCalendarResponse as EmployeeHolidayCalendarResponse,
    EmployeePayload as EmployeePayload,
    HolidayCalendarPayload as HolidayCalendarPayload,
    HolidayCalendarResponse as HolidayCalendarResponse,
    HolidayPayload as HolidayPayload,
    HolidayResponse as HolidayResponse,
    TeamPayload as TeamPayload,
    UserActivationPayload as UserActivationPayload,
    UserCreatePayload as UserCreatePayload,
    UserLoginPayload as UserLoginPayload,
    UserPayload as UserPayload,
    UserStatusPayload as UserStatusPayload,
    _emit_holiday_calendar_reminders as _emit_holiday_calendar_reminders,
    _organization_admin as _organization_admin,
    _organization_user as _organization_user,
    companies_collection as companies_collection,
    employees_collection as employees_collection,
    users_collection as users_collection,
    roles_collection as roles_collection,
    permissions_collection as permissions_collection,
    audit_logs_collection as audit_logs_collection,
    departments_collection as departments_collection,
    business_units_collection as business_units_collection,
    teams_collection as teams_collection,
    designations_collection as designations_collection,
    holiday_calendars_collection as holiday_calendars_collection,
    holidays_collection as holidays_collection,
    employee_holiday_calendars_collection as employee_holiday_calendars_collection,
    holiday_calendar_reminders_collection as holiday_calendar_reminders_collection,
    organization_audit_collection as organization_audit_collection,
    activate_account as activate_account,
    assign_employee_holiday_calendar as assign_employee_holiday_calendar,
    create_business_unit as create_business_unit,
    create_company as create_company,
    create_department as create_department,
    create_designation as create_designation,
    create_employee as create_employee,
    create_holiday as create_holiday,
    create_holiday_calendar as create_holiday_calendar,
    create_team as create_team,
    create_user as create_user,
    deactivate_company as deactivate_company,
    deactivate_holiday as deactivate_holiday,
    get_activation_details as get_activation_details,
    get_current_user as get_current_user,
    get_department as get_department,
    get_employee_holiday_calendar as get_employee_holiday_calendar,
    get_user as get_user,
    list_calendar_holidays as list_calendar_holidays,
    list_departments as list_departments,
    list_users as list_users,
    login_user as login_user,
    logout_user as logout_user,
    router as core_router,
    serialize_user as serialize_user,
    update_company as update_company,
    update_department as update_department,
    update_holiday as update_holiday,
    update_user as update_user,
    update_user_status as update_user_status,
    validate_holiday_date as validate_holiday_date,
)

#Attendance
from app.attendance import router as attendance_router, ensure_attendance_indexes, ensure_wfh_tracking_indexes, process_wfh_location_escalations, generate_due_wfh_absences, mark_attendance_issues
from app.essl import router as essl_attendance_router, ensure_essl_indexes
from app.attendance_requests import router as attendance_requests_router
from app.time_adjustments import router as time_adjustments_router
from app.user_guide_pdf import router as user_guide_pdf_router
from app.weekly_off_selection import router as weekly_off_selection_router
from app.weekly_off_birthday import router as weekly_off_birthday_router, run_birthday_notification_sweep, ensure_feature_indexes
from app.mobile_releases import router as mobile_releases_router, ensure_mobile_release_indexes
from app.mobile_tracking import router as mobile_tracking_router
from app.wfh_incidents import router as wfh_incidents_router
from app.wfh_wake_push import router as wfh_wake_push_router, process_wfh_wake_pushes
from app.wfh_reports import router as wfh_reports_router
from app.recruitment import (
    router as recruitment_router, public_router as recruitment_public_router, ensure_recruitment_indexes,
    process_due_followup_reminders, process_interview_reminders, process_offer_expiry,
)
from app.pip import router as pip_router, ensure_pip_indexes, send_pip_reminders
from app.employee_documents import (
    router as employee_documents_router, ensure_employee_document_indexes, import_preboarding_documents,
)
from app.approval_inbox import router as approval_inbox_router
from app.wfh_manual_attendance import router as wfh_manual_attendance_router, ensure_wfh_manual_attendance_indexes
from app.wfh_face_devices import router as wfh_face_devices_router
from app.approval_reminders import router as approval_reminders_router, ensure_approval_reminder_indexes, run_approval_reminders

# Notification
from app.notifications import (
    create_system_notification,
    router as notifications_router,
)

from app.db.mongodb import (
    MONGODB_DATABASE,
    client,
    db,
    ensure_business_units_collection,
    ensure_companies_collection,
    ensure_departments_collection,
    ensure_designations_collection,
    ensure_employees_collection,
    ensure_users_collection,
    ensure_roles_collection,
    ensure_permissions_collection,
    ensure_audit_logs_collection,
    ensure_employee_holiday_calendars_collection,
    ensure_holiday_calendars_collection,
    ensure_holidays_collection,
    ensure_teams_collection,
)


app = FastAPI(title="HRMS Backend", description="Backend API for HRMS application", version="1.0.0")
logger = logging.getLogger(__name__)
from app.timezone import ORG_TIMEZONE as ORGANIZATION_TIMEZONE, ORG_TIMEZONE_NAME


_wfh_absence_scheduler_stop = threading.Event()
_wfh_absence_scheduler_thread: threading.Thread | None = None
_wfh_tracking_scheduler_stop = threading.Event()
_wfh_tracking_scheduler_thread: threading.Thread | None = None


def _run_wfh_absence_scheduler() -> None:
    """Run the WFH end-of-day absence sweep in the backend process."""
    while not _wfh_absence_scheduler_stop.is_set():
        try:
            summary = generate_due_wfh_absences()
            if summary.get("created"):
                logger.info("WFH automatic absence generation: %s", summary)
        except Exception:
            logger.exception("WFH automatic absence generation failed.")
        try:
            issues = mark_attendance_issues()
            if issues.get("marked"):
                logger.info("Attendance Issue marking: %s", issues)
        except Exception:
            logger.exception("Attendance Issue marking failed.")
        try:
            process_medical_leave_document_deadlines()
        except Exception:
            logger.exception("Medical Leave supporting-document deadline sweep failed.")
        try:
            tracking_summary = process_wfh_location_escalations()
            if tracking_summary.get("notifications_sent"):
                logger.info("WFH location escalation notifications: %s", tracking_summary)
        except Exception:
            logger.exception("WFH location escalation sweep failed.")
        try:
            birthday_summary = run_birthday_notification_sweep()
            if birthday_summary.get("reminders") or birthday_summary.get("announcements"):
                logger.info("Birthday notification sweep: %s", birthday_summary)
        except Exception:
            logger.exception("Birthday notification sweep failed.")
        try:
            followup_summary = process_due_followup_reminders()
            if followup_summary.get("reminders"):
                logger.info("Recruitment follow-up reminders: %s", followup_summary)
        except Exception:
            logger.exception("Recruitment follow-up reminder sweep failed.")
        try:
            interview_summary = process_interview_reminders()
            if any(interview_summary.values()):
                logger.info("Recruitment interview reminders: %s", interview_summary)
        except Exception:
            logger.exception("Recruitment interview reminder sweep failed.")
        try:
            expired_offers = process_offer_expiry()
            if expired_offers:
                logger.info("Recruitment offers expired: %s", expired_offers)
        except Exception:
            logger.exception("Recruitment offer expiry sweep failed.")
        try:
            pip_reminders = send_pip_reminders()
            if any(pip_reminders.values()):
                logger.info("PIP reminders: %s", pip_reminders)
        except Exception:
            logger.exception("PIP reminder sweep failed.")
        try:
            approval_reminders = run_approval_reminders()
            if approval_reminders.get("reminders") or approval_reminders.get("escalations"):
                logger.info("Approval reminders: %s", approval_reminders)
        except Exception:
            logger.exception("Approval reminder sweep failed.")
        _wfh_absence_scheduler_stop.wait(60)




def _run_wfh_tracking_scheduler() -> None:
    """Check due location escalation stages frequently enough for minute thresholds."""
    while not _wfh_tracking_scheduler_stop.is_set():
        try:
            process_wfh_location_escalations()
        except Exception:
            logger.exception("WFH location escalation sweep failed.")
        try:
            process_wfh_wake_pushes()
        except Exception:
            logger.exception("WFH wake push sweep failed.")
        _wfh_tracking_scheduler_stop.wait(10)

@app.get("/api/system/time")
def get_system_time(response: Response):
    """Return the authoritative organization clock configuration for the UI."""
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    now = datetime.now(ORGANIZATION_TIMEZONE)
    return {
        "server_time_ms": int(now.timestamp() * 1000),
        "timezone": ORG_TIMEZONE_NAME,
        "local_datetime": now.isoformat(),
    }


@app.on_event("startup")
def start_wfh_absence_scheduler() -> None:
    global _wfh_absence_scheduler_thread, _wfh_tracking_scheduler_thread
    ensure_session_indexes()
    ensure_feature_indexes()
    ensure_mobile_release_indexes()
    ensure_recruitment_indexes()
    ensure_pip_indexes()
    ensure_approval_reminder_indexes()
    ensure_employee_document_indexes()
    try:
        # Copy joining documents of already-converted employees; runs once per file.
        imported = import_preboarding_documents()
        if imported:
            logger.info("Imported %s pre-boarding documents into employee records", imported)
    except Exception:  # noqa: BLE001 - never block startup on the backfill
        logger.exception("Importing pre-boarding documents failed")
    if os.getenv("WFH_BIOMETRIC_WARMUP", "true").strip().casefold() not in {"0", "false", "no", "off"}:
        # Load the face models in the background so the first WFH check-in
        # after a restart does not pay the ~2 s model start-up cost.
        from app.wfh_biometrics import warm_up as warm_up_wfh_biometrics
        threading.Thread(target=warm_up_wfh_biometrics, name="wfh-biometric-warmup", daemon=True).start()
    if _wfh_absence_scheduler_thread and _wfh_absence_scheduler_thread.is_alive():
        return
    # The sweep uses an atomic upsert protected by the unique
    # (user_id, attendance_date) index. Ensure it exists before the first
    # scheduler pass, including when this app starts with multiple workers.
    ensure_attendance_indexes()
    ensure_wfh_tracking_indexes()
    ensure_wfh_manual_attendance_indexes()
    _wfh_absence_scheduler_stop.clear()
    _wfh_absence_scheduler_thread = threading.Thread(
        target=_run_wfh_absence_scheduler,
        name="wfh-automatic-absence",
        daemon=True,
    )
    _wfh_absence_scheduler_thread.start()
    if not (_wfh_tracking_scheduler_thread and _wfh_tracking_scheduler_thread.is_alive()):
        _wfh_tracking_scheduler_stop.clear()
        _wfh_tracking_scheduler_thread = threading.Thread(
            target=_run_wfh_tracking_scheduler,
            name="wfh-location-escalation",
            daemon=True,
        )
        _wfh_tracking_scheduler_thread.start()


@app.on_event("shutdown")
def stop_wfh_absence_scheduler() -> None:
    _wfh_absence_scheduler_stop.set()
    _wfh_tracking_scheduler_stop.set()
    if _wfh_absence_scheduler_thread and _wfh_absence_scheduler_thread.is_alive():
        _wfh_absence_scheduler_thread.join(timeout=5)
    if _wfh_tracking_scheduler_thread and _wfh_tracking_scheduler_thread.is_alive():
        _wfh_tracking_scheduler_thread.join(timeout=5)


@app.middleware("http")
async def protect_organization_routes(request: Request, call_next):
    organization_prefixes = (
        "/api/companies",
        "/api/business-units",
        "/api/departments",
        "/api/teams",
        "/api/designations",
        "/api/holiday-calendars",
        "/api/holidays",
        "/api/employee-holiday-calendars",
        "/api/organization",
    )
    if not request.url.path.startswith(organization_prefixes):
        return await call_next(request)
    if request.method == "OPTIONS":
        return await call_next(request)
    try:
        user = _organization_user(request.headers.get("authorization"))
        role = str(user.get("role", "")).strip().casefold()
        profile_organization_read = (
            request.method == "GET"
            and request.url.path.rstrip("/") == "/api/organization/me"
        )
        if role == "hr manager" and not profile_organization_read:
            raise HTTPException(status_code=403, detail="HOD does not have access to Organization Setup.")
        allowed_read_roles = {"hr admin", "administrator", "manager", "employee"}
        if profile_organization_read:
            allowed_read_roles.update({"hr manager", "super admin"})
        if role not in allowed_read_roles:
            raise HTTPException(status_code=403, detail="You are not authorized to view organization information.")
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and role not in {"hr admin", "administrator"}:
            raise HTTPException(status_code=403, detail="Only HR Admin or Administrator can manage organization setup.")
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return await call_next(request)

app.include_router(
    password_reset_router
)

#Attendance Router
app.include_router(attendance_router)
app.include_router(essl_attendance_router)
app.include_router(attendance_requests_router)
app.include_router(time_adjustments_router)
app.include_router(user_guide_pdf_router)
app.include_router(weekly_off_selection_router)
app.include_router(weekly_off_birthday_router)

# Employee Master / employee extra details router
app.include_router(
    employee_details_router
)

# Reporting Manager assignment router
app.include_router(
    reporting_manager_router
)

# Notifications Router
app.include_router(notifications_router)

# Leave Management Router
app.include_router(leave_router)
app.include_router(payroll_router)
app.include_router(core_router)
app.include_router(mobile_releases_router)
app.include_router(mobile_tracking_router)
app.include_router(wfh_incidents_router)
app.include_router(wfh_wake_push_router)
app.include_router(wfh_reports_router)
app.include_router(recruitment_router)
# Candidate portal (offer response & joining documents): no login, private token per offer.
app.include_router(recruitment_public_router)
app.include_router(pip_router)
app.include_router(employee_documents_router)
app.include_router(approval_inbox_router)
app.include_router(wfh_manual_attendance_router)
app.include_router(wfh_face_devices_router)
app.include_router(approval_reminders_router)
# --- x ---

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        origin.strip()
        for origin in os.getenv(
            "CORS_ALLOWED_ORIGINS",
            "http://localhost:5173,http://127.0.0.1:5173",
        ).split(",")
        if origin.strip()
    ],
    # Permit the Vite frontend from a private LAN address (for phone testing).
    # Keep this limited to local/private IPv4 addresses on the Vite dev port.
    allow_origin_regex=os.getenv(
        "CORS_ALLOWED_ORIGIN_REGEX",
        r"https?://(localhost|127\.0\.0\.1|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(1[6-9]|2[0-9]|3[01])\.\d{1,3}\.\d{1,3}):5173",
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


