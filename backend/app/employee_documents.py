"""Employee Documents: identity proofs, education certificates, experience letters and other records.

Rules
    * Access: an employee sees only their own documents; HR Admin sees everyone's.
      Reporting Managers and HODs have no access.
    * Every upload, by the employee or by HR, waits for an HR Admin to verify or
      reject it. An HR Admin cannot verify their own documents.
    * A verified document is never deleted. A newer version replaces it only once
      HR verifies the newer one; the old version is then archived (HR can still
      open it).
    * An upload that is awaiting review or rejected can be deleted by its owner or
      by HR, or replaced by a new upload.
    * ID numbers are never stored in full, only in masked form (last 4 characters).
    * Every file view or download is written to an access log.
    * Files live in GridFS (bucket ``employee_document_files``), not in the records.
    * Notifications: an employee's upload notifies their assigned HR Admin (or every
      HR Admin when none is assigned); an HR upload, verification or rejection
      notifies the employee.

Data model
    One record per uploaded file in ``employee_documents``. Versions of the same
    document share a ``lineage``: the document type for types an employee has only
    one of (Aadhaar, PAN, photo...), otherwise the id of the first version. Among
    the active records of a lineage there is at most one in the "verified" lane and
    one in the "pending" lane (awaiting review or rejected); a unique index enforces it.
"""
from __future__ import annotations

import inspect
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import quote

from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import Response
from gridfs import GridFSBucket
from gridfs.errors import NoFile
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from pymongo import ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.db.mongodb import db
from app.employee_details import get_authenticated_user
from app.notifications import create_system_notification
from app.timezone import ORG_TIMEZONE
from app.uploads import DOCUMENT_MAX_BYTES, validate_document_upload

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/employee-documents", tags=["Employee Documents"])

documents_collection = db["employee_documents"]
access_log_collection = db["employee_document_access_log"]
users_collection = db["users"]
candidate_files_collection = db["candidate_files"]
preboarding_collection = db["preboarding"]
files_bucket = GridFSBucket(db, bucket_name="employee_document_files")

HR_ADMIN_ROLE = "hr admin"
NOTIFICATION_VALIDITY = timedelta(days=14)
ACTION_URL = "/documents"

# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------
# "single": an employee keeps one current document of each type in the category.
CATEGORIES: dict[str, dict[str, Any]] = {
    "identity": {"label": "Identity proof", "single": True, "types": {
        "aadhaar": "Aadhaar card", "pan": "PAN card", "passport": "Passport",
        "voter_id": "Voter ID", "driving_licence": "Driving licence",
    }},
    "education": {"label": "Education", "single": False, "types": {
        "class_10": "10th certificate / marksheet", "class_12": "12th certificate / marksheet",
        "diploma": "Diploma certificate", "ug": "Undergraduate degree", "pg": "Postgraduate degree",
        "other_certificate": "Other certificate",
    }},
    "experience": {"label": "Experience", "single": False, "types": {
        "experience_letter": "Experience letter", "relieving_letter": "Relieving letter",
        "payslips": "Payslips", "appointment_letter": "Offer / appointment letter",
    }},
    "address_proof": {"label": "Address proof", "single": True, "types": {"address_proof": "Address proof"}},
    "bank_proof": {"label": "Bank proof", "single": True, "types": {"bank_proof": "Bank proof (cancelled cheque / passbook)"}},
    "photo": {"label": "Photograph", "single": True, "types": {"photo": "Passport-size photograph"}},
    "other": {"label": "Other", "single": False, "types": {"other": "Other document"}},
}
DOC_TYPES: dict[str, dict[str, Any]] = {
    doc_type: {"category": category, "label": label, "single": spec["single"]}
    for category, spec in CATEGORIES.items() for doc_type, label in spec["types"].items()
}
TITLE_REQUIRED_TYPES = {"other_certificate", "other"}

# doc_type -> (pattern, error message)
ID_NUMBER_RULES: dict[str, tuple[str, str]] = {
    "aadhaar": (r"[2-9][0-9]{11}", "Aadhaar number must be 12 digits."),
    "pan": (r"[A-Z]{5}[0-9]{4}[A-Z]", "PAN must use the format ABCDE1234F."),
    "passport": (r"[A-Z][0-9]{7}", "Passport number must look like A1234567."),
    "voter_id": (r"[A-Z]{3}[0-9]{7}", "Voter ID must look like ABC1234567."),
    "driving_licence": (r"[A-Z0-9]{10,20}", "Driving licence number must be 10 to 20 letters or digits."),
}

# The documents every employee must have verified (the pre-boarding required set).
MANDATORY_DOCUMENTS: list[dict[str, Any]] = [
    {"key": "photo", "label": "Passport-size photograph", "doc_types": {"photo"}},
    {"key": "aadhaar", "label": "Aadhaar card", "doc_types": {"aadhaar"}},
    {"key": "pan", "label": "PAN card", "doc_types": {"pan"}},
    {"key": "education", "label": "Education certificate", "doc_types": set(CATEGORIES["education"]["types"])},
    {"key": "bank_proof", "label": "Bank proof", "doc_types": {"bank_proof"}},
]

STATUS_LABELS = {"uploaded": "Awaiting verification", "verified": "Verified", "rejected": "Re-upload requested"}

# Pre-boarding document key -> (doc_type, title)
PREBOARDING_MAP: dict[str, tuple[str, str | None]] = {
    "photo": ("photo", None),
    "aadhaar": ("aadhaar", None),
    "pan": ("pan", None),
    "education": ("other_certificate", "Highest education certificate"),
    "bank_proof": ("bank_proof", None),
    "experience": ("experience_letter", None),
    "payslips": ("payslips", None),
    "address_proof": ("address_proof", None),
}


def utc_now() -> datetime:
    """Current UTC time; patched in tests."""
    return datetime.now(timezone.utc)


def _today() -> date:
    return utc_now().astimezone(ORG_TIMEZONE).date()


def ensure_employee_document_indexes() -> None:
    documents_collection.create_index(
        [("user_id", ASCENDING), ("lineage", ASCENDING), ("lane", ASCENDING)], unique=True,
        name="one_document_per_lane", partialFilterExpression={"state": "active"},
    )
    documents_collection.create_index([("user_id", ASCENDING), ("state", ASCENDING), ("category", ASCENDING)])
    documents_collection.create_index([("state", ASCENDING), ("status", ASCENDING), ("uploaded_at", ASCENDING)])
    documents_collection.create_index(
        [("source.candidate_file_id", ASCENDING)], unique=True, name="preboarding_file_imported_once",
        partialFilterExpression={"source.candidate_file_id": {"$type": "objectId"}},
    )
    access_log_collection.create_index([("user_id", ASCENDING), ("at", DESCENDING)])


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------
def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str):
        value = re.sub(r"\s+", " ", value).strip()
        return value or None
    return value


def mask_id_number(doc_type: str, number: str) -> str:
    if doc_type == "aadhaar":
        return f"XXXX XXXX {number[-4:]}"
    return "X" * (len(number) - 4) + number[-4:]


class DocumentMeta(BaseModel):
    category: str
    doc_type: str
    title: str | None = Field(default=None, max_length=150)
    employer: str | None = Field(default=None, max_length=150)
    id_number: str | None = Field(default=None, max_length=30)
    issue_date: date | None = None
    expiry_date: date | None = None
    replaces: str | None = None

    @field_validator("title", "employer", "id_number", "replaces", mode="before")
    @classmethod
    def _clean(cls, value):
        return _blank_to_none(value)

    @model_validator(mode="after")
    def _check(self):
        spec = DOC_TYPES.get(self.doc_type)
        if self.category not in CATEGORIES or not spec or spec["category"] != self.category:
            raise ValueError("Choose a valid document category and type.")
        if self.category == "experience" and not self.employer:
            raise ValueError("Enter the employer's name for experience documents.")
        if self.doc_type in TITLE_REQUIRED_TYPES and not self.title:
            raise ValueError("Enter a title that describes this document.")
        if self.id_number:
            rule = ID_NUMBER_RULES.get(self.doc_type)
            if not rule:
                raise ValueError("An ID number applies only to identity documents.")
            number = re.sub(r"[\s-]", "", self.id_number).upper()
            if not re.fullmatch(rule[0], number):
                raise ValueError(rule[1])
            # Keep only the masked form; the full number is never stored.
            self.id_number = mask_id_number(self.doc_type, number)
        if self.issue_date and self.issue_date > _today():
            raise ValueError("Issue date cannot be in the future.")
        if self.issue_date and self.expiry_date and self.expiry_date < self.issue_date:
            raise ValueError("Expiry date cannot be before the issue date.")
        return self


class ReviewPayload(BaseModel):
    decision: Literal["verify", "reject"]
    remark: str | None = Field(default=None, max_length=500)

    @field_validator("remark", mode="before")
    @classmethod
    def _clean(cls, value):
        return _blank_to_none(value)


# ---------------------------------------------------------------------------
# Access helpers
# ---------------------------------------------------------------------------
def current_user(authorization: str | None = Header(default=None)) -> dict:
    return get_authenticated_user(authorization)


def _uid(user: dict) -> str:
    return str(user["_id"])


def is_hr_admin(user: dict | None) -> bool:
    return str((user or {}).get("role", "")).strip().casefold() == HR_ADMIN_ROLE


def _oid(value: str, what: str) -> ObjectId:
    if not ObjectId.is_valid(str(value or "")):
        raise HTTPException(404, f"{what} not found.")
    return ObjectId(value)


def _employee(user_id: str) -> dict:
    employee = users_collection.find_one({"_id": _oid(user_id, "Employee")}, {"name": 1, "employee_id": 1, "role": 1, "is_active": 1})
    if not employee:
        raise HTTPException(404, "Employee not found.")
    return employee


def _authorize(actor: dict, user_id: str) -> str:
    """Return "self" or "hr", or refuse."""
    if _uid(actor) == user_id:
        return "self"
    if is_hr_admin(actor):
        return "hr"
    raise HTTPException(403, "You can only view your own documents.")


def _log_access(actor: dict, record: dict, action: str) -> None:
    access_log_collection.insert_one({
        "user_id": record["user_id"], "document_id": record["_id"], "action": action,
        "doc_type": record.get("doc_type"), "file_name": record.get("file_name"),
        "actor_id": _uid(actor), "actor_name": actor.get("name"), "actor_role": actor.get("role"), "at": utc_now(),
    })


def _hr_reviewers(user_id: str) -> list[str]:
    """The employee's assigned HR Admin, or every active HR Admin when none is assigned."""
    owner = users_collection.find_one({"_id": _oid(user_id, "Employee")}, {"hr_admin_id": 1}) or {}
    assigned = str(owner.get("hr_admin_id") or "")
    if ObjectId.is_valid(assigned) and assigned != user_id:
        hr = users_collection.find_one({"_id": ObjectId(assigned), "is_active": True}, {"role": 1})
        if is_hr_admin(hr):
            return [assigned]
    admins = users_collection.find(
        {"is_active": True, "role": {"$regex": r"^\s*hr admin\s*$", "$options": "i"}}, {"_id": 1})
    return [str(a["_id"]) for a in admins if str(a["_id"]) != user_id]


def _notify(user_ids: list[str], title: str, message: str, event_key: str) -> None:
    """Best effort: a notification failure never undoes the document action."""
    if not user_ids:
        return
    try:
        # Older versions of the notification service cannot store a link.
        link = {"action_url": ACTION_URL} if "action_url" in inspect.signature(create_system_notification).parameters else {}
        create_system_notification(title=title, message=message, validity=NOTIFICATION_VALIDITY,
                                   event_key=event_key, user_ids=user_ids, **link)
    except Exception:  # noqa: BLE001
        logger.exception("Employee document notification failed (%s)", event_key)


def _describe(record: dict) -> str:
    label = DOC_TYPES.get(record.get("doc_type"), {}).get("label", "document")
    return f"{label} ({record['title']})" if record.get("title") else label


def _delete_file(file_id: Any) -> None:
    if not file_id:
        return
    try:
        files_bucket.delete(file_id)
    except NoFile:
        pass


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------
def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    return value


def _serialize(record: dict, actor: dict, *, has_verified_version: bool = False) -> dict:
    hr = is_hr_admin(actor)
    own = record["user_id"] == _uid(actor)
    pending = record.get("state") == "active" and record.get("lane") == "pending"
    expiry = record.get("expiry_date")
    spec = DOC_TYPES.get(record.get("doc_type"), {})
    row = {
        "id": str(record["_id"]),
        "user_id": record["user_id"],
        "category": record.get("category"),
        "category_label": CATEGORIES.get(record.get("category"), {}).get("label"),
        "doc_type": record.get("doc_type"),
        "doc_type_label": spec.get("label"),
        "lineage": record.get("lineage"),
        "title": record.get("title"),
        "employer": record.get("employer"),
        "id_number_masked": record.get("id_number_masked"),
        "issue_date": record.get("issue_date"),
        "expiry_date": expiry,
        "is_expired": bool(expiry and expiry < _today().isoformat()),
        "status": record.get("status"),
        "status_label": STATUS_LABELS.get(record.get("status")),
        "remark": record.get("remark"),
        "state": record.get("state"),
        "file_name": record.get("file_name"),
        "content_type": record.get("content_type"),
        "size": record.get("size"),
        "uploaded_at": _iso(record.get("uploaded_at")),
        "uploaded_by_role": record.get("uploaded_by_role"),
        "reviewed_at": _iso(record.get("reviewed_at")),
        "archived_at": _iso(record.get("archived_at")),
        "source": (record.get("source") or {}).get("type"),
        # A pending upload that will replace the verified version once HR verifies it.
        "replaces_verified": bool(pending and has_verified_version),
        "can_delete": bool(pending and (own or hr)),
        "can_review": bool(hr and not own and pending and record.get("status") in {"uploaded", "rejected"}),
    }
    if hr:
        row["uploaded_by"] = record.get("uploaded_by")
        row["reviewed_by"] = record.get("reviewed_by")
        row["superseded_by"] = str(record["superseded_by"]) if record.get("superseded_by") else None
        row["history"] = [{**item, "at": _iso(item.get("at"))} for item in record.get("history") or []]
    return row


def _checklist(records: list[dict]) -> list[dict]:
    rows = []
    for item in MANDATORY_DOCUMENTS:
        statuses = {r.get("status") for r in records if r.get("state") == "active" and r.get("doc_type") in item["doc_types"]}
        status = next((s for s in ("verified", "uploaded", "rejected") if s in statuses), "missing")
        rows.append({"key": item["key"], "label": item["label"], "status": status,
                     "status_label": STATUS_LABELS.get(status, "Not uploaded")})
    return rows


def list_documents(user_id: str, actor: dict, include_archived: bool = False) -> dict:
    viewer = _authorize(actor, user_id)
    employee = _employee(user_id)
    query: dict[str, Any] = {"user_id": user_id}
    if not (include_archived and viewer == "hr"):
        query["state"] = "active"
    records = list(documents_collection.find(query, {"history": 0} if viewer != "hr" else None).sort("uploaded_at", ASCENDING))
    verified_lineages = {r["lineage"] for r in records if r.get("state") == "active" and r.get("status") == "verified"}
    checklist = _checklist(records)
    return {
        "employee": {"id": user_id, "name": employee.get("name"), "employee_id": employee.get("employee_id")},
        "documents": [_serialize(r, actor, has_verified_version=r.get("lineage") in verified_lineages) for r in records],
        "checklist": checklist,
        "mandatory_complete": all(row["status"] == "verified" for row in checklist),
    }


# ---------------------------------------------------------------------------
# Core actions
# ---------------------------------------------------------------------------
def save_upload(employee: dict, actor: dict, content: bytes, filename: str, meta: DocumentMeta) -> dict:
    """Store a new document (or a new version of one) awaiting HR verification."""
    user_id = str(employee["_id"])
    viewer = _authorize(actor, user_id)
    filename, mime = validate_document_upload(content, filename, DOCUMENT_MAX_BYTES)
    new_id = ObjectId()
    if DOC_TYPES[meta.doc_type]["single"]:
        lineage = meta.doc_type
    elif meta.replaces:
        target = documents_collection.find_one({"_id": _oid(meta.replaces, "Document"), "user_id": user_id, "state": "active"})
        if not target:
            raise HTTPException(404, "The document you are replacing was not found.")
        if target.get("category") != meta.category:
            raise HTTPException(422, "A replacement must be in the same category as the original document.")
        lineage = target["lineage"]
    else:
        lineage = str(new_id)

    now = utc_now()
    file_id = files_bucket.upload_from_stream(filename, content, metadata={"user_id": user_id, "content_type": mime})
    # A new upload replaces any version of this document still awaiting review or rejected.
    replaced = documents_collection.find_one_and_delete(
        {"user_id": user_id, "lineage": lineage, "state": "active", "lane": "pending"})
    history = list((replaced or {}).get("history") or [])
    history.append({"action": "uploaded", "by": _uid(actor), "at": now, "file_name": filename,
                    **({"replaced_pending_file": replaced.get("file_name")} if replaced else {})})
    record = {
        "_id": new_id, "user_id": user_id, "category": meta.category, "doc_type": meta.doc_type, "lineage": lineage,
        "title": meta.title, "employer": meta.employer, "id_number_masked": meta.id_number,
        "issue_date": meta.issue_date.isoformat() if meta.issue_date else None,
        "expiry_date": meta.expiry_date.isoformat() if meta.expiry_date else None,
        "state": "active", "lane": "pending", "status": "uploaded", "remark": None,
        "file_id": file_id, "file_name": filename, "content_type": mime, "size": len(content),
        "uploaded_by": _uid(actor), "uploaded_by_role": viewer, "uploaded_at": now,
        "reviewed_by": None, "reviewed_at": None,
        "source": {"type": "hr" if viewer == "hr" else "self"},
        "history": history,
    }
    try:
        documents_collection.insert_one(record)
    except DuplicateKeyError:
        _delete_file(file_id)
        raise HTTPException(409, "Another upload of this document is in progress. Please try again.") from None
    if replaced:
        _delete_file(replaced.get("file_id"))
    if viewer == "self":
        _notify(_hr_reviewers(user_id), f"Document to verify: {employee.get('name') or 'Employee'}",
                f"{employee.get('name') or 'An employee'} uploaded {_describe(record)}. Please verify it.",
                f"employee-document:{new_id}:uploaded")
    else:
        _notify([user_id], "HR added a document to your records",
                f"HR uploaded your {_describe(record)}. It will appear as verified once checked.",
                f"employee-document:{new_id}:hr-uploaded")
    has_verified = bool(documents_collection.find_one(
        {"user_id": user_id, "lineage": lineage, "state": "active", "status": "verified"}, {"_id": 1}))
    return _serialize(record, actor, has_verified_version=has_verified)


def _parse_meta(**values: Any) -> DocumentMeta:
    try:
        return DocumentMeta(**values)
    except ValidationError as error:
        message = error.errors()[0].get("msg", "Invalid document details.")
        raise HTTPException(422, message.removeprefix("Value error, ")) from None


async def _read_upload(file: UploadFile) -> bytes:
    return await file.read(DOCUMENT_MAX_BYTES + 1)


def review_document(doc_id: str, payload: ReviewPayload, actor: dict) -> dict:
    if not is_hr_admin(actor):
        raise HTTPException(403, "Only HR Admin can verify documents.")
    record = documents_collection.find_one({"_id": _oid(doc_id, "Document")})
    if not record or record.get("state") != "active" or record.get("lane") != "pending":
        raise HTTPException(409, "This document is not awaiting review.")
    if record["user_id"] == _uid(actor):
        raise HTTPException(403, "Another HR Admin must verify your own documents.")
    now = utc_now()
    entry = {"by": _uid(actor), "at": now, "remark": payload.remark}
    if payload.decision == "reject":
        if not payload.remark:
            raise HTTPException(422, "Explain what the employee needs to fix.")
        updated = documents_collection.find_one_and_update(
            {"_id": record["_id"], "state": "active", "lane": "pending", "status": "uploaded"},
            {"$set": {"status": "rejected", "remark": payload.remark, "reviewed_by": _uid(actor), "reviewed_at": now},
             "$push": {"history": {"action": "rejected", **entry}}},
            return_document=ReturnDocument.AFTER,
        )
        if not updated:
            raise HTTPException(409, "This document has already been reviewed.")
        _notify([updated["user_id"]], "Please re-upload a document",
                f"HR could not verify your {_describe(updated)}. Reason: {payload.remark}",
                f"employee-document:{updated['_id']}:rejected")
        return _serialize(updated, actor)

    # Claim the document first so two reviewers cannot both verify it.
    claimed = documents_collection.find_one_and_update(
        {"_id": record["_id"], "state": "active", "lane": "pending", "status": {"$in": ["uploaded", "rejected"]}},
        {"$set": {"status": "verified", "lane": "verifying", "remark": payload.remark,
                  "reviewed_by": _uid(actor), "reviewed_at": now},
         "$push": {"history": {"action": "verified", **entry}}},
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        raise HTTPException(409, "This document has already been reviewed.")
    documents_collection.update_many(
        {"user_id": claimed["user_id"], "lineage": claimed["lineage"], "state": "active", "lane": "verified"},
        {"$set": {"state": "archived", "archived_at": now, "superseded_by": claimed["_id"]},
         "$push": {"history": {"action": "archived", "by": _uid(actor), "at": now}}},
    )
    updated = documents_collection.find_one_and_update(
        {"_id": claimed["_id"]}, {"$set": {"lane": "verified"}}, return_document=ReturnDocument.AFTER)
    _notify([updated["user_id"]], "Document verified", f"HR verified your {_describe(updated)}.",
            f"employee-document:{updated['_id']}:verified")
    return _serialize(updated, actor)


def delete_document(doc_id: str, actor: dict) -> dict:
    record = documents_collection.find_one({"_id": _oid(doc_id, "Document")})
    if not record:
        raise HTTPException(404, "Document not found.")
    _authorize(actor, record["user_id"])
    if record.get("state") != "active" or record.get("lane") != "pending":
        raise HTTPException(409, "A verified document cannot be deleted. Upload a newer version instead.")
    deleted = documents_collection.find_one_and_delete({"_id": record["_id"], "state": "active", "lane": "pending"})
    if not deleted:
        raise HTTPException(409, "This document was reviewed in the meantime. Refresh and try again.")
    _delete_file(deleted.get("file_id"))
    _log_access(actor, deleted, "deleted")
    return {"deleted": True, "id": doc_id}


def open_document_file(doc_id: str, actor: dict) -> tuple[dict, bytes]:
    record = documents_collection.find_one({"_id": _oid(doc_id, "Document")}, {"history": 0})
    if not record:
        raise HTTPException(404, "Document not found.")
    viewer = _authorize(actor, record["user_id"])
    if viewer == "self" and record.get("state") != "active":
        raise HTTPException(404, "Document not found.")
    try:
        content = files_bucket.open_download_stream(record["file_id"]).read()
    except NoFile:
        raise HTTPException(404, "The file for this document is missing.") from None
    _log_access(actor, record, "viewed")
    return record, content


# ---------------------------------------------------------------------------
# Pre-boarding import
# ---------------------------------------------------------------------------
def import_preboarding_documents(user_id: str | None = None) -> int:
    """Copy joining documents of converted candidates into their employee records.

    Safe to run repeatedly: each pre-boarding file is imported at most once.
    Returns the number of documents imported.
    """
    query: dict[str, Any] = {"kind": {"$regex": "^preboarding:"}, "employee_user_id": user_id or {"$type": "string"}}
    imported = 0
    for stored in candidate_files_collection.find(query):
        key = str(stored.get("kind", "")).split(":", 1)[1]
        mapping = PREBOARDING_MAP.get(key)
        owner = str(stored.get("employee_user_id") or "")
        if not mapping or not ObjectId.is_valid(owner):
            continue
        if documents_collection.find_one({"source.candidate_file_id": stored["_id"]}, {"_id": 1}):
            continue
        doc_type, title = mapping
        preboarding = preboarding_collection.find_one({"candidate_id": stored.get("candidate_id")}, {"documents": 1}) or {}
        state = ((preboarding.get("documents") or {}).get(key) or {})
        if state.get("file_id") and state["file_id"] != stored["_id"]:
            continue  # an older file that was replaced during pre-boarding
        status = state.get("status") if state.get("status") in {"verified", "rejected"} else "uploaded"
        new_id = ObjectId()
        content = bytes(stored.get("data") or b"")
        if not content:
            continue
        now = utc_now()
        file_id = files_bucket.upload_from_stream(
            stored.get("file_name") or key, content, metadata={"user_id": owner, "content_type": stored.get("content_type")})
        record = {
            "_id": new_id, "user_id": owner, "category": DOC_TYPES[doc_type]["category"], "doc_type": doc_type,
            "lineage": doc_type if DOC_TYPES[doc_type]["single"] else str(new_id),
            "title": title, "employer": None, "id_number_masked": None, "issue_date": None, "expiry_date": None,
            "state": "active", "lane": "verified" if status == "verified" else "pending", "status": status,
            "remark": state.get("remark"), "file_id": file_id, "file_name": stored.get("file_name"),
            "content_type": stored.get("content_type"), "size": len(content),
            "uploaded_by": stored.get("uploaded_by"), "uploaded_by_role": "preboarding",
            "uploaded_at": stored.get("uploaded_at") or now,
            "reviewed_by": state.get("reviewed_by"), "reviewed_at": state.get("reviewed_at"),
            "source": {"type": "preboarding", "candidate_file_id": stored["_id"]},
            "history": [{"action": "imported_from_preboarding", "by": None, "at": now, "status": status}],
        }
        try:
            documents_collection.insert_one(record)
        except DuplicateKeyError:
            # Already imported, or the employee already has this document in the same state.
            _delete_file(file_id)
            continue
        imported += 1
    return imported


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@router.get("/catalog")
def get_catalog(user: dict = Depends(current_user)):
    return {
        "categories": [
            {"key": key, "label": spec["label"], "single": spec["single"],
             "types": [{"key": t, "label": label, "id_number": t in ID_NUMBER_RULES,
                        "title_required": t in TITLE_REQUIRED_TYPES} for t, label in spec["types"].items()],
             "employer_required": key == "experience"}
            for key, spec in CATEGORIES.items()
        ],
        "mandatory": [{"key": item["key"], "label": item["label"]} for item in MANDATORY_DOCUMENTS],
        "max_bytes": DOCUMENT_MAX_BYTES,
        "accepted": ["application/pdf", "image/jpeg", "image/png"],
        "is_hr_admin": is_hr_admin(user),
    }


@router.get("/me")
def get_my_documents(user: dict = Depends(current_user)):
    return list_documents(_uid(user), user)


@router.post("/me")
async def upload_my_document(
    file: UploadFile = File(...),
    category: str = Form(...),
    doc_type: str = Form(...),
    title: str | None = Form(default=None),
    employer: str | None = Form(default=None),
    id_number: str | None = Form(default=None),
    issue_date: date | None = Form(default=None),
    expiry_date: date | None = Form(default=None),
    replaces: str | None = Form(default=None),
    user: dict = Depends(current_user),
):
    meta = _parse_meta(category=category, doc_type=doc_type, title=title, employer=employer, id_number=id_number,
                       issue_date=issue_date, expiry_date=expiry_date, replaces=replaces)
    return save_upload(user, user, await _read_upload(file), file.filename or "", meta)


@router.get("/pending")
def get_pending_documents(limit: int = Query(default=200, ge=1, le=500), user: dict = Depends(current_user)):
    """HR review queue: uploads awaiting verification, oldest first."""
    if not is_hr_admin(user):
        raise HTTPException(403, "Only HR Admin can review documents.")
    records = list(documents_collection.find({"state": "active", "status": "uploaded"}, {"history": 0})
                   .sort("uploaded_at", ASCENDING).limit(limit))
    ids = {ObjectId(r["user_id"]) for r in records if ObjectId.is_valid(r["user_id"])}
    people = {str(p["_id"]): p for p in users_collection.find({"_id": {"$in": list(ids)}}, {"name": 1, "employee_id": 1})}
    verified = {(r["user_id"], r["lineage"]) for r in documents_collection.find(
        {"state": "active", "status": "verified", "lineage": {"$in": [r["lineage"] for r in records]}}, {"user_id": 1, "lineage": 1})}
    rows = []
    for record in records:
        row = _serialize(record, user, has_verified_version=(record["user_id"], record["lineage"]) in verified)
        person = people.get(record["user_id"]) or {}
        row["employee"] = {"id": record["user_id"], "name": person.get("name"), "employee_id": person.get("employee_id")}
        rows.append(row)
    return {"documents": rows, "count": len(rows)}


@router.get("/employees/{user_id}")
def get_employee_documents(user_id: str, include_archived: bool = False, user: dict = Depends(current_user)):
    return list_documents(user_id, user, include_archived)


@router.post("/employees/{user_id}")
async def upload_employee_document(
    user_id: str,
    file: UploadFile = File(...),
    category: str = Form(...),
    doc_type: str = Form(...),
    title: str | None = Form(default=None),
    employer: str | None = Form(default=None),
    id_number: str | None = Form(default=None),
    issue_date: date | None = Form(default=None),
    expiry_date: date | None = Form(default=None),
    replaces: str | None = Form(default=None),
    user: dict = Depends(current_user),
):
    """HR uploads a document on an employee's behalf (e.g. a copy handed over in person)."""
    if not is_hr_admin(user):
        raise HTTPException(403, "Only HR Admin can upload documents for other employees.")
    employee = _employee(user_id)
    meta = _parse_meta(category=category, doc_type=doc_type, title=title, employer=employer, id_number=id_number,
                       issue_date=issue_date, expiry_date=expiry_date, replaces=replaces)
    return save_upload(employee, user, await _read_upload(file), file.filename or "", meta)


@router.get("/employees/{user_id}/access-log")
def get_access_log(user_id: str, limit: int = Query(default=200, ge=1, le=1000), user: dict = Depends(current_user)):
    if not is_hr_admin(user):
        raise HTTPException(403, "Only HR Admin can view the document access log.")
    _employee(user_id)
    rows = access_log_collection.find({"user_id": user_id}, {"_id": 0}).sort("at", DESCENDING).limit(limit)
    return {"entries": [{**row, "document_id": str(row.get("document_id")), "at": _iso(row.get("at"))} for row in rows]}


@router.post("/{doc_id}/review")
def review_document_route(doc_id: str, payload: ReviewPayload, user: dict = Depends(current_user)):
    return review_document(doc_id, payload, user)


@router.delete("/{doc_id}")
def delete_document_route(doc_id: str, user: dict = Depends(current_user)):
    return delete_document(doc_id, user)


@router.get("/{doc_id}/file")
def download_document_route(doc_id: str, user: dict = Depends(current_user)):
    record, content = open_document_file(doc_id, user)
    return Response(content=content, media_type=record.get("content_type") or "application/octet-stream", headers={
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(record.get('file_name') or 'document')}",
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })
