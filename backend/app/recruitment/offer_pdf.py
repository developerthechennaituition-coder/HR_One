"""Offer letter PDF (reportlab), branded like the payslip."""
from __future__ import annotations

from datetime import date
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.payslip_pdf import _amount_words_indian, _company_snapshot
from app.pdf_letterhead import add_watermark, draw_letterhead, page_margins

BRAND = colors.HexColor("#1f3b73")


def _money(value: float) -> str:
    """Indian digit grouping: 12,34,567.00"""
    amount = f"{float(value or 0):.2f}"
    whole, fraction = amount.split(".")
    negative = whole.startswith("-")
    whole = whole.lstrip("-")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{'-' if negative else ''}{whole}.{fraction}"


def _date_text(value: str | date | None) -> str:
    if not value:
        return "—"
    parsed = value if isinstance(value, date) else date.fromisoformat(str(value)[:10])
    return parsed.strftime("%d %B %Y")


def build_offer_pdf(offer: dict, candidate: dict, *, draft: bool = False) -> bytes:
    company = _company_snapshot(None)
    company_name = company.get("name") or company.get("company_name") or "Company"
    styles = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=10, leading=14.5, spaceAfter=6)
    small = ParagraphStyle("small", parent=body, fontSize=8.5, leading=11, textColor=colors.HexColor("#555555"))
    heading = ParagraphStyle("heading", parent=styles["Heading2"], fontSize=13, textColor=BRAND, spaceAfter=6)
    right = ParagraphStyle("right", parent=body, alignment=TA_RIGHT)
    e = lambda value: escape(str(value or ""))  # noqa: E731

    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer, pagesize=A4, **page_margins(company),
        title=f"Offer letter - {candidate.get('name')}", author=company_name,
    )

    def decorate(canvas, doc):
        draw_letterhead(canvas, doc, company, reference=f"{company_name} · Private & Confidential · Ref {offer.get('reference')}")

    # The letterhead carries the logo and brand; keep the legal entity, address, ref and date here.
    header = Table([[Paragraph(
        f"<b>{e(company_name)}</b><br/><font size=8.5>{e(company.get('address'))}</font>", body,
    ), Paragraph(f"<b>Ref:</b>&nbsp;{e(offer.get('reference'))}<br/><b>Date:</b> {_date_text(offer.get('issue_date'))}", right)]],
        colWidths=[114 * mm, 60 * mm])
    header.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0),
                                ("RIGHTPADDING", (0, 0), (-1, -1), 0)]))

    annual = float(offer.get("annual_ctc") or 0)
    address_lines = "<br/>".join(e(line) for line in [candidate.get("name"), candidate.get("current_location")] if line)
    reporting = offer.get("reporting_manager_name")
    story = [
        header, Spacer(1, 8 * mm),
        Paragraph(address_lines, body),
        Spacer(1, 4 * mm),
        Paragraph(f"<b>Subject: Offer of employment — {e(offer.get('designation_name'))}</b>", body),
        Paragraph(f"Dear {e(candidate.get('name'))},", body),
        Paragraph(
            f"We are pleased to offer you the position of <b>{e(offer.get('designation_name'))}</b>"
            + (f" in the <b>{e(offer.get('department_name'))}</b> department" if offer.get("department_name") else "")
            + f" at {e(company_name)}. This letter sets out the key terms of your employment.", body),
    ]
    terms = [
        ["Date of joining", _date_text(offer.get("joining_date"))],
        ["Work location", offer.get("work_location") or "—"],
        ["Work mode", offer.get("work_mode") or "—"],
        ["Employment type", offer.get("employment_type") or "Full Time"],
        ["Reporting to", reporting or "—"],
        ["Probation period", f"{offer['probation_months']} months" if offer.get("probation_months") else "Not applicable"],
        ["Annual CTC", f"INR {_money(annual)}"],
        ["", f"({_amount_words_indian(annual)})"],
    ]
    terms_table = Table([[Paragraph(f"<b>{e(label)}</b>", body), Paragraph(e(value), body)] for label, value in terms], colWidths=[45 * mm, 129 * mm])
    terms_table.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                                     ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f5f7fb"))]))
    story += [Spacer(1, 2 * mm), terms_table, Spacer(1, 4 * mm)]
    story.append(Paragraph(
        "Your compensation details are given in Annexure A. Salary is paid monthly and is subject to applicable statutory deductions "
        "and the company's policies as amended from time to time.", body))
    if offer.get("probation_months"):
        story.append(Paragraph(
            f"You will be on probation for {offer['probation_months']} months from your date of joining, after which your "
            "confirmation will be based on your performance.", body))
    story.append(Paragraph(
        "This offer is subject to satisfactory verification of your documents, credentials and references. "
        "Please bring the originals of the documents uploaded in the onboarding portal on your first day.", body))
    if offer.get("additional_terms"):
        story.append(Paragraph(f"<b>Additional terms:</b> {e(offer['additional_terms'])}".replace("\n", "<br/>"), body))
    story.append(Paragraph(
        f"Please confirm your acceptance by <b>{_date_text(offer.get('expires_at'))}</b> using the link in the offer email. "
        "This offer lapses automatically if it is not accepted by that date.", body))
    story += [Spacer(1, 3 * mm), Paragraph("We look forward to welcoming you to the team.", body), Spacer(1, 10 * mm)]
    signature = Table([[
        Paragraph(f"For <b>{e(company_name)}</b><br/><br/><br/>{e(offer.get('signatory_name') or 'Human Resources')}<br/>"
                  f"<font size=8.5>{e(offer.get('signatory_title') or 'HR Department')}</font>", body),
        Paragraph(
            ("<b>Accepted</b><br/><br/>"
             f"{e(offer.get('accepted_name'))}<br/><font size=8.5>Electronically accepted on {_date_text(offer.get('responded_at'))}</font>")
            if offer.get("status") == "accepted" else
            "<b>Acceptance</b><br/><br/><br/>Signature: ____________________<br/><font size=8.5>Name &amp; date</font>", body),
    ]], colWidths=[87 * mm, 87 * mm])
    signature.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    story += [KeepTogether(signature), PageBreak()]

    # Annexure A — compensation breakup
    story += [Paragraph("Annexure A — Compensation structure", heading),
              Paragraph(f"{e(candidate.get('name'))} · {e(offer.get('designation_name'))}", small), Spacer(1, 3 * mm)]
    rows = [["Component", "Monthly (INR)", "Annual (INR)"]]
    earnings = [item for item in offer.get("components", []) if item.get("category") == "earning"]
    deductions = [item for item in offer.get("components", []) if item.get("category") == "deduction"]
    for item in earnings:
        rows.append([item["name"], _money(item["monthly_amount"]), _money(item["monthly_amount"] * 12)])
    gross = sum(item["monthly_amount"] for item in earnings)
    rows.append(["Gross earnings", _money(gross), _money(gross * 12)])
    deduction_start = len(rows)
    for item in deductions:
        rows.append([f"Less: {item['name']}", _money(item["monthly_amount"]), _money(item["monthly_amount"] * 12)])
    deduction_total = sum(item["monthly_amount"] for item in deductions)
    if deductions:
        rows.append(["Estimated net take-home", _money(gross - deduction_total), _money((gross - deduction_total) * 12)])
    rows.append(["Total Cost to Company (CTC)", "", _money(annual)])
    table = Table(rows, colWidths=[90 * mm, 42 * mm, 42 * mm])
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), BRAND), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c9d1e3")), ("FONTSIZE", (0, 0), (-1, -1), 9.5),
        ("FONTNAME", (0, len(earnings) + 1), (-1, len(earnings) + 1), "Helvetica-Bold"),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"), ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#eef2fa")),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]
    if deductions:
        style.append(("TEXTCOLOR", (0, deduction_start), (-1, deduction_start + len(deductions) - 1), colors.HexColor("#9a1c1c")))
        style.append(("FONTNAME", (0, -2), (-1, -2), "Helvetica-Bold"))
    table.setStyle(TableStyle(style))
    story += [table, Spacer(1, 4 * mm), Paragraph(
        "Statutory deductions (PF, ESI, professional tax and income tax) apply as per law. "
        "The net take-home shown is indicative and may vary with your tax declarations.", small)]

    add_watermark(document, "DRAFT" if draft else "Confidential")
    document.build(story, onFirstPage=decorate, onLaterPages=decorate)
    return buffer.getvalue()
