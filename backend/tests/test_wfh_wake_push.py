"""Firebase wake pushes for WFH phones that went silent."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app import wfh_wake_push
from app.wfh_wake_push import due_for_wake, send_wake_push


class DueForWakeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)

    def tracking(self, **values):
        return {"tracking_status": "within_radius", "push_token": "t" * 40,
                "last_heartbeat_at": self.now - timedelta(minutes=6), **values}

    def test_silent_for_more_than_five_minutes_is_woken(self):
        self.assertTrue(due_for_wake(self.tracking(), self.now))

    def test_recent_contact_is_not_woken(self):
        self.assertFalse(due_for_wake(self.tracking(last_heartbeat_at=self.now - timedelta(minutes=2)), self.now))

    def test_a_recent_gps_update_counts_as_contact(self):
        self.assertFalse(due_for_wake(self.tracking(last_update_at=self.now - timedelta(seconds=30)), self.now))

    def test_waits_ten_minutes_between_pushes(self):
        self.assertFalse(due_for_wake(self.tracking(last_wake_push_at=self.now - timedelta(minutes=4)), self.now))
        self.assertTrue(due_for_wake(self.tracking(last_wake_push_at=self.now - timedelta(minutes=11)), self.now))

    def test_stops_after_the_daily_limit(self):
        self.assertFalse(due_for_wake(self.tracking(wake_push_count=12), self.now))

    def test_stopped_session_or_no_token_is_never_woken(self):
        self.assertFalse(due_for_wake(self.tracking(tracking_status="stopped"), self.now))
        self.assertFalse(due_for_wake(self.tracking(push_token=None), self.now))


class SendWakePushTests(unittest.TestCase):
    def setUp(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump({"project_id": "hrms-test", "client_email": "push@hrms-test.iam.gserviceaccount.com", "private_key": pem}, handle)
        handle.close()
        self.path = handle.name
        wfh_wake_push._cached_token.clear()

    def tearDown(self):
        os.unlink(self.path)
        wfh_wake_push._cached_token.clear()

    def test_not_configured_sends_nothing(self):
        with patch.dict(os.environ, {"FIREBASE_SERVICE_ACCOUNT_FILE": ""}):
            self.assertFalse(wfh_wake_push.push_configured())
            self.assertEqual(wfh_wake_push.process_wfh_wake_pushes(), 0)

    def test_sends_a_high_priority_data_message_without_personal_data(self):
        requests = []

        def fake_urlopen(request, timeout=0):
            requests.append(request)
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = json.dumps({"access_token": "oauth-token", "expires_in": 3600}).encode()
            return response

        with patch.dict(os.environ, {"FIREBASE_SERVICE_ACCOUNT_FILE": self.path}), \
             patch.object(wfh_wake_push.urllib.request, "urlopen", side_effect=fake_urlopen):
            self.assertEqual(send_wake_push("device-token-" + "x" * 30, "session-1"), "sent")
        token_request, fcm_request = requests
        self.assertIn("oauth2.googleapis.com", token_request.full_url)
        self.assertEqual(fcm_request.full_url, "https://fcm.googleapis.com/v1/projects/hrms-test/messages:send")
        self.assertEqual(fcm_request.headers["Authorization"], "Bearer oauth-token")
        message = json.loads(fcm_request.data)["message"]
        self.assertEqual(message["android"]["priority"], "high")
        self.assertEqual(message["data"], {"type": "wfh_gps_wake", "session_id": "session-1"})
        self.assertNotIn("notification", message)


if __name__ == "__main__":
    unittest.main()
