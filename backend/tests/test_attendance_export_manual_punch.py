"""Manual WFH punches in the Excel attendance exports."""

import asyncio
import unittest
from collections import defaultdict
from io import BytesIO
from unittest.mock import patch

from bson import ObjectId
from openpyxl import load_workbook

from app import attendance, attendance_export

PENDING = {"status": "pending", "label": "Manual check-in 09:05 (pending)", "punches": [], "removed_sessions": []}
REJECTED = {"status": "rejected", "label": "Absent: manual check-in rejected", "punches": [], "removed_sessions": [{}]}


def _row(day, manual=None, status="Present"):
    return {
        "attendance_date": f"2026-12-{day:02d}", "day": "Thursday", "status": status,
        "check_in_text": "09:05 AM", "check_out_text": "06:00 PM",
        "working_minutes": 480, "break_minutes": 0, "total_duration_minutes": 480,
        "permissions": [], "in_legacy": True, "wfh_manual": manual,
        "attendance_source": "WFH_FACE_GPS", "attendance_source_label": "WFH (Face & GPS)",
    }


def _header_column(sheet, header_row, text):
    return next(col for col in range(1, sheet.max_column + 1) if sheet.cell(header_row, col).value == text)


class MultiEmployeeExportTests(unittest.TestCase):
    def test_manual_punch_column_and_summary_count(self):
        report = {
            "info": {"name": "Test", "user_id": "1", "employee_code": "E1", "employee_id": "E1", "department_name": "Ops"},
            "employee": {"name": "Test"},
            "rows": [_row(1, PENDING), _row(2), _row(3, REJECTED, status="Absent")],
        }
        output = attendance_export.build_multi_employee_attendance_workbook(
            [report], company_name="Co", month=12, year=2026, generated_on="24-Dec-2026",
        )
        sheet = load_workbook(output)["Attendance Report"]
        header_row = next(r for r in range(1, sheet.max_row + 1) if sheet.cell(r, 1).value == "S.No.")
        col = _header_column(sheet, header_row, "Manual WFH Punch")
        self.assertEqual(col, sheet.max_column)
        values = [sheet.cell(header_row + offset, col) for offset in (1, 2, 3)]
        self.assertEqual(values[0].value, "Manual check-in 09:05 (pending)")
        self.assertEqual(values[0].fill.fgColor.rgb[-6:], "FFF2CC")
        self.assertEqual(values[1].value, "—")
        self.assertEqual(values[2].fill.fgColor.rgb[-6:], "F4CCCC")
        cells = {sheet.cell(r, c).value: sheet.cell(r, c + 2).value
                 for r in range(1, sheet.max_row + 1) for c in range(1, sheet.max_column - 1)}
        self.assertEqual(cells.get("Manual WFH Punch Days"), 2)


class MonthlyExportTests(unittest.TestCase):
    def export(self, rows):
        summary = defaultdict(int, {"pending_request_count": 0, "hr_admin_edited_dates": ["2026-12-02"],
                                    "total_working_duration": "8h", "total_break_duration": "0h",
                                    "total_elapsed_duration": "8h", "permission_total_text": "—",
                                    "total_overtime_duration": "0h 00m"})
        employee = {"_id": ObjectId(), "name": "Test Employee", "employee_id": "E1"}
        with (
            patch.object(attendance, "_report_employee", return_value=employee),
            patch.object(attendance, "_monthly_report_rows", return_value=rows),
            patch.object(attendance, "_complete_monthly_report", return_value={"rows": rows, "summary": summary}),
        ):
            response = attendance.export_user_monthly_attendance(str(employee["_id"]), 2026, 12, "Bearer x")

        async def collect():
            return b"".join([chunk async for chunk in response.body_iterator])

        return load_workbook(BytesIO(asyncio.run(collect())))

    def test_manual_punch_column_is_filterable_and_counted(self):
        workbook = self.export([_row(1, PENDING), _row(2)])
        detail = next(sheet for sheet in workbook.worksheets if sheet.title != "Monthly Summary")
        col = _header_column(detail, 3, "Manual WFH Punch")
        self.assertEqual(col, detail.max_column)
        self.assertEqual(detail.cell(4, col).value, "Manual check-in 09:05 (pending)")
        self.assertEqual(detail.cell(4, col).fill.fgColor.rgb[-6:], "FFF2CC")
        last = detail.cell(3, col).column_letter
        # The table and filter now cover every column (they stopped at W).
        self.assertTrue(detail.auto_filter.ref.startswith(f"A3:{last}"))
        self.assertTrue(detail.tables["MonthlyAttendance"].ref.startswith(f"A3:{last}"))

        summary = workbook["Monthly Summary"]
        labels = {summary.cell(r, c).value: summary.cell(r, c + 1).value
                  for r in range(1, summary.max_row + 1) for c in range(1, summary.max_column)}
        self.assertEqual(labels.get("Manual WFH Punch Days"), 1)
        # The HR Admin edited block no longer covers the last metrics.
        for metric in ("Compensatory Time Earned", "Compensatory Time Settled", "Compensatory Time Pending",
                       "Total Qualifying Break Time", "Pending Attendance / Permission Requests"):
            self.assertIn(metric, labels)
        self.assertIn("HR Admin Edited Attendance Summary", labels)
        self.assertEqual(labels.get("Total HR Admin Edited Attendance"), 1)


if __name__ == "__main__":
    unittest.main()
