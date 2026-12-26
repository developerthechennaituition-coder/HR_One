"""Submitting the WFH Late Check-In Permission form (draft -> approval request)."""
import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from bson import ObjectId

from app import attendance
from app.attendance import COMPANY_TZ


class FakeRequest:
    async def json(self):
        return {"draft_id": "draft-token"}


class LateCheckInSubmitTests(unittest.TestCase):
    def submit(self, stored_clicked_at, now_local):
        user = {"_id": ObjectId(), "role": "Employee", "is_wfh_enabled": True}
        draft = {"_id": "draft-1", "clicked_at": stored_clicked_at}
        submit_request = MagicMock()
        with patch.object(attendance, "_ensure_wfh_attendance_enabled"), \
             patch.object(attendance, "_require_wfh_employee", return_value=user), \
             patch.object(attendance, "_assert_wfh_email_scope"), \
             patch.object(attendance, "company_now", return_value=now_local), \
             patch.object(attendance.wfh_late_check_in_drafts_collection, "find_one", return_value=draft), \
             patch.object(attendance.wfh_late_check_in_drafts_collection, "delete_one"), \
             patch.object(attendance, "_wfh_effective_schedule", return_value={"scheduled_start": "11:00"}), \
             patch.object(attendance, "_wfh_late_check_in_request", side_effect=[None, {"_id": ObjectId()}]), \
             patch.object(attendance, "_wfh_check_in_deadlines", return_value=(now_local, now_local, now_local)), \
             patch.object(attendance, "_submit_wfh_late_check_in_request", submit_request), \
             patch.object(attendance, "_wfh_late_check_in_status", return_value={"status": "pending"}):
            result = asyncio.run(attendance.submit_wfh_late_check_in(FakeRequest(), "Bearer token"))
        return result, submit_request

    def test_naive_stored_click_time_is_treated_as_utc(self):
        # MongoDB returns the stored click time as a naive UTC datetime.
        # 06:55 UTC is 12:25 in Asia/Kolkata; the permission ends one hour later.
        now_local = datetime(2026, 12, 23, 12, 26, tzinfo=COMPANY_TZ)
        result, submit_request = self.submit(datetime(2026, 12, 23, 6, 55), now_local)
        self.assertEqual(result["status"], "pending")
        args = submit_request.call_args.args
        requested_end, click_at = args[5], args[6]
        self.assertEqual(click_at.strftime("%H:%M"), "12:25")
        self.assertEqual(requested_end.strftime("%H:%M"), "13:25")

    def test_end_time_is_exactly_one_hour_after_the_clicked_minute(self):
        now_local = datetime(2026, 12, 23, 12, 35, tzinfo=COMPANY_TZ)
        _, submit_request = self.submit(datetime(2026, 12, 23, 7, 4, 42), now_local)
        self.assertEqual(submit_request.call_args.args[6].strftime("%H:%M"), "12:34")
        self.assertEqual(submit_request.call_args.args[5].strftime("%H:%M"), "13:34")

    def test_aware_stored_click_time_is_unchanged(self):
        now_local = datetime(2026, 12, 23, 12, 26, tzinfo=COMPANY_TZ)
        _, submit_request = self.submit(datetime(2026, 12, 23, 6, 55, tzinfo=timezone.utc), now_local)
        self.assertEqual(submit_request.call_args.args[5].strftime("%H:%M"), "13:25")


if __name__ == "__main__":
    unittest.main()
