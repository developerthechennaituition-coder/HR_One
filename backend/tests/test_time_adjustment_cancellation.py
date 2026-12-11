"""Focused tests for time-adjustment cancellation timing and approval rules."""

from datetime import date, datetime, timedelta

from app.time_adjustments import _cancellation_deadline, _public, COMPANY_TZ


def test_cancellation_deadline_is_one_hour_before_preferred_check_in():
    deadline = _cancellation_deadline({
        "attendance_date": "2026-12-10",
        "approved_check_in": "09:30",
        "requested_check_in": "09:00",
    })
    assert deadline == datetime(2026, 12, 10, 8, 30, tzinfo=COMPANY_TZ)


def test_cancellation_deadline_uses_requested_check_in_before_final_approval():
    deadline = _cancellation_deadline({
        "attendance_date": "2026-12-10",
        "requested_check_in": "08:15",
    })
    assert deadline == datetime(2026, 12, 10, 7, 15, tzinfo=COMPANY_TZ)


def test_cancellation_is_allowed_at_deadline_but_not_after(monkeypatch):
    request = {
        "status": "approved",
        "attendance_date": "2026-12-10",
        "approved_check_in": "09:30",
        "requested_check_in": "09:00",
    }
    deadline = _cancellation_deadline(request)

    monkeypatch.setattr("app.time_adjustments._now", lambda: deadline)
    assert _public(request)["cancellation_allowed"] is True

    monkeypatch.setattr(
        "app.time_adjustments._now",
        lambda: deadline + timedelta(microseconds=1),
    )
    assert _public(request)["cancellation_allowed"] is False
