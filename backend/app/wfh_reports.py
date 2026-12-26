"""Excel export of WFH GPS compliance and the incident register.

Scope and filters are the same as the incident register: HR Admin exports
everyone, managers and HODs only the employees they can monitor. Raw GPS
coordinates are deliberately not exported.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from app.attendance import (
    _current_user,
    attendance_collection,
    company_today,
    wfh_gps_points_collection,
    wfh_location_incidents_collection,
)
from app.wfh_incidents import (
    INCIDENT_LABELS,
    INCIDENT_TYPES,
    STAGE_LABELS,
    _aware,
    _employee_identity,
    _incident_end,
    _register_filters,
    _type_of,
    compute_compliance,
    gps_tracked_days,
)

router = APIRouter(prefix="/api/attendance", tags=["WFH GPS Reports"])

MAX_EXPORT_DAYS = 31
MAX_INCIDENT_ROWS = 20000
IST = timezone(timedelta(hours=5, minutes=30))
HEADER_FILL = PatternFill("solid", fgColor="1F4E78")
HEADER_FONT = Font(bold=True, color="FFFFFF")
DATETIME_FORMAT = "dd-mmm-yyyy hh:mm AM/PM"
CLOSED_REASONS = {"returned": "Returned / restored", "at_checkout": "Ended at check-out",
                  "checkout": "Ended at check-out", "logout": "Ended at logout"}


def _ist(value: Any) -> datetime | None:
    aware = _aware(value)
    return aware.astimezone(IST).replace(tzinfo=None) if aware else None


def _minutes(seconds: float | int | None) -> float | None:
    return None if seconds is None else round(float(seconds) / 60.0, 1)


def _write_table(sheet, headers: list[str], rows: list[list[Any]], widths: list[int], start_row: int = 1) -> None:
    for column, title in enumerate(headers, 1):
        cell = sheet.cell(row=start_row, column=column, value=title)
        cell.fill, cell.font = HEADER_FILL, HEADER_FONT
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    for offset, row in enumerate(rows, 1):
        for column, value in enumerate(row, 1):
            cell = sheet.cell(row=start_row + offset, column=column, value=value)
            if isinstance(value, datetime):
                cell.number_format = DATETIME_FORMAT
    for column, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    sheet.freeze_panes = sheet.cell(row=start_row + 1, column=1)
    if rows:
        sheet.auto_filter.ref = f"A{start_row}:{get_column_letter(len(headers))}{start_row + len(rows)}"


def _daily_compliance(scope_ids: list[str], start: str, end: str) -> dict[tuple[str, str], dict[str, Any]]:
    """Compliance for every employee-day that had GPS tracking."""
    tracked_days = gps_tracked_days(scope_ids, start, end)
    if not tracked_days:
        return {}
    today = company_today().isoformat()
    now = datetime.now(timezone.utc)
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for user_id, days in tracked_days.items():
        sessions_by_day = {
            str(row.get("attendance_date")): row.get("wfh_sessions") or []
            for row in attendance_collection.find(
                {"user_id": user_id, "attendance_source": "WFH_FACE_GPS",
                 "attendance_date": {"$in": sorted(days)}},
                {"_id": 0, "attendance_date": 1, "wfh_sessions": 1},
            )
        }
        points_by_day: dict[str, list[dict[str, Any]]] = {}
        for point in wfh_gps_points_collection.find(
            {"user_id": user_id, "attendance_date": {"$in": sorted(days)}},
            {"_id": 0, "attendance_date": 1, "session_id": 1, "captured_at": 1, "status": 1},
        ):
            points_by_day.setdefault(str(point.get("attendance_date")), []).append(point)
        for day in sorted(days):
            score = compute_compliance(
                sessions_by_day.get(day, []), points_by_day.get(day, []), now=now, is_today=day == today,
            )
            if score:
                result[(user_id, day)] = score
    return result


def build_gps_report_workbook(
    *, incidents: list[dict[str, Any]], compliance: dict[tuple[str, str], dict[str, Any]],
    start: str, end: str, generated_by: str, filters_text: str,
) -> BytesIO:
    identities: dict[str, tuple[str, str, str]] = {}

    def identity(user_id: str) -> tuple[str, str, str]:
        if user_id not in identities:
            identities[user_id] = _employee_identity(user_id)
        return identities[user_id]

    workbook = Workbook()

    # --- Summary ---------------------------------------------------------
    summary = workbook.active
    summary.title = "Summary"
    summary["A1"] = "WFH GPS and Incident Report"
    summary["A1"].font = Font(bold=True, size=14)
    summary["A2"] = f"Period: {start} to {end}"
    summary["A3"] = f"Generated by {generated_by} on {datetime.now(IST).strftime('%d %b %Y, %I:%M %p')} IST"
    summary["A4"] = f"Filters: {filters_text}. Incident filters apply to the Incidents sheet; compliance covers every tracked day."
    summary["A5"] = "Information only. Incidents and compliance never change attendance, half-days or payroll."
    summary["A5"].font = Font(italic=True)

    per_employee: dict[str, dict[str, Any]] = {}

    def bucket(user_id: str) -> dict[str, Any]:
        return per_employee.setdefault(user_id, {
            "days": 0, "session": 0, "inside": 0, "outside": 0, "no_gps": 0,
            "types": {key: 0 for key in INCIDENT_TYPES},
            "active": 0, "pending": 0, "justified": 0, "unjustified": 0,
        })

    for (user_id, _), score in compliance.items():
        entry = bucket(user_id)
        entry["days"] += 1
        entry["session"] += score["session_seconds"]
        entry["inside"] += score["inside_seconds"]
        entry["outside"] += score["outside_seconds"]
        entry["no_gps"] += score["no_gps_seconds"]
    for incident in incidents:
        entry = bucket(str(incident.get("user_id") or ""))
        entry["types"][_type_of(incident)] = entry["types"].get(_type_of(incident), 0) + 1
        decision = (incident.get("review") or {}).get("decision")
        if incident.get("status") == "active":
            entry["active"] += 1
        elif decision in ("justified", "unjustified"):
            entry[decision] += 1
        else:
            entry["pending"] += 1

    def pct(part: float, whole: float) -> float | None:
        return round(part * 100.0 / whole, 1) if whole else None

    summary_rows = []
    for user_id, entry in sorted(per_employee.items(), key=lambda item: identity(item[0])[0].lower()):
        name, code, department = identity(user_id)
        summary_rows.append([
            name, code, department, entry["days"], _minutes(entry["session"]),
            pct(entry["inside"], entry["session"]), pct(entry["outside"], entry["session"]),
            pct(entry["no_gps"], entry["session"]),
            *[entry["types"].get(key, 0) for key in INCIDENT_TYPES],
            entry["active"], entry["pending"], entry["justified"], entry["unjustified"],
        ])
    _write_table(
        summary,
        ["Employee", "Employee ID", "Department", "Tracked days", "Session minutes",
         "Inside %", "Outside %", "No GPS %",
         *[INCIDENT_LABELS[key] for key in INCIDENT_TYPES],
         "In progress", "Pending review", "Justified", "Unjustified"],
        summary_rows, [26, 14, 18, 10, 12, 10, 10, 10, 14, 14, 14, 14, 11, 12, 11, 12], start_row=7,
    )
    if not summary_rows:
        summary.cell(row=8, column=1, value="No GPS-tracked days or incidents in this period.")

    # --- Incidents -------------------------------------------------------
    sheet = workbook.create_sheet("Incidents")
    rows = []
    for incident in incidents:
        name, code, department = identity(str(incident.get("user_id") or ""))
        started, ended = _aware(incident.get("started_at")), _incident_end(incident)
        active = incident.get("status") == "active"
        closed_reason = None if active else (
            "returned" if incident.get("recovered_at") else str(incident.get("status") or "").replace("ended_", ""))
        review = incident.get("review") or {}
        comments = incident.get("comments") or []
        explanations = sum(1 for c in comments if c.get("kind") == "employee_explanation")
        rows.append([
            name, code, department,
            INCIDENT_LABELS.get(_type_of(incident), _type_of(incident)),
            incident.get("attendance_date"), incident.get("session_number"),
            _ist(started), None if active else _ist(ended),
            None if active or not (started and ended) else _minutes((ended - started).total_seconds()),
            incident.get("distance_m"), incident.get("radius_m"),
            "In progress" if active else CLOSED_REASONS.get(closed_reason or "", closed_reason),
            ", ".join(STAGE_LABELS.get(int(stage), str(stage)) for stage in sorted(incident.get("notified_stages") or [])),
            "In progress" if active else (review.get("decision") or "pending").capitalize(),
            review.get("note"), review.get("reviewed_by_name"), _ist(review.get("reviewed_at")),
            explanations, len(comments) - explanations,
        ])
    _write_table(
        sheet,
        ["Employee", "Employee ID", "Department", "Type", "Attendance date", "Session",
         "Started (IST)", "Ended (IST)", "Duration (min)", "Distance (m)", "Radius (m)", "Closed by",
         "Alerted", "HR decision", "HR reason", "Reviewed by", "Reviewed at (IST)",
         "Employee explanations", "Manager / HR comments"],
        rows, [24, 13, 16, 26, 14, 8, 20, 20, 12, 11, 10, 18, 34, 13, 36, 18, 20, 12, 12],
    )

    # --- Daily compliance ------------------------------------------------
    sheet = workbook.create_sheet("Daily compliance")
    rows = []
    for (user_id, day), score in sorted(compliance.items(), key=lambda item: (identity(item[0][0])[0].lower(), item[0][1])):
        name, code, department = identity(user_id)
        rows.append([
            name, code, department, day, _minutes(score["session_seconds"]),
            _minutes(score["inside_seconds"]), _minutes(score["outside_seconds"]), _minutes(score["no_gps_seconds"]),
            score["inside_pct"], score["outside_pct"], score["no_gps_pct"],
        ])
    _write_table(
        sheet,
        ["Employee", "Employee ID", "Department", "Date", "Session minutes", "Inside minutes",
         "Outside minutes", "No GPS minutes", "Inside %", "Outside %", "No GPS %"],
        rows, [24, 13, 16, 12, 12, 12, 12, 12, 10, 10, 10],
    )

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


@router.get("/wfh/reports/export.xlsx")
def export_wfh_gps_report(
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    incident_type: str | None = Query(default=None),
    review_status: str | None = Query(default=None),
    employee_id: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
):
    actor = _current_user(authorization)
    f = _register_filters(actor, date_from, date_to, incident_type, review_status, employee_id)
    start, end = f["start"], f["end"]
    if (end - start).days + 1 > MAX_EXPORT_DAYS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"Export at most {MAX_EXPORT_DAYS} days at a time.")
    incidents = list(wfh_location_incidents_collection.find(f["query"], {"_id": 0})
                     .sort([("started_at", 1)]).limit(MAX_INCIDENT_ROWS + 1))
    if len(incidents) > MAX_INCIDENT_ROWS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            "Too many incidents to export. Choose a shorter period or one employee.")
    compliance = _daily_compliance(f["scope_ids"], start.isoformat(), end.isoformat())
    filters = []
    if incident_type:
        filters.append(f"type = {INCIDENT_LABELS.get(incident_type, incident_type)}")
    if review_status:
        filters.append(f"review status = {review_status}")
    if employee_id:
        filters.append(f"employee = {_employee_identity(employee_id)[0]}")
    output = build_gps_report_workbook(
        incidents=incidents, compliance=compliance,
        start=start.isoformat(), end=end.isoformat(),
        generated_by=actor.get("name") or actor.get("full_name") or "User",
        filters_text=", ".join(filters) or "none",
    )
    filename = f"WFH_GPS_Report_{start.isoformat()}_to_{end.isoformat()}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
