"""A second face template for the employee's other kind of device.

An employee registers their face once (the main template). A phone camera
and a laptop webcam see a face differently (lens, angle, light), so the main
template can match poorly on the other kind of device. The employee may
register one more template for the other device type:

* "phone"  - the Android/iOS app or a mobile browser,
* "laptop" - a desktop/laptop browser.

The new template is recorded with the same two-turn liveness capture as the
main registration and stays *pending* until HR Admin approves it, after
comparing its photo with the main registration photo. (Anyone who knows the
employee's password could otherwise add their own face.) Once approved, face
verification on that device type matches against it as well as the main
template, with unchanged limits.

This module does not import app.attendance at module level (attendance
imports it); routes import it when called.
"""

from __future__ import annotations

import base64
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from bson import ObjectId
from fastapi import APIRouter, Header, HTTPException, status
from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.db.mongodb import db
from app.wfh_biometrics import (
    FACE_FRAME_MAX_DISTANCE,
    FACE_MATCH_TOLERANCE,
    decode_frames,
    decrypt_face_photo,
    encrypt_face_photo,
    encrypt_face_template,
    template_distance,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/attendance/wfh/face-devices", tags=["WFH Face Devices"])

wfh_face_device_templates_collection = db["wfh_face_device_templates"]
users_collection = db["users"]
leave_notifications_collection = db["leave_notifications"]
notification_sequences_collection = db["notification_sequences"]

DEVICE_CLASSES = ("phone", "laptop")
DEVICE_LABELS = {"phone": "phone", "laptop": "laptop / desktop"}
PLATFORM_DEVICE_CLASS = {
    "android-app": "phone",
    "ios-app": "phone",
    "web-mobile": "phone",
    "web-desktop": "laptop",
}
OPEN_STATUSES = ("pending", "active")


def device_class_for(platform: Any) -> str | None:
    return PLATFORM_DEVICE_CLASS.get(platform) if isinstance(platform, str) else None


def ensure_wfh_face_device_indexes() -> None:
    # One pending or active template per employee and device type.
    wfh_face_device_templates_collection.create_index(
        [("user_id", 1), ("device_class", 1)],
        unique=True,
        partialFilterExpression={"status": {"$in": list(OPEN_STATUSES)}},
        name="uq_open_face_device_template",
    )
    wfh_face_device_templates_collection.create_index([("status", 1), ("created_at", 1)])


def active_device_template(user_id: str, device_class: str | None) -> bytes | None:
    if device_class not in DEVICE_CLASSES:
        return None
    record = wfh_face_device_templates_collection.find_one(
        {"user_id": user_id, "device_class": device_class, "status": "active"},
        {"template_encrypted": 1},
    )
    return (record or {}).get("template_encrypted")


def device_templates_summary(user_id: str) -> list[dict[str, Any]]:
    """Per device type: the latest template's status (for the employee page)."""
    latest: dict[str, dict[str, Any]] = {}
    for record in wfh_face_device_templates_collection.find(
        {"user_id": user_id}, {"template_encrypted": 0, "photo_encrypted": 0},
    ).sort("created_at", 1):
        latest[record["device_class"]] = record
    return [
        {
            "device_class": device_class,
            "status": record.get("status"),
            "created_at": _iso(record.get("created_at")),
            "decided_at": _iso(record.get("decided_at")),
            "decision_remarks": record.get("decision_remarks"),
        }
        for device_class, record in latest.items()
    ]


# For registrations made before the device type was recorded: suggest a
# second registration only where the face check has failed recently.
SUGGEST_AFTER_FAILURES_WITHIN_DAYS = 14


def suggested_device_classes(user_id: str, primary_device_class: str | None) -> list[str]:
    """Device types on which the employee should be offered a registration.

    Known main device type: the other type. Unknown (registered before 24 Dec
    2026): the types with a face-match failure in the last 14 days, so
    employees are not asked to register on the device they already use.
    """
    if primary_device_class in DEVICE_CLASSES:
        return [item for item in DEVICE_CLASSES if item != primary_device_class]
    from app.wfh_face_attempts import wfh_face_attempts_collection

    since = datetime.now(timezone.utc) - timedelta(days=SUGGEST_AFTER_FAILURES_WITHIN_DAYS)
    platforms = wfh_face_attempts_collection.distinct(
        "client_platform", {"user_id": user_id, "failed_stage": "face_match", "started_at": {"$gte": since}},
    )
    return [item for item in DEVICE_CLASSES if any(device_class_for(platform) == item for platform in platforms)]


def delete_device_templates(user_id: str) -> int:
    """Used when HR Admin resets the employee's face registration."""
    return wfh_face_device_templates_collection.delete_many({"user_id": user_id}).deleted_count


def _iso(value: Any) -> str | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _photo_url(encrypted: bytes | None) -> str | None:
    if not encrypted:
        return None
    try:
        return "data:image/jpeg;base64," + base64.b64encode(decrypt_face_photo(encrypted)).decode("ascii")
    except (RuntimeError, ValueError):
        logger.warning("A stored face photograph could not be opened.")
        return None


def similarity_label(distance: Any) -> str:
    if not isinstance(distance, (int, float)):
        return "unknown"
    if distance <= FACE_MATCH_TOLERANCE:
        return "likely_same"
    if distance <= FACE_FRAME_MAX_DISTANCE:
        return "uncertain"
    return "likely_different"


def _notify(recipient_id: str, title: str, message: str, template_id: str) -> None:
    """Same Leave notification collection and UI as the other WFH requests."""
    try:
        if not ObjectId.is_valid(recipient_id):
            return
        recipient = users_collection.find_one({"_id": ObjectId(recipient_id)}, {"name": 1, "employee_id": 1})
        if not recipient:
            return
        sequence = notification_sequences_collection.find_one_and_update(
            {"_id": "leave_notification"}, {"$inc": {"value": 1}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        leave_notifications_collection.insert_one({
            "leave_notification_id": f"L{int(sequence['value']):03d}",
            "recipient_user_id": recipient_id,
            "employee_name": recipient.get("name"),
            "employee_id": recipient.get("employee_id"),
            "leave_request_id": None,
            "permission_request_id": None,
            "wfh_face_device_template_id": template_id,
            "related_user_id": recipient_id,
            "related_user_name": recipient.get("name"),
            "notification_type": "wfh_face_device", "title": title, "message": message,
            "is_read": False, "is_starred": False, "is_deleted": False,
            "created_at": datetime.now(timezone.utc), "expires_at": None,
            "read_at": None, "deleted_at": None,
        })
    except Exception:  # noqa: BLE001 - the saved template stays authoritative
        logger.exception("Could not notify %s about face device template %s", recipient_id, template_id)


def _hr_admin_ids(user: dict[str, Any]) -> list[str]:
    from app import leave

    try:
        return [str(leave._resolve_stage_approver(user, "hr_admin", "WFH face registration")["_id"])]
    except HTTPException:
        return [
            str(item["_id"])
            for item in users_collection.find(
                {"is_active": True, "role": {"$regex": "^hr[ _]admin$", "$options": "i"}}, {"_id": 1}
            )
        ]


def _audit(actor: dict[str, Any], action: str, template_id: str, details: dict[str, Any] | None = None) -> None:
    try:
        now = datetime.now(timezone.utc)
        db["audit_logs"].insert_one({
            "user_id": str(actor["_id"]), "action": action, "entity": "wfh_face_device_template",
            "entity_id": template_id, "details": details or {}, "timestamp": now, "created_at": now,
        })
    except Exception:  # noqa: BLE001
        logger.exception("Could not write the audit log for face device template %s", template_id)


# ---------------------------------------------------------------------------
# Employee
# ---------------------------------------------------------------------------

class FaceDevicePayload(BaseModel):
    challenge_id: str = Field(min_length=20, max_length=100)
    frames: list[str] = Field(min_length=8, max_length=24)
    attempt_id: str | None = Field(default=None, max_length=64)
    client_elapsed_ms: float | None = Field(default=None, ge=0)
    client_platform: str | None = Field(default=None, max_length=20)
    capture_mode: Literal["guided", "timed"] | None = None


@router.post("/register")
def register_face_device(
    body: FaceDevicePayload,
    authorization: str | None = Header(default=None),
):
    """Record a face template for this device type, pending HR Admin approval."""
    from app import attendance

    user = attendance._require_wfh_employee(authorization)
    attendance._assert_wfh_email_scope(authorization, "register_device")
    with attendance._tracked_wfh_attempt(user, "register_device", body, record_success=True) as tracker:
        result = _register(attendance, user, body, tracker)
    return result


def _register(attendance: Any, user: dict[str, Any], body: Any, tracker: dict[str, Any]) -> dict[str, Any]:
    user_id = str(user["_id"])
    device_class = device_class_for(body.client_platform)
    if not device_class:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "This device type could not be recognised. Update the app and try again.")
    primary = attendance.wfh_face_templates_collection.find_one(
        {"user_id": user_id}, {"template_encrypted": 1, "photo_encrypted": 1, "device_class": 1},
    )
    if not primary:
        raise HTTPException(status.HTTP_409_CONFLICT, "Register your face first.")
    if primary.get("device_class") == device_class:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Your face is already registered on a {DEVICE_LABELS[device_class]}.")
    existing = wfh_face_device_templates_collection.find_one(
        {"user_id": user_id, "device_class": device_class, "status": {"$in": list(OPEN_STATUSES)}}, {"status": 1},
    )
    if existing:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Your {DEVICE_LABELS[device_class]} face registration is already "
            f"{'waiting for HR Admin approval' if existing['status'] == 'pending' else 'approved'}.",
        )

    tracker["stage"] = "challenge_expired"
    challenge = attendance._consume_wfh_face_challenge(user_id, body.challenge_id, "register_device")
    tracker["stage"] = "server"
    template = attendance._decode_and_verify_face(body.frames, challenge["actions"], "")
    if template is None:
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, "Face registration failed. Please try again.")
    try:
        distance = round(template_distance(template, primary["template_encrypted"]), 4)
        encrypted_template = encrypt_face_template(template)
        encrypted_photo = encrypt_face_photo(decode_frames(body.frames)[-1])
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    now = datetime.now(timezone.utc)
    try:
        inserted = wfh_face_device_templates_collection.insert_one({
            "user_id": user_id,
            "employee_id": user.get("employee_id", ""),
            "device_class": device_class,
            "client_platform": body.client_platform,
            "template_encrypted": encrypted_template,
            "photo_encrypted": encrypted_photo,
            "distance_to_primary": distance,
            "status": "pending",
            "created_at": now,
            "updated_at": now,
        })
    except DuplicateKeyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "A face registration for this device type already exists.") from exc
    template_id = str(inserted.inserted_id)
    name = f"{user.get('name') or 'An employee'} ({user.get('employee_id') or 'no employee ID'})"
    for admin_id in _hr_admin_ids(user):
        _notify(admin_id, "WFH Face Registration for a New Device",
                f"{name} registered their face on a {DEVICE_LABELS[device_class]}. Compare it with their main registration "
                "photo and approve or reject it in WFH Settings.", template_id)
    _audit(user, "WFH_FACE_DEVICE_REGISTERED", template_id, {"device_class": device_class, "distance_to_primary": distance})
    return {"device_class": device_class, "status": "pending", "id": template_id}


@router.get("/mine")
def my_face_devices(authorization: str | None = Header(default=None)):
    from app import attendance

    user = attendance._require_wfh_employee(authorization, require_wfh_enabled=False)
    primary = attendance.wfh_face_templates_collection.find_one({"user_id": str(user["_id"])}, {"device_class": 1})
    return {
        "primary_registered": primary is not None,
        "primary_device_class": (primary or {}).get("device_class"),
        "devices": device_templates_summary(str(user["_id"])),
    }


# ---------------------------------------------------------------------------
# HR Admin
# ---------------------------------------------------------------------------

def _admin_item(record: dict[str, Any], person: dict[str, Any] | None, with_photos: bool) -> dict[str, Any]:
    item = {
        "id": str(record["_id"]),
        "user_id": record.get("user_id"),
        "employee_name": (person or {}).get("name", ""),
        "employee_id": (person or {}).get("employee_id") or record.get("employee_id", ""),
        "device_class": record.get("device_class"),
        "device_label": DEVICE_LABELS.get(record.get("device_class"), record.get("device_class")),
        "client_platform": record.get("client_platform"),
        "status": record.get("status"),
        "distance_to_primary": record.get("distance_to_primary"),
        "similarity": similarity_label(record.get("distance_to_primary")),
        "created_at": _iso(record.get("created_at")),
        "decided_at": _iso(record.get("decided_at")),
        "decision_remarks": record.get("decision_remarks"),
    }
    if with_photos:
        from app import attendance

        primary = attendance.wfh_face_templates_collection.find_one({"user_id": record.get("user_id")}, {"photo_encrypted": 1})
        item["photograph_data_url"] = _photo_url(record.get("photo_encrypted"))
        item["primary_photograph_data_url"] = _photo_url((primary or {}).get("photo_encrypted"))
    return item


def device_templates_for_admin(user_id: str) -> list[dict[str, Any]]:
    """Every device template of one employee, newest first, with photos."""
    person = users_collection.find_one({"_id": ObjectId(user_id)}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(user_id) else None
    return [
        _admin_item(record, person, with_photos=True)
        for record in wfh_face_device_templates_collection.find({"user_id": user_id}, {"template_encrypted": 0}).sort("created_at", -1)
    ]


@router.get("/pending")
def pending_face_devices(authorization: str | None = Header(default=None)):
    from app import attendance

    attendance._require_wfh_admin(authorization)
    records = list(wfh_face_device_templates_collection.find({"status": "pending"}, {"template_encrypted": 0}).sort("created_at", 1))
    ids = [ObjectId(item["user_id"]) for item in records if ObjectId.is_valid(item.get("user_id"))]
    people = {str(item["_id"]): item for item in users_collection.find({"_id": {"$in": ids}}, {"name": 1, "employee_id": 1})}
    return {"requests": [_admin_item(record, people.get(record["user_id"]), with_photos=True) for record in records]}


class FaceDeviceDecision(BaseModel):
    action: Literal["approve", "reject"]
    remarks: str | None = Field(default=None, max_length=500)


@router.post("/{template_id}/decision")
def decide_face_device(template_id: str, payload: FaceDeviceDecision, authorization: str | None = Header(default=None)):
    from app import attendance

    admin = attendance._require_wfh_admin(authorization)
    if not ObjectId.is_valid(template_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Face registration not found.")
    remarks = (payload.remarks or "").strip() or None
    if payload.action == "reject" and not remarks:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Please give a reason for rejecting this face registration.")
    record = wfh_face_device_templates_collection.find_one({"_id": ObjectId(template_id)}, {"template_encrypted": 0, "photo_encrypted": 0})
    if not record:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Face registration not found.")
    if record.get("user_id") == str(admin["_id"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot approve your own face registration.")
    now = datetime.now(timezone.utc)
    new_status = "active" if payload.action == "approve" else "rejected"
    updated = wfh_face_device_templates_collection.find_one_and_update(
        {"_id": record["_id"], "status": "pending"},
        {"$set": {"status": new_status, "decided_by": str(admin["_id"]), "decided_at": now,
                  "decision_remarks": remarks, "updated_at": now}},
        projection={"template_encrypted": 0, "photo_encrypted": 0},
        return_document=ReturnDocument.AFTER,
    )
    if not updated:
        raise HTTPException(status.HTTP_409_CONFLICT, "This face registration has already been decided.")
    label = DEVICE_LABELS.get(record["device_class"], record["device_class"])
    if new_status == "active":
        _notify(record["user_id"], "Face registration approved",
                f"Your face registration for your {label} was approved. Face verification on a {label} now uses it.", template_id)
    else:
        _notify(record["user_id"], "Face registration rejected",
                f"Your face registration for your {label} was rejected by HR Admin. Remarks: {remarks}. "
                "You can register again on that device.", template_id)
    _audit(admin, "WFH_FACE_DEVICE_APPROVED" if new_status == "active" else "WFH_FACE_DEVICE_REJECTED", template_id, {"remarks": remarks})
    person = users_collection.find_one({"_id": ObjectId(record["user_id"])}, {"name": 1, "employee_id": 1}) if ObjectId.is_valid(record["user_id"]) else None
    return _admin_item(updated, person, with_photos=False)
