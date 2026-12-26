import unittest
from unittest.mock import patch

from bson import ObjectId

from app import attendance


class WfhGpsNotificationAudienceTests(unittest.TestCase):
    def setUp(self):
        self.employee = str(ObjectId())
        self.reporting_manager = str(ObjectId())
        self.line_manager = str(ObjectId())
        self.hod = str(ObjectId())
        self.hr_admin = str(ObjectId())
        self.unassigned_hr_admin = str(ObjectId())
        self.employee_details = {self.employee: {"user_id": self.employee}}
        self.users = {
            self.employee: {
                "role": "Employee", "is_active": True,
                "reporting_manager_id": self.reporting_manager,
                "line_manager_id": self.line_manager,
                "hod_id": self.hod,
                "hr_admin_id": self.hr_admin,
            },
            self.reporting_manager: {"role": "Employee", "is_active": True},
            self.line_manager: {"role": "Employee", "is_active": True},
            self.hod: {"role": "HR Manager", "is_active": True},
            self.hr_admin: {"role": "HR Admin", "is_active": True},
            self.unassigned_hr_admin: {"role": "HR Admin", "is_active": True},
        }

    def _details_find_one(self, query, *_args):
        return self.employee_details.get(str(query.get("user_id")))

    def _users_find_one(self, query, *_args):
        record = self.users.get(str(query.get("_id")))
        if not record or record.get("is_active") is False:
            return None
        pattern = query.get("role", {}).get("$regex", "")
        import re
        return record if re.search(pattern, record.get("role", ""), re.I) else None

    def test_only_explicitly_assigned_active_authorities_receive_gps_alerts(self):
        with patch.object(attendance.employee_details_collection, "find_one", side_effect=self._details_find_one), \
             patch.object(attendance.users_collection, "find_one", side_effect=self._users_find_one):
            recipients = attendance._wfh_escalation_recipients(self.employee)

        self.assertEqual(recipients, {
            0: [self.employee],
            1: [self.reporting_manager],
            2: [self.line_manager],
            3: [self.hod],
            4: [self.hr_admin],
        })
        all_recipients = {item for group in recipients.values() for item in group}
        self.assertIn(self.employee, all_recipients)
        self.assertNotIn(self.unassigned_hr_admin, all_recipients)

    def test_inactive_or_missing_authorities_are_skipped_without_global_hr_admin_fallback(self):
        self.users[self.line_manager]["is_active"] = False
        self.users[self.hr_admin]["is_active"] = False
        self.users[self.employee]["hr_admin_id"] = ""
        with patch.object(attendance.employee_details_collection, "find_one", side_effect=self._details_find_one), \
             patch.object(attendance.users_collection, "find_one", side_effect=self._users_find_one):
            recipients = attendance._wfh_escalation_recipients(self.employee)

        self.assertEqual(recipients[0], [self.employee])
        self.assertEqual(recipients[1], [self.reporting_manager])
        self.assertEqual(recipients[2], [])
        self.assertEqual(recipients[3], [self.hod])
        self.assertEqual(recipients[4], [])


    def test_escalation_thresholds_skip_unassigned_authorities(self):
        self.users[self.employee]["line_manager_id"] = ""
        with patch.object(attendance.employee_details_collection, "find_one", side_effect=self._details_find_one), \
             patch.object(attendance.users_collection, "find_one", side_effect=self._users_find_one):
            thresholds = attendance._wfh_gps_escalation_thresholds(self.employee)

        self.assertEqual(thresholds, {
            0: 120,
            1: 180,
            3: 240,
            4: 300,
        })

    def test_gps_outage_alerts_reach_authorities_only_after_ten_minutes_of_silence(self):
        self.users[self.employee]["line_manager_id"] = ""
        with patch.object(attendance.employee_details_collection, "find_one", side_effect=self._details_find_one), \
             patch.object(attendance.users_collection, "find_one", side_effect=self._users_find_one):
            thresholds = attendance._wfh_gps_outage_thresholds(self.employee)
        # Outage starts 5 minutes after the last contact: employee then,
        # authorities from 10 minutes of silence, a minute apart.
        self.assertEqual(attendance.WFH_GPS_STALE_AFTER_SECONDS, 300)
        self.assertEqual(thresholds, {0: 0, 1: 300, 3: 360, 4: 420})

    def test_duplicate_assignment_is_not_notified_twice(self):
        self.users[self.employee]["line_manager_id"] = self.reporting_manager
        with patch.object(attendance.employee_details_collection, "find_one", side_effect=self._details_find_one), \
             patch.object(attendance.users_collection, "find_one", side_effect=self._users_find_one):
            recipients = attendance._wfh_escalation_recipients(self.employee)

        self.assertEqual(recipients[0], [self.employee])
        self.assertEqual(recipients[1], [self.reporting_manager])
        self.assertEqual(recipients[2], [])


if __name__ == "__main__":
    unittest.main()
