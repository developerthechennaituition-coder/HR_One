"""Focused tests for time-adjustment cancellation timing and approval rules."""

from datetime import date, datetime, timedelta

from bson import ObjectId

from app.time_adjustments import (
    _cancellation_deadline,
    _allocate_permission_time,
    _permission_interval_minutes,
    _permission_time_available,
    _plan_permission_adjustment,
    _schedule_snapshot_matches,
    _schedule,
    _split_permission_adjustment,
    _public,
    consume_permission_credit,
    restore_permission_credit,
    _validate_times,
    COMPANY_TZ,
)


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


def test_equal_preferred_duration_needs_no_time_treatment():
    schedule = {"check_in": "09:00", "check_out": "17:00", "duration_minutes": 480}
    result = _validate_times(schedule, "09:00", "17:00")
    assert result["duration_difference_minutes"] == 0
    assert result["shortage_minutes"] == 0
    assert result["additional_minutes"] == 0


def test_half_day_leave_schedule_uses_remaining_working_half_and_protects_leave(monkeypatch):
    from fastapi import HTTPException
    import pytest
    from types import SimpleNamespace
    from app import time_adjustments

    monkeypatch.setattr(time_adjustments, "applicable_schedule", lambda *_args, **_kwargs: {
        "scheduled_work_start_time": "09:00",
        "scheduled_work_end_time": "17:00",
        "scheduled_work_duration": 480,
        "half_day_working_duration": 240,
    })
    monkeypatch.setattr(time_adjustments, "permission_requests_collection", SimpleNamespace(find=lambda _query: []))
    monkeypatch.setattr(time_adjustments, "_get_leave_type_code", lambda leave: leave["leave_type"])
    monkeypatch.setattr(time_adjustments, "_approved_leaves_for_date", lambda *_args: [{
        "day_part": "first_half", "leave_type": "CL",
    }])

    schedule = _schedule({"_id": "employee-1"}, date(2026, 12, 14))

    assert schedule["half_day_schedule"] is True
    assert schedule["half_day_leave_part"] == "first_half"
    assert (schedule["check_in"], schedule["check_out"], schedule["duration_minutes"]) == ("13:00", "17:00", 240)
    assert schedule["minimum_check_in"] == "13:00"
    with pytest.raises(HTTPException, match="Check-in must be between"):
        _validate_times(schedule, "12:59", "17:00")
    assert _validate_times(schedule, "13:00", "18:00")["additional_minutes"] == 60


def test_second_half_leave_prevents_check_out_adjustment_into_leave(monkeypatch):
    from fastapi import HTTPException
    import pytest
    from types import SimpleNamespace
    from app import time_adjustments

    monkeypatch.setattr(time_adjustments, "applicable_schedule", lambda *_args, **_kwargs: {
        "scheduled_work_start_time": "09:00",
        "scheduled_work_end_time": "17:00",
        "scheduled_work_duration": 480,
        "half_day_working_duration": 240,
    })
    monkeypatch.setattr(time_adjustments, "permission_requests_collection", SimpleNamespace(find=lambda _query: []))
    monkeypatch.setattr(time_adjustments, "_get_leave_type_code", lambda leave: leave["leave_type"])
    monkeypatch.setattr(time_adjustments, "_approved_leaves_for_date", lambda *_args: [{
        "day_part": "second_half", "leave_type": "CL",
    }])

    schedule = _schedule({"_id": "employee-1"}, date(2026, 12, 14))

    assert (schedule["check_in"], schedule["check_out"], schedule["duration_minutes"]) == ("09:00", "13:00", 240)
    assert schedule["maximum_check_out"] == "13:00"
    with pytest.raises(HTTPException, match="cannot extend into an approved leave half"):
        _validate_times(schedule, "09:00", "13:01")


def test_existing_time_adjustment_does_not_shift_the_half_day_leave_boundary_twice(monkeypatch):
    from types import SimpleNamespace
    from app import time_adjustments

    monkeypatch.setattr(time_adjustments, "applicable_schedule", lambda *_args, **_kwargs: {
        "scheduled_work_start_time": "13:00",
        "scheduled_work_end_time": "18:00",
        "scheduled_work_duration": 300,
        "original_scheduled_work_start_time": "09:00",
        "original_scheduled_work_end_time": "17:00",
        "original_scheduled_work_duration": 480,
        "half_day_working_duration": 240,
        "time_adjustment": {"status": "approved"},
    })
    monkeypatch.setattr(time_adjustments, "permission_requests_collection", SimpleNamespace(find=lambda _query: []))
    monkeypatch.setattr(time_adjustments, "_get_leave_type_code", lambda leave: leave["leave_type"])
    monkeypatch.setattr(time_adjustments, "_approved_leaves_for_date", lambda *_args: [{
        "day_part": "first_half", "leave_type": "CL",
    }])

    schedule = _schedule({"_id": "employee-1"}, date(2026, 12, 14))

    assert (schedule["check_in"], schedule["check_out"], schedule["duration_minutes"]) == ("13:00", "17:00", 240)


def test_schedule_snapshot_detects_new_half_day_leave_boundaries():
    original = {
        "check_in": "09:00",
        "check_out": "17:00",
        "duration_minutes": 480,
        "half_day_leave_part": None,
        "minimum_check_in": None,
        "maximum_check_out": None,
    }
    current = {**original, "half_day_leave_part": "first_half", "minimum_check_in": "13:00"}

    assert _schedule_snapshot_matches(original, original)
    assert not _schedule_snapshot_matches(current, original)


def test_permission_adjustment_splits_only_available_time_and_returns_remainder():
    adjusted, remaining = _split_permission_adjustment(150, 60)
    assert (adjusted, remaining) == (60, 90)

    assert _plan_permission_adjustment(150, 60, "overtime") == (60, 90)
    assert _plan_permission_adjustment(150, 60, "save_permission_credit") == (60, 90)


def test_partial_permission_adjustment_requires_exactly_one_remaining_treatment():
    from fastapi import HTTPException
    import pytest

    with pytest.raises(HTTPException, match="Choose OT or Compensatory Permission Credit"):
        _plan_permission_adjustment(150, 60, None)
    with pytest.raises(HTTPException, match="No eligible previously taken Permission"):
        _plan_permission_adjustment(150, 0, "overtime")
    with pytest.raises(HTTPException, match="remaining-time option"):
        _plan_permission_adjustment(60, 90, "overtime")


def test_permission_interval_duration_is_minute_exact():
    assert _permission_interval_minutes({"start_time": "13:15", "end_time": "14:00"}) == 45


class _Cursor(list):
    def sort(self, key_or_list, direction=1):
        if isinstance(key_or_list, list):
            for key, order in reversed(key_or_list):
                super().sort(key=lambda row: row.get(key) or "", reverse=order < 0)
        else:
            super().sort(key=lambda row: row.get(key_or_list) or "", reverse=direction < 0)
        return self


class _Collection:
    def __init__(self, rows):
        self.rows = rows

    def find(self, query):
        if "transaction_type" in query:
            return _Cursor([
                row for row in self.rows
                if row.get("employee_user_id") == query.get("employee_user_id")
                and row.get("transaction_type") == query.get("transaction_type")
                and row.get("status") in query.get("status", {}).get("$in", [])
            ])
        return _Cursor([
            row for row in self.rows
            if row.get("user_id") == query.get("user_id")
            and row.get("status") == "approved"
            and row.get("permission_date", "") < query["permission_date"]["$lt"]
            and not row.get("request_type")
            and (row.get("cancellation") or {}).get("status") != "approved"
        ])


class _MemoryCollection(_Collection):
    def find_one(self, query):
        for row in self.rows:
            matches = True
            for key, expected in query.items():
                actual = row.get(key)
                if isinstance(expected, dict) and "$ne" in expected:
                    matches = actual != expected["$ne"]
                else:
                    matches = actual == expected
                if not matches:
                    break
            if matches:
                return row
        return None

    def update_one(self, query, update):
        from types import SimpleNamespace

        row = next((item for item in self.rows if item.get("_id") == query.get("_id")), None)
        if not row:
            return SimpleNamespace(modified_count=0)
        for key, expected in query.items():
            if key == "_id":
                continue
            actual = row.get(key)
            if isinstance(expected, dict) and "$exists" in expected:
                if (key in row) != expected["$exists"]:
                    return SimpleNamespace(modified_count=0)
            elif actual != expected:
                return SimpleNamespace(modified_count=0)
        for key, value in update.get("$set", {}).items():
            row[key] = value
        for key, value in update.get("$inc", {}).items():
            row[key] = row.get(key, 0) + value
        return SimpleNamespace(modified_count=1)

    def insert_one(self, document):
        document.setdefault("_id", ObjectId())
        self.rows.append(document)


def test_permission_time_available_includes_due_and_unadjusted_past_permissions(monkeypatch):
    from app import time_adjustments

    monkeypatch.setattr(time_adjustments, "ledger", _Collection([{
        "employee_user_id": "employee-1",
        "transaction_type": "permission_time_due",
        "remaining_minutes": 30,
        "status": "to_be_adjusted",
    }]))
    monkeypatch.setattr(time_adjustments, "permission_requests_collection", _Collection([
        {
            "user_id": "employee-1", "status": "approved",
            "permission_date": "2026-02-10", "start_time": "09:00", "end_time": "10:00",
            "permission_time_adjusted_minutes": 15,
        },
        {
            "user_id": "employee-1", "status": "approved",
            "permission_date": "2026-03-02", "start_time": "09:00", "end_time": "10:00",
        },
        {
            "user_id": "employee-1", "status": "approved",
            "permission_date": "2026-02-12", "start_time": "09:00", "end_time": "10:00",
            "request_type": "wfh_late_check_in",
        },
    ]))
    assert _permission_time_available("employee-1", "2026-03-01") == 75


def test_permission_time_summary_keeps_unverified_credits_out_of_available_balance(monkeypatch):
    from app import time_adjustments

    monkeypatch.setattr(time_adjustments, "ledger", _Collection([
        {
            "employee_user_id": "employee-1",
            "transaction_type": "permission_time_credit_pending",
            "duration_minutes": 60,
            "remaining_minutes": 60,
            "status": "awaiting_work",
        },
        {
            "employee_user_id": "employee-1",
            "transaction_type": "permission_time_credit",
            "duration_minutes": 30,
            "remaining_minutes": 30,
            "status": "available",
        },
    ]))
    monkeypatch.setattr(time_adjustments, "permission_requests_collection", _Collection([]))

    summary = time_adjustments._permission_time_summary("employee-1")

    assert summary["permission_time_credit_minutes"] == 30
    assert summary["permission_time_credit_pending_minutes"] == 60


def test_permission_time_allocation_uses_due_then_oldest_approved_permission(monkeypatch):
    from app import time_adjustments

    due = {
        "_id": "due-ledger", "employee_user_id": "employee-1",
        "request_id": "shortage-request", "transaction_type": "permission_time_due",
        "duration_minutes": 20, "remaining_minutes": 20, "status": "to_be_adjusted",
        "created_at": "2026-01-01",
    }
    permission = {
        "_id": "permission-1", "user_id": "employee-1", "status": "approved",
        "permission_date": "2026-02-10", "start_time": "09:00", "end_time": "10:00",
        "permission_time_adjusted_minutes": 10, "created_at": "2026-02-10",
    }
    prior_request = {"request_id": "shortage-request", "permission_time_settled_minutes": 0}
    monkeypatch.setattr(time_adjustments, "ledger", _MemoryCollection([due]))
    monkeypatch.setattr(time_adjustments, "permission_requests_collection", _MemoryCollection([permission]))
    monkeypatch.setattr(time_adjustments, "requests", _MemoryCollection([prior_request]))

    allocations = _allocate_permission_time("employee-1", "2026-03-01", 50)

    assert [allocation["kind"] for allocation in allocations] == ["due", "permission"]
    assert [allocation["minutes"] for allocation in allocations] == [20, 30]
    assert due["remaining_minutes"] == 0
    assert permission["permission_time_adjusted_minutes"] == 40
    assert prior_request["permission_time_settled_minutes"] == 20


def test_approved_permission_consumes_and_cancellation_restores_permission_credit(monkeypatch):
    from app import time_adjustments

    credit = {
        "_id": ObjectId(), "employee_user_id": "employee-1",
        "request_id": "adjustment-1", "transaction_type": "permission_time_credit",
        "duration_minutes": 45, "remaining_minutes": 45, "status": "available",
    }
    permission = {
        "_id": "permission-1", "user_id": "employee-1",
        "permission_date": "2026-03-10", "start_time": "09:00", "end_time": "10:00",
    }
    ledger_collection = _MemoryCollection([credit])
    permission_collection = _MemoryCollection([permission])
    monkeypatch.setattr(time_adjustments, "ledger", ledger_collection)
    monkeypatch.setattr(time_adjustments, "permission_requests_collection", permission_collection)

    used = consume_permission_credit(permission, "approver-1")
    assert used == 45
    assert credit["remaining_minutes"] == 0
    assert permission["permission_time_credit_used_minutes"] == 45

    restored = restore_permission_credit(permission, "approver-1")
    assert restored == 45
    assert credit["remaining_minutes"] == 45
    assert ledger_collection.find_one({
        "request_id": "permission-1", "transaction_type": "permission_time_credit_usage",
    })["status"] == "cancelled"
