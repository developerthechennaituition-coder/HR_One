"""Test-wide settings applied before the app package is imported."""
import os

# Tests must not write the phone GPS upload log into backend/logs.
os.environ.setdefault("GPS_UPLOAD_LOG_FILE", "off")
