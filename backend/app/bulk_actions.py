"""Shared helpers for bulk approve / reject of approval-queue requests.

Every bulk endpoint runs the module's existing single-request decision
handler once per selected request, so each request still passes the same
approval-stage, hierarchy, balance, overlap and payroll-lock checks as a
one-by-one decision. One failing request never stops the others; the
response lists which requests succeeded and why the rest failed.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator

logger = logging.getLogger(__name__)

MAX_BULK_ITEMS = 100
BULK_APPROVE_DEFAULT_REMARKS = "Approved through bulk approval."


class BulkDecisionPayload(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=MAX_BULK_ITEMS)
    action: Literal["approve", "reject"]
    remarks: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def _check(self) -> "BulkDecisionPayload":
        self.remarks = (self.remarks or "").strip() or None
        if self.action == "reject" and (not self.remarks or len(self.remarks) < 3):
            raise ValueError("A rejection reason (at least 3 characters) is required for bulk rejection.")
        cleaned = [str(item).strip() for item in self.ids if str(item or "").strip()]
        if not cleaned:
            raise ValueError("Select at least one request.")
        # Keep the caller's order, drop duplicates.
        self.ids = list(dict.fromkeys(cleaned))
        return self


def _detail_text(detail: Any) -> str:
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list):
        return " ".join(str(item.get("msg") if isinstance(item, dict) else item) for item in detail) or "Request failed."
    if isinstance(detail, dict):
        parts = [str(detail.get("message") or "")]
        dates = detail.get("dates")
        if isinstance(dates, list):
            parts.extend(f"{item.get('attendance_date')}: {item.get('message')}" for item in dates if isinstance(item, dict))
        return " ".join(part for part in parts if part) or "Request failed."
    return str(detail or "Request failed.")


# A decision at an intermediate stage does not close the request: an approval
# moves it to the next approver, and a rejection sends it to the final
# approver for the binding decision. Report what really happened.
FORWARDED_STATUSES = {"pending", "pending_hr_admin", "processing"}


def outcome_of(action: str, response: Any) -> str:
    status_value = str((response or {}).get("status") or "").strip().lower() if isinstance(response, dict) else ""
    if status_value in FORWARDED_STATUSES:
        return "forwarded"
    if status_value == "rejected":
        return "rejected"
    if status_value in {"approved", "partially_approved"}:
        return "approved"
    return "rejected" if action == "reject" else "approved"


def run_bulk(module: str, actor: dict[str, Any], payload: BulkDecisionPayload,
             handler: Callable[[str], Any]) -> dict[str, Any]:
    """Run ``handler(request_id)`` for every selected id and summarise the outcome."""
    results: list[dict[str, Any]] = []
    for request_id in payload.ids:
        try:
            response = handler(request_id)
            results.append({"id": request_id, "ok": True, "outcome": outcome_of(payload.action, response),
                            "status": (response or {}).get("status") if isinstance(response, dict) else None})
        except HTTPException as exc:
            results.append({"id": request_id, "ok": False, "status_code": exc.status_code, "error": _detail_text(exc.detail)})
        except Exception:  # noqa: BLE001 - one bad record must not stop the batch
            logger.exception("Bulk %s %s failed for request %s", module, payload.action, request_id)
            results.append({"id": request_id, "ok": False, "status_code": 500,
                            "error": "Unexpected error while processing this request. Try it individually."})
    succeeded = sum(1 for item in results if item["ok"])
    outcomes = {name: sum(1 for item in results if item.get("outcome") == name) for name in ("approved", "rejected", "forwarded")}
    logger.info(
        "Bulk %s %s by user=%s total=%s succeeded=%s failed=%s",
        module, payload.action, actor.get("_id"), len(results), succeeded, len(results) - succeeded,
    )
    return {
        "action": payload.action,
        "total": len(results),
        "succeeded": succeeded,
        "failed": len(results) - succeeded,
        "outcomes": outcomes,
        "results": results,
    }
