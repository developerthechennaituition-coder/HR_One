"""Interview emails with calendar (.ics) invites, using the HRMS SMTP settings."""
from __future__ import annotations

import logging
import os
import smtplib
import threading
from datetime import datetime, timezone
from email.message import EmailMessage

logger = logging.getLogger(__name__)


def _ics_text(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def build_ics(*, uid: str, sequence: int, start: datetime, end: datetime, summary: str,
              description: str, location: str | None, cancelled: bool = False) -> bytes:
    stamp = lambda value: value.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")  # noqa: E731
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//HRMS//Recruitment//EN",
        f"METHOD:{'CANCEL' if cancelled else 'REQUEST'}",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"SEQUENCE:{sequence}",
        f"DTSTAMP:{stamp(datetime.now(timezone.utc))}",
        f"DTSTART:{stamp(start)}",
        f"DTEND:{stamp(end)}",
        f"SUMMARY:{_ics_text(summary)}",
        f"DESCRIPTION:{_ics_text(description)}",
        f"LOCATION:{_ics_text(location or '')}",
        f"STATUS:{'CANCELLED' if cancelled else 'CONFIRMED'}",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def ics_method(ics: bytes) -> str:
    for line in ics.decode("utf-8", errors="ignore").splitlines():
        if line.upper().startswith("METHOD:"):
            return line.split(":", 1)[1].strip().upper() or "REQUEST"
    return "REQUEST"


def smtp_configured() -> bool:
    return bool(os.getenv("SMTP_HOST", "").strip() and (os.getenv("SMTP_FROM", "").strip() or os.getenv("SMTP_USERNAME", "").strip()))


def send_email(recipients: list[str], subject: str, body: str, ics: bytes | None = None,
               attachments: list[tuple[str, bytes, str]] | None = None) -> str:
    """Send one email per recipient so addresses are never exposed to each other."""
    recipients = [value for value in dict.fromkeys(recipients) if value]
    if not recipients:
        return "no_recipients"
    if not smtp_configured():
        logger.info("SMTP not configured; skipped recruitment email %r to %d recipient(s).", subject, len(recipients))
        return "not_configured"
    host = os.getenv("SMTP_HOST", "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    username = os.getenv("SMTP_USERNAME", "").strip()
    password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", "").strip() or username
    with smtplib.SMTP(host, port, timeout=15) as smtp:
        smtp.starttls()
        if username:
            smtp.login(username, password)
        for recipient in recipients:
            message = EmailMessage()
            message["Subject"] = subject
            message["From"] = sender
            message["To"] = recipient
            message.set_content(body)
            if ics:
                # Calendar clients act on the MIME method, so it must match the
                # ICS body (CANCEL removes the event, REQUEST adds/updates it).
                message.add_attachment(ics, maintype="text", subtype="calendar", filename="invite.ics", params={"method": ics_method(ics)})
            for filename, content, mime_type in attachments or []:
                maintype, subtype = mime_type.split("/", 1)
                message.add_attachment(content, maintype=maintype, subtype=subtype, filename=filename)
            smtp.send_message(message)
    return "smtp"


def send_in_background(recipients: list[str], subject: str, body: str, ics: bytes | None = None,
                       attachments: list[tuple[str, bytes, str]] | None = None) -> None:
    """Email delivery must never block or fail a recruitment action."""
    def _run():
        try:
            send_email(recipients, subject, body, ics, attachments)
        except Exception:  # noqa: BLE001
            logger.exception("Recruitment email %r failed.", subject)

    threading.Thread(target=_run, name="recruitment-email", daemon=True).start()
