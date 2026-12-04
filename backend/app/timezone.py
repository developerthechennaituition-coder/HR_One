"""Single authoritative organization timezone configuration for HRMS."""
import os
from zoneinfo import ZoneInfo

ORG_TIMEZONE_NAME = (os.getenv("ORG_TIMEZONE") or "Asia/Kolkata").strip()
ORG_TIMEZONE = ZoneInfo(ORG_TIMEZONE_NAME)
