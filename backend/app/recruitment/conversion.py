"""Convert an accepted candidate into an HRMS employee.

The conversion reuses the existing HRMS flows instead of writing records directly:
  1. user           -> core_routes.create_user (inactive user + activation email)
  2. employee master -> employee_details.save_employee_details (all its validation)
  3. approvers      -> reporting manager / HOD / HR Admin on the user record
  4. salary         -> payroll.upsert_salary_profile from the accepted offer (optional)
  5. documents      -> joining documents linked to the new employee
  6. finalize       -> application Joined, job headcount updated, people notified

Each step's outcome is stored on the application, so a retry after a failure
continues from the failed step and never creates a second user.
"""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, EmailStr, Field
from pymongo import ReturnDocument

from app.recruitment.common import (
    applications_collection, candidate_files_collection, candidates_collection, clean_text, current_user, is_recruiter, role_of,
    users_by_role,
    jobs_collection, offers_collection, parse_oid, preboarding_collection, serialize, user_brief, user_id_of,
    users_collection, utc_now,
)
from app.recruitment.offers import _move_stage, _notify, _timeline

router = APIRouter()
logger = logging.getLogger(__name__)

STEPS = ["user", "employee_details", "approvers", "salary", "documents", "finalize"]
STEP_LABELS = {
    "user": "Create login & send activation email",
    "employee_details": "Employee Master details",
    "approvers": "Reporting manager, HOD & HR approver",
    "salary": "Payroll salary profile",
    "documents": "Link joining documents",
    "finalize": "Mark as joined",
}
# A failure in these stops the conversion; the others are recorded and can be fixed later.
CRITICAL_STEPS = {"user", "employee_details", "approvers", "finalize"}
LOCK_TTL = timedelta(minutes=2)


class ConvertPayload(BaseModel):
    employee_id: str = Field(min_length=1, max_length=30)
    work_email: EmailStr
    role: Literal["Employee", "HR Manager", "HR Admin"] = "Employee"
    date_of_joining: date | None = None
    work_stage: Literal["Probation", "Employee", "Internship"] = "Probation"
    working_type: Literal["Full Time", "Part Time"] | None = "Full Time"
    working_category: Literal["Work From Office", "Work From Home", "Hybrid"] | None = None
    scheduled_work_start_time: str | None = Field(default=None, max_length=5)
    scheduled_work_end_time: str | None = Field(default=None, max_length=5)
    reporting_manager_id: str | None = None
    hod_id: str | None = None
    hr_admin_id: str | None = None
    create_salary_profile: bool = True
    allow_unverified_documents: bool = False
    override_remark: str | None = Field(default=None, max_length=500)


def _can_convert(user: dict) -> bool:
    # Employee Master and Payroll accept only the exact "HR Admin" role, so an
    # Administrator would leave a half-created user behind. Check it up front.
    return role_of(user) == "hr admin"


def _context(application_id: str, user: dict) -> tuple[dict, dict, dict, dict, dict | None]:
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can convert candidates to employees.")
    app = applications_collection.find_one({"_id": parse_oid(application_id, "Application")})
    if not app:
        raise HTTPException(404, "Application not found")
    job = jobs_collection.find_one({"_id": app["job_id"]}) or {}
    candidate = candidates_collection.find_one({"_id": app["candidate_id"]}) or {}
    offer = offers_collection.find_one({"application_id": app["_id"], "status": "accepted"})
    preboarding = preboarding_collection.find_one({"application_id": app["_id"]})
    return app, job, candidate, offer or {}, preboarding


def _recent_employee_ids() -> list[str]:
    records = users_collection.find({"employee_id": {"$type": "string", "$ne": ""}}, {"employee_id": 1}).sort("created_at", -1).limit(8)
    return [record["employee_id"] for record in records]


@router.get("/applications/{application_id}/conversion")
def conversion_context(application_id: str, user: dict = Depends(current_user)):
    app, job, candidate, offer, preboarding = _context(application_id, user)
    details = (preboarding or {}).get("details") or {}
    conversion = app.get("conversion") or {}
    blockers = []
    if not _can_convert(user):
        blockers.append("Only an HR Admin account can convert candidates (Employee Master and Payroll need the HR Admin role).")
    if not offer:
        blockers.append("The candidate has not accepted an offer.")
    if app.get("status") != "active":
        blockers.append("The application is not active.")
    documents_verified = bool(preboarding and preboarding.get("status") == "verified")
    work_mode = offer.get("work_mode")
    # Only roles the leave-approval assignment accepts (exact HR Manager / HR Admin);
    # anything else would stop the conversion halfway at the approvers step.
    hod_options = users_by_role({"hr manager"})
    return {
        "approver_options": {"hods": hod_options, "hr_admins": users_by_role({"hr admin"})},
        "ready": not blockers,
        "blockers": blockers,
        "documents_verified": documents_verified,
        "preboarding_status": (preboarding or {}).get("status"),
        "conversion": serialize(conversion) or None,
        "steps": [{"key": key, "label": STEP_LABELS[key], **serialize((conversion.get("steps") or {}).get(key) or {"status": "pending"})} for key in STEPS],
        "employee": user_brief(conversion.get("user_id")),
        "recent_employee_ids": _recent_employee_ids(),
        "defaults": {
            "work_email": candidate.get("email") or details.get("personal_email") or "",
            "date_of_joining": offer.get("joining_date"),
            "work_stage": "Probation" if offer.get("probation_months") else ("Internship" if offer.get("employment_type") == "Internship" else "Employee"),
            "working_type": "Part Time" if offer.get("employment_type") == "Part Time" else "Full Time",
            "working_category": work_mode if work_mode in {"Work From Office", "Work From Home", "Hybrid"} else "Work From Office",
            "reporting_manager_id": offer.get("reporting_manager_id"),
            "hod_id": job.get("hod_id") if any(item["id"] == job.get("hod_id") for item in hod_options) else None,
            "hr_admin_id": user_id_of(user) if _can_convert(user) else None,
            "monthly_salary": round(sum(item["monthly_amount"] for item in offer.get("components", []) if item["category"] == "earning"), 2) if offer else None,
            "has_bank_details": bool(details.get("bank_account_number")),
        },
    }


def _set_step(app_id: ObjectId, step: str, status: str, **values) -> None:
    applications_collection.update_one({"_id": app_id}, {"$set": {
        f"conversion.steps.{step}": {"status": status, "at": utc_now(), **values},
    }})


def _http_error_text(error: Exception) -> str:
    if isinstance(error, HTTPException):
        detail = error.detail
        if isinstance(detail, list):
            return "; ".join(str(item.get("msg", item)) for item in detail)
        return str(detail.get("message") if isinstance(detail, dict) else detail)
    return str(error) or error.__class__.__name__


def _step_user(app: dict, candidate: dict, payload: ConvertPayload) -> tuple[str, dict]:
    from app.core_routes import UserCreatePayload, create_user

    mobile = re.sub(r"\D", "", candidate.get("mobile") or "")
    create = UserCreatePayload(
        name=candidate.get("name"), work_email=payload.work_email, mobile=mobile, role=payload.role,
        employee_id=payload.employee_id.strip(), country="India", country_iso="IN", country_code="+91",
    )
    try:
        result = create_user(create)
        delivery = result.get("delivery")
        user_id = result["user"]["id"]
        activation = {"delivery": delivery, "activation_url": result.get("activation_url")}
    except HTTPException as error:
        if error.status_code != 503:
            raise
        # create_user stores the user before emailing; the email failed but the account exists.
        record = users_collection.find_one({"work_email": str(payload.work_email).strip().lower()}, {"_id": 1})
        if not record:
            raise
        user_id = str(record["_id"])
        activation = {"delivery": "failed", "activation_url": None,
                      "warning": "The activation email could not be sent. Resend it from User Management."}
    return user_id, activation


def _step_employee_details(user_id: str, offer: dict, preboarding: dict | None, payload: ConvertPayload, authorization: str | None) -> None:
    from app.employee_details import EmployeeExtraDetailsPayload, save_employee_details

    details = (preboarding or {}).get("details") or {}
    joining = payload.date_of_joining or date.fromisoformat(offer["joining_date"])
    has_schedule = bool(payload.scheduled_work_start_time and payload.scheduled_work_end_time)
    master = EmployeeExtraDetailsPayload(
        date_of_birth=details.get("date_of_birth") or None,
        blood_group=details.get("blood_group") or "",
        date_of_joining=joining,
        working_type=payload.working_type if has_schedule else "",
        working_category=payload.working_category or offer.get("work_mode") or "Work From Office",
        scheduled_work_start_time=payload.scheduled_work_start_time if has_schedule else "",
        scheduled_work_end_time=payload.scheduled_work_end_time if has_schedule else "",
        working_schedule_starting_date=joining if has_schedule else None,
        work_stage=payload.work_stage,
        nationality=details.get("nationality") or "",
        address=", ".join(value for value in [details.get("address"), details.get("pincode")] if value),
        gender=details.get("gender") or "",
        marital_status=details.get("marital_status") or "",
        department=offer.get("department_name") or "",
        designation=offer.get("designation_name") or "",
        city=details.get("city") or "",
        district=details.get("district") or None,
        state=details.get("state") or "",
        country=details.get("country") or "India",
    )
    save_employee_details(user_id, master, authorization=authorization, x_user_id=None)


def _validate_approvers(payload: ConvertPayload, user_id: str) -> None:
    from app.reporting_manager import _validate_approver_assignment

    try:
        if payload.reporting_manager_id and (
            not ObjectId.is_valid(payload.reporting_manager_id)
            or not users_collection.find_one({"_id": ObjectId(payload.reporting_manager_id), "is_active": True}, {"_id": 1})
        ):
            raise HTTPException(422, "Reporting manager not found or inactive.")
        for field in ("hod_id", "hr_admin_id"):
            _validate_approver_assignment(field, getattr(payload, field), user_id)
    except HTTPException as error:
        raise HTTPException(422, _http_error_text(error)) from error


def _step_approvers(user_id: str, payload: ConvertPayload) -> dict:
    from app.reporting_manager import _validate_approver_assignment

    updates: dict = {}
    if payload.reporting_manager_id:
        if not ObjectId.is_valid(payload.reporting_manager_id) or payload.reporting_manager_id == user_id:
            raise HTTPException(422, "Select a valid reporting manager.")
        if not users_collection.find_one({"_id": ObjectId(payload.reporting_manager_id), "is_active": True}, {"_id": 1}):
            raise HTTPException(422, "Reporting manager not found or inactive.")
        updates["reporting_manager_id"] = payload.reporting_manager_id
    for field in ("hod_id", "hr_admin_id"):
        value = _validate_approver_assignment(field, getattr(payload, field), user_id)
        if value:
            updates[field] = value
    if updates:
        users_collection.update_one({"_id": ObjectId(user_id)}, {"$set": {**updates, "updated_at": utc_now()}})
    if updates.get("reporting_manager_id"):
        from app.db.mongodb import db

        db["employee_details"].update_one({"user_id": user_id}, {"$set": {"reporting_manager_id": updates["reporting_manager_id"], "updated_at": utc_now()}}, upsert=True)
    return updates


def _step_salary(offer: dict, preboarding: dict | None, payload: ConvertPayload, authorization: str | None, employee_id: str) -> dict:
    from app.payroll import SalaryComponent, SalaryProfilePayload, upsert_salary_profile

    details = (preboarding or {}).get("details") or {}
    earnings = [item for item in offer.get("components", []) if item["category"] == "earning"]
    joining = payload.date_of_joining or date.fromisoformat(offer["joining_date"])
    profile = SalaryProfilePayload(
        employee_id=employee_id,
        monthly_salary=round(sum(item["monthly_amount"] for item in earnings), 2),
        bank_name=details.get("bank_name") or "",
        bank_account_number=details.get("bank_account_number") or "",
        pan_card_number=details.get("pan_number") or "",
        effective_from=joining.isoformat(),
        components=[
            SalaryComponent(name=item["name"], amount=item["monthly_amount"], category=item["category"],
                            calculation_type="fixed", included_in_monthly_salary=item["category"] == "earning")
            for item in offer.get("components", [])
        ],
        notes=f"Created from accepted offer {offer.get('reference')}",
    )
    saved = upsert_salary_profile(employee_id, profile, authorization=authorization, x_user_id=None)
    return {"monthly_salary": saved.get("monthly_salary") if isinstance(saved, dict) else None}


@router.post("/applications/{application_id}/convert")
def convert_to_employee(
    application_id: str,
    payload: ConvertPayload,
    user: dict = Depends(current_user),
    authorization: str | None = Header(default=None),
):
    app, job, candidate, offer, preboarding = _context(application_id, user)
    if not _can_convert(user):
        raise HTTPException(403, "Only an HR Admin account can convert candidates to employees.")
    conversion = app.get("conversion") or {}
    if conversion.get("completed_at"):
        raise HTTPException(409, "This candidate has already been converted to an employee.")
    if not offer:
        raise HTTPException(409, "The candidate must accept an offer before conversion.")
    if app.get("status") != "active":
        raise HTTPException(409, "The application is not active.")
    if not preboarding or preboarding.get("status") != "verified":
        if not payload.allow_unverified_documents:
            raise HTTPException(409, "Joining documents are not fully verified yet.")
        if len(clean_text(payload.override_remark)) < 5:
            raise HTTPException(422, "Explain why you are converting before the documents are verified.")
    if payload.date_of_joining and payload.date_of_joining < date.fromisoformat(offer["joining_date"]) - timedelta(days=60):
        raise HTTPException(422, "Date of joining is far earlier than the offer's joining date.")
    if ((conversion.get("steps") or {}).get("approvers") or {}).get("status") != "done":
        # Check approvers before anything is created, so a wrong choice can't leave
        # a half-converted employee behind.
        _validate_approvers(payload, conversion.get("user_id") or "")

    # One conversion at a time per application (double clicks, two HR tabs).
    now = utc_now()
    locked = applications_collection.find_one_and_update(
        {"_id": app["_id"], "$or": [{"conversion.lock_at": None}, {"conversion.lock_at": {"$lt": now - LOCK_TTL}}]},
        {"$set": {"conversion.lock_at": now, "conversion.started_by": conversion.get("started_by") or user_id_of(user),
                  "conversion.started_at": conversion.get("started_at") or now}},
        return_document=ReturnDocument.AFTER,
    )
    if not locked:
        raise HTTPException(409, "A conversion is already running for this candidate. Wait a moment and refresh.")
    steps = dict((locked.get("conversion") or {}).get("steps") or {})
    user_id = (locked.get("conversion") or {}).get("user_id")
    activation = (locked.get("conversion") or {}).get("activation")
    # Once the login exists, its employee ID is authoritative: a retry must never
    # write salary or timeline data under a different (possibly existing) ID.
    employee_id = (locked.get("conversion") or {}).get("employee_id") if user_id else None
    employee_id = employee_id or payload.employee_id.strip()
    stopped_at = None
    try:
        for step in STEPS:
            if (steps.get(step) or {}).get("status") in {"done", "skipped"}:
                continue
            try:
                if step == "user":
                    if user_id and users_collection.find_one({"_id": ObjectId(user_id)}, {"_id": 1}):
                        _set_step(app["_id"], step, "done")
                        continue
                    user_id, activation = _step_user(app, candidate, payload)
                    employee_id = payload.employee_id.strip()
                    applications_collection.update_one({"_id": app["_id"]}, {"$set": {
                        "conversion.user_id": user_id, "conversion.employee_id": employee_id, "conversion.activation": activation,
                        "conversion.work_email": str(payload.work_email).strip().lower(), "conversion.role": payload.role,
                    }})
                    _set_step(app["_id"], step, "done", delivery=activation.get("delivery"))
                elif step == "employee_details":
                    _step_employee_details(user_id, offer, preboarding, payload, authorization)
                    _set_step(app["_id"], step, "done")
                elif step == "approvers":
                    assigned = _step_approvers(user_id, payload)
                    _set_step(app["_id"], step, "done", assigned=sorted(assigned))
                elif step == "salary":
                    if not payload.create_salary_profile:
                        _set_step(app["_id"], step, "skipped", note="Set up salary manually in Payroll.")
                        continue
                    result = _step_salary(offer, preboarding, payload, authorization, employee_id)
                    _set_step(app["_id"], step, "done", **result)
                elif step == "documents":
                    linked = candidate_files_collection.update_many(
                        {"candidate_id": app["candidate_id"]}, {"$set": {"employee_user_id": user_id}},
                    ).modified_count
                    from app.employee_documents import import_preboarding_documents
                    imported = import_preboarding_documents(user_id)
                    _set_step(app["_id"], step, "done", linked=linked, imported=imported)
                elif step == "finalize":
                    _finalize(app, job, candidate, offer, user, user_id, payload, employee_id)
                    _set_step(app["_id"], step, "done")
            except Exception as error:  # noqa: BLE001 - recorded per step and surfaced to HR
                message = _http_error_text(error)
                if not isinstance(error, HTTPException):
                    logger.exception("Conversion step %s failed for application %s", step, app["_id"])
                _set_step(app["_id"], step, "failed", error=message)
                if step == "user":
                    # Nothing was created; report the reason (e.g. duplicate employee ID) directly.
                    raise HTTPException(error.status_code if isinstance(error, HTTPException) and error.status_code < 500 else 422, message) from error
                if step in CRITICAL_STEPS:
                    stopped_at = step
                    break
    finally:
        applications_collection.update_one({"_id": app["_id"]}, {"$set": {"conversion.lock_at": None}})

    if payload.allow_unverified_documents and (not preboarding or preboarding.get("status") != "verified"):
        _timeline(app["_id"], user_id_of(user), "Converted before all joining documents were verified", reason=clean_text(payload.override_remark, 500))
    context = conversion_context(application_id, user)
    context["stopped_at"] = stopped_at
    context["activation"] = serialize((applications_collection.find_one({"_id": app["_id"]}, {"conversion.activation": 1}) or {}).get("conversion", {}).get("activation"))
    return context


def _finalize(app: dict, job: dict, candidate: dict, offer: dict, user: dict, user_id: str, payload: ConvertPayload, employee_id: str) -> None:
    from app.recruitment.applications import _sync_job_filled

    now = utc_now()
    fresh = applications_collection.find_one({"_id": app["_id"]}) or app
    _move_stage(fresh, user_id_of(user), "joined", "Converted to employee")
    applications_collection.update_one({"_id": app["_id"]}, {"$set": {"conversion.completed_at": now, "conversion.completed_by": user_id_of(user)}})
    candidates_collection.update_one({"_id": app["candidate_id"]}, {"$set": {"employee_user_id": user_id, "updated_at": now}})
    _timeline(app["_id"], user_id_of(user), f"Converted to employee {employee_id} — welcome aboard!")
    _sync_job_filled(job)
    joining = (payload.date_of_joining or date.fromisoformat(offer["joining_date"])).strftime("%d %b %Y")
    _notify([payload.reporting_manager_id, job.get("hod_id")], f"New joiner: {candidate.get('name')}",
            f"{candidate.get('name')} joins as {offer.get('designation_name')} on {joining} (Employee ID {employee_id}).",
            f"recruitment:conversion:{app['_id']}:joined", action_url="/team-members")
