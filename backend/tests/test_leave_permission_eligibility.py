from datetime import date, datetime, timezone
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app import leave


USER = {"_id": "employee-1"}
DAY = date(2026, 12, 14)
SCHEDULE = {
    "scheduled_work_start_time": "09:00",
    "scheduled_work_end_time": "17:00",
}


def _validate(day, start="10:00", end="11:00", approved_leaves=None):
    with patch.object(leave, "company_now", return_value=datetime(2026, 12, 11, tzinfo=timezone.utc)), \
         patch.object(leave, "company_weekly_off_weekdays", return_value=set()), \
         patch.object(leave, "_weekly_off_conflicts", return_value={}), \
         patch("app.attendance_requests._build_calendar", return_value={"days": [day]}), \
         patch("app.attendance_requests._approved_leaves_for_date", return_value=approved_leaves or []), \
         patch("app.working_details.applicable_schedule", return_value=SCHEDULE):
        return leave._permission_eligibility(USER, DAY, start, end)


def _day(status, **extra):
    return {
        "attendance_date": DAY.isoformat(),
        "status": status,
        "is_holiday": False,
        "half_day_present_side": None,
        **extra,
    }


@pytest.mark.parametrize("status", ["Present", "Not Marked", "Upcoming"])
def test_permission_allows_full_working_day_statuses(status):
    result = _validate(_day(status))
    assert result["eligible"] is True
    assert result["remaining_half"] is None


@pytest.mark.parametrize("status", ["Absent", "Weekly Off", "Holiday", "Leave"])
def test_permission_rejects_restricted_attendance_statuses(status):
    with pytest.raises(HTTPException) as error:
        _validate(_day(status, is_holiday=status == "Holiday"))
    assert error.value.status_code == 422


def test_permission_on_half_day_present_is_limited_to_other_working_half():
    day = _day("Half-Day Present", half_day_present_side="first")
    assert _validate(day, "13:00", "14:00")["remaining_half"] == "second_half"
    with pytest.raises(HTTPException, match="remaining second working half"):
        _validate(day, "10:00", "11:00")


def test_permission_on_half_day_not_marked_is_limited_to_unmarked_half():
    day = _day(
        "Half-Day Not Marked",
        first_half_status="Not Marked",
        second_half_status="Present",
    )
    assert _validate(day, "10:00", "11:00")["remaining_half"] == "first_half"
    with pytest.raises(HTTPException, match="remaining first working half"):
        _validate(day, "13:00", "14:00")


def test_permission_preserves_approved_half_day_leave_and_restricts_time():
    leave_record = {"day_part": "first_half"}
    day = _day("Leave")
    assert _validate(day, "13:00", "14:00", [leave_record])["remaining_half"] == "second_half"
    with pytest.raises(HTTPException, match="remaining second working half"):
        _validate(day, "10:00", "11:00", [leave_record])


def test_permission_must_fit_the_employee_working_schedule():
    with pytest.raises(HTTPException, match="scheduled working time"):
        _validate(_day("Present"), "08:00", "09:00")
