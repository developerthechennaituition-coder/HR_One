from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from app.attendance import employee_joining_date
from app.db.mongodb import db
from app.session import authenticate_token


router = APIRouter(
    prefix="/api/reporting-manager",
    tags=["Reporting Manager"],
)


users_collection = db["users"]
employee_details_collection = db["employee_details"]
attendance_collection = db["attendance"]
leave_requests_collection = db["leave_requests"]
leave_types_collection = db["leave_types"]


# ============================================================
# MODELS
# ============================================================

class ReportingManagerPayload(BaseModel):
    reporting_manager_id: str | None = None
    # Optional so existing clients that send only the Reporting Manager keep
    # working; fields left out of the request are not changed.
    hod_id: str | None = None
    hr_admin_id: str | None = None


# Leave-approval assignments: field on the user -> (required stored role, label).
# HOD keeps the stored role identifier "HR Manager".
APPROVER_ASSIGNMENTS = {
    "hod_id": ("hr manager", "HOD"),
    "hr_admin_id": ("hr admin", "HR Admin"),
}


# ============================================================
# AUTHENTICATION
# ============================================================

def _current_user(authorization: str | None) -> dict[str, Any]:
    if not authorization:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
        )

    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Authentication required")

    user = authenticate_token(token.strip())

    if not user:
        raise HTTPException(
            status_code=401,
            detail="User not found or inactive",
        )

    return user


def _require_hr_admin(user: dict[str, Any]) -> None:
    role = str(user.get("role", "")).strip().lower()

    if role != "hr admin":
        raise HTTPException(
            status_code=403,
            detail="Only HR Admin can manage Reporting Manager assignments",
        )




def _stored_reporting_manager_id(user: dict[str, Any] | None) -> str:
    if not user:
        return ""
    manager_id = str(user.get("reporting_manager_id") or "")
    if manager_id:
        return manager_id
    details = employee_details_collection.find_one({"user_id": str(user.get("_id") or "")}, {"reporting_manager_id": 1}) or {}
    return str(details.get("reporting_manager_id") or "")

def _is_reporting_manager(user_id: str) -> bool:
    """
    A user is considered a Reporting Manager when at least one
    active user has this user's ID as reporting_manager_id.
    """

    if not ObjectId.is_valid(user_id):
        return False

    manager = users_collection.find_one(
        {
            "reporting_manager_id": user_id,
            "is_active": True,
        },
        {
            "_id": 1,
        },
    )

    if manager is not None:
        return True
    return employee_details_collection.find_one(
        {"reporting_manager_id": user_id},
        {"_id": 1},
    ) is not None


def _has_line_manager_team(user_id: str) -> bool:
    """True when an active employee's Reporting Manager reports to this user."""
    if not ObjectId.is_valid(user_id):
        return False
    direct_ids = {str(item["_id"]) for item in users_collection.find(
        {"reporting_manager_id": user_id, "is_active": True}, {"_id": 1}
    )}
    for detail in employee_details_collection.find({"reporting_manager_id": user_id}, {"user_id": 1}):
        value = str(detail.get("user_id") or "")
        if ObjectId.is_valid(value) and users_collection.find_one(
            {"_id": ObjectId(value), "is_active": True}, {"_id": 1}
        ):
            direct_ids.add(value)
    if not direct_ids:
        return False
    if users_collection.find_one(
        {"reporting_manager_id": {"$in": list(direct_ids)}, "is_active": True}, {"_id": 1}
    ):
        return True
    return employee_details_collection.find_one(
        {"reporting_manager_id": {"$in": list(direct_ids)}}, {"_id": 1}
    ) is not None


def _require_reporting_manager(user: dict[str, Any]) -> None:
    user_id = str(user["_id"])
    if not (_is_reporting_manager(user_id) or _has_line_manager_team(user_id)):
        raise HTTPException(
            status_code=403,
            detail="Only an assigned Reporting Manager or Line Manager can access Team Members",
        )


def _team_member_for_manager(manager: dict[str, Any], member_id: str) -> dict[str, Any] | None:
    """Return a descendant only when the reporting chain leads back to this manager."""
    if not ObjectId.is_valid(member_id):
        return None
    manager_id = str(manager["_id"])
    member = users_collection.find_one({"_id": ObjectId(member_id), "is_active": True})
    if not member or member_id == manager_id:
        return None
    seen = {member_id}
    current_id = _stored_reporting_manager_id(member)
    depth = 0
    while ObjectId.is_valid(current_id) and current_id not in seen and depth < 100:
        if current_id == manager_id:
            member["_team_view_level"] = depth
            return member
        seen.add(current_id)
        parent = users_collection.find_one({"_id": ObjectId(current_id), "is_active": True})
        if not parent:
            break
        current_id = _stored_reporting_manager_id(parent)
        depth += 1
    return None


# ============================================================
# SERIALIZERS
# ============================================================

def _serialize_manager(
    user: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": str(user["_id"]),
        "employee_id": user.get("employee_id"),
        "name": user.get("name"),
        "work_email": user.get("work_email"),
        "country_code": user.get("country_code"),
        "mobile": user.get("mobile"),
        "role": user.get("role"),
        "is_active": bool(user.get("is_active")),
    }


def _serialize_team_member(
    user: dict[str, Any],
    details: dict[str, Any] | None = None,
    reporting_manager: dict[str, Any] | None = None,
) -> dict[str, Any]:

    details = details or {}

    return {
        "id": str(user["_id"]),

        "employee_id": (
            user.get("employee_id")
            or details.get("employee_id")
        ),

        "name": (
            user.get("name")
            or details.get("employee_name")
            or ""
        ),

        "work_email": (
            user.get("work_email")
            or details.get("email")
            or ""
        ),

        "mobile": (
            user.get("mobile")
            or details.get("phone")
            or ""
        ),

        "role": user.get("role"),

        "is_active": bool(
            user.get("is_active")
        ),

        # Employee details
        "date_of_birth": details.get("date_of_birth"),
        "blood_group": details.get("blood_group"),
        "date_of_joining": details.get("date_of_joining"),
        # Same precedence as the attendance module: user record, then employee details.
        "joining_date": employee_joining_date({
            "date_of_joining": (
                user.get("date_of_joining")
                if user.get("date_of_joining") is not None
                else details.get("date_of_joining")
            ),
        }),
        "work_field": details.get("work_field"),
        "nationality": details.get("nationality"),
        "religion": details.get("religion"),
        "address": details.get("address"),
        "gender": details.get("gender"),
        "marital_status": details.get("marital_status"),
        "city": details.get("city"),
        "district": details.get("district"),
        "state": details.get("state"),
        "country": details.get("country") or "",
        "mobile_country": user.get("country") or user.get("country_iso"),
        "country_iso": user.get("country_iso"),
        "country_code": user.get("country_code"),

        "department": (
            details.get("department")
            or user.get("department")
        ),

        "designation": (
            details.get("designation")
            or user.get("designation")
        ),

        "status": (
            details.get("status")
            or ("Active" if user.get("is_active") else "Inactive")
        ),

        "reporting_manager_id": _stored_reporting_manager_id(user),
        "reporting_manager": (
            _serialize_manager(reporting_manager)
            if reporting_manager
            else None
        ),
        "working_category": details.get("working_category"),
        "working_type": details.get("working_type"),
        "scheduled_work_start_time": details.get("scheduled_work_start_time"),
        "scheduled_work_end_time": details.get("scheduled_work_end_time"),
        "scheduled_work_duration": details.get("scheduled_work_duration"),
        "working_schedule_starting_date": details.get("working_schedule_starting_date"),
        "working_days": details.get("working_days") or details.get("working_days_per_week") or details.get("weekly_working_days"),
        "break_details": details.get("break_details") or details.get("breaks") or [],
        "break_start_time": details.get("break_start_time"),
        "break_end_time": details.get("break_end_time"),
    }


def _serialize_attendance(record: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}

    for key, value in record.items():

        if key == "_id":
            result["id"] = str(value)

        elif isinstance(value, datetime) and value.tzinfo is None:
            result[key] = value.replace(tzinfo=timezone.utc).isoformat()

        elif isinstance(value, ObjectId):
            result[key] = str(value)

        else:
            result[key] = value

    return result


# ============================================================
# REPORTING MANAGER STATUS
# ============================================================

@router.get("/me")
def reporting_manager_status(
    authorization: str | None = Header(default=None),
):
    """
    Returns whether the currently logged-in user is a
    Reporting Manager.

    This endpoint is used by Header.jsx to decide whether
    Team Members should be displayed.
    """

    user = _current_user(authorization)

    user_id = str(user["_id"])

    is_reporting_manager = _is_reporting_manager(user_id)
    is_line_manager = _has_line_manager_team(user_id)

    return {
        "is_reporting_manager": is_reporting_manager or is_line_manager,
        "is_line_manager": is_line_manager,
        "user_id": user_id,
        "team_member_count": users_collection.count_documents(
            {"reporting_manager_id": user_id, "is_active": True}
        ),
        "line_team_member_count": (
            users_collection.count_documents({
                "reporting_manager_id": {"$in": [
                    str(item["_id"]) for item in users_collection.find(
                        {"reporting_manager_id": user_id, "is_active": True}, {"_id": 1}
                    )
                ]},
                "is_active": True,
            }) if is_line_manager else 0
        ),
    }


# ============================================================
# REPORTING MANAGER OPTIONS
# ============================================================

@router.get("/options")
def reporting_manager_options(
    authorization: str | None = Header(default=None),
):
    user = _current_user(authorization)

    _require_hr_admin(user)

    records = users_collection.find(
        {
            "is_active": True,
        }
    ).sort(
        "name",
        1,
    )

    return [
        _serialize_manager(record)
        for record in records
    ]


# ============================================================
# GET REPORTING MANAGER OF AN EMPLOYEE
# ============================================================

@router.get("/{user_id}")
def get_reporting_manager(
    user_id: str,
    authorization: str | None = Header(default=None),
):
    viewer = _current_user(authorization)

    target_id = (
        ObjectId(user_id)
        if ObjectId.is_valid(user_id)
        else None
    )

    if not target_id:
        raise HTTPException(
            status_code=400,
            detail="Invalid employee user ID",
        )

    if str(viewer["_id"]) != user_id:
        _require_hr_admin(viewer)

    target = users_collection.find_one(
        {
            "_id": target_id,
        }
    )

    if not target:
        raise HTTPException(
            status_code=404,
            detail="Employee not found",
        )

    manager_id = target.get(
        "reporting_manager_id"
    )

    if not manager_id:

        details = employee_details_collection.find_one(
            {
                "user_id": user_id,
            },
            {
                "reporting_manager_id": 1,
            },
        )

        manager_id = (
            details.get("reporting_manager_id")
            if details
            else None
        )

    manager = None

    if (
        manager_id
        and ObjectId.is_valid(str(manager_id))
    ):
        manager = users_collection.find_one(
            {
                "_id": ObjectId(str(manager_id)),
                "is_active": True,
            }
        )

    line_manager = (
        users_collection.find_one(
            {"_id": ObjectId(_stored_reporting_manager_id(manager)), "is_active": True}
        )
        if manager and ObjectId.is_valid(_stored_reporting_manager_id(manager))
        else None
    )
    return {
        "user_id": user_id,
        "reporting_manager_id": (
            str(manager["_id"])
            if manager
            else None
        ),
        "reporting_manager": (
            _serialize_manager(manager)
            if manager
            else None
        ),
        "line_manager": _serialize_manager(line_manager) if line_manager else None,
        **_approver_assignments(target),
    }


def _approver_assignments(target: dict[str, Any]) -> dict[str, Any]:
    """Assigned HOD and HR Admin (id + summary) for an employee."""
    result: dict[str, Any] = {}
    for field in APPROVER_ASSIGNMENTS:
        assigned_id = str(target.get(field) or "")
        assigned = (
            users_collection.find_one({"_id": ObjectId(assigned_id)})
            if ObjectId.is_valid(assigned_id)
            else None
        )
        result[field] = str(assigned["_id"]) if assigned else None
        result[field.removesuffix("_id")] = _serialize_manager(assigned) if assigned else None
    return result


def _validate_approver_assignment(field: str, value: str | None, user_id: str) -> str | None:
    """An active account with the required role that is not the employee."""
    required_role, label = APPROVER_ASSIGNMENTS[field]
    value = value.strip() if value else None
    if not value:
        return None
    if not ObjectId.is_valid(value):
        raise HTTPException(status_code=400, detail=f"Invalid {label} ID")
    if value == user_id:
        raise HTTPException(status_code=400, detail=f"An employee cannot be their own {label}")
    account = users_collection.find_one({"_id": ObjectId(value), "is_active": True})
    if not account:
        raise HTTPException(status_code=404, detail=f"{label} not found or inactive")
    if str(account.get("role", "")).strip().lower() != required_role:
        raise HTTPException(status_code=400, detail=f"The selected account does not have the {label} role")
    return value


# ============================================================
# SET REPORTING MANAGER
# ============================================================

@router.put("/{user_id}")
def set_reporting_manager(
    user_id: str,
    payload: ReportingManagerPayload,
    authorization: str | None = Header(default=None),
):
    actor = _current_user(authorization)

    _require_hr_admin(actor)

    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid employee user ID",
        )

    target = users_collection.find_one(
        {
            "_id": ObjectId(user_id),
            "is_active": True,
        }
    )

    if not target:
        raise HTTPException(
            status_code=404,
            detail="Active employee not found",
        )

    manager_id = (
        payload.reporting_manager_id.strip()
        if payload.reporting_manager_id
        else None
    )

    if manager_id:

        if not ObjectId.is_valid(manager_id):
            raise HTTPException(
                status_code=400,
                detail="Invalid reporting manager ID",
            )

        if manager_id == user_id:
            raise HTTPException(
                status_code=400,
                detail=(
                    "An employee cannot be their own "
                    "reporting manager"
                ),
            )

        manager = users_collection.find_one(
            {
                "_id": ObjectId(manager_id),
                "is_active": True,
            }
        )

        if not manager:
            raise HTTPException(
                status_code=404,
                detail=(
                    "Reporting manager not found or inactive"
                ),
            )

        # Prevent circular reporting hierarchy.
        visited = {user_id}

        current_id = manager_id

        while current_id:

            if current_id in visited:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Reporting Manager assignment would "
                        "create a circular reporting hierarchy"
                    ),
                )

            visited.add(current_id)

            current = users_collection.find_one(
                {
                    "_id": ObjectId(current_id),
                },
                {
                    "reporting_manager_id": 1,
                },
            )

            next_id = (
                current.get("reporting_manager_id")
                if current
                else None
            )

            current_id = (
                str(next_id)
                if next_id
                else ""
            )

    # HOD / HR Admin approvers: validate only the fields the client sent.
    approver_updates = {
        field: _validate_approver_assignment(field, getattr(payload, field), user_id)
        for field in APPROVER_ASSIGNMENTS
        if field in payload.model_fields_set
    }
    previous_manager_id = str(target.get("reporting_manager_id") or "")

    now = datetime.now(timezone.utc)

    if approver_updates:
        users_collection.update_one(
            {"_id": ObjectId(user_id)},
            {
                "$set": {
                    **{field: value for field, value in approver_updates.items() if value},
                    "updated_at": now,
                },
                **(
                    {"$unset": {field: "" for field, value in approver_updates.items() if not value}}
                    if any(not value for value in approver_updates.values())
                    else {}
                ),
            },
        )

    # An empty request keeps the original meaning (clear the Reporting Manager);
    # otherwise the Reporting Manager changes only when it is sent.
    update_manager = (
        "reporting_manager_id" in payload.model_fields_set
        or not payload.model_fields_set
    )

    if not update_manager:
        manager_id = previous_manager_id or None

    elif manager_id:

        users_collection.update_one(
            {
                "_id": ObjectId(user_id),
            },
            {
                "$set": {
                    "reporting_manager_id": manager_id,
                    "updated_at": now,
                }
            },
        )

        employee_details_collection.update_one(
            {
                "user_id": user_id,
            },
            {
                "$set": {
                    "reporting_manager_id": manager_id,
                    "updated_at": now,
                }
            },
            upsert=True,
        )

    else:

        users_collection.update_one(
            {
                "_id": ObjectId(user_id),
            },
            {
                "$unset": {
                    "reporting_manager_id": "",
                },
                "$set": {
                    "updated_at": now,
                },
            },
        )

        employee_details_collection.update_one(
            {
                "user_id": user_id,
            },
            {
                "$unset": {
                    "reporting_manager_id": "",
                },
                "$set": {
                    "updated_at": now,
                },
            },
        )

    # Pending leave of this employee and of the old/new manager (whose own
    # Reporting Manager status may have changed) is routed again.
    from app.leave import reroute_pending_leave_requests

    reroute_pending_leave_requests({user_id, previous_manager_id, manager_id or ""})

    manager = None

    if manager_id:

        manager = users_collection.find_one(
            {
                "_id": ObjectId(manager_id),
                "is_active": True,
            }
        )

    return {
        **_approver_assignments(users_collection.find_one({"_id": ObjectId(user_id)}) or {}),
        "user_id": user_id,
        "reporting_manager_id": (
            str(manager["_id"])
            if manager
            else None
        ),
        "reporting_manager": (
            _serialize_manager(manager)
            if manager
            else None
        ),
    }


# ============================================================
# TEAM MEMBERS
# ============================================================

@router.get("/team-members/list")
def get_team_members(
    manager_id: str | None = None,
    view_as: str = "reporting_manager",
    authorization: str | None = Header(default=None),
):
    """Return direct reports or employees whose Reporting Manager reports to this Line Manager."""
    viewer = _current_user(authorization)
    _require_reporting_manager(viewer)
    viewer_id = str(viewer["_id"])
    if view_as not in {"reporting_manager", "line_manager"}:
        raise HTTPException(status_code=400, detail="Invalid team view.")

    selected_id = str(manager_id or viewer_id)
    if selected_id != viewer_id:
        selected_manager = _team_member_for_manager(viewer, selected_id)
        if not selected_manager:
            raise HTTPException(status_code=403, detail="You can only view teams within your reporting hierarchy.")
        query = {"reporting_manager_id": selected_id, "is_active": True}
        manager_for_response = selected_manager
    elif view_as == "reporting_manager":
        query = {"reporting_manager_id": viewer_id, "is_active": True}
        manager_for_response = viewer
    else:
        direct_ids = {str(item["_id"]) for item in users_collection.find(
            {"reporting_manager_id": viewer_id, "is_active": True}, {"_id": 1}
        )}
        for detail in employee_details_collection.find({"reporting_manager_id": viewer_id}, {"user_id": 1}):
            value = str(detail.get("user_id") or "")
            if ObjectId.is_valid(value) and users_collection.find_one(
                {"_id": ObjectId(value), "is_active": True}, {"_id": 1}
            ):
                direct_ids.add(value)
        direct_ids = list(direct_ids)
        query = {"reporting_manager_id": {"$in": direct_ids}, "is_active": True} if direct_ids else {"_id": {"$exists": False}}
        manager_for_response = viewer

    users_by_id = {str(item["_id"]): item for item in users_collection.find(query)}
    if selected_id != viewer_id or view_as == "reporting_manager":
        legacy_manager_ids = [selected_id]
    else:
        legacy_manager_ids = direct_ids if view_as == "line_manager" else [selected_id]
    if legacy_manager_ids:
        for detail in employee_details_collection.find({"reporting_manager_id": {"$in": legacy_manager_ids}}, {"user_id": 1, "reporting_manager_id": 1}):
            employee_id = str(detail.get("user_id") or "")
            if not ObjectId.is_valid(employee_id) or employee_id in users_by_id:
                continue
            account = users_collection.find_one({"_id": ObjectId(employee_id), "is_active": True})
            if account:
                users_by_id[employee_id] = account

    result = []
    for user in users_by_id.values():
        user_id = str(user["_id"])
        details = employee_details_collection.find_one({"user_id": user_id})
        actual_rm_id = _stored_reporting_manager_id(user)
        actual_rm = users_collection.find_one(
            {"_id": ObjectId(actual_rm_id), "is_active": True}
        ) if ObjectId.is_valid(actual_rm_id) else None
        item = _serialize_team_member(user, details, actual_rm)
        item["has_team_members"] = (
            users_collection.find_one({"reporting_manager_id": user_id, "is_active": True}, {"_id": 1}) is not None
            or employee_details_collection.find_one({"reporting_manager_id": user_id}, {"_id": 1}) is not None
        )
        item["team_view_level"] = "line_manager" if selected_id == viewer_id and view_as == "line_manager" else "reporting_manager"
        result.append(item)

    result.sort(key=lambda item: (
        str((item.get("reporting_manager") or {}).get("name") or "").casefold(),
        str((item.get("reporting_manager") or {}).get("employee_id") or "").casefold(),
        str(item.get("name") or "").casefold(),
    ))
    return {
        "reporting_manager": _serialize_manager(manager_for_response),
        "view_as": view_as if selected_id == viewer_id else "reporting_manager",
        "count": len(result),
        "team_members": result,
    }


@router.get("/team-members/{member_id}")
def get_team_member(
    member_id: str,
    authorization: str | None = Header(default=None),
):
    """
    Returns full read-only profile of a direct team member.
    """

    manager = _current_user(authorization)

    _require_reporting_manager(manager)

    if not ObjectId.is_valid(member_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid employee ID",
        )

    manager_id = str(manager["_id"])

    member = _team_member_for_manager(manager, member_id)

    if not member:
        raise HTTPException(
            status_code=404,
            detail=(
                "Employee is not a member of your team"
            ),
        )

    details = employee_details_collection.find_one(
        {
            "user_id": member_id,
        }
    )

    actual_manager_id = _stored_reporting_manager_id(member)
    actual_reporting_manager = users_collection.find_one(
        {"_id": ObjectId(actual_manager_id), "is_active": True}
    ) if ObjectId.is_valid(actual_manager_id) else None
    result = _serialize_team_member(member, details, actual_reporting_manager)
    result["team_view_level"] = member.get("_team_view_level", 0)
    reporting_manager = actual_reporting_manager
    line_manager = (
        users_collection.find_one({"_id": ObjectId(_stored_reporting_manager_id(reporting_manager)), "is_active": True})
        if reporting_manager and ObjectId.is_valid(_stored_reporting_manager_id(reporting_manager))
        else None
    )
    result["line_manager"] = _serialize_manager(line_manager) if line_manager else None
    for field in ("hod_id", "hr_admin_id"):
        assigned_id = str(member.get(field) or "")
        assigned = users_collection.find_one({"_id": ObjectId(assigned_id), "is_active": True}) if ObjectId.is_valid(assigned_id) else None
        result[field.removesuffix("_id")] = _serialize_manager(assigned) if assigned else None
    return result

# ============================================================
# TEAM MEMBER ATTENDANCE
# ============================================================

@router.get("/team-members/{member_id}/attendance")
def get_team_member_attendance(
    member_id: str,
    year: int | None = None,
    month: int | None = None,
    attendance_type: str | None = None,
    authorization: str | None = Header(default=None),
):
    """
    Returns attendance only for a direct team member.

    Read-only endpoint for Reporting Managers.
    """

    # --------------------------------------------------------
    # Authenticate current user
    # --------------------------------------------------------

    manager = _current_user(authorization)

    _require_reporting_manager(manager)

    # --------------------------------------------------------
    # Validate employee MongoDB ID
    # --------------------------------------------------------

    if not ObjectId.is_valid(member_id):
        raise HTTPException(
            status_code=400,
            detail="Invalid employee ID",
        )

    manager_id = str(manager["_id"])

    # --------------------------------------------------------
    # Verify that employee belongs to this manager
    # --------------------------------------------------------

    member = _team_member_for_manager(manager, member_id)

    if not member:
        raise HTTPException(
            status_code=404,
            detail="Employee is not a member of your team",
        )

    # --------------------------------------------------------
    # Base attendance query
    # --------------------------------------------------------

    query: dict[str, Any] = {
        "user_id": member_id,
    }

    # --------------------------------------------------------
    # IMPORTANT
    #
    # attendance_date is stored as STRING in the HRMS:
    #
    # "2026-10-01"
    #
    # Therefore DO NOT use Python datetime objects here.
    # --------------------------------------------------------

    if year is not None and month is not None:

        if month < 1 or month > 12:
            raise HTTPException(
                status_code=400,
                detail="Invalid month",
            )

        # Start of selected month
        start_date = (
            f"{year:04d}-{month:02d}-01"
        )

        # Calculate next month
        if month == 12:
            next_year = year + 1
            next_month = 1
        else:
            next_year = year
            next_month = month + 1

        # Start of next month
        end_date = (
            f"{next_year:04d}-{next_month:02d}-01"
        )

        # ----------------------------------------------------
        # String range query
        # ----------------------------------------------------

        query["attendance_date"] = {
            "$gte": start_date,
            "$lt": end_date,
        }

    # --------------------------------------------------------
    # Get attendance records
    # --------------------------------------------------------

    records = list(
        attendance_collection.find(
            query
        ).sort(
            "attendance_date",
            1,
        )
    )

    approved_leaves = []

    if year is not None and month is not None:
        leave_records = leave_requests_collection.find(
            {
                "user_id": member_id,
                "status": "approved",
                "from_date": {"$lt": end_date},
                "to_date": {"$gte": start_date},
            }
        ).sort("from_date", 1)

        for leave in leave_records:
            leave_type_id = leave.get("leave_type_id")
            leave_type_query = (
                {"_id": ObjectId(str(leave_type_id))}
                if ObjectId.is_valid(str(leave_type_id))
                else {"_id": leave_type_id}
            )
            leave_type = leave_types_collection.find_one(
                leave_type_query
            )
            serialized_leave = _serialize_attendance(leave)
            serialized_leave["leave_type_code"] = (
                leave_type.get("code") if leave_type else None
            )
            serialized_leave["leave_type_name"] = (
                leave_type.get("name") if leave_type else None
            )
            approved_leaves.append(serialized_leave)

    # Published holidays that apply to this member (religion + assigned calendar).
    holidays = []
    if year is not None and month is not None:
        from calendar import monthrange
        from datetime import date

        from app.leave import _holiday_names

        month_holidays = _holiday_names(member, date(year, month, 1), date(year, month, monthrange(year, month)[1]))
        holidays = [
            {"holiday_date": day.isoformat(), "holiday_name": name}
            for day, name in sorted(month_holidays.items())
        ]

    # Pending and approved permission requests shown on the calendar.
    permissions = []
    if year is not None and month is not None:
        permissions = [
            {
                "permission_date": item.get("permission_date"),
                "start_time": item.get("start_time"),
                "end_time": item.get("end_time"),
                "status": item.get("status"),
                "reason": item.get("reason"),
            }
            for item in db["permission_requests"].find(
                {
                    "user_id": member_id,
                    "status": {"$in": ["pending", "approved"]},
                    "permission_date": {"$gte": start_date, "$lt": end_date},
                }
            ).sort([("permission_date", 1), ("start_time", 1)])
        ]

    attendance_type=attendance_collection.distinct(
        "attendance_type",
        {"user_id": member_id},
    )

    # --------------------------------------------------------
    # Return response
    # --------------------------------------------------------

    # Enrich each saved attendance day with the same calculated punch-issue
    # information used by the daily attendance endpoint. This lets the team
    # calendar show issue indicators without exposing raw database fields.
    attendance_rows = []
    if records:
        from datetime import date as _date
        from app.attendance import _calculate_daily_attendance, company_now, record_effective_status
        from app.attendance_calculations import attendance_issue

        for attendance_record in records:
            row = _serialize_attendance(attendance_record)
            row["status"] = record_effective_status(attendance_record) or row.get("status")
            date_value = str(attendance_record.get("attendance_date") or "")[:10]
            try:
                selected_day = _date.fromisoformat(date_value)
                daily = _calculate_daily_attendance(member_id, selected_day, member)
                issue = attendance_issue(
                    daily.get("first_check_in") or attendance_record.get("check_in_time"),
                    daily.get("last_check_out") or attendance_record.get("check_out_time"),
                    daily.get("working_intervals") or [],
                    attendance_date=selected_day, now=company_now(),
                    scheduled_start=daily.get("scheduled_work_start_time"),
                    scheduled_end=daily.get("scheduled_work_end_time"),
                )
                row.update(issue)
            except (TypeError, ValueError):
                row.update({"has_attendance_issue": False, "attendance_issue_details": []})
            attendance_rows.append(row)

    # Keep Team Member Details aligned with the employee and HR calendars:
    # use the same per-date status mapping, half-day calculation, leave data,
    # and attendance-issue interpretation after the direct-report check above.
    if year is not None and month is not None:
        from app.attendance_requests import _build_calendar
        attendance_rows = _build_calendar(member, year, month)["days"]

    return {
        "employee": {
            "id": str(member["_id"]),
            "employee_id": member.get(
                "employee_id"
            ),
            "name": member.get(
                "name"
            ),
        },

        "count": len(records),

        "attendance": attendance_rows,
        "approved_leaves": approved_leaves,
        "holidays": holidays,
        "permissions": permissions,
        "attendance_type":attendance_type,
    }