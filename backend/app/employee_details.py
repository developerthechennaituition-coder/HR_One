from datetime import date, datetime, timezone
import re

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator, model_validator

from app.db.mongodb import db


router = APIRouter(
    prefix="/api/employee-details",
    tags=["Employee Master"],
)

users_collection = db["users"]
employee_details_collection = db["employee_details"]


# ============================================================
# SERIALIZATION HELPERS
# ============================================================

def serialize_date(value):
    if value is None:
        return None

    if isinstance(value, datetime):
        return value.date().isoformat()

    if isinstance(value, date):
        return value.isoformat()

    return str(value)


def serialize_datetime(value):
    if value is None:
        return None

    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()

    return str(value)


def serialize_user(user: dict) -> dict:
    """User Management data. Employee Master never edits these fields."""
    return {
        "id": str(user["_id"]),
        "employee_id": user.get("employee_id", ""),
        "name": user.get("name", ""),
        "work_email": user.get("work_email", ""),
        "country": user.get("country", ""),
        "country_iso": user.get("country_iso"),
        "country_code": user.get("country_code"),
        "mobile": user.get("mobile", ""),
        "role": user.get("role", ""),
        "is_active": bool(user.get("is_active", False)),
        "created_at": serialize_datetime(user.get("created_at")),
        "last_login": serialize_datetime(user.get("last_login")),
        "login_count": int(user.get("login_count", 0) or 0),
    }


def serialize_details(record: dict | None) -> dict:
    if not record:
        return {
            "date_of_birth": None,
            "blood_group": "",
            "date_of_joining": None,
            "work_stage": "Employee",
            "work_field": "",
            "nationality": "",
            "address": "",
            "gender": "",
            "marital_status": "",
            "religion": "",
            "department": "",
            "designation": "",
            "city": "",
            "district": "",
            "state": "",
            "country": "",
            "working_type": "",
            "working_category": "Work From Office",
            "scheduled_work_start_time": "",
            "scheduled_work_end_time": "",
            "scheduled_work_duration": 0,
            "half_day_working_duration": 0,
            "schedule_effective_from": "",
            "working_schedule_starting_date": "",
            "working_schedule_history": [],
        }

    return {
        "date_of_birth": serialize_date(record.get("date_of_birth")),
        "blood_group": record.get("blood_group") or "",
        "date_of_joining": serialize_date(record.get("date_of_joining")),
        "work_stage": record.get("work_stage") if record.get("work_stage") in {"Probation", "Employee", "Internship"} else "Employee",
        "work_field": record.get("work_field") or "",
        "nationality": record.get("nationality") or "",
        "address": record.get("address") or "",
        "gender": record.get("gender") or "",
        "marital_status": record.get("marital_status") or "",
        "religion": record.get("religion") or "",
        "department": record.get("department") or "",
        "designation": record.get("designation") or "",
        "city": record.get("city") or "",
        "district": record.get("district") or "",
        "state": record.get("state") or "",
        "country": record.get("country") or "",
        "working_type": record.get("working_type") or "",
        "working_category": record.get("working_category") if record.get("working_category") in {"Work From Office", "Work From Home", "Hybrid"} else "Work From Home",
        "scheduled_work_start_time": record.get("scheduled_work_start_time") or "",
        "scheduled_work_end_time": record.get("scheduled_work_end_time") or "",
        "scheduled_work_duration": int(record.get("scheduled_work_duration") or 0),
        "half_day_working_duration": int(record.get("half_day_working_duration") or 0),
        "schedule_effective_from": serialize_date(record.get("schedule_effective_from")) or "",
        "working_schedule_starting_date": serialize_date(record.get("schedule_effective_from")) or "",
        "working_schedule_history": record.get("working_schedule_history") or [],
    }


def serialize_record(user: dict) -> dict:
    user_id = str(user["_id"])
    details = employee_details_collection.find_one({"user_id": user_id})
    details_payload = serialize_details(details)
    # Preserve WFH eligibility for legacy accounts that already have WFH
    # configuration but predate the working_category field.
    if not details or not details.get("working_category"):
        details_payload["working_category"] = (
            "Work From Home"
            if user.get("is_wfh_enabled") is True or user.get("wfh_permitted_from")
            else "Work From Office"
        )

    return {
        "user": serialize_user(user),
        "details": details_payload,
    }


MASTER_SELF_SERVICE_FIELDS = {
    "gender", "marital_status", "religion", "city", "district", "state", "country",
    "date_of_birth", "blood_group", "nationality", "address",
}

def _master_field_is_missing(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())

def _missing_master_fields(record: dict | None) -> list[str]:
    record = record or {}
    return sorted(field for field in MASTER_SELF_SERVICE_FIELDS if _master_field_is_missing(record.get(field)))


# ============================================================
# AUTHENTICATION / PERMISSION
# ============================================================

def get_authenticated_user(
    authorization: str | None = None,
    x_user_id: str | None = None,
) -> dict:
    """Resolve the user only from a valid shared bearer session.

    x_user_id remains in the function signature for route compatibility but is
    deliberately never treated as authentication.
    """
    from app.session import authenticate_token

    token = None
    if isinstance(authorization, str):
        scheme, separator, value = authorization.strip().partition(" ")
        if separator and scheme.casefold() == "bearer":
            token = value.strip()

    user = authenticate_token(token)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    return user


def is_hr_admin(user: dict) -> bool:
    return (
        str(user.get("role", ""))
        .strip()
        .lower()
        == "hr admin"
    )


# ============================================================
# USER LOOKUP
# ============================================================

def get_user_by_id(user_id: str) -> dict:
    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid user ID",
        )

    user = users_collection.find_one({"_id": ObjectId(user_id)})

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    return user


# ============================================================
# REQUEST MODEL
# ============================================================

class EmployeeExtraDetailsPayload(BaseModel):
    date_of_birth: date | None = None
    blood_group: str = ""
    date_of_joining: date | None = None
    working_type: str = ""
    working_category: str | None = None
    scheduled_work_start_time: str = ""
    scheduled_work_end_time: str = ""
    working_schedule_starting_date: date | None = None
    working_details_update: bool | None = None
    work_stage: str = "Employee"
    work_field: str = ""
    nationality: str = ""
    address: str = ""
    gender: str = ""
    marital_status: str = ""
    religion: str = ""
    department: str = ""
    designation: str = ""
    city: str = ""
    district: str | None = Field(default=None, max_length=120)
    state: str = ""
    country: str = ""

    @model_validator(mode="after")
    def validate_work_schedule(self):
        self.working_type = (self.working_type or "").strip()
        if self.district is not None:
            self.district = self.district.strip()
        if self.working_category is not None:
            self.working_category = self.working_category.strip()
            if self.working_category not in {"Work From Office", "Work From Home", "Hybrid"}:
                raise ValueError("Working Category must be Work From Office, Work From Home, or Hybrid.")
        if self.working_type and self.working_type not in {"Full Time", "Part Time"}:
            raise ValueError("Working Type must be Full Time or Part Time.")
        start = (self.scheduled_work_start_time or "").strip()
        end = (self.scheduled_work_end_time or "").strip()
        if bool(start) != bool(end):
            raise ValueError("Scheduled Work Start Time and End Time must both be provided.")
        if self.working_type and not (start and end):
            raise ValueError("Scheduled Work Start Time and End Time are required when Working Type is selected.")
        if (start or end) and not self.working_type:
            raise ValueError("Select a Working Type before entering scheduled work times.")
        if start and end:
            from app.working_details import clock_minutes, schedule_duration
            if clock_minutes(start) is None or clock_minutes(end) is None:
                raise ValueError("Scheduled work times must use HH:MM format.")
            if schedule_duration(start, end) <= 0:
                raise ValueError("Scheduled Work End Time must differ from Start Time.")
        self.scheduled_work_start_time = start
        self.scheduled_work_end_time = end
        return self

    @field_validator("work_stage")
    @classmethod
    def validate_work_stage(cls, value: str) -> str:
        value = (value or "Employee").strip().title()
        if value not in {"Probation", "Employee", "Internship"}:
            raise ValueError("Work Stage must be Probation, Employee, or Internship.")
        return value

    @field_validator("blood_group")
    @classmethod
    def validate_blood_group(cls, value: str) -> str:
        value = (value or "").strip()

        if not value:
            return ""

        # Frontend stores the exact required format: A+ve, AB-ve, etc.
        if not re.fullmatch(r"(?:A|B|AB|O)[+-]ve", value):
            raise ValueError(
                "Blood group must be A+ve, A-ve, B+ve, B-ve, AB+ve, AB-ve, O+ve or O-ve."
            )

        return value

    @field_validator(
        "work_field",
        "nationality",
        "address",
        "gender",
        "marital_status",
        "religion",
        "department",
        "designation",
        "city",
        "state",
        "country",
    )
    @classmethod
    def clean_text(cls, value: str) -> str:
        return (value or "").strip()


class EmployeeSelfMasterPayload(BaseModel):
    date_of_birth: date | None = None
    blood_group: str | None = None
    gender: str | None = None
    marital_status: str | None = None
    religion: str | None = None
    city: str | None = None
    district: str | None = Field(default=None, max_length=120)
    state: str | None = None
    country: str | None = None
    nationality: str | None = None
    address: str | None = None

    @field_validator("blood_group")
    @classmethod
    def validate_self_blood_group(cls, value):
        value = (value or "").strip()
        if value and not re.fullmatch(r"(?:A|B|AB|O)[+-]ve", value):
            raise ValueError("Select a valid blood group (A+ve, A-ve, B+ve, B-ve, AB+ve, AB-ve, O+ve).")
        return value

    @field_validator("gender")
    @classmethod
    def validate_gender(cls, value):
        value = (value or "").strip()
        if value and value not in {"Female", "Male", "Other", "Prefer not to say"}:
            raise ValueError("Select a valid gender.")
        return value

    @field_validator("marital_status")
    @classmethod
    def validate_marital_status(cls, value):
        value = (value or "").strip()
        if value and value not in {"Single", "Married", "Divorced", "Widowed", "Prefer not to say"}:
            raise ValueError("Select a valid marital status.")
        return value

    @field_validator("religion", "city", "district", "state", "country", "nationality", "address")
    @classmethod
    def clean_self_text(cls, value):
        return (value or "").strip()


# ============================================================
# INDEX
# ============================================================

@router.on_event("startup")
def create_employee_details_indexes():
    employee_details_collection.create_index(
        [("user_id", 1)],
        unique=True,
    )


# ============================================================
# EMPLOYEE MASTER LIST
# ============================================================

@router.get("")
def list_employee_details(
    search: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    role: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    """Return every User Management user for Employee Master."""

    get_authenticated_user(authorization, x_user_id)

    query: dict = {}

    if search and search.strip():
        regex = {
            "$regex": search.strip(),
            "$options": "i",
        }

        query["$or"] = [
            {"name": regex},
            {"work_email": regex},
            {"employee_id": regex},
            {"mobile": regex},
        ]

    if status_filter:
        normalized = status_filter.strip().lower()

        if normalized not in {"all", "active", "inactive"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Status must be active, inactive, or all",
            )

        if normalized != "all":
            query["is_active"] = normalized == "active"

    if role and role.strip() and role.strip().lower() != "all":
        query["role"] = role.strip()

    users = users_collection.find(query).sort("created_at", -1)

    return [serialize_record(user) for user in users]


# ============================================================
# GET ONE EMPLOYEE
# ============================================================

@router.get("/{user_id}")
def get_employee_details(
    user_id: str,
    authorization: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    """Return User Management data + Employee Master extra data."""

    get_authenticated_user(authorization, x_user_id)

    user = get_user_by_id(user_id)
    return serialize_record(user)


@router.get("/me/master-completion")
def get_my_master_completion(
    authorization: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    current_user = get_authenticated_user(authorization, x_user_id)
    user_id = str(current_user["_id"])
    record = employee_details_collection.find_one({"user_id": user_id}) or {}
    missing = _missing_master_fields(record)
    return {"complete": not missing, "missing_fields": missing, "details": serialize_details(record)}


@router.post("/{user_id}/self-master")
def save_employee_self_master(
    user_id: str,
    payload: EmployeeSelfMasterPayload,
    authorization: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    """Employees may fill their own blank master fields once; populated fields are immutable to them."""
    current_user = get_authenticated_user(authorization, x_user_id)
    if str(current_user.get("_id")) != str(user_id):
        raise HTTPException(status_code=403, detail="You can only complete your own Employee Master information.")

    values = payload.model_dump(exclude_unset=True, mode="json")
    values = {key: value for key, value in values.items() if key in MASTER_SELF_SERVICE_FIELDS and not _master_field_is_missing(value)}
    if not values:
        raise HTTPException(status_code=422, detail="Enter at least one missing Employee Master information value before saving.")

    target = get_user_by_id(user_id)
    now = datetime.now(timezone.utc)
    employee_details_collection.update_one(
        {"user_id": user_id},
        {"$setOnInsert": {"user_id": user_id, "created_at": now}},
        upsert=True,
    )
    # Each field is conditionally written independently, so a concurrent HR Admin
    # update to one field does not prevent the employee from saving other blank fields.
    saved_any = False
    for field, value in values.items():
        result = employee_details_collection.update_one(
            {
                "user_id": user_id,
                "$or": [{field: {"$exists": False}}, {field: None}, {field: ""}, {field: {"$regex": r"^\s*$"}}],
            },
            {"$set": {field: value, "updated_at": now}},
        )
        saved_any = saved_any or result.modified_count > 0
    saved = employee_details_collection.find_one({"user_id": user_id}) or {}
    if not saved_any:
        raise HTTPException(status_code=409, detail="These Employee Master fields have already been registered. Refresh the page to view the saved information.")
    return {
        "message": "Your Employee Master information was saved successfully.",
        "details": serialize_details(saved),
        "complete": not _missing_master_fields(saved),
        "missing_fields": _missing_master_fields(saved),
    }


# ============================================================
# CREATE / UPDATE EXTRA DETAILS
# ============================================================

@router.put("/{user_id}")
def save_employee_details(
    user_id: str,
    payload: EmployeeExtraDetailsPayload,
    authorization: str | None = Header(default=None),
    x_user_id: str | None = Header(default=None),
):
    """Only HR Admin can create/update Employee Master extra details."""

    current_user = get_authenticated_user(
        authorization,
        x_user_id,
    )

    if not is_hr_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only HR Admin can create or edit Employee Master details.",
        )

    target_user = get_user_by_id(user_id)
    now = datetime.now(timezone.utc)

    values = payload.model_dump(mode="json")
    if values.get("district") is None:
        # Older clients do not send District; keep the stored value unchanged.
        values.pop("district", None)
    working_details_update = values.pop("working_details_update", None)
    values.pop("working_schedule_starting_date", None)
    from app.working_details import record_schedule_change
    existing_details = employee_details_collection.find_one({"user_id": str(target_user["_id"])}) or {}
    if values.get("working_category") is None:
        values["working_category"] = existing_details.get("working_category") or "Work From Home"
    from app.attendance import company_today

    has_working_schedule = bool(
        payload.working_type or payload.scheduled_work_start_time or payload.scheduled_work_end_time
    )
    schedule_effective_date = payload.working_schedule_starting_date
    if has_working_schedule and schedule_effective_date is None:
        # Backward compatibility for older API clients: retain the current
        # effective date when editing an existing schedule; otherwise use today.
        schedule_effective_date = (
            date.fromisoformat(str(existing_details.get("schedule_effective_from"))[:10])
            if existing_details.get("schedule_effective_from")
            else company_today()
        )
    old_schedule_values = (
        existing_details.get("working_type") or "",
        existing_details.get("scheduled_work_start_time") or "",
        existing_details.get("scheduled_work_end_time") or "",
    )
    new_schedule_values = (
        values.get("working_type") or "",
        values.get("scheduled_work_start_time") or "",
        values.get("scheduled_work_end_time") or "",
    )
    should_update_schedule = (
        working_details_update is True
        or (working_details_update is None and old_schedule_values != new_schedule_values)
    )
    payroll_schedule_notice = None
    if schedule_effective_date is not None and should_update_schedule:
        joining_date_value = (
            payload.date_of_joining
            or target_user.get("joining_date")
            or target_user.get("date_of_joining")
            or existing_details.get("date_of_joining")
            or existing_details.get("joining_date")
        )
        from app.working_details import _as_date
        joining_date = _as_date(joining_date_value)
        if joining_date and schedule_effective_date < joining_date:
            raise HTTPException(
                status_code=422,
                detail="Working Details Starting Date cannot be earlier than the Date of Joining.",
            )

        # A schedule effective-date change must not rewrite any month already
        # approved, processed, or paid in payroll. Check the full date span
        # whose effective schedule would change, including the selected month.
        employee_id = str(target_user.get("employee_id") or "").strip()
        if not employee_id:
            employee_master = db["employees"].find_one(
                {"user_id": str(target_user["_id"])}, {"employee_id": 1}
            ) or {}
            employee_id = str(employee_master.get("employee_id") or "").strip()
        old_effective_date = _as_date(existing_details.get("schedule_effective_from"))
        affected_start = min(old_effective_date, schedule_effective_date) if old_effective_date else schedule_effective_date
        # A schedule applies forward until the next effective-dated schedule.
        # Include that full interval so a change cannot alter an approved future
        # payroll month indirectly.
        later_schedule_dates = [
            parsed for item in (existing_details.get("working_schedule_history") or [])
            if isinstance(item, dict)
            for parsed in [_as_date(item.get("effective_from"))]
            if parsed and parsed > schedule_effective_date
        ]
        affected_end = min(later_schedule_dates) - __import__("datetime").timedelta(days=1) if later_schedule_dates else date.max
        if employee_id:
            locked_payrolls = db["monthly_payroll_records"].find({
                "employee_id": employee_id,
                "status": {"$regex": "^(approved|processed|paid)$", "$options": "i"},
            }, {"period": 1, "month": 1, "year": 1, "status": 1})
            for payroll_row in locked_payrolls:
                period = str(payroll_row.get("period") or "").strip()
                try:
                    period_year, period_month = (int(part) for part in period[:7].split("-"))
                    period_start = date(period_year, period_month, 1)
                    from calendar import monthrange
                    period_end = date(period_year, period_month, monthrange(period_year, period_month)[1])
                except (ValueError, TypeError):
                    continue
                if period_start <= affected_end and period_end >= affected_start:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Working Details cannot be changed because the affected date range includes {period_start.strftime('%B %Y')} payroll, which is {payroll_row.get('status')}.",
                    )

        try:
            schedule_fields = record_schedule_change(
                existing_details,
                values,
                schedule_effective_date,
                joining_date=(
                    joining_date_value
                ),
                force_effective_date=(
                    payload.working_schedule_starting_date is not None
                    and str(payload.working_schedule_starting_date)
                    != str(existing_details.get("schedule_effective_from") or "")[:10]
                ),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        values.update(schedule_fields)
    else:
        # Do not alter a previously configured schedule when this save did not
        # intentionally edit Working Details.
        for key in (
            "working_type", "scheduled_work_start_time", "scheduled_work_end_time",
            "scheduled_work_duration", "half_day_working_duration",
            "schedule_effective_from", "working_schedule_history",
        ):
            values.pop(key, None)
    values["updated_at"] = now

    employee_details_collection.update_one(
        {"user_id": str(target_user["_id"])},
        {
            "$set": values,
            "$setOnInsert": {
                "user_id": str(target_user["_id"]),
                "created_at": now,
            },
        },
        upsert=True,
    )

    saved = employee_details_collection.find_one(
        {"user_id": str(target_user["_id"])}
    )

    return {
        "message": "Employee details saved successfully.",
        "user": serialize_user(target_user),
        "details": serialize_details(saved),
        "schedule_effective_date_notice": payroll_schedule_notice,
    }
