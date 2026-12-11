from datetime import date
from unittest.mock import patch

from app import leave


class _LeaveCursor:
    def __init__(self, records):
        self.records = records

    def __iter__(self):
        return iter(self.records)


class _LeaveCollection:
    def __init__(self, records):
        self.records = records

    def find(self, _query, _projection=None):
        return _LeaveCursor(self.records)


def _existing(day_part, status="approved"):
    return {
        "from_date": "2026-12-09",
        "to_date": "2026-12-09",
        "leave_dates": ["2026-12-09"],
        "day_part": day_part,
        "status": status,
    }


def test_opposite_half_day_leave_can_be_submitted_for_same_date():
    with patch.object(leave, "leave_requests_collection", _LeaveCollection([_existing("first_half")])):
        assert leave._overlap_exists(
            "employee-1", date(2026, 12, 9), date(2026, 12, 9),
            day_part="second_half",
        ) is False


def test_same_half_day_leave_remains_blocked_for_same_date():
    with patch.object(leave, "leave_requests_collection", _LeaveCollection([_existing("first_half")])):
        assert leave._overlap_exists(
            "employee-1", date(2026, 12, 9), date(2026, 12, 9),
            day_part="first_half",
        ) is True


def test_full_day_leave_still_conflicts_with_existing_half_day_leave():
    with patch.object(leave, "leave_requests_collection", _LeaveCollection([_existing("first_half")])):
        assert leave._overlap_exists(
            "employee-1", date(2026, 12, 9), date(2026, 12, 9),
            day_part="full_day",
        ) is True


def test_opposite_half_day_leave_can_be_approved_after_first_half():
    existing = _existing("first_half")
    with patch.object(leave, "leave_requests_collection", _LeaveCollection([existing])):
        assert leave._overlap_exists(
            "employee-1", date(2026, 12, 9), date(2026, 12, 9),
            exclude_request_id="second-request",
            day_part="second_half",
        ) is False
