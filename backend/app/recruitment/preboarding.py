"""Pre-boarding: joining details and documents collected through the candidate portal.

Sensitive data (bank account, PAN, Aadhaar files) is visible to HR Admin only;
the HOD sees progress, not contents.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Literal
from urllib.parse import quote

from bson import Binary
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from pymongo import ReturnDocument

from app.recruitment import mailer
from app.recruitment.common import (
    DOCUMENT_STATUSES, PREBOARDING_DOCUMENTS, PREBOARDING_MAX_BYTES, PREBOARDING_STATUSES, applications_collection,
    candidate_files_collection, candidates_collection, clean_text, current_user, is_hod, is_recruiter, jobs_collection,
    offers_collection, parse_oid, preboarding_collection, serialize, user_brief, user_id_of, utc_now, visible_job_ids,
)
from app.recruitment.offers import _notify, _timeline, public_router, resolve_portal
from app.uploads import validate_document_upload

router = APIRouter()

REQUIRED_DETAIL_FIELDS = {
    "date_of_birth": "Date of birth", "gender": "Gender", "address": "Address", "city": "City", "state": "State",
    "emergency_contact_name": "Emergency contact name", "emergency_contact_phone": "Emergency contact phone",
    "bank_account_name": "Bank account holder name", "bank_name": "Bank name", "bank_account_number": "Bank account number",
    "ifsc_code": "IFSC code", "pan_number": "PAN number",
}
DETAIL_LABELS = {
    **REQUIRED_DETAIL_FIELDS, "blood_group": "Blood group", "marital_status": "Marital status", "nationality": "Nationality",
    "personal_email": "Personal email", "district": "District", "country": "Country", "pincode": "PIN code",
    "emergency_contact_relation": "Emergency contact relationship", "aadhaar_last4": "Aadhaar (last 4)",
}


class PreboardingDetails(BaseModel):
    date_of_birth: date | None = None
    gender: Literal["Male", "Female", "Other", "Prefer not to say"] | None = None
    blood_group: str | None = Field(default=None, max_length=5)
    marital_status: Literal["Single", "Married", "Divorced", "Widowed"] | None = None
    nationality: str | None = Field(default="Indian", max_length=60)
    personal_email: str | None = Field(default=None, max_length=160)
    address: str | None = Field(default=None, max_length=500)
    city: str | None = Field(default=None, max_length=80)
    district: str | None = Field(default=None, max_length=80)
    state: str | None = Field(default=None, max_length=80)
    country: str | None = Field(default="India", max_length=80)
    pincode: str | None = Field(default=None, max_length=10)
    emergency_contact_name: str | None = Field(default=None, max_length=120)
    emergency_contact_relation: str | None = Field(default=None, max_length=60)
    emergency_contact_phone: str | None = Field(default=None, max_length=20)
    bank_account_name: str | None = Field(default=None, max_length=120)
    bank_name: str | None = Field(default=None, max_length=120)
    bank_account_number: str | None = Field(default=None, max_length=20)
    ifsc_code: str | None = Field(default=None, max_length=11)
    pan_number: str | None = Field(default=None, max_length=10)
    aadhaar_last4: str | None = Field(default=None, max_length=4)

    @field_validator("*", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("blood_group")
    @classmethod
    def _blood(cls, value):
        if value and not re.fullmatch(r"(?:A|B|AB|O)[+-]ve", value):
            raise ValueError("Blood group must look like A+ve, O-ve, AB+ve.")
        return value or None

    @field_validator("pan_number")
    @classmethod
    def _pan(cls, value):
        value = (value or "").upper()
        if value and not re.fullmatch(r"[A-Z]{5}[0-9]{4}[A-Z]", value):
            raise ValueError("PAN must use the format ABCDE1234F.")
        return value or None

    @field_validator("ifsc_code")
    @classmethod
    def _ifsc(cls, value):
        value = (value or "").upper()
        if value and not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", value):
            raise ValueError("IFSC must look like HDFC0001234.")
        return value or None

    @field_validator("bank_account_number")
    @classmethod
    def _account(cls, value):
        if value and not re.fullmatch(r"[0-9]{6,20}", value):
            raise ValueError("Bank account number must contain 6 to 20 digits.")
        return value or None

    @field_validator("aadhaar_last4")
    @classmethod
    def _aadhaar(cls, value):
        if value and not re.fullmatch(r"[0-9]{4}", value):
            raise ValueError("Enter only the last 4 digits of Aadhaar.")
        return value or None

    @field_validator("pincode")
    @classmethod
    def _pincode(cls, value):
        if value and not re.fullmatch(r"[0-9]{6}", value):
            raise ValueError("PIN code must be 6 digits.")
        return value or None

    @field_validator("emergency_contact_phone")
    @classmethod
    def _phone(cls, value):
        digits = re.sub(r"\D", "", value or "")
        if value and not 10 <= len(digits) <= 15:
            raise ValueError("Enter a valid emergency contact phone number.")
        return value or None

    @field_validator("personal_email")
    @classmethod
    def _email(cls, value):
        if value and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
            raise ValueError("Enter a valid email address.")
        return value.lower() if value else None

    @field_validator("date_of_birth")
    @classmethod
    def _dob(cls, value):
        if value and not date(1940, 1, 1) <= value <= date.today() - timedelta(days=365 * 16):
            raise ValueError("Enter a valid date of birth (at least 16 years old).")
        return value


class ReviewPayload(BaseModel):
    decision: Literal["verify", "reject"]
    remark: str | None = Field(default=None, max_length=500)


# ---------------------------------------------------------------------------
# State helpers
# ---------------------------------------------------------------------------
def _documents_template() -> dict:
    return {item["key"]: {"status": "missing", "file_id": None} for item in PREBOARDING_DOCUMENTS}


def ensure_preboarding(offer: dict) -> dict:
    existing = preboarding_collection.find_one({"application_id": offer["application_id"]})
    if existing:
        if existing.get("offer_id") != offer["_id"]:
            preboarding_collection.update_one({"_id": existing["_id"]}, {"$set": {"offer_id": offer["_id"]}})
        return existing
    now = utc_now()
    document = {
        "application_id": offer["application_id"],
        "candidate_id": offer["candidate_id"],
        "job_id": offer["job_id"],
        "offer_id": offer["_id"],
        "status": "not_started",
        "details": {},
        "documents": _documents_template(),
        "submitted_at": None,
        "verified_at": None,
        "created_at": now,
        "updated_at": now,
        "history": [{"action": "created", "at": now}],
    }
    document["_id"] = preboarding_collection.insert_one(document).inserted_id
    return document


def _missing_details(details: dict) -> list[str]:
    return [label for field, label in REQUIRED_DETAIL_FIELDS.items() if not details.get(field)]


def _required_keys() -> list[str]:
    return [item["key"] for item in PREBOARDING_DOCUMENTS if item["required"]]


def _recompute_status(record: dict) -> str:
    documents = record.get("documents", {})
    statuses = {key: (documents.get(key) or {}).get("status", "missing") for key in documents}
    if any(value == "rejected" for value in statuses.values()):
        return "changes_requested"
    if record.get("reopened"):
        # HR reopened the record for edits. Whatever the candidate changes must be
        # re-checked: it stays open/submitted until HR confirms (confirm_preboarding).
        return "submitted" if record.get("submitted_at") else "in_progress"
    required_verified = all(statuses.get(key) == "verified" for key in _required_keys())
    uploaded_reviewed = all(value in {"verified", "missing"} for value in statuses.values())
    # Verification is HR's decision: once every required document is verified,
    # every uploaded one reviewed and the details complete, the record is
    # verified even if the candidate never pressed Submit (e.g. HR uploaded the
    # copies handed over in person, or after a re-upload).
    if required_verified and uploaded_reviewed and not _missing_details(record.get("details", {})):
        return "verified"
    if record.get("submitted_at"):
        return "submitted"
    if record.get("details") or any(value != "missing" for value in statuses.values()):
        return "in_progress"
    return "not_started"


def _save_status(record: dict) -> dict:
    status = _recompute_status(record)
    update: dict = {"status": status, "updated_at": utc_now()}
    if status == "verified" and record.get("status") != "verified":
        update["verified_at"] = utc_now()
    elif status != "verified":
        update["verified_at"] = None
    return preboarding_collection.find_one_and_update({"_id": record["_id"]}, {"$set": update}, return_document=ReturnDocument.AFTER)


def _document_rows(record: dict, *, include_files: bool, cache: dict | None = None) -> list[dict]:
    rows = []
    for item in PREBOARDING_DOCUMENTS:
        state = (record.get("documents") or {}).get(item["key"]) or {"status": "missing"}
        row = {
            **item,
            "status": state.get("status", "missing"),
            "status_label": DOCUMENT_STATUSES.get(state.get("status", "missing")),
            "remark": state.get("remark"),
            "uploaded_at": serialize(state.get("uploaded_at")),
            "uploaded_by": state.get("uploaded_by"),
        }
        if include_files:
            row.update({
                "file_name": state.get("file_name"), "size": state.get("size"), "content_type": state.get("content_type"),
                "reviewed_by_user": user_brief(state.get("reviewed_by"), cache), "reviewed_at": serialize(state.get("reviewed_at")),
            })
        elif state.get("file_name"):
            row["file_name"] = state.get("file_name")
        rows.append(row)
    return rows


def portal_preboarding_view(offer: dict) -> dict:
    record = preboarding_collection.find_one({"application_id": offer["application_id"]}) or ensure_preboarding(offer)
    details = serialize(record.get("details") or {})
    if details.get("bank_account_number"):
        # Never send the full account number back to the browser.
        details["bank_account_number_masked"] = "•" * max(len(details["bank_account_number"]) - 4, 0) + details["bank_account_number"][-4:]
        details["bank_account_number"] = None
    return {
        "status": record.get("status"),
        "status_label": PREBOARDING_STATUSES.get(record.get("status")),
        "details": details,
        "missing_details": _missing_details(record.get("details") or {}),
        "documents": _document_rows(record, include_files=False),
        "submitted_at": serialize(record.get("submitted_at")),
        "locked": record.get("status") == "verified",
    }


def _store_file(record: dict, key: str, content: bytes, filename: str, mime: str, uploaded_by: str | None) -> dict:
    previous = ((record.get("documents") or {}).get(key) or {}).get("file_id")
    file_id = candidate_files_collection.insert_one({
        "candidate_id": record["candidate_id"], "application_id": record["application_id"], "kind": f"preboarding:{key}",
        "file_name": filename, "content_type": mime, "size": len(content), "data": Binary(content),
        "uploaded_by": uploaded_by, "uploaded_at": utc_now(),
    }).inserted_id
    updated = preboarding_collection.find_one_and_update(
        {"_id": record["_id"]},
        {"$set": {f"documents.{key}": {
            "status": "uploaded", "file_id": file_id, "file_name": filename, "content_type": mime, "size": len(content),
            "uploaded_at": utc_now(), "uploaded_by": uploaded_by or "candidate", "remark": None,
        }, "updated_at": utc_now()},
         "$push": {"history": {"action": "uploaded", "document": key, "at": utc_now(), "by": uploaded_by}}},
        return_document=ReturnDocument.AFTER,
    )
    if previous:
        candidate_files_collection.delete_one({"_id": previous})
    return _save_status(updated)


def _validated_upload(content: bytes, filename: str) -> tuple[str, str]:
    return validate_document_upload(content, filename, PREBOARDING_MAX_BYTES)


def _check_key(key: str) -> None:
    if key not in {item["key"] for item in PREBOARDING_DOCUMENTS}:
        raise HTTPException(404, "Unknown document.")


# ---------------------------------------------------------------------------
# Candidate portal endpoints
# ---------------------------------------------------------------------------
def _portal_record(token: str) -> tuple[dict, dict]:
    offer = resolve_portal(token)
    if offer.get("status") != "accepted":
        raise HTTPException(409, "Joining formalities open after you accept the offer.")
    record = preboarding_collection.find_one({"application_id": offer["application_id"]}) or ensure_preboarding(offer)
    app = applications_collection.find_one({"_id": offer["application_id"]}, {"conversion": 1}) or {}
    if (app.get("conversion") or {}).get("completed_at"):
        raise HTTPException(409, "Your joining formalities are complete. Please contact HR for any changes.")
    return offer, record


@public_router.put("/portal/{token}/details")
def portal_save_details(token: str, payload: PreboardingDetails):
    offer, record = _portal_record(token)
    if record.get("status") == "verified":
        raise HTTPException(409, "Your details have been verified. Please contact HR for any changes.")
    values = payload.model_dump(mode="json", exclude_unset=True)
    existing = record.get("details") or {}
    # The account number is masked in the portal; an empty value keeps the stored one.
    if not values.get("bank_account_number") and existing.get("bank_account_number"):
        values.pop("bank_account_number", None)
    details = {**existing, **values}
    updated = preboarding_collection.find_one_and_update(
        {"_id": record["_id"]},
        {"$set": {"details": details, "updated_at": utc_now()}, "$push": {"history": {"action": "details_saved", "at": utc_now()}}},
        return_document=ReturnDocument.AFTER,
    )
    _save_status(updated)
    return portal_preboarding_view(offer)


@public_router.post("/portal/{token}/documents/{key}")
async def portal_upload_document(token: str, key: str, file: UploadFile = File(...)):
    _check_key(key)
    offer, record = _portal_record(token)
    if ((record.get("documents") or {}).get(key) or {}).get("status") == "verified":
        raise HTTPException(409, "This document has already been verified.")
    content = await file.read(PREBOARDING_MAX_BYTES + 1)
    filename, mime = _validated_upload(content, file.filename or "")
    _store_file(record, key, content, filename, mime, None)
    return portal_preboarding_view(offer)


@public_router.post("/portal/{token}/submit")
def portal_submit(token: str):
    offer, record = _portal_record(token)
    missing = _missing_details(record.get("details") or {})
    missing_documents = [item["label"] for item in PREBOARDING_DOCUMENTS
                         if item["required"] and ((record.get("documents") or {}).get(item["key"]) or {}).get("status", "missing") in {"missing", "rejected"}]
    if missing or missing_documents:
        raise HTTPException(422, {"message": "Please complete the following before submitting.", "missing": missing + missing_documents})
    now = utc_now()
    updated = preboarding_collection.find_one_and_update(
        {"_id": record["_id"]},
        {"$set": {"submitted_at": now, "updated_at": now}, "$push": {"history": {"action": "submitted", "at": now}}},
        return_document=ReturnDocument.AFTER,
    )
    _save_status(updated)
    app = applications_collection.find_one({"_id": record["application_id"]}, {"owner_id": 1}) or {}
    candidate = candidates_collection.find_one({"_id": record["candidate_id"]}, {"name": 1}) or {}
    _timeline(record["application_id"], None, "Candidate submitted joining documents for verification")
    _notify([app.get("owner_id")], f"Documents submitted: {candidate.get('name')}",
            f"{candidate.get('name')} submitted joining details and documents. Verify them before conversion.",
            f"recruitment:preboarding:{record['_id']}:submitted:{now.strftime('%Y%m%d%H%M%S')}")
    return portal_preboarding_view(offer)


def _ensure_not_converted(record: dict) -> None:
    app = applications_collection.find_one({"_id": record["application_id"]}, {"conversion": 1}) or {}
    if (app.get("conversion") or {}).get("completed_at"):
        # Joining documents were copied to the employee at conversion; later
        # changes here would never reach that record.
        raise HTTPException(409, "This candidate is now an employee. Manage their documents in Employee Documents.")


# ---------------------------------------------------------------------------
# HR / HOD endpoints
# ---------------------------------------------------------------------------
def _hr_record(application_id: str, user: dict) -> tuple[dict, dict]:
    app = applications_collection.find_one({"_id": parse_oid(application_id, "Application")})
    job = jobs_collection.find_one({"_id": app["job_id"]}) if app else None
    visible = visible_job_ids(user) if (is_recruiter(user) or is_hod(user)) else []
    if not app or not job or not (is_recruiter(user) or (visible is not None and job["_id"] in visible)):
        raise HTTPException(404, "Application not found")
    record = preboarding_collection.find_one({"application_id": app["_id"]})
    if not record:
        raise HTTPException(404, "Pre-boarding starts when the candidate accepts the offer.")
    return app, record


@router.get("/applications/{application_id}/preboarding")
def get_preboarding(application_id: str, user: dict = Depends(current_user)):
    app, record = _hr_record(application_id, user)
    cache: dict = {}
    # The HOD tracks progress only; personal and bank details are HR's alone.
    details = serialize(record.get("details") or {}) if is_recruiter(user) else {}
    awaiting_confirmation = bool(record.get("reopened") and record.get("submitted_at"))
    changed_fields = []
    if is_recruiter(user) and record.get("reopened"):
        before, after = record.get("details_at_reopen") or {}, record.get("details") or {}
        changed_fields = [DETAIL_LABELS.get(key, key) for key in sorted(set(before) | set(after)) if before.get(key) != after.get(key)]
    offer = offers_collection.find_one({"_id": record.get("offer_id")}, {"joining_date": 1, "status": 1}) or {}
    return {
        "id": str(record["_id"]),
        "status": record.get("status"),
        "status_label": PREBOARDING_STATUSES.get(record.get("status")),
        "details": details,
        "missing_details": _missing_details(record.get("details") or {}),
        "documents": _document_rows(record, include_files=is_recruiter(user), cache=cache),
        "submitted_at": serialize(record.get("submitted_at")),
        "verified_at": serialize(record.get("verified_at")),
        "joining_date": offer.get("joining_date"),
        "is_hr": is_recruiter(user),  # may view details and files
        "can_review": is_recruiter(user) and not (app.get("conversion") or {}).get("completed_at"),  # may change them
        "conversion": serialize(app.get("conversion")),
        "reopened": bool(record.get("reopened")),
        "awaiting_confirmation": awaiting_confirmation,
        "changed_fields": changed_fields,
    }


@router.post("/preboarding/{preboarding_id}/documents/{key}/review")
def review_document(preboarding_id: str, key: str, payload: ReviewPayload, user: dict = Depends(current_user)):
    _check_key(key)
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can verify documents.")
    record = preboarding_collection.find_one({"_id": parse_oid(preboarding_id, "Pre-boarding")})
    if not record:
        raise HTTPException(404, "Pre-boarding not found")
    _ensure_not_converted(record)
    state = (record.get("documents") or {}).get(key) or {}
    if state.get("status") not in {"uploaded", "verified", "rejected"} or not state.get("file_id"):
        raise HTTPException(409, "This document has not been uploaded.")
    remark = clean_text(payload.remark, 500) or None
    if payload.decision == "reject" and not remark:
        raise HTTPException(422, "Tell the candidate what to fix.")
    status = "verified" if payload.decision == "verify" else "rejected"
    updated = preboarding_collection.find_one_and_update(
        {"_id": record["_id"]},
        {"$set": {f"documents.{key}.status": status, f"documents.{key}.remark": remark,
                  f"documents.{key}.reviewed_by": user_id_of(user), f"documents.{key}.reviewed_at": utc_now(), "updated_at": utc_now()},
         "$push": {"history": {"action": status, "document": key, "by": user_id_of(user), "at": utc_now(), "remark": remark}}},
        return_document=ReturnDocument.AFTER,
    )
    if status == "rejected":
        # The candidate must re-submit after fixing the document.
        updated = preboarding_collection.find_one_and_update({"_id": record["_id"]}, {"$set": {"submitted_at": None}}, return_document=ReturnDocument.AFTER)
        candidate = candidates_collection.find_one({"_id": record["candidate_id"]}) or {}
        label = next(item["label"] for item in PREBOARDING_DOCUMENTS if item["key"] == key)
        if candidate.get("email"):
            mailer.send_in_background([candidate["email"]], "Action needed: please re-upload a joining document",
                                      f"Dear {candidate.get('name')},\n\nPlease re-upload your {label}. Reason: {remark}\n\n"
                                      "Use the personal link from your offer email to upload it again.\n\nRegards,\nHR Team\n")
        _timeline(record["application_id"], user_id_of(user), f"Re-upload requested: {label}", reason=remark)
    saved = _save_status(updated)
    if saved.get("status") == "verified" and record.get("status") != "verified":
        _timeline(record["application_id"], user_id_of(user), "All joining documents verified — ready to convert to employee")
    return get_preboarding(str(record["application_id"]), user)


@router.post("/preboarding/{preboarding_id}/documents/{key}")
async def hr_upload_document(preboarding_id: str, key: str, file: UploadFile = File(...), user: dict = Depends(current_user)):
    """HR uploads a document on the candidate's behalf (e.g. a copy handed over in person)."""
    _check_key(key)
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can upload documents.")
    record = preboarding_collection.find_one({"_id": parse_oid(preboarding_id, "Pre-boarding")})
    if not record:
        raise HTTPException(404, "Pre-boarding not found")
    _ensure_not_converted(record)
    content = await file.read(PREBOARDING_MAX_BYTES + 1)
    filename, mime = _validated_upload(content, file.filename or "")
    _store_file(record, key, content, filename, mime, user_id_of(user))
    return get_preboarding(str(record["application_id"]), user)


@router.get("/preboarding/{preboarding_id}/documents/{key}")
def download_document(preboarding_id: str, key: str, user: dict = Depends(current_user)):
    _check_key(key)
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can open joining documents.")
    record = preboarding_collection.find_one({"_id": parse_oid(preboarding_id, "Pre-boarding")})
    file_id = (((record or {}).get("documents") or {}).get(key) or {}).get("file_id")
    stored = candidate_files_collection.find_one({"_id": file_id}) if file_id else None
    if not stored:
        raise HTTPException(404, "Document not found.")
    return Response(content=bytes(stored["data"]), media_type=stored.get("content_type") or "application/octet-stream", headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(stored.get('file_name') or key)}",
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@router.post("/preboarding/{preboarding_id}/reopen")
def reopen_preboarding(preboarding_id: str, user: dict = Depends(current_user)):
    """Let the candidate edit again after verification (e.g. a changed bank account)."""
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can reopen pre-boarding.")
    record = preboarding_collection.find_one({"_id": parse_oid(preboarding_id, "Pre-boarding")})
    if not record:
        raise HTTPException(404, "Pre-boarding not found")
    _ensure_not_converted(record)
    updated = preboarding_collection.find_one_and_update(
        {"_id": record["_id"]},
        {"$set": {"submitted_at": None, "reopened": True, "details_at_reopen": record.get("details") or {}, "updated_at": utc_now()},
         "$push": {"history": {"action": "reopened", "by": user_id_of(user), "at": utc_now()}}},
        return_document=ReturnDocument.AFTER,
    )
    _save_status(updated)
    return get_preboarding(str(record["application_id"]), user)


@router.post("/preboarding/{preboarding_id}/confirm")
def confirm_preboarding(preboarding_id: str, user: dict = Depends(current_user)):
    """HR re-checked the details (and documents) the candidate changed after a reopen."""
    if not is_recruiter(user):
        raise HTTPException(403, "Only HR Admin can confirm joining details.")
    record = preboarding_collection.find_one({"_id": parse_oid(preboarding_id, "Pre-boarding")})
    if not record:
        raise HTTPException(404, "Pre-boarding not found")
    _ensure_not_converted(record)
    if not record.get("reopened"):
        raise HTTPException(409, "This record is not waiting for confirmation.")
    if not record.get("submitted_at"):
        raise HTTPException(409, "Wait for the candidate to submit their changes.")
    updated = preboarding_collection.find_one_and_update(
        {"_id": record["_id"], "reopened": True},
        {"$set": {"reopened": False, "updated_at": utc_now()}, "$unset": {"details_at_reopen": ""},
         "$push": {"history": {"action": "confirmed", "by": user_id_of(user), "at": utc_now()}}},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(409, "This record was changed by someone else. Refresh and try again.")
    saved = _save_status(updated)
    if saved.get("status") == "verified":
        _timeline(record["application_id"], user_id_of(user), "HR confirmed the candidate's updated joining details")
    return get_preboarding(str(record["application_id"]), user)
