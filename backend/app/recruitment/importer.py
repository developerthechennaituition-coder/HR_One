"""Bulk candidate import from Excel (.xlsx) or CSV (e.g. Naukri / Indeed exports)."""
from __future__ import annotations

import csv
import io
import re
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError

from app.recruitment.candidates import CandidatePayload, _candidate_document
from app.recruitment.common import (
    CANDIDATE_SOURCES, candidates_collection, clean_text, jobs_collection, parse_oid, recruitment_manager,
    user_id_of, utc_now,
)
from app.recruitment.intake import add_application, insert_candidate

router = APIRouter()

MAX_ROWS = 1000
MAX_FILE_BYTES = 5 * 1024 * 1024
# Header aliases seen in common job-portal exports, normalised to our fields.
COLUMNS: dict[str, list[str]] = {
    "name": ["name", "full name", "candidate name", "candidate"],
    "mobile": ["mobile", "mobile number", "phone", "phone number", "contact number", "contact"],
    "email": ["email", "email id", "email address", "e-mail"],
    "current_company": ["current company", "company", "current employer", "employer", "organization"],
    "current_designation": ["current designation", "designation", "current role", "role", "job title"],
    "total_experience": ["total experience", "experience", "total exp", "exp (years)", "experience (years)", "work experience"],
    "relevant_experience": ["relevant experience", "relevant exp"],
    "current_ctc": ["current ctc", "ctc", "current salary", "annual salary"],
    "expected_ctc": ["expected ctc", "expected salary"],
    "notice_period_days": ["notice period", "notice period (days)", "notice"],
    "current_location": ["current location", "location", "city"],
    "preferred_location": ["preferred location", "preferred locations"],
    "skills": ["skills", "key skills", "skill set"],
    "source": ["source"],
}
TEMPLATE_HEADERS = ["Name", "Mobile", "Email", "Current Company", "Current Designation", "Total Experience",
                    "Relevant Experience", "Current CTC", "Expected CTC", "Notice Period", "Current Location",
                    "Preferred Location", "Skills", "Source"]


class ImportCommitPayload(BaseModel):
    rows: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_ROWS)
    job_id: str | None = None
    default_source: str = "Other"
    add_existing_to_job: bool = True


def _header_key(value: Any) -> str | None:
    text = re.sub(r"\s+", " ", str(value or "")).strip().casefold()
    for field, aliases in COLUMNS.items():
        if text in aliases:
            return field
    return None


def _number(value: Any, *, lakhs: bool = False) -> float | None:
    """'4.5 Yrs' -> 4.5; '6 LPA' / '6 Lacs' -> 600000 for salary columns; '' -> None."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number * 100000 if lakhs and 0 < number < 200 else number
    text = str(value).replace(",", "").strip().lower()
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    number = float(match.group())
    if lakhs and (re.search(r"\b(l|lpa|lac|lacs|lakh|lakhs)\b", text) or 0 < number < 200):
        number *= 100000
    if "month" in text and not lakhs:
        number = number / 12
    return round(number, 2)


def _notice_days(value: Any) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return int(round(value))
    text = str(value).lower()
    if "immediate" in text:
        return 0
    match = re.search(r"\d+(?:\.\d+)?", text)
    if not match:
        return None
    number = float(match.group())
    if "month" in text:
        number *= 30
    elif "week" in text:
        number *= 7
    return int(round(number))


def _read_rows(content: bytes, filename: str) -> list[list[Any]]:
    name = (filename or "").lower()
    if name.endswith(".xlsx") or content.startswith(b"PK\x03\x04"):
        from openpyxl import load_workbook

        try:
            workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        except Exception as error:  # noqa: BLE001
            raise HTTPException(422, "Could not read the Excel file. Save it as .xlsx and try again.") from error
        sheet = workbook.worksheets[0]
        return [list(row) for row in sheet.iter_rows(values_only=True)]
    if name.endswith(".csv"):
        text = content.decode("utf-8-sig", errors="replace")
        return [row for row in csv.reader(io.StringIO(text))]
    raise HTTPException(422, "Upload an .xlsx or .csv file.")


def _row_to_fields(header: list[str | None], row: list[Any], default_source: str) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for index, key in enumerate(header):
        if key and index < len(row) and row[index] not in (None, ""):
            fields[key] = row[index]
    mobile = fields.get("mobile")
    if isinstance(mobile, float):
        mobile = str(int(mobile))  # Excel stores long numbers as floats
    source = clean_text(fields.get("source"), 60)
    source = next((item for item in CANDIDATE_SOURCES if item.casefold() == source.casefold()), None) if source else None
    skills = fields.get("skills")
    return {
        "name": clean_text(fields.get("name"), 120),
        "mobile": str(mobile or "").strip(),
        "email": clean_text(fields.get("email"), 160) or None,
        "current_company": clean_text(fields.get("current_company"), 150) or None,
        "current_designation": clean_text(fields.get("current_designation"), 150) or None,
        "total_experience": _number(fields.get("total_experience")),
        "relevant_experience": _number(fields.get("relevant_experience")),
        "current_ctc": _number(fields.get("current_ctc"), lakhs=True),
        "expected_ctc": _number(fields.get("expected_ctc"), lakhs=True),
        "notice_period_days": _notice_days(fields.get("notice_period_days")),
        "current_location": clean_text(fields.get("current_location"), 150) or None,
        "preferred_location": clean_text(fields.get("preferred_location"), 150) or None,
        "skills": [item.strip() for item in re.split(r"[,;|]", str(skills or "")) if item.strip()][:50],
        "source": source or default_source,
    }


def _validate(fields: dict[str, Any]) -> tuple[dict | None, list[str]]:
    """Returns (candidate document, errors) using the same rules as the Add Candidate form."""
    try:
        payload = CandidatePayload(**fields)
        return _candidate_document(payload), []
    except ValidationError as error:
        return None, [f"{'.'.join(str(part) for part in item['loc'])}: {str(item['msg']).replace('Value error, ', '')}" for item in error.errors()]
    except HTTPException as error:
        return None, [str(error.detail)]


def _analyse(rows: list[dict[str, Any]]) -> list[dict]:
    results = []
    seen_mobiles: dict[str, int] = {}
    seen_emails: dict[str, int] = {}
    documents = []
    for index, fields in enumerate(rows):
        document, errors = _validate(fields)
        documents.append(document)
        status, duplicate_of = ("error", None) if errors else ("new", None)
        if document:
            earlier = seen_mobiles.get(document["mobile"]) or (seen_emails.get(document["email"]) if document.get("email") else None)
            if earlier:
                status, errors = "error", [f"Duplicate of row {earlier} in this file"]
            seen_mobiles.setdefault(document["mobile"], index + 1)
            if document.get("email"):
                seen_emails.setdefault(document["email"], index + 1)
        results.append({"row": index + 1, "fields": fields, "status": status, "errors": errors, "duplicate_of": duplicate_of})
    # One query for every existing match instead of one per row.
    mobiles = [doc["mobile"] for doc in documents if doc]
    emails = [doc["email"] for doc in documents if doc and doc.get("email")]
    existing = list(candidates_collection.find({"$or": [{"mobile": {"$in": mobiles}}, {"alternate_mobile": {"$in": mobiles}}, {"email": {"$in": emails}}]},
                                               {"name": 1, "mobile": 1, "alternate_mobile": 1, "email": 1})) if mobiles or emails else []
    by_mobile = {}
    by_email = {}
    for record in existing:
        for value in (record.get("mobile"), record.get("alternate_mobile")):
            if value:
                by_mobile[value] = record
        if record.get("email"):
            by_email[record["email"]] = record
    for result, document in zip(results, documents):
        if result["status"] != "new" or not document:
            continue
        match = by_mobile.get(document["mobile"]) or (by_email.get(document["email"]) if document.get("email") else None)
        if match:
            result["status"] = "existing"
            result["duplicate_of"] = {"id": str(match["_id"]), "name": match.get("name")}
    return results


@router.get("/candidates/import/template")
def import_template(_user: dict = Depends(recruitment_manager)):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Candidates"
    sheet.append(TEMPLATE_HEADERS)
    sheet.append(["Anitha R", "9876543210", "anitha@example.com", "Acme Pvt Ltd", "QA Engineer", "4.5", "3", "6 LPA", "8 LPA",
                  "30", "Chennai", "Chennai", "Selenium, API testing", "Naukri"])
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F3B73")
    for column, width in zip("ABCDEFGHIJKLMN", [22, 14, 28, 22, 22, 10, 10, 12, 12, 10, 16, 16, 30, 14]):
        sheet.column_dimensions[column].width = width
    notes = workbook.create_sheet("How to fill")
    for line in [
        "One candidate per row. Name and Mobile are required.",
        "Experience in years (e.g. 4.5). CTC as a yearly amount (e.g. 600000) or in lakhs (e.g. '6 LPA').",
        "Notice period in days, or text like '2 months' / 'Immediate'.",
        f"Source must be one of: {', '.join(CANDIDATE_SOURCES)}. Leave blank to use the source chosen during import.",
        "Columns from Naukri / Indeed exports with similar names are recognised automatically.",
    ]:
        notes.append([line])
    notes.column_dimensions["A"].width = 110
    buffer = io.BytesIO()
    workbook.save(buffer)
    return Response(content=buffer.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="candidate-import-template.xlsx"'})


@router.post("/candidates/import/preview")
async def import_preview(file: UploadFile = File(...), default_source: str = "Other", _user: dict = Depends(recruitment_manager)):
    content = await file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        raise HTTPException(413, "The file must be smaller than 5 MB.")
    if default_source not in CANDIDATE_SOURCES:
        raise HTTPException(422, "Select a valid default source.")
    raw = [row for row in _read_rows(content, file.filename or "") if any(cell not in (None, "") for cell in row)]
    if len(raw) < 2:
        raise HTTPException(422, "The file has no candidate rows.")
    header = [_header_key(value) for value in raw[0]]
    if "name" not in header or "mobile" not in header:
        raise HTTPException(422, "The first row must contain at least 'Name' and 'Mobile' columns. Download the template for the expected format.")
    body = raw[1:]
    if len(body) > MAX_ROWS:
        raise HTTPException(422, f"Import at most {MAX_ROWS} candidates at a time.")
    rows = [_row_to_fields(header, row, default_source) for row in body]
    results = _analyse(rows)
    recognised = [raw[0][index] for index, key in enumerate(header) if key]
    ignored = [raw[0][index] for index, key in enumerate(header) if not key and raw[0][index] not in (None, "")]
    return {
        "rows": results,
        "summary": {status: sum(1 for item in results if item["status"] == status) for status in ("new", "existing", "error")},
        "recognised_columns": [str(value) for value in recognised],
        "ignored_columns": [str(value) for value in ignored],
    }


@router.post("/candidates/import/commit")
def import_commit(payload: ImportCommitPayload, user: dict = Depends(recruitment_manager)):
    job = None
    if payload.job_id:
        job = jobs_collection.find_one({"_id": parse_oid(payload.job_id, "Job"), "status": "open"})
        if not job:
            raise HTTPException(409, "Choose an open job, or import into the talent pool.")
    # Never trust the preview: analyse the rows again on the server.
    results = _analyse(payload.rows)
    me = user_id_of(user)
    created = added = skipped = 0
    errors = []
    now = utc_now()
    for result in results:
        if result["status"] == "error":
            errors.append({"row": result["row"], "errors": result["errors"]})
            continue
        if result["status"] == "existing":
            if job and payload.add_existing_to_job:
                existing = candidates_collection.find_one({"_id": parse_oid(result["duplicate_of"]["id"], "Candidate")})
                if existing and add_application(existing, job, me, me, "Added by bulk import (existing profile)"):
                    added += 1
                    continue
            skipped += 1
            continue
        document, _errors = _validate(result["fields"])
        try:
            candidate = insert_candidate({**document, "consent_at": None, "created_by": me, "import_batch_at": now})
        except HTTPException:
            skipped += 1
            continue
        created += 1
        if job and add_application(candidate, job, me, me, "Added by bulk import"):
            added += 1
    return {"created": created, "added_to_job": added, "skipped": skipped, "errors": errors}

