"""Candidate profiles, duplicate detection and resume storage."""
from __future__ import annotations

import re
from urllib.parse import quote

from bson import Binary, ObjectId
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError

from app.recruitment.common import (
    APPLICATION_STATUSES, CANDIDATE_SOURCES, RESUME_MAX_BYTES, STAGE_LABELS,
    applications_collection, calls_collection, candidate_files_collection, candidates_collection, clean_text,
    followups_collection, is_recruiter, jobs_collection, normalize_email, parse_oid, recruitment_manager,
    recruitment_reader, serialize, user_brief, user_id_of, utc_now, validate_mobile, visible_job_ids,
)

router = APIRouter()


class CandidatePayload(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    mobile: str = Field(min_length=6, max_length=20)
    alternate_mobile: str | None = Field(default=None, max_length=20)
    email: str | None = Field(default=None, max_length=160)
    current_company: str | None = Field(default=None, max_length=150)
    current_designation: str | None = Field(default=None, max_length=150)
    total_experience: float | None = Field(default=None, ge=0, le=60)
    relevant_experience: float | None = Field(default=None, ge=0, le=60)
    current_ctc: float | None = Field(default=None, ge=0)
    expected_ctc: float | None = Field(default=None, ge=0)
    notice_period_days: int | None = Field(default=None, ge=0, le=365)
    current_location: str | None = Field(default=None, max_length=150)
    preferred_location: str | None = Field(default=None, max_length=150)
    source: str = Field(default="Other", max_length=60)
    source_detail: str | None = Field(default=None, max_length=150)
    referrer_user_id: str | None = None
    skills: list[str] = Field(default_factory=list, max_length=50)
    notes: str | None = Field(default=None, max_length=5000)
    consent_given: bool = False


class CandidateCreatePayload(CandidatePayload):
    job_id: str | None = None


def _candidate_document(payload: CandidatePayload) -> dict:
    if payload.source not in CANDIDATE_SOURCES:
        raise HTTPException(422, "Select a valid candidate source.")
    referrer = None
    if payload.referrer_user_id:
        if payload.source != "Referral":
            raise HTTPException(422, "A referring employee can only be set for the Referral source.")
        referrer = user_brief(payload.referrer_user_id)
        if not referrer:
            raise HTTPException(422, "Referring employee not found.")
    if (payload.relevant_experience is not None and payload.total_experience is not None
            and payload.relevant_experience > payload.total_experience):
        raise HTTPException(422, "Relevant experience cannot be more than total experience.")
    return {
        "name": clean_text(payload.name, 120),
        "mobile": validate_mobile(payload.mobile),
        "alternate_mobile": validate_mobile(payload.alternate_mobile, required=False),
        "email": normalize_email(payload.email),
        "current_company": clean_text(payload.current_company, 150) or None,
        "current_designation": clean_text(payload.current_designation, 150) or None,
        "total_experience": payload.total_experience,
        "relevant_experience": payload.relevant_experience,
        "current_ctc": payload.current_ctc,
        "expected_ctc": payload.expected_ctc,
        "notice_period_days": payload.notice_period_days,
        "current_location": clean_text(payload.current_location, 150) or None,
        "preferred_location": clean_text(payload.preferred_location, 150) or None,
        "source": payload.source,
        "source_detail": clean_text(payload.source_detail, 150) or None,
        "referrer_user_id": payload.referrer_user_id if referrer else None,
        "skills": list(dict.fromkeys(clean_text(skill, 60) for skill in payload.skills if clean_text(skill, 60))),
        "notes": (payload.notes or "").strip() or None,
    }


def find_duplicates(mobile: str | None, email: str | None, exclude_id: ObjectId | None = None) -> list[dict]:
    clauses = []
    if mobile:
        clauses += [{"mobile": mobile}, {"alternate_mobile": mobile}]
    if email:
        clauses.append({"email": email})
    if not clauses:
        return []
    query: dict = {"$or": clauses}
    if exclude_id:
        query["_id"] = {"$ne": exclude_id}
    return list(candidates_collection.find(query).limit(5))


def _application_briefs(candidate_ids: list[ObjectId], job_ids: list[ObjectId] | None) -> dict[str, list[dict]]:
    query: dict = {"candidate_id": {"$in": candidate_ids}}
    if job_ids is not None:
        query["job_id"] = {"$in": job_ids}
    applications = list(applications_collection.find(query, {"timeline": 0}))
    jobs = {
        job["_id"]: job for job in jobs_collection.find(
            {"_id": {"$in": list({app["job_id"] for app in applications})}}, {"title": 1, "job_code": 1},
        )
    }
    result: dict[str, list[dict]] = {}
    for app in applications:
        job = jobs.get(app["job_id"], {})
        result.setdefault(str(app["candidate_id"]), []).append({
            "id": str(app["_id"]),
            "job_id": str(app["job_id"]),
            "job_title": job.get("title"),
            "job_code": job.get("job_code"),
            "stage": app.get("stage"),
            "stage_label": STAGE_LABELS.get(app.get("stage"), app.get("stage")),
            "status": app.get("status"),
            "status_label": APPLICATION_STATUSES.get(app.get("status"), app.get("status")),
        })
    return result


def duplicate_summary(candidate: dict) -> dict:
    """What HR sees when a new entry matches an existing profile, including past outcomes."""
    applications = _application_briefs([candidate["_id"]], None).get(str(candidate["_id"]), [])
    return {
        "id": str(candidate["_id"]),
        "name": candidate.get("name"),
        "mobile": candidate.get("mobile"),
        "email": candidate.get("email"),
        "created_at": serialize(candidate.get("created_at")),
        "applications": applications,
    }


def public_candidate(candidate: dict, cache: dict | None = None) -> dict:
    data = serialize(candidate)
    data["referrer"] = user_brief(candidate.get("referrer_user_id"), cache)
    data["created_by_user"] = user_brief(candidate.get("created_by"), cache)
    return data


def get_visible_candidate(candidate_id: str, user: dict) -> dict:
    candidate = candidates_collection.find_one({"_id": parse_oid(candidate_id, "Candidate")})
    if not candidate:
        raise HTTPException(404, "Candidate not found")
    job_ids = visible_job_ids(user)
    if job_ids is not None and not applications_collection.find_one({"candidate_id": candidate["_id"], "job_id": {"$in": job_ids}}, {"_id": 1}):
        raise HTTPException(404, "Candidate not found")
    return candidate


@router.get("/candidates/duplicates")
def check_duplicates(
    mobile: str | None = Query(default=None, max_length=20),
    email: str | None = Query(default=None, max_length=160),
    exclude_id: str | None = Query(default=None),
    _user: dict = Depends(recruitment_manager),
):
    normalized_mobile = None
    normalized_email = None
    try:
        normalized_mobile = validate_mobile(mobile, required=False)
    except HTTPException:
        pass
    try:
        normalized_email = normalize_email(email)
    except HTTPException:
        pass
    exclude = ObjectId(exclude_id) if exclude_id and ObjectId.is_valid(exclude_id) else None
    return {"items": [duplicate_summary(record) for record in find_duplicates(normalized_mobile, normalized_email, exclude)]}


@router.get("/candidates")
def list_candidates(
    q: str | None = Query(default=None, max_length=100),
    source: str | None = Query(default=None),
    job_id: str | None = Query(default=None),
    stage: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    user: dict = Depends(recruitment_reader),
):
    query: dict = {}
    visible = visible_job_ids(user)
    application_query: dict = {}
    if visible is not None:
        application_query["job_id"] = {"$in": visible}
    if job_id:
        job_oid = parse_oid(job_id, "Job")
        if visible is not None and job_oid not in visible:
            raise HTTPException(404, "Job not found")
        application_query["job_id"] = job_oid
    if stage:
        application_query["stage"] = stage
    if status:
        application_query["status"] = status
    if application_query:
        query["_id"] = {"$in": applications_collection.distinct("candidate_id", application_query)}
    if source:
        query["source"] = source
    if q and q.strip():
        pattern = re.escape(q.strip())
        digits = re.sub(r"\D", "", q)
        clauses = [
            {"name": {"$regex": pattern, "$options": "i"}},
            {"email": {"$regex": pattern, "$options": "i"}},
            {"current_company": {"$regex": pattern, "$options": "i"}},
            {"skills": {"$regex": pattern, "$options": "i"}},
        ]
        if len(digits) >= 4:
            clauses.append({"mobile": {"$regex": re.escape(digits)}})
        query["$or"] = clauses
    total = candidates_collection.count_documents(query)
    records = list(
        candidates_collection.find(query).sort("created_at", DESCENDING).skip((page - 1) * page_size).limit(page_size)
    )
    applications = _application_briefs([record["_id"] for record in records], visible)
    cache: dict = {}
    items = []
    for record in records:
        item = public_candidate(record, cache)
        item["applications"] = applications.get(str(record["_id"]), [])
        items.append(item)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.post("/candidates", status_code=201)
def create_candidate(payload: CandidateCreatePayload, user: dict = Depends(recruitment_manager)):
    from app.recruitment.applications import create_application_record

    document = _candidate_document(payload)
    duplicates = find_duplicates(document["mobile"], document["email"])
    if document["alternate_mobile"]:
        duplicates += [item for item in find_duplicates(document["alternate_mobile"], None) if item not in duplicates]
    if duplicates:
        raise HTTPException(409, {
            "message": "A candidate with this mobile number or email already exists.",
            "duplicates": [duplicate_summary(record) for record in duplicates],
        })
    job = None
    if payload.job_id:
        job = jobs_collection.find_one({"_id": parse_oid(payload.job_id, "Job")})
        if not job:
            raise HTTPException(404, "Job not found")
    now = utc_now()
    document.update({
        "consent_at": now if payload.consent_given else None,
        "resume": None,
        "created_by": user_id_of(user),
        "created_at": now,
        "updated_at": now,
    })
    try:
        result = candidates_collection.insert_one(document)
    except DuplicateKeyError as error:
        # Lost a race with a concurrent insert of the same person.
        raise HTTPException(409, {"message": "A candidate with this mobile number or email already exists.", "duplicates": []}) from error
    document["_id"] = result.inserted_id
    data = public_candidate(document)
    data["application"] = create_application_record(document, job, user) if job else None
    return data


@router.get("/candidates/{candidate_id}")
def get_candidate(candidate_id: str, user: dict = Depends(recruitment_reader)):
    from app.recruitment.applications import public_application

    candidate = get_visible_candidate(candidate_id, user)
    visible = visible_job_ids(user)
    app_query: dict = {"candidate_id": candidate["_id"]}
    if visible is not None:
        app_query["job_id"] = {"$in": visible}
    applications = list(applications_collection.find(app_query).sort("created_at", DESCENDING))
    application_ids = [app["_id"] for app in applications]
    cache: dict = {}
    calls = list(calls_collection.find({"application_id": {"$in": application_ids}}).sort("called_at", DESCENDING).limit(200))
    followups = list(followups_collection.find({"application_id": {"$in": application_ids}}).sort("due_at", DESCENDING).limit(200))
    from app.recruitment.activity import public_call, public_followup

    data = public_candidate(candidate, cache)
    data["applications"] = [public_application(app, cache=cache, include_timeline=True) for app in applications]
    data["calls"] = [public_call(call, cache) for call in calls]
    data["followups"] = [public_followup(item, cache) for item in followups]
    data["can_manage"] = is_recruiter(user)
    return data


@router.put("/candidates/{candidate_id}")
def update_candidate(candidate_id: str, payload: CandidatePayload, user: dict = Depends(recruitment_manager)):
    candidate = get_visible_candidate(candidate_id, user)
    document = _candidate_document(payload)
    if "referrer_user_id" not in payload.model_fields_set:
        # The edit form doesn't send the referrer; keep the stored one so the
        # referring employee keeps the referral (and its credit).
        document.pop("referrer_user_id", None)
    duplicates = find_duplicates(document["mobile"], document["email"], candidate["_id"])
    if duplicates:
        raise HTTPException(409, {
            "message": "Another candidate already uses this mobile number or email.",
            "duplicates": [duplicate_summary(record) for record in duplicates],
        })
    document["updated_at"] = utc_now()
    if payload.consent_given and not candidate.get("consent_at"):
        document["consent_at"] = document["updated_at"]
    try:
        candidates_collection.update_one({"_id": candidate["_id"]}, {"$set": document})
    except DuplicateKeyError as error:
        raise HTTPException(409, {"message": "Another candidate already uses this mobile number or email.", "duplicates": []}) from error
    return public_candidate(candidates_collection.find_one({"_id": candidate["_id"]}))


def _detect_resume_type(content: bytes, filename: str) -> str:
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if content.startswith(b"%PDF-") and extension == "pdf":
        return "application/pdf"
    if content.startswith(b"PK\x03\x04") and extension == "docx":
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if content.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1") and extension == "doc":
        return "application/msword"
    raise HTTPException(422, "Upload the resume as a genuine PDF, DOC or DOCX file.")


@router.post("/candidates/{candidate_id}/resume")
async def upload_resume(candidate_id: str, file: UploadFile = File(...), user: dict = Depends(recruitment_manager)):
    candidate = get_visible_candidate(candidate_id, user)
    content = await file.read(RESUME_MAX_BYTES + 1)
    if not content:
        raise HTTPException(422, "The selected resume file is empty.")
    if len(content) > RESUME_MAX_BYTES:
        raise HTTPException(413, "Resume must be smaller than 5 MB.")
    filename = clean_text(re.sub(r"[\\/\r\n\"]", "_", file.filename or "resume"), 150) or "resume"
    mime_type = _detect_resume_type(content, filename)
    now = utc_now()
    result = candidate_files_collection.insert_one({
        "candidate_id": candidate["_id"],
        "kind": "resume",
        "file_name": filename,
        "content_type": mime_type,
        "size": len(content),
        "data": Binary(content),
        "uploaded_by": user_id_of(user),
        "uploaded_at": now,
    })
    resume = {"file_id": result.inserted_id, "file_name": filename, "content_type": mime_type, "size": len(content), "uploaded_at": now}
    candidates_collection.update_one({"_id": candidate["_id"]}, {"$set": {"resume": resume, "updated_at": now}})
    previous = (candidate.get("resume") or {}).get("file_id")
    if previous:
        candidate_files_collection.delete_one({"_id": previous, "candidate_id": candidate["_id"]})
    return {"resume": serialize(resume)}


@router.get("/candidates/{candidate_id}/resume")
def download_resume(candidate_id: str, user: dict = Depends(recruitment_reader)):
    candidate = get_visible_candidate(candidate_id, user)
    file_id = (candidate.get("resume") or {}).get("file_id")
    record = candidate_files_collection.find_one({"_id": file_id, "candidate_id": candidate["_id"]}) if file_id else None
    if not record:
        raise HTTPException(404, "No resume uploaded for this candidate.")
    name = record.get("file_name") or "resume"
    return Response(
        content=bytes(record["data"]),
        media_type=record.get("content_type") or "application/octet-stream",
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(name)}",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
