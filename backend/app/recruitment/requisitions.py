"""Manpower requisitions (optional): a manager or HOD asks for headcount before a job opens.

Approval chain
* Raised by a manager (an employee with direct reports): HOD -> HR Admin.
* Raised by an HOD: HR Admin.
* Raised by HR Admin: approved on submission (HR can also open jobs directly).
An approved requisition becomes a job opening when HR converts it.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from pymongo import DESCENDING, ReturnDocument

from app.recruitment.common import (
    EMPLOYMENT_TYPES, HOD_ROLES, PRIORITIES, WORK_MODES, clean_text, current_user, departments_collection,
    designations_collection, is_hod, is_recruiter, jobs_collection, next_sequence, parse_oid, requisitions_collection,
    serialize, user_brief, user_id_of, users_by_role, users_collection, utc_now,
)
from app.recruitment.jobs import JobPayload, create_job

router = APIRouter()

REQUISITION_STATUSES = {
    "pending_hod": "Awaiting HOD approval",
    "pending_hr": "Awaiting HR approval",
    "approved": "Approved",
    "rejected": "Rejected",
    "cancelled": "Cancelled",
    "converted": "Job opened",
}
REASONS = {"new_position": "New position", "replacement": "Replacement"}


class RequisitionPayload(BaseModel):
    title: str = Field(min_length=2, max_length=150)
    department_id: str | None = None
    designation_id: str | None = None
    headcount: int = Field(default=1, ge=1, le=100)
    reason: Literal["new_position", "replacement"] = "new_position"
    replacing: str | None = Field(default=None, max_length=150)
    justification: str = Field(min_length=10, max_length=3000)
    budget_min: float | None = Field(default=None, ge=0)
    budget_max: float | None = Field(default=None, ge=0)
    experience_min: float | None = Field(default=None, ge=0, le=60)
    experience_max: float | None = Field(default=None, ge=0, le=60)
    skills: list[str] = Field(default_factory=list, max_length=50)
    location: str | None = Field(default=None, max_length=150)
    work_mode: Literal["Work From Office", "Work From Home", "Hybrid"] = "Work From Office"
    employment_type: Literal["Full Time", "Part Time", "Contract", "Internship"] = "Full Time"
    priority: Literal["Low", "Medium", "High", "Critical"] = "Medium"
    target_date: date | None = None
    hod_id: str | None = None

    @model_validator(mode="after")
    def _ranges(self):
        if self.budget_min is not None and self.budget_max is not None and self.budget_min > self.budget_max:
            raise ValueError("Minimum budget cannot be more than maximum budget.")
        if self.experience_min is not None and self.experience_max is not None and self.experience_min > self.experience_max:
            raise ValueError("Minimum experience cannot be more than maximum experience.")
        if self.reason == "replacement" and not (self.replacing or "").strip():
            raise ValueError("Name the employee being replaced.")
        return self


class DecisionPayload(BaseModel):
    decision: Literal["approve", "reject"]
    remark: str | None = Field(default=None, max_length=1000)


class CancelPayload(BaseModel):
    reason: str = Field(min_length=2, max_length=500)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def is_people_manager(user: dict) -> bool:
    from app.leave import _direct_report_ids

    try:
        return bool(_direct_report_ids(user_id_of(user)))
    except Exception:  # noqa: BLE001
        return bool(users_collection.find_one({"reporting_manager_id": user_id_of(user), "is_active": True}, {"_id": 1}))


def can_raise(user: dict) -> bool:
    return is_recruiter(user) or is_hod(user) or is_people_manager(user)


def _name(collection, record_id: str | None, field: str, label: str) -> str | None:
    if not record_id:
        return None
    record = collection.find_one({"_id": parse_oid(record_id, label)}, {field: 1})
    if not record:
        raise HTTPException(422, f"Selected {label.lower()} does not exist.")
    return record.get(field)


def _notify(user_ids: list[str | None], title: str, message: str, event_key: str) -> None:
    recipients = [value for value in dict.fromkeys(user_ids) if value]
    if not recipients:
        return
    try:
        from app.notifications import create_system_notification

        create_system_notification(title=title, message=message, validity=timedelta(days=14), event_key=event_key,
                                   user_ids=recipients, action_url="/recruitment/requisitions")
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).exception("Requisition notification failed: %s", title)


def _hr_admin_ids() -> list[str]:
    return [item["id"] for item in users_by_role({"hr admin"})]


def public_requisition(record: dict, user: dict, cache: dict | None = None) -> dict:
    data = serialize(record)
    data["status_label"] = REQUISITION_STATUSES.get(record.get("status"))
    data["reason_label"] = REASONS.get(record.get("reason"))
    data["requested_by_user"] = user_brief(record.get("requested_by"), cache)
    data["hod"] = user_brief(record.get("hod_id"), cache)
    data["approvals"] = [{**serialize(item), "by_user": user_brief(item.get("by"), cache)} for item in record.get("approvals", [])]
    me = user_id_of(user)
    data["can_decide"] = (
        (record.get("status") == "pending_hod" and record.get("hod_id") == me)
        or (record.get("status") == "pending_hr" and is_recruiter(user))
    )
    data["can_cancel"] = record.get("status") in {"pending_hod", "pending_hr", "approved"} and (record.get("requested_by") == me or is_recruiter(user))
    data["can_convert"] = record.get("status") == "approved" and is_recruiter(user)
    return data


def _get(requisition_id: str, user: dict) -> dict:
    record = requisitions_collection.find_one({"_id": parse_oid(requisition_id, "Requisition")})
    if not record:
        raise HTTPException(404, "Requisition not found")
    me = user_id_of(user)
    if not (is_recruiter(user) or record.get("requested_by") == me or record.get("hod_id") == me):
        raise HTTPException(404, "Requisition not found")
    return record


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------
@router.get("/requisitions/eligibility")
def requisition_eligibility(user: dict = Depends(current_user)):
    me = user_id_of(user)
    pending = 0
    if is_recruiter(user):
        pending = requisitions_collection.count_documents({"status": "pending_hr"})
    elif is_hod(user):
        pending = requisitions_collection.count_documents({"status": "pending_hod", "hod_id": me})
    return {
        "can_raise": can_raise(user),
        "can_approve": is_recruiter(user) or is_hod(user),
        "pending_approvals": pending,
        "has_requests": bool(requisitions_collection.find_one({"requested_by": me}, {"_id": 1})),
    }


@router.get("/requisitions/lookups")
def requisition_lookups(user: dict = Depends(current_user)):
    if not can_raise(user):
        raise HTTPException(403, "Only managers, HODs and HR can raise manpower requests.")
    return {
        "departments": [{"id": str(item["_id"]), "name": item.get("department_name")}
                        for item in departments_collection.find({"is_active": {"$ne": False}}, {"department_name": 1}).sort("department_name", 1)],
        "designations": [{"id": str(item["_id"]), "name": item.get("designation_name")}
                         for item in designations_collection.find({"is_active": {"$ne": False}}, {"designation_name": 1}).sort("designation_name", 1)],
        "hods": users_by_role(HOD_ROLES),
        "default_hod_id": user.get("hod_id") if not is_hod(user) else user_id_of(user),
        "work_modes": WORK_MODES, "employment_types": EMPLOYMENT_TYPES, "priorities": PRIORITIES,
        "reasons": [{"key": key, "label": label} for key, label in REASONS.items()],
        "statuses": [{"key": key, "label": label} for key, label in REQUISITION_STATUSES.items()],
        "is_hod": is_hod(user), "is_hr": is_recruiter(user),
    }


@router.post("/requisitions", status_code=201)
def create_requisition(payload: RequisitionPayload, user: dict = Depends(current_user)):
    if not can_raise(user):
        raise HTTPException(403, "Only managers, HODs and HR can raise manpower requests.")
    me = user_id_of(user)
    hod_id = payload.hod_id or (me if is_hod(user) else user.get("hod_id"))
    if not hod_id:
        raise HTTPException(422, "Select the HOD who should approve this request.")
    hod = users_collection.find_one({"_id": parse_oid(hod_id, "HOD"), "is_active": True}, {"role": 1, "name": 1}) if ObjectId.is_valid(str(hod_id)) else None
    if not hod or str(hod.get("role", "")).strip().casefold() not in HOD_ROLES:
        raise HTTPException(422, "The selected approver must be an active HOD.")
    now = utc_now()
    approvals = []
    if is_recruiter(user):
        status = "approved"
        approvals.append({"level": "hr", "decision": "approve", "by": me, "at": now, "remark": "Raised by HR"})
    elif hod_id == me:
        status = "pending_hr"
        approvals.append({"level": "hod", "decision": "approve", "by": me, "at": now, "remark": "Raised by HOD"})
    else:
        status = "pending_hod"
    document = {
        "code": f"MRF-{next_sequence('requisition_code'):04d}",
        "title": clean_text(payload.title, 150),
        "department_id": payload.department_id or None,
        "department_name": _name(departments_collection, payload.department_id, "department_name", "Department"),
        "designation_id": payload.designation_id or None,
        "designation_name": _name(designations_collection, payload.designation_id, "designation_name", "Designation"),
        "headcount": payload.headcount,
        "reason": payload.reason,
        "replacing": clean_text(payload.replacing, 150) or None,
        "justification": payload.justification.strip(),
        "budget_min": payload.budget_min, "budget_max": payload.budget_max,
        "experience_min": payload.experience_min, "experience_max": payload.experience_max,
        "skills": list(dict.fromkeys(clean_text(item, 60) for item in payload.skills if clean_text(item, 60))),
        "location": clean_text(payload.location, 150) or None,
        "work_mode": payload.work_mode, "employment_type": payload.employment_type, "priority": payload.priority,
        "target_date": payload.target_date.isoformat() if payload.target_date else None,
        "hod_id": hod_id,
        "status": status,
        "approvals": approvals,
        "job_id": None,
        "requested_by": me,
        "created_at": now,
        "updated_at": now,
    }
    document["_id"] = requisitions_collection.insert_one(document).inserted_id
    who = user.get("name") or "A manager"
    if status == "pending_hod":
        _notify([hod_id], f"Manpower request: {document['title']}", f"{who} requested {payload.headcount} × {document['title']}. Review and approve.",
                f"recruitment:requisition:{document['_id']}:hod")
    elif status == "pending_hr":
        _notify(_hr_admin_ids(), f"Manpower request: {document['title']}", f"{who} (HOD) requested {payload.headcount} × {document['title']}.",
                f"recruitment:requisition:{document['_id']}:hr")
    return public_requisition(document, user)


@router.get("/requisitions")
def list_requisitions(
    scope: Literal["mine", "approvals", "all"] = Query(default="mine"),
    status: str | None = Query(default=None),
    user: dict = Depends(current_user),
):
    me = user_id_of(user)
    if scope == "mine":
        query: dict = {"requested_by": me}
    elif scope == "approvals":
        if is_recruiter(user):
            query = {"status": "pending_hr"}
        elif is_hod(user):
            query = {"status": "pending_hod", "hod_id": me}
        else:
            raise HTTPException(403, "You have no requisitions to approve.")
    else:
        if is_recruiter(user):
            query = {}
        elif is_hod(user):
            query = {"$or": [{"hod_id": me}, {"requested_by": me}]}
        else:
            raise HTTPException(403, "You can only see your own requests.")
    if status:
        query["status"] = status
    cache: dict = {}
    records = list(requisitions_collection.find(query).sort("created_at", DESCENDING).limit(500))
    return {"items": [public_requisition(record, user, cache) for record in records]}


@router.get("/requisitions/{requisition_id}")
def get_requisition(requisition_id: str, user: dict = Depends(current_user)):
    return public_requisition(_get(requisition_id, user), user)


@router.post("/requisitions/{requisition_id}/decision")
def decide_requisition(requisition_id: str, payload: DecisionPayload, user: dict = Depends(current_user)):
    record = _get(requisition_id, user)
    me = user_id_of(user)
    if record.get("status") == "pending_hod":
        if record.get("hod_id") != me:
            raise HTTPException(403, "Only the assigned HOD can approve this request.")
        level, next_status = "hod", "pending_hr"
    elif record.get("status") == "pending_hr":
        if not is_recruiter(user):
            raise HTTPException(403, "Only HR Admin can give final approval.")
        level, next_status = "hr", "approved"
    else:
        raise HTTPException(409, "This request is not awaiting approval.")
    remark = clean_text(payload.remark, 1000) or None
    if payload.decision == "reject" and not remark:
        raise HTTPException(422, "Enter a reason for rejecting.")
    status = next_status if payload.decision == "approve" else "rejected"
    updated = requisitions_collection.find_one_and_update(
        {"_id": record["_id"], "status": record["status"]},
        {"$set": {"status": status, "updated_at": utc_now()},
         "$push": {"approvals": {"level": level, "decision": payload.decision, "by": me, "at": utc_now(), "remark": remark}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This request was changed by someone else. Refresh and try again.")
    if status == "pending_hr":
        _notify(_hr_admin_ids(), f"Manpower request approved by HOD: {record['title']}",
                f"{record['headcount']} × {record['title']} needs HR approval.", f"recruitment:requisition:{record['_id']}:hr")
    _notify([record.get("requested_by")], f"Manpower request {REQUISITION_STATUSES[status].lower()}: {record['title']}",
            f"{record['code']} — {REQUISITION_STATUSES[status]}." + (f" Remark: {remark}" if remark else ""),
            f"recruitment:requisition:{record['_id']}:{status}")
    return public_requisition(updated, user)


@router.post("/requisitions/{requisition_id}/cancel")
def cancel_requisition(requisition_id: str, payload: CancelPayload, user: dict = Depends(current_user)):
    record = _get(requisition_id, user)
    if not public_requisition(record, user)["can_cancel"]:
        raise HTTPException(409, "This request can no longer be cancelled.")
    updated = requisitions_collection.find_one_and_update(
        {"_id": record["_id"], "status": record["status"]},
        {"$set": {"status": "cancelled", "cancel_reason": clean_text(payload.reason, 500), "updated_at": utc_now()}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This request was changed by someone else. Refresh and try again.")
    return public_requisition(updated, user)


@router.post("/requisitions/{requisition_id}/convert", status_code=201)
def convert_requisition(requisition_id: str, payload: JobPayload, user: dict = Depends(current_user)):
    record = _get(requisition_id, user)
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can open a job from a request.")
    if record.get("status") != "approved":
        raise HTTPException(409, "Only an approved request can become a job.")
    claimed = requisitions_collection.find_one_and_update(
        {"_id": record["_id"], "status": "approved"}, {"$set": {"status": "converting", "updated_at": utc_now()}},
    )
    if not claimed:
        raise HTTPException(409, "This request is already being converted.")
    try:
        job = create_job(payload, user)
    except Exception:
        requisitions_collection.update_one({"_id": record["_id"]}, {"$set": {"status": "approved"}})
        raise
    jobs_collection.update_one({"_id": ObjectId(job["id"])}, {"$set": {"requisition_id": record["_id"], "requisition_code": record["code"]}})
    requisitions_collection.update_one({"_id": record["_id"]}, {"$set": {"status": "converted", "job_id": ObjectId(job["id"]), "updated_at": utc_now()}})
    _notify([record.get("requested_by"), record.get("hod_id")], f"Job opened: {job['title']}",
            f"Your request {record['code']} is now job {job['job_code']}. Hiring has started.",
            f"recruitment:requisition:{record['_id']}:converted")
    job["requisition_code"] = record["code"]
    return job

