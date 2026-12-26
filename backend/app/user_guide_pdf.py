"""Authenticated PDF generation for the HRMS guides.

- POST /api/user-guide/download-pdf: the role-based HRMS Project Guide. The
  frontend sends the sections for the signed-in role (they are built from the
  pages in that role's navigation, including the HRMS Map).
- GET /api/user-guide/wfh-attendance-pdf: the WFH Attendance guidance, built
  from app.wfh_guidance_content so it always matches the current page.
- GET /api/user-guide/wfh-attendance: the same guidance as JSON, shown in the
  app's guidance view.
"""
from __future__ import annotations

from io import BytesIO
from pathlib import Path
import re
from xml.sax.saxutils import escape

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, PageBreak

from app.attendance import _current_user
from app.wfh_guidance_content import WFH_GUIDANCE_INTRO, WFH_GUIDANCE_SECTIONS, WFH_GUIDANCE_TITLE

router = APIRouter(prefix="/api/user-guide", tags=["HRMS User Guide"])
FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
REGULAR_FONT = FONT_DIR / "NotoSans-Regular.ttf"
BOLD_FONT = FONT_DIR / "NotoSans-Bold.ttf"

# "Label: text" at the start of a paragraph; the label is shown in bold.
LABEL_PATTERN = re.compile(r"^([^:.\n]{2,70}):\s+(.+)$", re.DOTALL)
STEP_PATTERN = re.compile(r"^(\d{1,2})\.\s+(.+)$")
BULLET_PATTERN = re.compile(r"^[-•]\s+(.+)$")


class GuideSection(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    body: str = Field(max_length=30000)


class GuidePdfRequest(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    intro: str = Field(default="", max_length=2000)
    role: str = Field(min_length=1, max_length=100)
    sections: list[GuideSection] = Field(min_length=1, max_length=120)


def _register_fonts() -> None:
    if not REGULAR_FONT.is_file() or not BOLD_FONT.is_file():
        raise HTTPException(status_code=500, detail="HRMS guide PDF fonts are not configured.")
    if "HRMSNoto" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("HRMSNoto", str(REGULAR_FONT)))
        pdfmetrics.registerFont(TTFont("HRMSNoto-Bold", str(BOLD_FONT)))
        pdfmetrics.registerFontFamily("HRMSNoto", normal="HRMSNoto", bold="HRMSNoto-Bold", italic="HRMSNoto", boldItalic="HRMSNoto-Bold")


def _styles() -> dict[str, ParagraphStyle]:
    return {
        "cover_title": ParagraphStyle("HRMSCoverTitle", fontName="HRMSNoto-Bold", fontSize=25, leading=32, textColor=colors.HexColor("#17365D"), alignment=TA_LEFT, spaceAfter=12),
        "eyebrow": ParagraphStyle("HRMSEyebrow", fontName="HRMSNoto-Bold", fontSize=9, leading=13, textColor=colors.HexColor("#2563EB"), spaceAfter=18),
        "intro": ParagraphStyle("HRMSIntro", fontName="HRMSNoto", fontSize=11, leading=18, textColor=colors.HexColor("#334155"), spaceAfter=16),
        "h1": ParagraphStyle("HRMSSection", fontName="HRMSNoto-Bold", fontSize=14, leading=19, textColor=colors.HexColor("#1E40AF"), spaceBefore=10, spaceAfter=8, keepWithNext=True),
        "body": ParagraphStyle("HRMSBody", fontName="HRMSNoto", fontSize=9.5, leading=15, textColor=colors.HexColor("#273449"), alignment=TA_LEFT, spaceAfter=7, splitLongWords=1, allowWidows=0, allowOrphans=0),
        "item": ParagraphStyle("HRMSItem", fontName="HRMSNoto", fontSize=9.5, leading=15, textColor=colors.HexColor("#273449"), leftIndent=7 * mm, bulletIndent=1.5 * mm, bulletFontName="HRMSNoto-Bold", spaceAfter=3, splitLongWords=1),
        "toc": ParagraphStyle("HRMSTOC", fontName="HRMSNoto", fontSize=9.5, leading=15, textColor=colors.HexColor("#334155"), leftIndent=5 * mm, spaceAfter=4),
        "small": ParagraphStyle("HRMSSmall", fontName="HRMSNoto", fontSize=8.5, leading=13, textColor=colors.HexColor("#64748B")),
    }


def _with_label(text: str) -> str:
    """Escape text; show a leading "Label:" in bold."""
    match = LABEL_PATTERN.match(text)
    if match:
        return f"<b>{escape(match.group(1).strip())}:</b> {escape(match.group(2).strip())}"
    return escape(text)


def _body_flowables(body: str, styles: dict[str, ParagraphStyle]) -> list:
    """Turn a section body into paragraphs, numbered steps and bullets.

    Blank lines separate paragraphs. Inside a paragraph, lines starting with
    "1. " or "- " become hanging-indent list items; other lines are joined.
    """
    flowables: list = []
    for block in re.split(r"\n\s*\n", body.replace("\r\n", "\n")):
        text_lines: list[str] = []

        def flush_text() -> None:
            if text_lines:
                flowables.append(Paragraph(_with_label(" ".join(text_lines)), styles["body"]))
                text_lines.clear()

        for raw_line in block.split("\n"):
            line = raw_line.strip()
            if not line:
                continue
            step = STEP_PATTERN.match(line)
            bullet = BULLET_PATTERN.match(line)
            if step:
                flush_text()
                flowables.append(Paragraph(_with_label(step.group(2)), styles["item"], bulletText=f"{step.group(1)}."))
            elif bullet:
                flush_text()
                flowables.append(Paragraph(_with_label(bullet.group(1)), styles["item"], bulletText="•"))
            else:
                text_lines.append(line)
        flush_text()
    return flowables


def render_guide_pdf(
    *,
    title: str,
    intro: str,
    sections: list[tuple[str, str]],
    eyebrow: str,
    running_header: str,
    footer_note: str,
    cover_lines: list[str] | None = None,
    closing_note: str = "",
) -> bytes:
    """Render a guide with cover, table of contents and numbered sections."""
    _register_fonts()
    styles = _styles()
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, rightMargin=19 * mm, leftMargin=19 * mm,
        topMargin=21 * mm, bottomMargin=21 * mm,
        title=title, author="HRMS", subject=title,
    )

    def page_chrome(canvas, document):
        canvas.saveState()
        width, height = A4
        if document.page > 1:
            canvas.setStrokeColor(colors.HexColor("#DCE4EF"))
            canvas.setLineWidth(0.5)
            canvas.line(18 * mm, height - 14 * mm, width - 18 * mm, height - 14 * mm)
            canvas.setFont("HRMSNoto-Bold", 7.5)
            canvas.setFillColor(colors.HexColor("#315A91"))
            canvas.drawString(18 * mm, height - 11 * mm, running_header)
            canvas.line(18 * mm, 14 * mm, width - 18 * mm, 14 * mm)
            canvas.setFont("HRMSNoto", 7.5)
            canvas.setFillColor(colors.HexColor("#64748B"))
            canvas.drawString(18 * mm, 9 * mm, footer_note)
            canvas.drawRightString(width - 18 * mm, 9 * mm, f"Page {document.page}")
        canvas.restoreState()

    story: list = [Spacer(1, 35 * mm), Paragraph(escape(eyebrow), styles["eyebrow"]), Paragraph(escape(title), styles["cover_title"])]
    if intro.strip():
        story.append(Paragraph(escape(intro.strip()), styles["intro"]))
    if cover_lines:
        story.append(Spacer(1, 10 * mm))
        story.extend(Paragraph(line, styles["intro"]) for line in cover_lines)
    story.append(PageBreak())
    story.extend([Paragraph("Table of Contents", styles["h1"]), Spacer(1, 3 * mm)])
    for index, (section_title, _) in enumerate(sections, start=1):
        story.append(Paragraph(f"{index}. {escape(section_title)}", styles["toc"]))
    story.append(PageBreak())

    for index, (section_title, body) in enumerate(sections, start=1):
        story.append(Paragraph(f"{index}. {escape(section_title)}", styles["h1"]))
        story.extend(_body_flowables(body, styles))
        story.append(Spacer(1, 2 * mm))
    if closing_note:
        story.extend([Spacer(1, 4 * mm), Paragraph(escape(closing_note), styles["small"])])
    doc.build(story, onFirstPage=page_chrome, onLaterPages=page_chrome)
    return buffer.getvalue()


def _pdf_response(content: bytes, filename: str, inline: bool) -> StreamingResponse:
    disposition = "inline" if inline else "attachment"
    headers = {"Content-Disposition": f'{disposition}; filename="{filename}"', "Cache-Control": "no-store"}
    return StreamingResponse(BytesIO(content), media_type="application/pdf", headers=headers)


@router.post("/download-pdf")
def download_user_guide_pdf(payload: GuidePdfRequest, authorization: str | None = Header(default=None)):
    _current_user(authorization)
    content = render_guide_pdf(
        title=payload.title,
        intro=payload.intro,
        sections=[(section.title, section.body) for section in payload.sections],
        eyebrow="HRMS · PROJECT GUIDE",
        running_header="HRMS PROJECT GUIDE",
        footer_note="Role-based guidance · Follow the permissions shown in your HRMS account",
        cover_lines=[
            f"<b>Role:</b> {escape(payload.role.upper())}",
            "Prepared for the modules and pages available to this signed-in HRMS role.",
        ],
        closing_note="HRMS role-based guide. Use only the pages and actions available to your signed-in account. Company policy and server-side validation govern final decisions.",
    )
    return _pdf_response(content, "HRMS_Project_Guide.pdf", inline=False)


@router.get("/wfh-attendance")
def wfh_attendance_guidance(authorization: str | None = Header(default=None)):
    """The WFH Attendance guidance as data, for the in-app guidance view.

    Same content as the PDF; the body format is described in
    app.wfh_guidance_content.
    """
    _current_user(authorization)
    return {
        "title": WFH_GUIDANCE_TITLE,
        "intro": WFH_GUIDANCE_INTRO,
        "sections": [{"title": title, "body": body} for title, body in WFH_GUIDANCE_SECTIONS],
    }


@router.get("/wfh-attendance-pdf")
def wfh_attendance_guidance_pdf(
    inline: bool = Query(default=False),
    authorization: str | None = Header(default=None),
):
    _current_user(authorization)
    content = render_guide_pdf(
        title=WFH_GUIDANCE_TITLE,
        intro=WFH_GUIDANCE_INTRO,
        sections=WFH_GUIDANCE_SECTIONS,
        eyebrow="HRMS · EMPLOYEE GUIDANCE",
        running_header="HRMS · WFH ATTENDANCE GUIDANCE",
        footer_note="Follow the live messages on the WFH Attendance page · Company policy applies",
        cover_lines=[
            "Applies to the HRMS website and the HRMS Android app.",
            "Face and live-location checks are required at every check-in and check-out.",
        ],
        closing_note="This guidance does not override company attendance policy or HR Admin decisions.",
    )
    return _pdf_response(content, "HRMS_WFH_Attendance_Guidance.pdf", inline=inline)
