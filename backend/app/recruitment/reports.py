"""Recruitment reports: funnel, time-to-hire, stage durations, sources, recruiters, interviewers, offers.

The cohort is the set of applications created in the selected date range (in the
organization's timezone); activity metrics (calls, interviews) use the same range.
HR sees every job; an HOD sees the jobs they approve.
"""
from __future__ import annotations

import io
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from statistics import mean, median
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from app.recruitment.common import (
    APPLICATION_STATUSES, STAGE_KEYS, STAGE_LABELS, _aware, applications_collection, calls_collection,
    candidates_collection, feedback_collection, interviews_collection, jobs_collection, offers_collection,
    org_day_bounds, org_today, parse_oid, recruitment_reader, user_brief, visible_job_ids,
)

router = APIRouter()
STAGE_INDEX = {key: index for index, key in enumerate(STAGE_KEYS)}
MAX_RANGE_DAYS = 731


def _days(start: Any, end: Any) -> float | None:
    if not start or not end:
        return None
    return round((_aware(end) - _aware(start)).total_seconds() / 86400, 1)


def _summary(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "average": None, "median": None, "fastest": None, "slowest": None}
    return {"count": len(values), "average": round(mean(values), 1), "median": round(median(values), 1),
            "fastest": round(min(values), 1), "slowest": round(max(values), 1)}


def _pct(part: int, whole: int) -> float | None:
    return round(part * 100 / whole, 1) if whole else None


def _stage_entries(app: dict) -> dict[str, datetime]:
    """First time the application entered each stage."""
    entries: dict[str, datetime] = {"applied": app.get("created_at")}
    for entry in sorted(app.get("timeline") or [], key=lambda item: _aware(item.get("at"))):
        stage = entry.get("to_stage")
        if entry.get("type") == "move" and stage and stage not in entries:
            entries[stage] = entry.get("at")
    if app.get("stage") not in entries:
        entries[app.get("stage")] = app.get("updated_at") or app.get("created_at")
    return entries


def _furthest_stage(entries: dict[str, datetime]) -> int:
    return max(STAGE_INDEX.get(stage, 0) for stage in entries)


def build_report(start: date, end: date, user: dict, job_id: str | None = None, department: str | None = None) -> dict:
    if end < start:
        raise HTTPException(422, "The end date must be on or after the start date.")
    if (end - start).days > MAX_RANGE_DAYS:
        raise HTTPException(422, "Choose a range of up to 2 years.")
    range_start, _ = org_day_bounds(start)
    _, range_end = org_day_bounds(end)

    job_query: dict = {}
    visible = visible_job_ids(user)
    if visible is not None:
        job_query["_id"] = {"$in": visible}
    if job_id:
        job_query["_id"] = parse_oid(job_id, "Job") if visible is None or parse_oid(job_id, "Job") in visible else None
    if department:
        job_query["department_name"] = department
    jobs = {job["_id"]: job for job in jobs_collection.find(job_query)}
    job_ids = list(jobs)

    apps = list(applications_collection.find({"job_id": {"$in": job_ids}, "created_at": {"$gte": range_start, "$lt": range_end}}))
    candidates = {item["_id"]: item for item in candidates_collection.find({"_id": {"$in": list({app["candidate_id"] for app in apps})}}, {"source": 1})}
    cache: dict = {}

    # ---- Funnel -----------------------------------------------------------
    furthest = {}
    entries_by_app = {}
    for app in apps:
        entries = _stage_entries(app)
        entries_by_app[app["_id"]] = entries
        furthest[app["_id"]] = _furthest_stage(entries)
    total = len(apps)
    funnel = []
    previous = total
    for index, key in enumerate(STAGE_KEYS):
        reached = sum(1 for value in furthest.values() if value >= index)
        funnel.append({"key": key, "label": STAGE_LABELS[key], "reached": reached,
                       "of_applied": _pct(reached, total), "from_previous": _pct(reached, previous)})
        previous = reached

    # ---- Time to hire & stage durations -----------------------------------
    hire_days = []
    for app in apps:
        joined_at = (app.get("conversion") or {}).get("completed_at") or entries_by_app[app["_id"]].get("joined")
        if app.get("stage") == "joined" and joined_at:
            days = _days(app.get("created_at"), joined_at)
            if days is not None:
                hire_days.append(days)
    durations: dict[str, list[float]] = defaultdict(list)
    for entries in entries_by_app.values():
        ordered = sorted((STAGE_INDEX.get(stage, 0), at) for stage, at in entries.items() if at)
        for (index, at), (_next_index, next_at) in zip(ordered, ordered[1:]):
            days = _days(at, next_at)
            if days is not None and days >= 0:
                durations[STAGE_KEYS[index]].append(days)
    stage_durations = [{"key": key, "label": STAGE_LABELS[key], **_summary(durations.get(key, []))}
                       for key in STAGE_KEYS[:-1] if durations.get(key)]

    # ---- Sources ----------------------------------------------------------
    source_rows: dict[str, Counter] = defaultdict(Counter)
    for app in apps:
        source = (candidates.get(app["candidate_id"]) or {}).get("source") or "Other"
        reached = furthest[app["_id"]]
        row = source_rows[source]
        row["applications"] += 1
        row["shortlisted"] += reached >= STAGE_INDEX["shortlisted"]
        row["interviewed"] += reached >= STAGE_INDEX["interview"]
        row["offered"] += reached >= STAGE_INDEX["offered"]
        row["joined"] += app.get("stage") == "joined"
    sources = sorted(({"source": key, **dict(value), "shortlist_rate": _pct(value["shortlisted"], value["applications"]),
                       "hire_rate": _pct(value["joined"], value["applications"])} for key, value in source_rows.items()),
                     key=lambda item: -item["applications"])

    # ---- Recruiters -------------------------------------------------------
    recruiter_rows: dict[str, Counter] = defaultdict(Counter)
    for app in apps:
        owner = app.get("owner_id") or "unassigned"
        recruiter_rows[owner]["candidates"] += 1
        recruiter_rows[owner]["shortlisted"] += furthest[app["_id"]] >= STAGE_INDEX["shortlisted"]
        recruiter_rows[owner]["joined"] += app.get("stage") == "joined"
    for row in calls_collection.aggregate([
        {"$match": {"job_id": {"$in": job_ids}, "called_at": {"$gte": range_start, "$lt": range_end}}},
        {"$group": {"_id": "$called_by", "calls": {"$sum": 1}, "connected": {"$sum": {"$cond": ["$connected", 1, 0]}}}},
    ]):
        recruiter_rows[row["_id"] or "unassigned"]["calls"] += row["calls"]
        recruiter_rows[row["_id"] or "unassigned"]["connected_calls"] += row["connected"]
    recruiters = sorted(({"user": user_brief(key, cache) if key != "unassigned" else {"id": None, "name": "Unassigned"},
                          "candidates": value["candidates"], "calls": value["calls"], "connected_calls": value["connected_calls"],
                          "connect_rate": _pct(value["connected_calls"], value["calls"]), "shortlisted": value["shortlisted"],
                          "joined": value["joined"]} for key, value in recruiter_rows.items()),
                        key=lambda item: -(item["candidates"] + item["calls"]))

    # ---- Interviewers -----------------------------------------------------
    interviews = list(interviews_collection.find({"job_id": {"$in": job_ids}, "status": {"$in": ["scheduled", "completed"]},
                                                  "scheduled_start": {"$gte": range_start, "$lt": range_end}}))
    feedback = {(item["interview_id"], item["panelist_id"]): item for item in feedback_collection.find({"interview_id": {"$in": [item["_id"] for item in interviews]}})}
    panel_rows: dict[str, dict] = defaultdict(lambda: {"interviews": 0, "submitted": 0, "pending": 0, "turnaround": [], "scores": [], "recommendations": Counter()})
    now = datetime.now().astimezone()
    for interview in interviews:
        for member in interview.get("panel", []):
            row = panel_rows[member["user_id"]]
            row["interviews"] += 1
            record = feedback.get((interview["_id"], member["user_id"]))
            if record:
                row["submitted"] += 1
                hours = (_aware(record["submitted_at"]) - _aware(interview["scheduled_end"])).total_seconds() / 3600
                row["turnaround"].append(max(hours, 0))
                if record.get("average_score") is not None:
                    row["scores"].append(record["average_score"])
                row["recommendations"][record.get("recommendation")] += 1
            elif _aware(interview["scheduled_end"]) < now:
                row["pending"] += 1
    interviewers = sorted(({
        "user": user_brief(key, cache), "interviews": value["interviews"], "feedback_submitted": value["submitted"],
        "feedback_pending": value["pending"],
        "avg_turnaround_hours": round(mean(value["turnaround"]), 1) if value["turnaround"] else None,
        "avg_score_given": round(mean(value["scores"]), 2) if value["scores"] else None,
        "hire_recommendation_rate": _pct(value["recommendations"]["strong_hire"] + value["recommendations"]["hire"], value["submitted"]),
    } for key, value in panel_rows.items()), key=lambda item: -item["interviews"])
    round_results = Counter(item.get("result") or "pending" for item in interviews)

    # ---- Offers -----------------------------------------------------------
    offers = list(offers_collection.find({"job_id": {"$in": job_ids}, "created_at": {"$gte": range_start, "$lt": range_end},
                                          "status": {"$ne": "superseded"}}))
    offer_status = Counter(item["status"] for item in offers)
    responded = offer_status["accepted"] + offer_status["declined"] + offer_status["expired"]
    accepted_apps = {item["application_id"] for item in offers if item["status"] == "accepted"}
    accepted_app_docs = list(applications_collection.find({"_id": {"$in": list(accepted_apps)}}, {"stage": 1, "status": 1}))
    joined_after_accept = sum(1 for app in accepted_app_docs if app.get("stage") == "joined")
    dropped_after_accept = sum(1 for app in accepted_app_docs if app.get("status") in {"rejected", "withdrawn"})
    offer_ctc = [item["annual_ctc"] for item in offers if item["status"] == "accepted"]
    offers_summary = {
        "made": len(offers), "sent": sum(1 for item in offers if item.get("sent_at")),
        "accepted": offer_status["accepted"], "declined": offer_status["declined"], "expired": offer_status["expired"],
        "withdrawn": offer_status["withdrawn"], "awaiting_response": offer_status["sent"],
        "awaiting_approval": offer_status["pending_approval"],
        "acceptance_rate": _pct(offer_status["accepted"], responded),
        "joined_after_acceptance": joined_after_accept, "dropped_after_acceptance": dropped_after_accept,
        "over_budget": sum(1 for item in offers if item.get("over_budget")),
        "average_accepted_ctc": round(mean(offer_ctc)) if offer_ctc else None,
        "decline_reasons": [{"reason": key, "count": value} for key, value in Counter(item.get("decline_reason") for item in offers if item["status"] == "declined").most_common()],
    }

    # ---- Closures & jobs --------------------------------------------------
    closed = Counter((app.get("status"), app.get("status_reason") or "Not specified") for app in apps if app.get("status") in {"rejected", "withdrawn"})
    closure_reasons = [{"status": APPLICATION_STATUSES.get(status), "reason": reason, "count": count} for (status, reason), count in closed.most_common()]
    apps_per_job = Counter(app["job_id"] for app in apps)
    joined_per_job = Counter(app["job_id"] for app in apps if app.get("stage") == "joined")
    job_rows = []
    for job_key, job in jobs.items():
        first_join = applications_collection.find_one({"job_id": job_key, "stage": "joined"}, sort=[("updated_at", 1)], projection={"conversion": 1, "updated_at": 1})
        filled_at = ((first_join or {}).get("conversion") or {}).get("completed_at") or (first_join or {}).get("updated_at")
        job_rows.append({
            "id": str(job_key), "job_code": job.get("job_code"), "title": job.get("title"), "department": job.get("department_name"),
            "status": job.get("status"), "openings": job.get("openings"), "filled": job.get("filled") or 0,
            "applications_in_range": apps_per_job.get(job_key, 0), "joined_in_range": joined_per_job.get(job_key, 0),
            "days_open": _days(job.get("created_at"), filled_at or datetime.now().astimezone()),
            "time_to_fill_days": _days(job.get("created_at"), filled_at) if filled_at else None,
        })
    job_rows.sort(key=lambda item: (item["status"] != "open", -(item["applications_in_range"])))

    hires = sum(1 for app in apps if app.get("stage") == "joined")
    return {
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "filters": {"job_id": job_id, "department": department},
        "headline": {
            "applications": total, "hires": hires, "hire_rate": _pct(hires, total),
            "median_time_to_hire_days": _summary(hire_days)["median"],
            "offer_acceptance_rate": offers_summary["acceptance_rate"], "open_jobs": sum(1 for job in jobs.values() if job.get("status") == "open"),
            "interviews": len(interviews),
        },
        "funnel": funnel,
        "time_to_hire": _summary(hire_days),
        "stage_durations": stage_durations,
        "sources": sources,
        "recruiters": recruiters,
        "interviewers": interviewers,
        "round_results": {key: round_results.get(key, 0) for key in ("pass", "hold", "fail", "pending")},
        "offers": offers_summary,
        "closure_reasons": closure_reasons,
        "jobs": job_rows,
        "departments": sorted({job.get("department_name") for job in jobs_collection.find(
            {"_id": {"$in": visible}} if visible is not None else {}, {"department_name": 1}) if job.get("department_name")}),
    }


def _range(start: date | None, end: date | None) -> tuple[date, date]:
    end = end or org_today()
    start = start or (end - timedelta(days=89))
    return start, end


@router.get("/reports")
def recruitment_report(
    start: date | None = Query(default=None), end: date | None = Query(default=None),
    job_id: str | None = Query(default=None), department: str | None = Query(default=None),
    user: dict = Depends(recruitment_reader),
):
    start, end = _range(start, end)
    return build_report(start, end, user, job_id, department)


@router.get("/reports/export.xlsx")
def export_report(
    start: date | None = Query(default=None), end: date | None = Query(default=None),
    job_id: str | None = Query(default=None), department: str | None = Query(default=None),
    user: dict = Depends(recruitment_reader),
):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    start, end = _range(start, end)
    report = build_report(start, end, user, job_id, department)
    workbook = Workbook()
    header_font, header_fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3B73")

    def sheet(title: str, headers: list[str], rows: list[list[Any]], first: bool = False):
        ws = workbook.active if first else workbook.create_sheet(title)
        ws.title = title
        ws.append(headers)
        for cell in ws[1]:
            cell.font, cell.fill = header_font, header_fill
            cell.alignment = Alignment(wrap_text=True, vertical="center")
        for row in rows:
            ws.append(row)
        for index, header in enumerate(headers, start=1):
            width = max([len(str(header))] + [len(str(row[index - 1])) for row in rows if index - 1 < len(row) and row[index - 1] is not None])
            ws.column_dimensions[get_column_letter(index)].width = min(max(width + 2, 10), 50)
        ws.freeze_panes = "A2"

    headline = report["headline"]
    sheet("Summary", ["Metric", "Value"], [
        ["Period", f"{start.isoformat()} to {end.isoformat()}"], ["Applications", headline["applications"]], ["Hires", headline["hires"]],
        ["Hire rate %", headline["hire_rate"]], ["Median time to hire (days)", headline["median_time_to_hire_days"]],
        ["Average time to hire (days)", report["time_to_hire"]["average"]], ["Offer acceptance rate %", headline["offer_acceptance_rate"]],
        ["Interviews held", headline["interviews"]], ["Open jobs", headline["open_jobs"]],
    ], first=True)
    sheet("Funnel", ["Stage", "Reached", "% of applied", "% from previous stage"],
          [[row["label"], row["reached"], row["of_applied"], row["from_previous"]] for row in report["funnel"]])
    sheet("Stage durations", ["Stage", "Transitions", "Average days", "Median days", "Fastest", "Slowest"],
          [[row["label"], row["count"], row["average"], row["median"], row["fastest"], row["slowest"]] for row in report["stage_durations"]])
    sheet("Sources", ["Source", "Applications", "Shortlisted", "Interviewed", "Offered", "Joined", "Shortlist rate %", "Hire rate %"],
          [[row["source"], row["applications"], row["shortlisted"], row["interviewed"], row["offered"], row["joined"], row["shortlist_rate"], row["hire_rate"]] for row in report["sources"]])
    sheet("Recruiters", ["Recruiter", "Candidates owned", "Calls", "Connected", "Connect rate %", "Shortlisted", "Joined"],
          [[(row["user"] or {}).get("name"), row["candidates"], row["calls"], row["connected_calls"], row["connect_rate"], row["shortlisted"], row["joined"]] for row in report["recruiters"]])
    sheet("Interviewers", ["Panelist", "Interviews", "Feedback submitted", "Feedback pending", "Avg turnaround (hours)", "Avg score given", "Hire recommendation %"],
          [[(row["user"] or {}).get("name"), row["interviews"], row["feedback_submitted"], row["feedback_pending"], row["avg_turnaround_hours"], row["avg_score_given"], row["hire_recommendation_rate"]] for row in report["interviewers"]])
    offers = report["offers"]
    sheet("Offers", ["Metric", "Value"], [
        ["Offers made", offers["made"]], ["Sent", offers["sent"]], ["Accepted", offers["accepted"]], ["Declined", offers["declined"]],
        ["Expired", offers["expired"]], ["Withdrawn", offers["withdrawn"]], ["Awaiting response", offers["awaiting_response"]],
        ["Acceptance rate %", offers["acceptance_rate"]], ["Joined after acceptance", offers["joined_after_acceptance"]],
        ["Dropped after acceptance", offers["dropped_after_acceptance"]], ["Above budget", offers["over_budget"]],
        ["Average accepted CTC", offers["average_accepted_ctc"]],
    ] + [[f"Declined: {item['reason']}", item["count"]] for item in offers["decline_reasons"]])
    sheet("Closures", ["Outcome", "Reason", "Count"], [[row["status"], row["reason"], row["count"]] for row in report["closure_reasons"]])
    sheet("Jobs", ["Code", "Title", "Department", "Status", "Openings", "Filled", "Applications (range)", "Joined (range)", "Days open", "Time to fill (days)"],
          [[row["job_code"], row["title"], row["department"], row["status"], row["openings"], row["filled"], row["applications_in_range"], row["joined_in_range"], row["days_open"], row["time_to_fill_days"]] for row in report["jobs"]])
    buffer = io.BytesIO()
    workbook.save(buffer)
    filename = f"recruitment-report-{start.isoformat()}-to-{end.isoformat()}.xlsx"
    return Response(content=buffer.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})
