"""Focused request-shape tests for native Transistorsoft and outbox GPS payloads."""
from datetime import datetime, timezone

import pytest

from app.mobile_tracking import LocationBatch, LocationSample


def test_native_location_wrapper_with_extras_is_normalized():
    payload = LocationBatch.model_validate({
        "location": {
            "coords": {"latitude": 12.9716, "longitude": 77.5946, "accuracy": 15},
            "timestamp": "2026-12-21T10:30:00.000Z",
            "battery": {"level": 0.85},
            "activity": {"type": "on_foot"},
            "is_moving": True,
            "extras": {
                "employee_id": "employee-123",
                "session_id": "session-12345678",
                "device_id": "device-1234567890123456",
                "device_token": "a" * 64,
            },
        }
    })
    assert len(payload.locations) == 1
    sample = payload.locations[0]
    assert sample.lat == pytest.approx(12.9716)
    assert sample.lng == pytest.approx(77.5946)
    assert sample.battery == pytest.approx(85)
    assert sample.is_moving is True
    assert sample.device_id == "device-1234567890123456"


def test_frontend_outbox_batch_accepts_unix_milliseconds_and_numeric_battery():
    payload = LocationBatch.model_validate({
        "employee_id": "employee-123",
        "session_id": "session-12345678",
        "device_id": "device-1234567890123456",
        "device_token": "b" * 64,
        "locations": [{
            "lat": 12.9716,
            "lng": 77.5946,
            "timestamp": 1797849000000,
            "battery": 85,
            "is_moving": False,
            "accuracy": 15,
            "event_id": "event-unique-123",
        }],
    })
    sample = payload.locations[0]
    assert sample.timestamp.tzinfo is not None
    assert sample.battery == 85
    assert sample.is_moving is False
    assert sample.event_id == "event-unique-123"


def test_invalid_coordinates_are_rejected_by_pydantic():
    with pytest.raises(Exception):
        LocationSample.model_validate({
            "lat": 91,
            "lng": 77.5,
            "timestamp": "2026-12-21T10:30:00Z",
        })


def test_invalid_timestamp_is_rejected():
    with pytest.raises(Exception):
        LocationSample.model_validate({"lat": 12.9, "lng": 77.5, "timestamp": "not-a-date"})



def test_transistorsoft_batch_location_with_persistence_extras_is_normalized():
    payload = LocationBatch.model_validate({
        "locations": [{
            "lat": 12.9716,
            "lng": 77.5946,
            "timestamp": "1797849000.250",
            "battery": 85,
            "is_moving": True,
            "is_mock": False,
            "accuracy": 12.5,
            "event_id": "native-uuid-001",
            "extras": {
                "employee_id": "employee-123",
                "session_id": "session-12345678",
                "device_id": "device-1234567890123456",
                "device_token": "c" * 64,
            },
        }],
    })
    sample = payload.locations[0]
    assert sample.employee_id == "employee-123"
    assert sample.session_id == "session-12345678"
    assert sample.device_id == "device-1234567890123456"
    assert sample.device_token == "c" * 64
    assert sample.timestamp.tzinfo is not None
    assert sample.event_id == "native-uuid-001"


def test_nested_location_inside_batch_sample_is_normalized():
    payload = LocationBatch.model_validate({
        "employee_id": "employee-123",
        "session_id": "session-12345678",
        "device_id": "device-1234567890123456",
        "device_token": "d" * 64,
        "locations": [{
            "location": {
                "coords": {"latitude": 12.9716, "longitude": 77.5946, "accuracy": 10},
                "timestamp": "2026-12-21T10:30:00.000Z",
            }
        }],
    })
    sample = payload.locations[0]
    assert sample.lat == pytest.approx(12.9716)
    assert sample.lng == pytest.approx(77.5946)
    assert sample.accuracy == pytest.approx(10)


def test_native_payload_uses_alias_when_canonical_field_is_null():
    sample = LocationSample.model_validate({
        "lat": None,
        "latitude": 12.9716,
        "lng": None,
        "longitude": 77.5946,
        "timestamp": None,
        "time": "1797849000.250",
        "accuracy": None,
        "accuracy_m": 9.5,
        "uuid": "native-alias-event-001",
    })
    assert sample.lat == pytest.approx(12.9716)
    assert sample.lng == pytest.approx(77.5946)
    assert sample.accuracy == pytest.approx(9.5)
    assert sample.event_id == "native-alias-event-001"
    assert sample.timestamp.tzinfo is not None


def test_native_root_array_batch_is_supported():
    payload = LocationBatch.model_validate([{
        "coords": {"latitude": 12.9716, "longitude": 77.5946, "accuracy": 11},
        "timestamp": "2026-12-22T06:00:00Z",
        "uuid": "native-root-array-event-001",
        "extras": {
            "employee_id": "employee-123",
            "session_id": "session-12345678",
            "device_id": "device-1234567890123456",
            "device_token": "e" * 64,
        },
    }])
    assert len(payload.locations) == 1
    assert payload.locations[0].lat == pytest.approx(12.9716)
    assert payload.locations[0].device_id == "device-1234567890123456"
