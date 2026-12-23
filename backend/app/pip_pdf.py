"""PDF export of a Performance Improvement Plan.

Built from the same viewer-specific data the API returns, so an employee's PDF
never contains HR review notes that the employee cannot see on screen.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from io import BytesIO
from typing import Any
from xml.sax.saxutils import escape

from fastapi import HTTPException

from app.payslip_pdf import _company_snapshot
from app.timezone import ORG_TIMEZONE

STATUS_LABELS = {
    "active": "Active", "pending_final_review": "Final review", "closed": "Closed",
    "pending_hr_review": "Awaiting HR review", "changes_requested": "Changes requested",
    "rejected": "Rejected", "withdrawn": "Withdrawn",
}
ACK_LABELS = {"pending": "Awaiting acknowledgement", "acknowledged": "Acknowledged", "not_acknowledged": "Issued, not acknowledged"}
RATING_LABELS = {"on_track": "On track", "at_risk": "At risk", "off_track": "Off track"}
OUTCOME_LABELS = {"successful": "Successful", "not_met": "Goals not met", "extend": "Extend the plan"}
COUNT_LABELS = [
    ("present", "Present"), ("half_day", "Half-day"), ("absent", "Absent"), ("leave", "Leave"),
    ("attendance_issue", "Issue"), ("not_marked", "Not marked"),
]


def _fmt_date(value: Any) -> str:
    if not value:
        return "-"
    if isinstance(value, datetime):
        # MongoDB returns naive datetimes in UTC.
        value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return value.astimezone(ORG_TIMEZONE).strftime("%d %b %Y")
    try:
        return date.fromisoformat(str(value)[:10]).strftime("%d %b %Y")
    except ValueError:
        return str(value)


def _person(person: dict[str, Any] | None) -> str:
    if not person:
        return "-"
    name = person.get("name") or "-"
    return f"{name} ({person['employee_id']})" if person.get("employee_id") else name


def build_pip_pdf(plan: dict[str, Any], employee_business_id: str | None = None) -> bytes:
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import mm
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    except ImportError:
        raise HTTPException(status_code=503, detail="PDF generation requires reportlab. Install backend requirements.")

    company = _company_snapshot(employee_business_id)
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, leftMargin=17 * mm, rightMargin=17 * mm, topMargin=15 * mm, bottomMargin=18 * mm,
        title=f"Performance Improvement Plan {plan['pip_id']}",
    )
    width = A4[0] - doc.leftMargin - doc.rightMargin
    dark, muted, border, shade = (colors.HexColor(c) for c in ("#292929", "#777777", "#D5D5D5", "#F4F5F7"))

    styles = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=9.5, leading=13, textColor=dark)
    small = ParagraphStyle("small", parent=body, fontSize=8.5, leading=11, textColor=muted)
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], fontSize=15, leading=19, textColor=dark, spaceAfter=2)
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], fontSize=11, leading=14, textColor=dark, spaceBefore=10, spaceAfter=4)
    cell = ParagraphStyle("cell", parent=body, fontSize=8.5, leading=11)
    head = ParagraphStyle("head", parent=cell, fontName="Helvetica-Bold")

    def p(text: Any, style=body) -> Paragraph:
        return Paragraph(escape(str(text if text not in (None, "") else "-")).replace("\n", "<br/>"), style)

    def table(rows: list[list[Any]], widths: list[float], header: bool = True) -> Table:
        data = [[p(value, head if header and index == 0 else cell) for value in row] for index, row in enumerate(rows)]
        # splitInRow lets one very tall row (a long note or response) continue on the next page.
        result = Table(data, colWidths=widths, repeatRows=1 if header else 0, splitInRow=1)
        style = [
            ("GRID", (0, 0), (-1, -1), 0.4, border),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
        if header:
            style.append(("BACKGROUND", (0, 0), (-1, 0), shade))
        else:
            style.append(("BACKGROUND", (0, 0), (0, -1), shade))
        result.setStyle(TableStyle(style))
        return result

    story: list[Any] = [
        p(company.get("name") or "", small),
        p("Performance Improvement Plan", h1),
        p(f"{plan['pip_id']}  ·  CONFIDENTIAL", small),
        Spacer(1, 6),
    ]

    ack = plan.get("acknowledgement") or {}
    period = f"{_fmt_date(plan.get('start_date'))} to {_fmt_date(plan.get('end_date'))} ({plan.get('duration_days')} days)"
    summary = [
        ["Employee", _person(plan.get("employee"))],
        ["Department", plan.get("department")],
        ["Reporting Manager", _person(plan.get("manager"))],
        ["HR Admin", _person(plan.get("hr_admin"))],
        ["Status", STATUS_LABELS.get(plan.get("status"), plan.get("status"))],
        ["Plan period", period],
    ]
    if plan.get("extension"):
        ext = plan["extension"]
        summary.append(["Extension", f"{ext['days']} days, from {_fmt_date(ext['previous_end_date'])} to {_fmt_date(ext['new_end_date'])}: {ext.get('comment') or ''}"])
    if ack:
        text = ACK_LABELS.get(ack.get("status"), ack.get("status"))
        if ack.get("acknowledged_at"):
            text += f" on {_fmt_date(ack['acknowledged_at'])}" + (" (late)" if ack.get("late") else "")
        if ack.get("comment"):
            text += f'. Employee comment: "{ack["comment"]}"'
        summary.append(["Acknowledgement", text])
    story.append(table(summary, [40 * mm, width - 40 * mm], header=False))

    story += [p("Reason", h2), p(plan.get("reason"))]
    if plan.get("support"):
        story += [p("Support offered", h2), p(plan["support"])]

    goal_titles = {goal["goal_id"]: goal["title"] for goal in plan.get("goals") or []}
    latest = {}
    for check_in in plan.get("check_ins") or []:
        for rating in check_in.get("ratings") or []:
            latest[rating["goal_id"]] = RATING_LABELS.get(rating["rating"], rating["rating"])
    story += [p("Goals", h2), table(
        [["#", "Goal", "How it is measured", "Target", "Latest rating"]]
        + [[i + 1, g["title"], g["measure"], g["target"], latest.get(g["goal_id"], "-")] for i, g in enumerate(plan.get("goals") or [])],
        [8 * mm, 45 * mm, width - 8 * mm - 45 * mm - 35 * mm - 25 * mm, 35 * mm, 25 * mm],
    )]

    evidence = plan.get("evidence") or {}
    snapshots = [(label, evidence.get(key)) for key, label in (("attendance_baseline", "Before the plan"), ("attendance_during_plan", "During the plan")) if evidence.get(key)]
    if snapshots:
        header = ["Period"] + [label for _, label in COUNT_LABELS] + ["Attendance rate"]
        rows = [header]
        for label, snap in snapshots:
            counts = snap.get("counts") or {}
            rate = snap.get("attendance_rate")
            rows.append(
                [f"{label}\n{_fmt_date(snap['from_date'])} – {_fmt_date(snap['to_date'])}"]
                + [counts.get(key, 0) for key, _ in COUNT_LABELS]
                + ["-" if rate is None else f"{rate}%"]
            )
        other = width - 40 * mm - 22 * mm
        story += [p("Attendance evidence", h2), table(rows, [40 * mm] + [other / len(COUNT_LABELS)] * len(COUNT_LABELS) + [22 * mm]),
                  p("Attendance rate = (present + half of half-days) ÷ working days with a record.", small)]

    story.append(p(f"Check-ins ({len(plan.get('check_ins') or [])})", h2))
    if plan.get("check_ins"):
        rows = [["Date", "By", "Ratings", "Notes", "Employee response"]]
        for check_in in plan["check_ins"]:
            ratings = "\n".join(f"{goal_titles.get(r['goal_id'], '?')}: {RATING_LABELS.get(r['rating'], r['rating'])}" for r in check_in.get("ratings") or [])
            rows.append([_fmt_date(check_in.get("date")), (check_in.get("by") or {}).get("name"), ratings, check_in.get("note"), check_in.get("employee_response")])
        story.append(table(rows, [22 * mm, 26 * mm, 52 * mm, (width - 100 * mm) / 2, (width - 100 * mm) / 2]))
    else:
        story.append(p("No check-ins recorded.", small))

    if plan.get("recommendation"):
        rec = plan["recommendation"]
        story += [p("Manager recommendation", h2), p(f"{OUTCOME_LABELS.get(rec['outcome'], rec['outcome'])}: {rec.get('summary') or ''}")]
    if plan.get("outcome"):
        outcome = plan["outcome"]
        story += [p("Final outcome", h2),
                  p(f"{OUTCOME_LABELS.get(outcome['result'], outcome['result'])} (closed {_fmt_date(outcome.get('at'))})"
                    + (f". {outcome['comment']}" if outcome.get("comment") else ""))]

    history = plan.get("history") or []
    if history:
        story += [p("History", h2), table(
            [["Date", "By", "Action", "Comment"]]
            + [[_fmt_date(e.get("at")), e.get("by_name"), str(e.get("action", "")).replace("_", " ").capitalize(), e.get("comment")] for e in history],
            [24 * mm, 32 * mm, 40 * mm, width - 96 * mm],
        )]

    generated = datetime.now(ORG_TIMEZONE).strftime("%d %b %Y, %I:%M %p IST")

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(muted)
        canvas.drawString(doc.leftMargin, 10 * mm, f"{plan['pip_id']} · Confidential · Generated {generated}")
        canvas.drawRightString(A4[0] - doc.rightMargin, 10 * mm, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()
