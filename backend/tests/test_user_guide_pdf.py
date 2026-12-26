"""HRMS Project Guide and WFH Attendance guidance PDFs.

Run: python -m unittest tests.test_user_guide_pdf
No database is needed: sign-in is patched.
"""
import os
import re
import unittest
from unittest import mock

os.environ.setdefault("MONGODB_DATABASE", "hrms_user_guide_pdf_test")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from reportlab.lib.styles import ParagraphStyle  # noqa: E402

from app import user_guide_pdf  # noqa: E402
from app.wfh_guidance_content import WFH_GUIDANCE_SECTIONS  # noqa: E402


def _text_of(flowables):
    return [(item.text if hasattr(item, "text") else "", getattr(item, "bulletText", None)) for item in flowables]


class GuideBodyFormattingTests(unittest.TestCase):
    def setUp(self):
        user_guide_pdf._register_fonts()
        self.styles = user_guide_pdf._styles()

    def test_numbered_steps_become_separate_list_items(self):
        body = "Intro line.\n1. Open WFH Attendance.\n2. Select Check In.\n\n- Keep Location on."
        items = _text_of(user_guide_pdf._body_flowables(body, self.styles))
        self.assertEqual(items[0], ("Intro line.", None))
        self.assertEqual(items[1], ("Open WFH Attendance.", "1."))
        self.assertEqual(items[2], ("Select Check In.", "2."))
        self.assertEqual(items[3], ("Keep Location on.", "•"))

    def test_leading_label_is_bold_and_text_is_escaped(self):
        items = _text_of(user_guide_pdf._body_flowables("Purpose and where to find it: Use <this> & that.", self.styles))
        self.assertEqual(items[0][0], "<b>Purpose and where to find it:</b> Use &lt;this&gt; &amp; that.")

    def test_sentence_with_colon_after_full_stop_is_not_a_label(self):
        items = _text_of(user_guide_pdf._body_flowables("Wait. Then: retry.", self.styles))
        self.assertNotIn("<b>", items[0][0])


class GuidePdfEndpointTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(user_guide_pdf.router)
        self.client = TestClient(app)

    def test_wfh_guidance_requires_sign_in(self):
        with mock.patch.object(user_guide_pdf, "_current_user", side_effect=HTTPException(status_code=401, detail="Not signed in")):
            response = self.client.get("/api/user-guide/wfh-attendance-pdf")
        self.assertEqual(response.status_code, 401)

    def test_wfh_guidance_pdf_download_and_inline_view(self):
        with mock.patch.object(user_guide_pdf, "_current_user", return_value={"role": "Employee"}):
            download = self.client.get("/api/user-guide/wfh-attendance-pdf")
            inline = self.client.get("/api/user-guide/wfh-attendance-pdf?inline=true")
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download.headers["content-type"], "application/pdf")
        self.assertTrue(download.content.startswith(b"%PDF"))
        self.assertIn("attachment;", download.headers["content-disposition"])
        self.assertIn("HRMS_WFH_Attendance_Guidance.pdf", download.headers["content-disposition"])
        self.assertIn("inline;", inline.headers["content-disposition"])
        self.assertGreaterEqual(len(re.findall(rb"/Type\s*/Page[^s]", download.content)), 4)

    def test_wfh_guidance_content_for_in_app_view(self):
        with mock.patch.object(user_guide_pdf, "_current_user", side_effect=HTTPException(status_code=401, detail="Not signed in")):
            self.assertEqual(self.client.get("/api/user-guide/wfh-attendance").status_code, 401)
        with mock.patch.object(user_guide_pdf, "_current_user", return_value={"role": "Employee"}):
            response = self.client.get("/api/user-guide/wfh-attendance")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["title"], user_guide_pdf.WFH_GUIDANCE_TITLE)
        self.assertEqual([s["title"] for s in data["sections"]], [title for title, _ in WFH_GUIDANCE_SECTIONS])

    def test_wfh_guidance_describes_current_break_flow(self):
        text = " ".join(body for _, body in WFH_GUIDANCE_SECTIONS)
        self.assertIn("select Cancel to take a break", text)
        self.assertNotIn("Start Break", text)

    def test_project_guide_pdf(self):
        payload = {
            "title": "Employee Project Guide", "intro": "Intro", "role": "employee",
            "sections": [{"title": "HRMS Map", "body": "Attendance: My Attendance, WFH Attendance\n1. Open the map."}],
        }
        with mock.patch.object(user_guide_pdf, "_current_user", return_value={"role": "Employee"}):
            response = self.client.post("/api/user-guide/download-pdf", json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertIn("HRMS_Project_Guide.pdf", response.headers["content-disposition"])


if __name__ == "__main__":
    unittest.main()
