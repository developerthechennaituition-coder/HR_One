"""HRMS backend application package.

Logging is configured here, before any ``app.*`` module is imported, so the
application owns the root logger. Some third-party packages (for example
``apkInspector``, used for APK manifest parsing) call
``logging.basicConfig(level=logging.DEBUG)`` at import time; when the root
logger has no handler yet that call silently switches every library
(matplotlib, multipart, PyMongo, ...) to DEBUG output. Configuring first makes
those library calls a no-op.
"""

import logging
import os

_LOG_FORMAT = "%(asctime)s - %(levelname)s - %(filename)s:%(lineno)d -> %(funcName)s : %(message)s"


def _configure_logging() -> None:
    level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    level = logging.getLevelName(level_name)
    if not isinstance(level, int):
        level = logging.INFO
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=level, format=_LOG_FORMAT)
    else:
        root.setLevel(level)
    # Font-cache and plotting diagnostics are never useful in server logs.
    logging.getLogger("matplotlib").setLevel(max(level, logging.WARNING))


def _configure_gps_upload_log() -> None:
    """Also write phone GPS upload decisions to a file.

    Uploads from the Android app happen while nobody watches the server
    console, so accepted, discarded and refused batches are kept in
    backend/logs/gps_uploads.log (5 files of 2 MB). Set GPS_UPLOAD_LOG_FILE to
    another path, or to "off" to disable it.
    """
    from logging.handlers import RotatingFileHandler
    from pathlib import Path

    configured = os.getenv("GPS_UPLOAD_LOG_FILE", "").strip()
    if configured.lower() in {"off", "none", "false", "0"}:
        return
    path = Path(configured) if configured else Path(__file__).resolve().parents[1] / "logs" / "gps_uploads.log"
    gps_logger = logging.getLogger("app.mobile_tracking")
    if any(getattr(handler, "_hrms_gps_upload_log", False) for handler in gps_logger.handlers):
        return  # uvicorn --reload re-imports the package
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8")
    except OSError as error:
        logging.getLogger(__name__).warning("GPS upload log file is unavailable (%s); console only.", error)
        return
    handler._hrms_gps_upload_log = True
    handler.setLevel(logging.INFO)
    handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    gps_logger.addHandler(handler)
    if gps_logger.getEffectiveLevel() > logging.INFO:
        gps_logger.setLevel(logging.INFO)


_configure_logging()
_configure_gps_upload_log()
