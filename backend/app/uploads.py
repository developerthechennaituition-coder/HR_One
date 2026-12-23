"""Shared checks for uploaded documents (PDF, JPG, PNG)."""
from __future__ import annotations

import re

from fastapi import HTTPException

DOCUMENT_MAX_BYTES = 5 * 1024 * 1024


def validate_document_upload(content: bytes, filename: str, max_bytes: int = DOCUMENT_MAX_BYTES) -> tuple[str, str]:
    """Return a safe file name and the MIME type, or raise a 413/422 error.

    The file's first bytes must match its extension, so a renamed file is refused.
    """
    if not content:
        raise HTTPException(422, "The selected file is empty.")
    if len(content) > max_bytes:
        raise HTTPException(413, f"Each document must be smaller than {max_bytes // (1024 * 1024)} MB.")
    filename = re.sub(r"\s+", " ", re.sub(r"[\\/\r\n\"]", "_", filename or "document")).strip()[:150] or "document"
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if content.startswith(b"%PDF-") and extension == "pdf":
        return filename, "application/pdf"
    if content.startswith(b"\x89PNG\r\n\x1a\n") and extension == "png":
        return filename, "image/png"
    if content.startswith(b"\xff\xd8\xff") and extension in {"jpg", "jpeg"}:
        return filename, "image/jpeg"
    raise HTTPException(422, "Upload a genuine PDF, JPG or PNG file.")
