"""Authenticated mobile release metadata, APK publishing and download routes."""

from __future__ import annotations

import hashlib
import io
import logging
import os
import re
import secrets
import shutil
import subprocess
import uuid
import zipfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from xml.etree import ElementTree

_root_log_level = logging.getLogger().level
# apkInspector calls logging.basicConfig(level=DEBUG) on import; keep the
# application's configured root level (see app/__init__.py).
from apkInspector.axml import ManifestStruct  # noqa: E402

logging.getLogger().setLevel(_root_log_level)

from bson import ObjectId
from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.attendance import _current_user
from app.db.mongodb import db


router = APIRouter(prefix="/api/mobile", tags=["Mobile releases"])
logger = logging.getLogger(__name__)
releases_collection = db["mobile_app_releases"]
download_tokens_collection = db["mobile_release_download_tokens"]
ANDROID_RELEASE_DIR = Path(__file__).resolve().parents[1] / "var" / "mobile-releases"
ANDROID_MANIFEST_NAMESPACE = "{http://schemas.android.com/apk/res/android}"
VERSION_PATTERN = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
MAX_UNCOMPRESSED_APK_BYTES = 600 * 1024 * 1024
MAX_APK_ENTRIES = 10000
MAX_APP_NAME_LENGTH = 80


class ReleaseAvailabilityPayload(BaseModel):
    available: bool


def ensure_mobile_release_indexes() -> None:
    releases_collection.create_index(
        [("platform", 1), ("version", 1)],
        unique=True,
        name="uq_mobile_release_platform_version",
    )
    releases_collection.create_index(
        [("platform", 1), ("is_available", 1), ("is_current", 1), ("published_at", -1)],
        name="ix_mobile_release_current",
    )
    releases_collection.create_index(
        "platform",
        unique=True,
        partialFilterExpression={"is_current": True},
        name="uq_mobile_release_single_current",
    )
    download_tokens_collection.create_index(
        "token_hash", unique=True, name="uq_mobile_release_download_token"
    )
    download_tokens_collection.create_index(
        "expires_at", expireAfterSeconds=0, name="ttl_mobile_release_download_token"
    )


def _require_hr_admin(authorization: str | None) -> dict[str, Any]:
    user = _current_user(authorization)
    role = str(user.get("role") or "").strip().casefold().replace("_", " ")
    if role != "hr admin":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Only HR Admin can manage mobile application releases.",
        )
    return user


def _release_directory() -> Path:
    configured = os.getenv("HRMS_MOBILE_RELEASE_DIR", "").strip()
    directory = Path(configured).expanduser().resolve() if configured else ANDROID_RELEASE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _maximum_apk_bytes() -> int:
    raw_value = os.getenv("HRMS_MOBILE_APK_MAX_BYTES", str(200 * 1024 * 1024))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise RuntimeError("HRMS_MOBILE_APK_MAX_BYTES must be a positive integer.") from exc
    if value < 1024 * 1024 or value > 1024 * 1024 * 1024:
        raise RuntimeError("HRMS_MOBILE_APK_MAX_BYTES must be between 1 MiB and 1 GiB.")
    return value


def _default_app_name() -> str:
    return os.getenv("HRMS_ANDROID_APP_NAME", "").strip()[:MAX_APP_NAME_LENGTH] or "HRMS"


def _validate_app_name(app_name: str | None) -> str:
    normalized = " ".join(str(app_name or "").split())
    if not normalized:
        return _default_app_name()
    if len(normalized) > MAX_APP_NAME_LENGTH or not normalized.isprintable():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Application name must be printable text of at most {MAX_APP_NAME_LENGTH} characters.",
        )
    return normalized


def _assert_version_code_increases(version_code: int) -> None:
    """Android installs an update only over a lower versionCode.

    Publishing an APK whose version code is not higher than every earlier
    release would leave existing users unable to install it as an update.
    """
    highest = releases_collection.find_one(
        {"platform": "android", "version_code": {"$type": "number"}},
        {"version": 1, "version_code": 1},
        sort=[("version_code", -1)],
    )
    if highest and version_code <= int(highest["version_code"]):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"The APK version code ({version_code}) must be higher than the latest published release "
            f"{highest.get('version')} (version code {highest['version_code']}); otherwise installed apps cannot update. "
            "Increase versionCode in the Android build and upload again.",
        )


def _validate_version(version: str) -> str:
    normalized = version.strip()
    if not VERSION_PATTERN.fullmatch(normalized):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Version must use semantic version format, for example 1.2.3.",
        )
    return normalized


def _verify_apk_signature(path: Path) -> None:
    configured = os.getenv("HRMS_APKSIGNER_PATH", "apksigner").strip()
    executable = shutil.which(configured) if not Path(configured).is_file() else configured
    if not executable:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "APK publishing is unavailable until Android SDK Build Tools apksigner is configured.",
        )
    try:
        result = subprocess.run(
            [executable, "verify", "--verbose", "--print-certs", str(path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK signature validation timed out.") from exc
    except OSError as exc:
        logger.exception("APK signature verifier could not be executed.")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "APK publishing is unavailable because the configured apksigner could not be executed.",
        ) from exc
    if result.returncode != 0:
        logger.warning("Rejected APK with invalid signature: %s", result.stderr[-1000:])
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "The APK signature could not be verified. Upload an APK signed with the production Android signing key.",
        )


def _inspect_apk(path: Path, expected_version: str) -> dict[str, Any]:
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if not entries or len(entries) > MAX_APK_ENTRIES:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK archive has an invalid number of entries.")
            names = [entry.filename for entry in entries]
            if len(names) != len(set(names)):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK archive contains duplicate file entries.")
            if any(
                name.startswith(("/", "\\"))
                or ".." in Path(name).parts
                or "\\" in name
                for name in names
            ):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK archive contains unsafe file paths.")
            total_uncompressed = sum(entry.file_size for entry in entries)
            if total_uncompressed > MAX_UNCOMPRESSED_APK_BYTES:
                raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "APK expands beyond the allowed validation size.")
            if any(
                entry.file_size > 0
                and (entry.compress_size == 0 or entry.file_size / entry.compress_size > 1000)
                for entry in entries
            ):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK archive has an unsafe compression ratio.")
            required = {"AndroidManifest.xml", "resources.arsc"}
            if not required.issubset(names) or not any(
                name.startswith("classes") and name.endswith(".dex") for name in names
            ):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The file is not a complete Android application APK.")
            manifest_info = archive.getinfo("AndroidManifest.xml")
            if manifest_info.file_size > 4 * 1024 * 1024:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK manifest exceeds the permitted size.")
            manifest_bytes = archive.read(manifest_info)
            if archive.testzip() is not None:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK archive integrity validation failed.")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, zlib.error) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The uploaded file is not a valid, intact APK archive.") from exc

    try:
        manifest_xml = ManifestStruct.parse(io.BytesIO(manifest_bytes)).get_manifest()
        manifest = ElementTree.fromstring(manifest_xml)
    except (ValueError, IndexError, KeyError, ElementTree.ParseError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK AndroidManifest.xml is invalid or unreadable.") from exc

    package_name = manifest.get("package", "")
    version_name = manifest.get(f"{ANDROID_MANIFEST_NAMESPACE}versionName", "")
    version_code = manifest.get(f"{ANDROID_MANIFEST_NAMESPACE}versionCode", "")
    expected_package = os.getenv("HRMS_ANDROID_APPLICATION_ID", "com.hrone.hrms").strip()
    application = manifest.find("application")
    debuggable = application is not None and application.get(
        f"{ANDROID_MANIFEST_NAMESPACE}debuggable", ""
    ).strip().lower() in {"true", "1", "0xffffffff", "-1"}
    if debuggable or package_name == f"{expected_package}.local" or version_name.endswith("-local"):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"This is a debug (local testing) build: package {package_name or 'unknown'}, version "
            f"{version_name or 'unknown'}. Upload the signed release build (app-release.apk, "
            f"package {expected_package}) instead.",
        )
    if package_name != expected_package:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"APK package name must be {expected_package}; the uploaded APK is {package_name or 'unknown'}.",
        )
    if version_name != expected_version:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"The version entered ({expected_version}) does not match the APK's version ({version_name or 'missing'}). "
            "Enter the APK's version, or rebuild the APK with this version.",
        )
    try:
        numeric_version_code = int(version_code, 0)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK manifest is missing a valid Android version code.") from exc
    if numeric_version_code < 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "APK version code must be a positive integer.")
    return {
        "package_name": package_name,
        "version_name": version_name,
        "version_code": numeric_version_code,
        "size_bytes": path.stat().st_size,
    }


def _safe_release_metadata(document: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(document["_id"]),
        "platform": document.get("platform"),
        "app_name": document.get("app_name") or _default_app_name(),
        "version": document.get("version"),
        "version_code": document.get("version_code"),
        "release_notes": document.get("release_notes", ""),
        "is_available": bool(document.get("is_available")),
        "is_current": bool(document.get("is_current")),
        "published_at": document.get("published_at").isoformat() if isinstance(document.get("published_at"), datetime) else None,
        "size_bytes": document.get("size_bytes"),
        "sha256": document.get("sha256"),
    }


def _activate_release(release: dict[str, Any]) -> None:
    previous = releases_collection.find_one(
        {"platform": release["platform"], "is_current": True},
        {"_id": 1},
    )
    if previous:
        releases_collection.update_one(
            {"_id": previous["_id"], "is_current": True},
            {"$set": {"is_current": False}},
        )
    try:
        result = releases_collection.update_one(
            {"_id": release["_id"], "is_available": True},
            {"$set": {"is_current": True, "activated_at": datetime.now(timezone.utc)}},
        )
        if result.matched_count != 1:
            raise HTTPException(status.HTTP_409_CONFLICT, "Release is unavailable and cannot be activated.")
    except (DuplicateKeyError, PyMongoError) as exc:
        if previous:
            releases_collection.update_one({"_id": previous["_id"]}, {"$set": {"is_current": True}})
        raise HTTPException(status.HTTP_409_CONFLICT, "Another release was activated concurrently. Refresh and retry.") from exc


@router.get("/releases/latest")
def get_latest_mobile_release(
    platform: str,
    authorization: str | None = Header(default=None),
):
    _current_user(authorization)
    normalized_platform = platform.strip().casefold()
    if normalized_platform not in {"android", "ios"}:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Platform must be android or ios.")
    if normalized_platform == "ios":
        version = os.getenv("HRMS_IOS_APP_VERSION", "").strip()
        distribution_url = os.getenv("HRMS_IOS_APP_DISTRIBUTION_URL", "").strip()
        release_notes = os.getenv("HRMS_IOS_RELEASE_NOTES", "").strip()
        if distribution_url and urlparse(distribution_url).scheme != "https":
            raise RuntimeError("HRMS_IOS_APP_DISTRIBUTION_URL must use HTTPS.")
        if version and not VERSION_PATTERN.fullmatch(version):
            raise RuntimeError("HRMS_IOS_APP_VERSION must use semantic version format.")
        return {
            "platform": "ios",
            "available": bool(version and distribution_url),
            "version": version or None,
            "release_notes": release_notes,
            "distribution_url": distribution_url or None,
        }

    release = releases_collection.find_one(
        {"platform": "android", "is_available": True, "is_current": True}
    ) or releases_collection.find_one(
        {"platform": "android", "is_available": True},
        sort=[("published_at", -1)],
    )
    if not release:
        return {"platform": "android", "available": False}
    return {
        **_safe_release_metadata(release),
        "available": True,
        "download_link_endpoint": f"/api/mobile/releases/{release['_id']}/download-link",
    }


@router.get("/admin/releases")
def list_mobile_releases(authorization: str | None = Header(default=None)):
    _require_hr_admin(authorization)
    return {
        "items": [
            _safe_release_metadata(item)
            for item in releases_collection.find(
                {"platform": "android"}, {"file_name": 0}
            ).sort("published_at", -1).limit(100)
        ]
    }


@router.post("/admin/releases/android", status_code=status.HTTP_201_CREATED)
async def upload_android_release(
    version: str = Form(...),
    release_notes: str = Form(default="", max_length=10000),
    app_name: str = Form(default="", max_length=200),
    apk: UploadFile = File(...),
    authorization: str | None = Header(default=None),
):
    admin = _require_hr_admin(authorization)
    normalized_version = _validate_version(version)
    normalized_app_name = _validate_app_name(app_name)
    if apk.content_type not in {"application/vnd.android.package-archive", "application/octet-stream", "application/zip"}:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Upload an Android APK file.")
    maximum_size = _maximum_apk_bytes()
    directory = _release_directory()
    temporary_path = directory / f".{uuid.uuid4().hex}.upload"
    final_path: Path | None = None
    hasher = hashlib.sha256()
    size = 0
    try:
        with temporary_path.open("xb") as output:
            while chunk := await apk.read(1024 * 1024):
                size += len(chunk)
                if size > maximum_size:
                    raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "APK exceeds the configured upload size limit.")
                hasher.update(chunk)
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if size == 0:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The uploaded APK is empty.")
        apk_metadata = _inspect_apk(temporary_path, normalized_version)
        _verify_apk_signature(temporary_path)
        duplicate = releases_collection.find_one(
            {"platform": "android", "version": normalized_version},
            {"_id": 1},
        )
        if duplicate:
            raise HTTPException(status.HTTP_409_CONFLICT, "This Android version has already been published.")
        _assert_version_code_increases(apk_metadata["version_code"])

        release_id = ObjectId()
        file_name = f"{release_id}.apk"
        final_path = directory / file_name
        os.replace(temporary_path, final_path)
        now = datetime.now(timezone.utc)
        document = {
            "_id": release_id,
            "platform": "android",
            "version": normalized_version,
            "version_code": apk_metadata["version_code"],
            "package_name": apk_metadata["package_name"],
            "app_name": normalized_app_name,
            "release_notes": release_notes.strip(),
            "file_name": file_name,
            "size_bytes": size,
            "sha256": hasher.hexdigest(),
            "is_available": True,
            "is_current": False,
            "published_at": now,
            "published_by": str(admin["_id"]),
        }
        try:
            releases_collection.insert_one(document)
        except DuplicateKeyError as exc:
            final_path.unlink(missing_ok=True)
            raise HTTPException(status.HTTP_409_CONFLICT, "This Android version has already been published.") from exc
        except PyMongoError as exc:
            final_path.unlink(missing_ok=True)
            logger.exception("Unable to save Android release metadata.")
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Unable to save Android release metadata.") from exc
        try:
            _activate_release(document)
        except HTTPException:
            releases_collection.delete_one({"_id": release_id})
            final_path.unlink(missing_ok=True)
            raise
        return _safe_release_metadata({**document, "is_current": True})
    finally:
        temporary_path.unlink(missing_ok=True)
        await apk.close()


@router.patch("/admin/releases/{release_id}/availability")
def set_mobile_release_availability(
    release_id: str,
    payload: ReleaseAvailabilityPayload,
    authorization: str | None = Header(default=None),
):
    _require_hr_admin(authorization)
    if not ObjectId.is_valid(release_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid release ID.")
    release = releases_collection.find_one({"_id": ObjectId(release_id), "platform": "android"})
    if not release:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mobile release was not found.")
    result = releases_collection.update_one(
        {"_id": release["_id"]},
        {"$set": {"is_available": payload.available, "updated_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count != 1:
        raise HTTPException(status.HTTP_409_CONFLICT, "Release availability changed. Refresh and retry.")
    if payload.available:
        _activate_release({**release, "is_available": True})
    elif release.get("is_current"):
        fallback = releases_collection.find_one(
            {"platform": "android", "is_available": True, "_id": {"$ne": release["_id"]}},
            sort=[("published_at", -1)],
        )
        releases_collection.update_one(
            {"_id": release["_id"]},
            {"$set": {"is_current": False}},
        )
        if fallback:
            _activate_release(fallback)
    return {"id": release_id, "is_available": payload.available}


@router.post("/admin/releases/{release_id}/activate")
def activate_mobile_release(
    release_id: str,
    authorization: str | None = Header(default=None),
):
    _require_hr_admin(authorization)
    if not ObjectId.is_valid(release_id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Invalid release ID.")
    release = releases_collection.find_one({"_id": ObjectId(release_id), "platform": "android"})
    if not release:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mobile release was not found.")
    if not release.get("is_available"):
        raise HTTPException(status.HTTP_409_CONFLICT, "An unavailable release cannot be activated.")
    _activate_release(release)
    return {"id": release_id, "is_current": True}


@router.post("/releases/{release_id}/download-link")
def create_mobile_release_download_link(
    release_id: str,
    authorization: str | None = Header(default=None),
):
    user = _current_user(authorization)
    if not ObjectId.is_valid(release_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mobile release was not found.")
    release = releases_collection.find_one({
        "_id": ObjectId(release_id),
        "platform": "android",
        "is_available": True,
    })
    if not release:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mobile release was not found.")
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=15)
    download_tokens_collection.insert_one({
        "token_hash": hashlib.sha256(token.encode("utf-8")).hexdigest(),
        "release_id": str(release["_id"]),
        "user_id": str(user["_id"]),
        "created_at": datetime.now(timezone.utc),
        "expires_at": expires_at,
    })
    return {
        "download_url": f"/api/mobile/releases/{release['_id']}/download?token={token}",
        "expires_at": expires_at.isoformat(),
    }


@router.get("/releases/{release_id}/download")
def download_android_release(release_id: str, token: str):
    if not ObjectId.is_valid(release_id) or not token:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mobile release download was not found.")
    now = datetime.now(timezone.utc)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    grant = download_tokens_collection.find_one({
        "token_hash": token_hash,
        "release_id": release_id,
        "expires_at": {"$gt": now},
    })
    if not grant:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The download link is invalid or has expired.")
    release = releases_collection.find_one({
        "_id": ObjectId(release_id),
        "platform": "android",
        "is_available": True,
    })
    if not release:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mobile release was not found.")
    path = _release_directory() / release["file_name"]
    if not path.is_file():
        logger.error("APK file is missing for published release %s", release_id)
        raise HTTPException(status.HTTP_404_NOT_FOUND, "The published APK file is unavailable.")
    return FileResponse(
        path,
        media_type="application/vnd.android.package-archive",
        filename=f"HROne-{release['version']}.apk",
        headers={"Cache-Control": "private, no-store"},
    )
