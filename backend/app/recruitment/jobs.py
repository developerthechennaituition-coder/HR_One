"""Job openings and recruitment lookups."""
from __future__ import annotations

import re
from datetime import date
from typing import Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, model_validator
from pymongo import DESCENDING, ReturnDocument

from app.recruitment.common import (
    APPLICATION_STATUSES, CALL_OUTCOMES, CANDIDATE_SOURCES, EMPLOYMENT_TYPES, FOLLOWUP_TYPES, HOD_ROLES,
    JOB_STATUSES, PRIORITIES, RECRUITER_ROLES, REJECTION_REASONS, STAGES, STAGE_KEYS, WORK_MODES,
    DEFAULT_CRITERIA, DEFAULT_ROUNDS, INTERVIEW_MODES, INTERVIEW_RESULTS, INTERVIEW_STATUSES, RECOMMENDATIONS,
    active_user_ids_with_roles, applications_collection, clean_text, departments_collection, interviews_collection, job_rounds,
    users_collection,
    designations_collection, is_recruiter, job_scope_query, jobs_collection, next_sequence, parse_oid,
    recruitment_manager, recruitment_reader, serialize, user_brief, user_id_of, users_by_role, utc_now,
)

router = APIRouter()


class RoundPayload(BaseModel):
    key: str | None = Field(default=None, max_length=40)
    name: str = Field(min_length=2, max_length=80)
    mode: Literal["in_person", "video", "phone"] = "video"
    duration_minutes: int = Field(default=60, ge=15, le=480)
    default_panel_ids: list[str] = Field(default_factory=list, max_length=10)
    criteria: list[str] = Field(default_factory=list, max_length=12)


class JobPayload(BaseModel):
    title: str = Field(min_length=2, max_length=150)
    department_id: str | None = None
    designation_id: str | None = None
    openings: int = Field(default=1, ge=1, le=500)
    location: str | None = Field(default=None, max_length=150)
    work_mode: Literal["Work From Office", "Work From Home", "Hybrid"] = "Work From Office"
    employment_type: Literal["Full Time", "Part Time", "Contract", "Internship"] = "Full Time"
    experience_min: float | None = Field(default=None, ge=0, le=60)
    experience_max: float | None = Field(default=None, ge=0, le=60)
    budget_min: float | None = Field(default=None, ge=0)
    budget_max: float | None = Field(default=None, ge=0)
    skills: list[str] = Field(default_factory=list, max_length=50)
    description: str | None = Field(default=None, max_length=20000)
    recruiter_ids: list[str] = Field(default_factory=list, max_length=20)
    hod_id: str | None = None
    priority: Literal["Low", "Medium", "High", "Critical"] = "Medium"
    target_date: date | None = None
    status: Literal["draft", "open"] = "open"
    rounds: list[RoundPayload] | None = Field(default=None, max_length=8)
    publish_on_careers: bool = False

    @model_validator(mode="after")
    def _ranges(self):
        if self.experience_min is not None and self.experience_max is not None and self.experience_min > self.experience_max:
            raise ValueError("Minimum experience cannot be more than maximum experience.")
        if self.budget_min is not None and self.budget_max is not None and self.budget_min > self.budget_max:
            raise ValueError("Minimum budget cannot be more than maximum budget.")
        return self


class JobStatusPayload(BaseModel):
    status: Literal["draft", "open", "on_hold", "closed", "filled"]
    remark: str | None = Field(default=None, max_length=500)


def _lookup_name(collection, record_id: str | None, field: str, label: str) -> str | None:
    if not record_id:
        return None
    record = collection.find_one({"_id": parse_oid(record_id, label)}, {field: 1})
    if not record:
        raise HTTPException(422, f"Selected {label.lower()} does not exist.")
    return record.get(field)


def _normalize_rounds(rounds: list[RoundPayload] | None, existing: list[dict] | None = None) -> list[dict]:
    if not rounds:
        return [dict(item) for item in (existing or DEFAULT_ROUNDS)]
    # Keys are stable identifiers: interviews reference a round by key, so a
    # renamed or reordered round keeps its history.
    result: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(rounds):
        key = re.sub(r"[^a-z0-9_-]", "", (item.key or "").lower())[:40]
        if not key or key in seen:
            base, suffix = f"round_{index + 1}", 2
            key = base
            while key in seen:
                key, suffix = f"{base}_{suffix}", suffix + 1
        seen.add(key)
        panel = list(dict.fromkeys(str(value) for value in item.default_panel_ids))
        if panel and len(_active_user_ids(panel)) != len(panel):
            raise HTTPException(422, f"Default panel for {item.name} contains an inactive or unknown user.")
        criteria = list(dict.fromkeys(clean_text(value, 60) for value in item.criteria if clean_text(value, 60))) or list(DEFAULT_CRITERIA)
        result.append({
            "key": key,
            "name": clean_text(item.name, 80),
            "mode": item.mode,
            "duration_minutes": item.duration_minutes,
            "default_panel_ids": panel,
            "criteria": criteria,
        })
    return result


def _active_user_ids(user_ids: list[str]) -> set[str]:
    valid = [ObjectId(value) for value in user_ids if ObjectId.is_valid(str(value))]
    return {str(record["_id"]) for record in users_collection.find({"_id": {"$in": valid}, "is_active": True}, {"_id": 1})}


def _job_document(payload: JobPayload) -> dict:
    recruiter_ids = list(dict.fromkeys(str(value) for value in payload.recruiter_ids))
    if recruiter_ids and active_user_ids_with_roles(recruiter_ids, RECRUITER_ROLES) != set(recruiter_ids):
        raise HTTPException(422, "Recruiters must be active HR Admin users.")
    if payload.hod_id and not active_user_ids_with_roles([payload.hod_id], HOD_ROLES):
        raise HTTPException(422, "Approving HOD must be an active HOD user.")
    if payload.status == "open" and not payload.hod_id:
        raise HTTPException(422, "Select the HOD who gives final selection approval before opening the job.")
    skills = list(dict.fromkeys(clean_text(skill, 60) for skill in payload.skills if clean_text(skill, 60)))
    return {
        "title": clean_text(payload.title, 150),
        "department_id": payload.department_id or None,
        "department_name": _lookup_name(departments_collection, payload.department_id, "department_name", "Department"),
        "designation_id": payload.designation_id or None,
        "designation_name": _lookup_name(designations_collection, payload.designation_id, "designation_name", "Designation"),
        "openings": payload.openings,
        "location": clean_text(payload.location, 150) or None,
        "work_mode": payload.work_mode,
        "employment_type": payload.employment_type,
        "experience_min": payload.experience_min,
        "experience_max": payload.experience_max,
        "budget_min": payload.budget_min,
        "budget_max": payload.budget_max,
        "skills": skills,
        "description": (payload.description or "").strip() or None,
        "recruiter_ids": recruiter_ids,
        "hod_id": payload.hod_id or None,
        "priority": payload.priority,
        "target_date": payload.target_date.isoformat() if payload.target_date else None,
        "publish_on_careers": payload.publish_on_careers,
    }


def _stage_counts(job_ids: list[ObjectId]) -> dict[str, dict[str, int]]:
    result: dict[str, dict[str, int]] = {}
    if not job_ids:
        return result
    pipeline = [
        {"$match": {"job_id": {"$in": job_ids}}},
        {"$group": {"_id": {"job": "$job_id", "stage": "$stage", "status": "$status"}, "count": {"$sum": 1}}},
    ]
    for row in applications_collection.aggregate(pipeline):
        job_key = str(row["_id"]["job"])
        counts = result.setdefault(job_key, {"total": 0, "active": 0, "joined": 0})
        counts["total"] += row["count"]
        if row["_id"].get("status") == "active":
            counts["active"] += row["count"]
            counts[row["_id"]["stage"]] = counts.get(row["_id"]["stage"], 0) + row["count"]
        if row["_id"].get("stage") == "joined":
            counts["joined"] += row["count"]
    return result


def public_job(job: dict, counts: dict | None = None, cache: dict | None = None) -> dict:
    data = serialize(job)
    data["status_label"] = JOB_STATUSES.get(job.get("status"), job.get("status"))
    data["hod"] = user_brief(job.get("hod_id"), cache)
    data["recruiters"] = [brief for brief in (user_brief(value, cache) for value in job.get("recruiter_ids", [])) if brief]
    data["created_by_user"] = user_brief(job.get("created_by"), cache)
    data["counts"] = counts or {"total": 0, "active": 0, "joined": 0}
    data["rounds"] = job_rounds(job)
    for item in data["rounds"]:
        item["default_panel"] = [brief for brief in (user_brief(value, cache) for value in item.get("default_panel_ids", [])) if brief]
    return data


def get_visible_job(job_id: str, user: dict) -> dict:
    job = jobs_collection.find_one({"_id": parse_oid(job_id, "Job"), **job_scope_query(user)})
    if not job:
        raise HTTPException(404, "Job not found")
    return job


@router.get("/lookups")
def recruitment_lookups(user: dict = Depends(recruitment_reader)):
    departments = [
        {"id": str(record["_id"]), "name": record.get("department_name")}
        for record in departments_collection.find({"is_active": {"$ne": False}}, {"department_name": 1}).sort("department_name", 1)
    ]
    designations = [
        {"id": str(record["_id"]), "name": record.get("designation_name")}
        for record in designations_collection.find({"is_active": {"$ne": False}}, {"designation_name": 1}).sort("designation_name", 1)
    ]
    return {
        "current_user": {"id": user_id_of(user), "name": user.get("name"), "can_manage": is_recruiter(user)},
        "departments": departments,
        "designations": designations,
        "recruiters": users_by_role(RECRUITER_ROLES),
        "hods": users_by_role(HOD_ROLES),
        "stages": [{"key": key, "label": label} for key, label in STAGES],
        "application_statuses": [{"key": key, "label": label} for key, label in APPLICATION_STATUSES.items()],
        "rejection_reasons": REJECTION_REASONS,
        "call_outcomes": [{"key": key, "label": value["label"], "connected": value["connected"]} for key, value in CALL_OUTCOMES.items()],
        "followup_types": [{"key": key, "label": label} for key, label in FOLLOWUP_TYPES.items()],
        "sources": CANDIDATE_SOURCES,
        "job_statuses": [{"key": key, "label": label} for key, label in JOB_STATUSES.items()],
        "work_modes": WORK_MODES,
        "employment_types": EMPLOYMENT_TYPES,
        "priorities": PRIORITIES,
        "panelists": _panelists(),
        "interview_modes": [{"key": key, "label": label} for key, label in INTERVIEW_MODES.items()],
        "interview_statuses": [{"key": key, "label": label} for key, label in INTERVIEW_STATUSES.items()],
        "interview_results": [{"key": key, "label": label} for key, label in INTERVIEW_RESULTS.items()],
        "recommendations": [{"key": key, "label": label} for key, label in RECOMMENDATIONS.items()],
        "default_criteria": DEFAULT_CRITERIA,
        "default_rounds": DEFAULT_ROUNDS,
        "integrations": _integrations(),
    }


def _integrations() -> dict:
    from app.recruitment.integrations import integration_status

    return integration_status()


def _panelists() -> list[dict]:
    """Every active employee can sit on an interview panel (managers, HODs, HR)."""
    records = users_collection.find(
        {"is_active": True},
        {"name": 1, "employee_id": 1, "role": 1, "designation": 1, "department": 1},
    ).sort("name", 1).limit(5000)
    return [
        {
            "id": str(record["_id"]), "name": record.get("name"), "employee_id": record.get("employee_id"),
            "role": record.get("role"), "designation": record.get("designation"), "department": record.get("department"),
        }
        for record in records
    ]


@router.get("/jobs")
def list_jobs(
    status: str | None = Query(default=None),
    q: str | None = Query(default=None, max_length=100),
    user: dict = Depends(recruitment_reader),
):
    query: dict = dict(job_scope_query(user))
    if status and status != "all":
        if status not in JOB_STATUSES:
            raise HTTPException(422, "Unknown job status")
        query["status"] = status
    if q and q.strip():
        pattern = re.escape(q.strip())
        query["$or"] = [
            {"title": {"$regex": pattern, "$options": "i"}},
            {"job_code": {"$regex": pattern, "$options": "i"}},
            {"department_name": {"$regex": pattern, "$options": "i"}},
        ]
    jobs = list(jobs_collection.find(query).sort("created_at", DESCENDING).limit(500))
    counts = _stage_counts([job["_id"] for job in jobs])
    cache: dict = {}
    return {"items": [public_job(job, counts.get(str(job["_id"])), cache) for job in jobs]}


@router.post("/jobs", status_code=201)
def create_job(payload: JobPayload, user: dict = Depends(recruitment_manager)):
    now = utc_now()
    document = _job_document(payload)
    if not document["recruiter_ids"]:
        document["recruiter_ids"] = [user_id_of(user)]
    document["rounds"] = _normalize_rounds(payload.rounds)
    document.update({
        "job_code": f"JOB-{next_sequence('job_code'):04d}",
        "status": payload.status,
        "filled": 0,
        "created_by": user_id_of(user),
        "created_at": now,
        "updated_at": now,
        "status_history": [{"status": payload.status, "by": user_id_of(user), "at": now, "remark": "Created"}],
    })
    result = jobs_collection.insert_one(document)
    document["_id"] = result.inserted_id
    return public_job(document)


@router.get("/jobs/{job_id}")
def get_job(job_id: str, user: dict = Depends(recruitment_reader)):
    job = get_visible_job(job_id, user)
    return public_job(job, _stage_counts([job["_id"]]).get(str(job["_id"])))


@router.put("/jobs/{job_id}")
def update_job(job_id: str, payload: JobPayload, user: dict = Depends(recruitment_manager)):
    job = get_visible_job(job_id, user)
    document = _job_document(payload)
    if not document["recruiter_ids"]:
        document["recruiter_ids"] = job.get("recruiter_ids") or [user_id_of(user)]
    if job.get("status") in {"closed", "filled"}:
        raise HTTPException(409, "Reopen the job before editing it.")
    current_rounds = job_rounds(job)
    rounds = _normalize_rounds(payload.rounds, current_rounds)
    used_keys = set(interviews_collection.distinct("round_key", {"job_id": job["_id"]}))
    removed = used_keys - {item["key"] for item in rounds}
    if removed:
        names = ", ".join(item["name"] for item in current_rounds if item["key"] in removed) or ", ".join(sorted(removed))
        raise HTTPException(409, f"Cannot remove rounds that already have interviews: {names}.")
    document["rounds"] = rounds
    now = utc_now()
    document["updated_at"] = now
    operation: dict = {"$set": document}
    if job.get("status") == "draft" and payload.status == "open":
        # Publishing a draft from the edit form.
        document["status"] = "open"
        operation["$push"] = {"status_history": {"status": "open", "by": user_id_of(user), "at": now, "remark": "Published"}}
    updated = jobs_collection.find_one_and_update(
        {"_id": job["_id"]}, operation, return_document=ReturnDocument.AFTER,
    )
    return public_job(updated, _stage_counts([job["_id"]]).get(str(job["_id"])))


@router.post("/jobs/{job_id}/status")
def change_job_status(job_id: str, payload: JobStatusPayload, user: dict = Depends(recruitment_manager)):
    job = get_visible_job(job_id, user)
    if payload.status == "open" and not job.get("hod_id"):
        raise HTTPException(422, "Select the HOD who gives final selection approval before opening the job.")
    if payload.status in {"on_hold", "closed"} and not clean_text(payload.remark):
        raise HTTPException(422, "Enter a remark when putting a job on hold or closing it.")
    now = utc_now()
    updated = jobs_collection.find_one_and_update(
        {"_id": job["_id"]},
        {
            "$set": {"status": payload.status, "updated_at": now},
            "$push": {"status_history": {
                "status": payload.status, "by": user_id_of(user), "at": now, "remark": clean_text(payload.remark) or None,
            }},
        },
        return_document=ReturnDocument.AFTER,
    )
    return public_job(updated, _stage_counts([job["_id"]]).get(str(job["_id"])))
