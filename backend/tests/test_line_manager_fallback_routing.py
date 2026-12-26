import unittest
from unittest.mock import patch

from bson import ObjectId
from fastapi import HTTPException

from app import leave


class LineManagerFallbackRoutingTests(unittest.TestCase):
    def setUp(self):
        self.employee_id = ObjectId()
        self.reporting_id = ObjectId()
        self.hod_id = ObjectId()
        self.employee = {
            "_id": self.employee_id,
            "reporting_manager_id": str(self.reporting_id),
            "hod_id": str(self.hod_id),
        }
        self.reporting = {
            "_id": self.reporting_id, "name": "Reporting Manager",
            "employee_id": "RM1", "is_active": True,
        }
        self.hod = {
            "_id": self.hod_id, "name": "HOD",
            "employee_id": "HOD1", "is_active": True, "role": "HR Manager",
        }

    def _users(self, line_manager=None):
        def find_one(query, projection=None):
            uid = str(query.get("_id") or "")
            if uid == str(self.reporting_id):
                return self.reporting if query.get("is_active") is not True or self.reporting.get("is_active") else None
            if uid == str(self.hod_id):
                return self.hod if query.get("is_active") is not True or self.hod.get("is_active") else None
            if line_manager and uid == str(line_manager["_id"]):
                return line_manager
            return None
        collection = type("Users", (), {"find_one": staticmethod(find_one)})()
        return collection

    def test_permission_chain_falls_back_to_hod_when_line_manager_missing(self):
        with patch.object(leave, "users_collection", self._users()), patch.object(
            leave, "_get_reporting_manager_id", side_effect=lambda user: user.get("reporting_manager_id"),
        ):
            chain = leave.resolve_permission_approval_chain(self.employee)
        self.assertEqual([step["stage"] for step in chain], ["reporting_manager", "hod"])
        self.assertEqual(chain[-1]["approver_id"], str(self.hod_id))

    def test_permission_chain_keeps_line_manager_when_active(self):
        line_id = ObjectId()
        line = {"_id": line_id, "name": "Line Manager", "employee_id": "LM1", "is_active": True}
        # The reporting manager points to the assigned line manager.
        self.reporting["reporting_manager_id"] = str(line_id)
        with patch.object(leave, "users_collection", self._users(line)), patch.object(
            leave, "_get_reporting_manager_id", side_effect=lambda user: user.get("reporting_manager_id"),
        ):
            chain = leave.resolve_permission_approval_chain(self.employee)
        self.assertEqual([step["stage"] for step in chain], ["reporting_manager", "line_manager"])
        self.assertEqual(chain[-1]["approver_id"], str(line_id))

    def test_missing_both_line_manager_and_hod_fails_cleanly(self):
        self.employee.pop("hod_id")
        with patch.object(leave, "users_collection", self._users()), patch.object(
            leave, "_get_reporting_manager_id", side_effect=lambda user: user.get("reporting_manager_id"),
        ):
            with self.assertRaises(HTTPException) as error:
                leave.resolve_permission_approval_chain(self.employee)
        self.assertEqual(error.exception.status_code, 422)


if __name__ == "__main__":
    unittest.main()
