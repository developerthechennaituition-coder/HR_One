"""Inside/outside decisions use GPS accuracy, and GPS spikes are set aside."""
import unittest
from datetime import datetime, timedelta, timezone

from pydantic import ValidationError

from app.attendance import (
    WfhApprovedLocationPayload,
    _average_wfh_location,
    _wfh_is_implausible_jump,
    _wfh_location_decision,
)


class LocationDecisionTests(unittest.TestCase):
    def test_inside_the_circle_is_inside_even_with_a_large_error(self):
        self.assertEqual(_wfh_location_decision(90, 100, 45), "within_radius")

    def test_clearly_outside_is_outside(self):
        # 160 m away, ±20 m: even the nearest possible position is 140 m away.
        self.assertEqual(_wfh_location_decision(160, 100, 20), "outside")

    def test_just_outside_within_the_gps_error_is_borderline(self):
        # 110 m away, ±40 m: the employee may well be inside.
        self.assertEqual(_wfh_location_decision(110, 100, 40), "borderline")

    def test_inaccurate_reading_decides_nothing(self):
        self.assertEqual(_wfh_location_decision(500, 100, 80), "low_accuracy")
        self.assertEqual(_wfh_location_decision(10, 100, 80), "low_accuracy")


class ImplausibleJumpTests(unittest.TestCase):
    def setUp(self):
        self.at = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
        # Last accepted reading at 9.6000, 77.9000.
        self.previous = {"current_latitude": 9.6, "current_longitude": 77.9, "accuracy_m": 10, "last_capture_at": self.at}

    def test_five_km_in_thirty_seconds_is_a_spike(self):
        self.assertTrue(_wfh_is_implausible_jump(self.previous, 9.645, 77.9, 10, self.at + timedelta(seconds=30)))

    def test_walking_or_driving_is_not_a_spike(self):
        # About 1 km in 2 minutes (30 km/h).
        self.assertFalse(_wfh_is_implausible_jump(self.previous, 9.609, 77.9, 10, self.at + timedelta(minutes=2)))

    def test_large_distance_after_a_long_gap_is_not_a_spike(self):
        self.assertFalse(_wfh_is_implausible_jump(self.previous, 9.645, 77.9, 10, self.at + timedelta(hours=1)))

    def test_never_two_spikes_in_a_row(self):
        previous = {**self.previous, "rejected_jump_count": 1}
        self.assertFalse(_wfh_is_implausible_jump(previous, 9.645, 77.9, 10, self.at + timedelta(seconds=30)))

    def test_first_reading_of_a_session_is_never_a_spike(self):
        self.assertFalse(_wfh_is_implausible_jump({}, 9.645, 77.9, 10, self.at))


class RegistrationQualityTests(unittest.TestCase):
    def test_average_weights_accurate_readings_more(self):
        latitude, _longitude, accuracy = _average_wfh_location([(9.6, 77.9, 5), (9.6002, 77.9, 40)])
        self.assertLess(latitude - 9.6, 0.00002)  # close to the ±5 m reading
        self.assertGreaterEqual(accuracy, 1)

    def test_scattered_readings_report_their_spread(self):
        # Two readings about 110 m apart cannot be called ±5 m.
        _lat, _lon, accuracy = _average_wfh_location([(9.6, 77.9, 5), (9.601, 77.9, 5)])
        self.assertGreater(accuracy, 20)

    def test_consistent_readings_stay_precise(self):
        _lat, _lon, accuracy = _average_wfh_location([(9.6, 77.9, 8), (9.60001, 77.9, 8), (9.6, 77.90001, 8)])
        self.assertLessEqual(accuracy, 20)

    def test_radius_below_fifty_metres_is_refused(self):
        with self.assertRaises(ValidationError):
            WfhApprovedLocationPayload(name="Home", latitude=9.6, longitude=77.9, allowed_radius=30, manually_verified=True)
        WfhApprovedLocationPayload(name="Home", latitude=9.6, longitude=77.9, allowed_radius=50, manually_verified=True)


if __name__ == "__main__":
    unittest.main()
