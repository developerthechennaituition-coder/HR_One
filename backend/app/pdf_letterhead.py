"""Company letterhead drawn on every page of formal PDFs (PIP, offer letter).

The text comes from the company's ``letterhead`` settings (Company Setup), so
nothing institution-specific is hard-coded. Empty fields are simply left out.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfbase.pdfmetrics import stringWidth

NAVY = colors.HexColor("#1f3b73")
ORANGE = colors.HexColor("#e8890c")
GREY = colors.HexColor("#555555")
RULE = colors.HexColor("#c9d1e3")
LOGO = Path(__file__).resolve().parents[1] / "assets" / "images" / "TCT_Company logo.jpg"
LETTERHEAD_FIELDS = ("brand_name", "tagline", "established", "accreditation", "regions", "phones", "email", "website")

SIDE = 18 * mm
LOGO_SIZE = 24 * mm
ESTABLISHED_SPACE = 5 * mm  # room for the established year under the logo
TOP_GAP = 10 * mm
COLUMN_GAP = 5 * mm  # between the logo and the brand/accreditation column
BRAND_MAX_SIZE = 30
TAGLINE_SIZE = 10.5
ACCREDITATION_SIZE = 8.5
ACCREDITATION_LEADING = 11
BRAND_TO_ACCREDITATION = 8 * mm  # baseline to baseline
RULE_GAP = 3.5 * mm  # between the tallest header block and the navy rule
FOOTER_TOP = 24 * mm  # the rule above the footer; content must stay above it
FRAME_PADDING = 6  # points; SimpleDocTemplate's default frame padding on every side


def letterhead_settings(company: dict[str, Any] | None) -> dict[str, str]:
    company = company or {}
    raw = company.get("letterhead") if isinstance(company.get("letterhead"), dict) else {}
    settings = {key: str(raw.get(key) or "").strip() for key in LETTERHEAD_FIELDS}
    legal_name = str(company.get("name") or company.get("company_name") or "").strip()
    settings["brand_name"] = settings["brand_name"] or legal_name
    # The legal entity goes in the footer when the brand name does not already say it.
    settings["legal_name"] = legal_name if legal_name.casefold() != settings["brand_name"].casefold() else ""
    return settings


def _fit_font(text: str, font: str, size: float, width: float) -> float:
    while size > 10 and stringWidth(text, font, size) > width:
        size -= 0.5
    return size


def _header_layout(settings: dict[str, str]) -> dict[str, Any]:
    """Positions of every header element, as distances down from the top of the page.

    The text column (brand name, optional tagline, accreditation lines) is
    centred vertically against the logo block so neither looks top-heavy.
    """
    has_logo = LOGO.is_file()
    text_left = SIDE + LOGO_SIZE + COLUMN_GAP if has_logo else SIDE
    text_width = A4[0] - SIDE - text_left
    brand = settings["brand_name"].upper()
    brand_size = _fit_font(brand, "Helvetica-Bold", BRAND_MAX_SIZE, text_width) if brand else 0

    lines: list[str] = []
    for paragraph in settings["accreditation"].splitlines():
        if paragraph.strip():
            lines += simpleSplit(paragraph.strip(), "Times-Roman", ACCREDITATION_SIZE, text_width)

    # Baselines relative to the top of the text column.
    cursor = brand_size * 0.72  # cap height of the brand name
    brand_baseline = cursor
    tagline_baseline = None
    if settings["tagline"]:
        cursor += 5.5 * mm
        tagline_baseline = cursor
    accreditation_baselines = []
    for index, _ in enumerate(lines):
        cursor += (BRAND_TO_ACCREDITATION if index == 0 else ACCREDITATION_LEADING)
        accreditation_baselines.append(cursor)
    text_height = cursor + (2 if lines else 0)  # descenders of the last line

    logo_height = (LOGO_SIZE + (ESTABLISHED_SPACE if settings["established"] else 0)) if has_logo else 0
    block = max(logo_height, text_height)
    text_top = TOP_GAP + (block - text_height) / 2
    logo_top = TOP_GAP + (block - logo_height) / 2
    return {
        "has_logo": has_logo, "text_left": text_left, "brand": brand, "brand_size": brand_size,
        "logo_top": logo_top, "brand_baseline": text_top + brand_baseline,
        "tagline_baseline": None if tagline_baseline is None else text_top + tagline_baseline,
        "accreditation": list(zip(lines, (text_top + b for b in accreditation_baselines))),
        "rule": TOP_GAP + block + RULE_GAP,
    }


def page_margins(company: dict[str, Any] | None) -> dict[str, float]:
    """Margins for SimpleDocTemplate that keep the story clear of the letterhead.

    The side margins allow for the frame's own padding, so text and tables line
    up exactly with the header and footer rules. The usable width is then
    ``content_width()``.
    """
    layout = _header_layout(letterhead_settings(company))
    return {
        "leftMargin": SIDE - FRAME_PADDING, "rightMargin": SIDE - FRAME_PADDING,
        "topMargin": layout["rule"] + 6 * mm - FRAME_PADDING,
        "bottomMargin": FOOTER_TOP + 5 * mm - FRAME_PADDING,
    }


def content_width() -> float:
    """Width available to text and tables between the side rules."""
    return A4[0] - 2 * SIDE


def add_watermark(doc, text: str) -> None:
    """Stamp a faint diagonal word on every page, drawn after the content so
    shaded tables cannot hide it. Call before ``doc.build``."""
    def stamp() -> None:
        canvas = doc.canv
        canvas.saveState()
        canvas.setFont("Helvetica-Bold", 78)
        canvas.setFillColor(colors.Color(0.85, 0.2, 0.25, alpha=0.06))
        canvas.translate(A4[0] / 2, A4[1] / 2)
        canvas.rotate(40)
        canvas.drawCentredString(0, 0, text)
        canvas.restoreState()

    doc.afterPage = stamp


def draw_letterhead(canvas, doc, company: dict[str, Any] | None, *, reference: str = "") -> None:
    settings = letterhead_settings(company)
    layout = _header_layout(settings)
    page_width, page_height = A4
    right = page_width - SIDE
    top = lambda offset: page_height - offset  # noqa: E731  (offsets are measured down from the page top)
    canvas.saveState()

    # Header: logo with the established year under it, and a left-aligned text column beside it.
    if layout["has_logo"]:
        canvas.drawImage(ImageReader(str(LOGO)), SIDE, top(layout["logo_top"] + LOGO_SIZE), LOGO_SIZE, LOGO_SIZE,
                         preserveAspectRatio=True, anchor="c", mask="auto")
        if settings["established"]:
            canvas.setFont("Helvetica-Bold", 9)
            canvas.setFillColor(colors.HexColor("#333333"))
            canvas.drawCentredString(SIDE + LOGO_SIZE / 2, top(layout["logo_top"] + LOGO_SIZE + 4 * mm),
                                     settings["established"])

    text_left = layout["text_left"]
    if layout["brand"]:
        canvas.setFont("Helvetica-Bold", layout["brand_size"])
        canvas.setFillColor(NAVY)
        canvas.drawString(text_left, top(layout["brand_baseline"]), layout["brand"])
    if layout["tagline_baseline"] is not None:
        canvas.setFont("Helvetica-Bold", TAGLINE_SIZE)
        canvas.setFillColor(ORANGE)
        canvas.drawRightString(right, top(layout["tagline_baseline"]), settings["tagline"].upper())
    canvas.setFont("Times-Roman", ACCREDITATION_SIZE)
    canvas.setFillColor(GREY)
    for line, baseline in layout["accreditation"]:
        canvas.drawString(text_left, top(baseline), line)

    canvas.setStrokeColor(NAVY)
    canvas.setLineWidth(1.2)
    canvas.line(SIDE, top(layout["rule"]), right, top(layout["rule"]))

    # Footer: legal name and contact lines centred, then reference and page number.
    canvas.setStrokeColor(RULE)
    canvas.setLineWidth(0.6)
    canvas.line(SIDE, FOOTER_TOP, right, FOOTER_TOP)
    first = "  ".join(part for part in (
        settings["regions"], f"Phone: {settings['phones']}" if settings["phones"] else "") if part)
    second = "  ".join(part for part in (
        f"Email: {settings['email']}" if settings["email"] else "",
        f"Website: {settings['website']}" if settings["website"] else "") if part)
    lines = [(line, font) for line, font in (
        (settings["legal_name"], "Times-Bold"), (first, "Times-Roman"), (second, "Times-Roman")) if line]
    for index, (line, font) in enumerate(lines):
        canvas.setFont(font, 8)
        canvas.setFillColor(GREY)
        canvas.drawCentredString(page_width / 2, FOOTER_TOP - (4 + 3.6 * index) * mm, line)

    canvas.setFont("Helvetica", 7)
    canvas.setFillColor(colors.HexColor("#777777"))
    if reference:
        canvas.drawString(SIDE, 6 * mm, reference)
    canvas.drawRightString(right, 6 * mm, f"Page {doc.page}")
    canvas.restoreState()
