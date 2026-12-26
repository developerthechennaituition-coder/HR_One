import { getOrganizationTimezone } from "../services/organizationTime.js";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  OUTCOME_LABELS,
  REQUEST_STATUS_BADGES,
  REQUEST_STATUS_LABELS,
  cancelAttendanceRequest,
  createAttendanceRequest,
  formatRequestDate,
  formatRequestDateTime,
  formatTimeRange,
  getMyAttendanceRequests,
} from "../services/attendanceRequestApi";
import useLiveRefresh from "../services/useLiveRefresh.js";

const MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const STATUS_FILTERS = ["Not Marked", "Absent", "Attendance Issue", "Half-Day Present", "Present", "Leave", "Casual Leave", "Medical Leave", "Weekly Off", "Holiday", "Not Applicable", "all"];
const ACTIVE_STATUSES = new Set(["pending", "processing"]);
const FINISHED_STATUSES = new Set(["approved", "partially_approved", "rejected", "cancelled"]);

const requestDateKey = (value) => {
  if (!value) return "";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return String(value).slice(0, 10);
  return new Intl.DateTimeFormat("en-CA", {
    timeZone: getOrganizationTimezone(),
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).format(parsed);
};

const timeSuffix = (checkIn, checkOut) => {
  const text = formatTimeRange(checkIn, checkOut);
  return text ? ` (${text})` : "";
};

function durationForClockPair(checkIn, checkOut) {
  if (!checkIn || !checkOut) return "—";
  const toMinutes = (value) => {
    const [hours, minutes] = String(value).slice(0, 5).split(":").map(Number);
    return hours * 60 + minutes;
  };
  let minutes = toMinutes(checkOut) - toMinutes(checkIn);
  if (minutes < 0) minutes += 1440;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

function totalDurationForEntry(entry) {
  const present = [["first", entry.first_half_status, entry.first_half_check_in, entry.first_half_check_out],
    ["second", entry.second_half_status, entry.second_half_check_in, entry.second_half_check_out]]
    .filter(([, status]) => status === "Present");
  const starts = present.map(([, , start]) => start).filter(Boolean).sort();
  const ends = present.map(([, , , end]) => end).filter(Boolean).sort();
  if (!starts.length || !ends.length) return "—";
  const toMinutes = (value) => {
    const [hours, minutes] = String(value).slice(0, 5).split(":").map(Number);
    return hours * 60 + minutes;
  };
  let minutes = toMinutes(ends[ends.length - 1]) - toMinutes(starts[0]);
  if (minutes < 0) minutes += 1440;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

export function DateDecisionList({ dates }) {
  return (
    <ul className="list-unstyled mb-0 small d-grid gap-1">
      {(dates || []).map((item) => (
        <li key={item.attendance_date}>
          <strong>{formatRequestDate(item.attendance_date)}</strong>
          {item.original_status && <span className="text-muted"> · was {item.original_status}{timeSuffix(item.original_check_in_time, item.original_check_out_time)}</span>}
          <div>Requested {item.requested_status === "Casual Leave" ? `Casual Leave (CL · ${item.requested_leave_day_part === "first_half" ? "First Half" : item.requested_leave_day_part === "second_half" ? "Second Half" : "Full Day"})` : item.requested_status === "Medical Leave" ? "Medical Leave (ML)" : item.requested_status}{timeSuffix(item.requested_check_in_time, item.requested_check_out_time)}{item.requested_status === "Permission" ? ` (${item.requested_permission_start_time}–${item.requested_permission_end_time})` : ""}</div>
          {item.requested_status === "Half-Day Present" && (
            <div className="small">
              First half: {item.requested_first_half_status || "—"}{timeSuffix(item.requested_first_half_check_in_time, item.requested_first_half_check_out_time)}
              {" · "}Second half: {item.requested_second_half_status || "—"}{timeSuffix(item.requested_second_half_check_in_time, item.requested_second_half_check_out_time)}
              <div>Total Duration: {item.requested_total_duration || "—"}</div>
            </div>
          )}
          {item.outcome ? (
            <div className={item.outcome === "rejected" || item.outcome === "not_applied" ? "text-danger" : "text-success"}>
              {OUTCOME_LABELS[item.outcome]}
              {(item.outcome === "approved" || item.outcome === "changed") && <> <strong>{item.final_status}</strong>{timeSuffix(item.final_check_in_time, item.final_check_out_time)}{item.final_status === "Permission" && item.requested_permission_start_time ? ` (${item.requested_permission_start_time}–${item.requested_permission_end_time})` : ""}</>}
              {item.outcome === "not_applied" && item.message && <span> — {item.message}</span>}
            </div>
          ) : <div className="text-muted">Awaiting assigned approver</div>}
        </li>
      ))}
    </ul>
  );
}

function rowProblem(entry) {
  const { day, requested_status: status, check_in: checkIn, check_out: checkOut } = entry;
  if (!status) return "Select the status you are requesting.";
  if (status === "Permission") {
    if (!entry.permission_start || !entry.permission_end) return "Enter Permission start and end times.";
    if (entry.permission_end <= entry.permission_start) return "Permission end must be later than Permission start.";
    if (!entry.permission_reason?.trim()) return "Enter a Permission reason.";
    return "";
  }
  if (status === "Casual Leave" && !entry.requested_leave_day_part) return "Select Full Day, First Half, or Second Half.";
  if (
    status === "Casual Leave" &&
    entry.requested_leave_day_part === "full_day" &&
    Number(entry.day.casual_leave_available || 0) < 1
  ) return "Full-day Casual Leave requires 1.0 available CL day. Select First Half or Second Half to use 0.5 CL.";
  if (status === "Half-Day Present") {
    const first = entry.first_half_status;
    const second = entry.second_half_status;
    if (!first || !second) return "Select a status for both halves.";
    if (!["Present", "Absent", "Leave", "Medical Leave", "Holiday", "Weekly Off"].includes(first) ||
        !["Present", "Absent", "Leave", "Medical Leave", "Holiday", "Weekly Off"].includes(second)) {
      return "Select a supported status for both halves.";
    }
    if (first !== "Present" && second !== "Present") return "At least one half must be Present.";
    for (const [label, halfStatus, start, end] of [
      ["First", first, entry.first_half_check_in, entry.first_half_check_out],
      ["Second", second, entry.second_half_check_in, entry.second_half_check_out],
    ]) {
      if (halfStatus !== "Present") continue;
      if (!start || !end) return `${label} Half requires check-in and check-out times.`;
      if (end <= start) return `${label} Half check-out must be later than check-in.`;
    }
    if (first === "Present" && second === "Present" &&
        entry.first_half_check_out > entry.second_half_check_in) {
      return "First-half and second-half working intervals cannot overlap.";
    }
    return "";
  }
  if (status !== "Present") return "";
  if (checkIn && checkOut && checkOut <= checkIn) return "Check-out must be later than check-in.";
  if (day.status === "Present") {
    if (day.check_in_time && !checkIn) return "An existing check-in cannot be removed.";
    if (day.check_out_time && !checkOut) return "An existing check-out cannot be removed.";
    if ((checkIn || null) === (day.check_in_time || null) && (checkOut || null) === (day.check_out_time || null)) {
      return "Change the check-in or check-out time to request a correction.";
    }
  }
  return "";
}

function MyAttendanceRequests({ calendar, year, month, maxYear, maxMonth, open, onOpenChange, onMonthChange, onChanged, onDecided, refreshKey = 0 }) {
  const [requests, setRequests] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [selected, setSelected] = useState({});
  const [remarks, setRemarks] = useState("");
  const [formError, setFormError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [statusFilter, setStatusFilter] = useState("Not Marked");
  const [dateFilter, setDateFilter] = useState("");
  const [requestListStatusFilter, setRequestListStatusFilter] = useState("all");
  const [requestHistoryTab, setRequestHistoryTab] = useState("submitted");
  const [submittedDateFilter, setSubmittedDateFilter] = useState("");
  const [responseDateFilter, setResponseDateFilter] = useState("");
  const [cancellingId, setCancellingId] = useState("");
  const [confirmCancelId, setConfirmCancelId] = useState("");
  const activeIdsRef = useRef(null);

  const loadRequests = useCallback(async () => {
    try {
      const data = await getMyAttendanceRequests();
      setRequests(data);
      setError("");
      // A request decided by HR Admin since the last load changes attendance:
      // let the page refresh the calendar and detailed attendance.
      const active = new Set(data.filter((item) => ACTIVE_STATUSES.has(item.status)).map((item) => item.id));
      if (activeIdsRef.current && [...activeIdsRef.current].some((id) => !active.has(id))) onDecided?.();
      activeIdsRef.current = active;
    } catch (loadError) {
      setError(loadError.message);
    } finally {
      setLoading(false);
    }
  }, [onDecided]);

  useEffect(() => { loadRequests(); }, [loadRequests, refreshKey]);

  const hasActive = requests.some((item) => ACTIVE_STATUSES.has(item.status));
  const filteredRequests = useMemo(() => requests.filter((request) =>
    (requestHistoryTab === "finished" ? FINISHED_STATUSES.has(request.status) : !FINISHED_STATUSES.has(request.status)) &&
    (requestListStatusFilter === "all" || request.status === requestListStatusFilter) &&
    (!submittedDateFilter || requestDateKey(request.submitted_at) === submittedDateFilter) &&
    (!responseDateFilter || requestDateKey(request.reviewed_at) === responseDateFilter)
  ), [requests, requestHistoryTab, requestListStatusFilter, submittedDateFilter, responseDateFilter]);

  const resetRequestListFilters = () => {
    setRequestListStatusFilter("all");
    setSubmittedDateFilter("");
    setResponseDateFilter("");
  };
  // Decisions arrive immediately through change events; while a request is
  // pending, also poll every 30 s (paused when the tab is hidden).
  useLiveRefresh(loadRequests, { intervalMs: hasActive ? 30000 : 0 });

  // Past dates of the displayed month that can be corrected or explain why not.
  const visibleDays = useMemo(() => (calendar?.days || []).filter((day) => {
    if (day.is_future) return false;
    if (dateFilter) return day.attendance_date === dateFilter;
    // Once the employee's scheduled end time has passed, keep today's
    // eligible date visible even when the status filter is set to another
    // attendance status, so its Requested Status options can be selected.
    if (day.is_today && day.eligible_for_request) return true;
    if (statusFilter === "all") return day.eligible_for_request || day.request;
    if (statusFilter === "Casual Leave") return day.status_label === "Casual Leave (CL)";
    if (statusFilter === "Medical Leave") return day.status_label === "Medical Leave (ML)";
    return day.status === statusFilter;
  }), [calendar, dateFilter, statusFilter]);

  const selectedDates = Object.keys(selected).sort();
  const limits = calendar?.limits;

  const resetForm = () => {
    setSelected({});
    setRemarks("");
    setFormError("");
    setDateFilter("");
    setStatusFilter("Not Marked");
  };

  const openForm = () => {
    resetForm();
    setSuccess("");
    onOpenChange(true);
  };

  const closeForm = () => {
    resetForm();
    onOpenChange(false);
  };

  const toggleDate = (day, checked) => {
    setSelected((current) => {
      const next = { ...current };
      if (checked) {
        next[day.attendance_date] = {
          day,
          requested_status: day.request_options.length === 1 ? day.request_options[0] : "",
          requested_leave_day_part: Number(day.casual_leave_available || 0) < 1 ? "first_half" : "full_day",
          // Existing times prefill the Present correction fields; nothing is invented.
          check_in: day.check_in_time || "",
          check_out: day.check_out_time || "",
          first_half_status: day.approved_half_leave && day.leave_day_part === "first_half"
            ? (String(day.leave_type_code || "").toUpperCase() === "ML" ? "Medical Leave" : "Leave")
            : day.first_half_status || (day.half_day_present_side === "first" ? "Present" : ""),
          second_half_status: day.approved_half_leave && day.leave_day_part === "second_half"
            ? (String(day.leave_type_code || "").toUpperCase() === "ML" ? "Medical Leave" : "Leave")
            : day.second_half_status || (day.half_day_present_side === "second" ? "Present" : ""),
          first_half_check_in: day.first_half_check_in_time || (day.half_day_present_side === "first" ? day.check_in_time || "" : ""),
          first_half_check_out: day.first_half_check_out_time || (day.half_day_present_side === "first" ? day.check_out_time || "" : ""),
          second_half_check_in: day.second_half_check_in_time || (day.half_day_present_side === "second" ? day.check_in_time || "" : ""),
          second_half_check_out: day.second_half_check_out_time || (day.half_day_present_side === "second" ? day.check_out_time || "" : ""),
          permission_start: "",
          permission_end: "",
          permission_reason: "",
        };
      } else {
        delete next[day.attendance_date];
      }
      return next;
    });
  };

  const updateEntry = (iso, changes) => setSelected((current) => ({ ...current, [iso]: { ...current[iso], ...changes } }));

  const jumpToDate = (iso) => {
    setDateFilter(iso);
    if (!iso) return;
    const [jumpYear, jumpMonth] = iso.split("-").map(Number);
    if (jumpYear !== year || jumpMonth !== month) onMonthChange?.(jumpYear, jumpMonth);
  };

  const shiftMonth = (delta) => {
    const index = year * 12 + (month - 1) + delta;
    setDateFilter("");
    onMonthChange?.(Math.floor(index / 12), (index % 12) + 1);
  };

  const submit = async (event) => {
    event.preventDefault();
    if (!selectedDates.length) {
      setFormError("Select at least one eligible date.");
      return;
    }
    const firstProblem = selectedDates.map((iso) => [iso, rowProblem(selected[iso])]).find(([, problem]) => problem);
    if (firstProblem) {
      setFormError(`${formatRequestDate(firstProblem[0])}: ${firstProblem[1]}`);
      return;
    }
    setSubmitting(true);
    setFormError("");
    try {
      const created = await createAttendanceRequest(
        selectedDates.map((iso) => {
          const entry = selected[iso];
          const isPresent = entry.requested_status === "Present";
          const isHalfDay = entry.requested_status === "Half-Day Present";
          return {
            attendance_date: iso,
            requested_status: entry.requested_status,
            requested_leave_day_part: entry.requested_status === "Casual Leave" ? entry.requested_leave_day_part : "full_day",
            requested_check_in_time: isPresent ? entry.check_in || null : null,
            requested_check_out_time: isPresent ? entry.check_out || null : null,
            requested_first_half_status: isHalfDay ? entry.first_half_status : null,
            requested_second_half_status: isHalfDay ? entry.second_half_status : null,
            requested_first_half_check_in_time: isHalfDay && entry.first_half_status === "Present" ? entry.first_half_check_in || null : null,
            requested_first_half_check_out_time: isHalfDay && entry.first_half_status === "Present" ? entry.first_half_check_out || null : null,
            requested_second_half_check_in_time: isHalfDay && entry.second_half_status === "Present" ? entry.second_half_check_in || null : null,
            requested_second_half_check_out_time: isHalfDay && entry.second_half_status === "Present" ? entry.second_half_check_out || null : null,
            requested_permission_start_time: entry.requested_status === "Permission" ? entry.permission_start : null,
            requested_permission_end_time: entry.requested_status === "Permission" ? entry.permission_end : null,
            requested_permission_reason: entry.requested_status === "Permission" ? entry.permission_reason.trim() : null,
          };
        }),
        remarks.trim(),
      );
      setSuccess(`Attendance request ${created.request_number} submitted for ${created.dates.length} date(s). Your request is now awaiting the assigned approval chain. Your attendance will change only after final approval.`);
      closeForm();
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      await Promise.all([loadRequests(), onChanged?.()]);
    } catch (submitError) {
      setFormError(submitError.message);
    } finally {
      setSubmitting(false);
    }
  };

  const cancelRequest = async (request) => {
    // Two-step confirmation in the page (window.confirm can be suppressed by the browser).
    if (confirmCancelId !== request.id) {
      setConfirmCancelId(request.id);
      return;
    }
    setConfirmCancelId("");
    setCancellingId(request.id);
    setError("");
    setSuccess("");
    try {
      await cancelAttendanceRequest(request.id);
      setSuccess(`Attendance request ${request.request_number} was cancelled.`);
      await Promise.all([loadRequests(), onChanged?.()]);
    } catch (cancelError) {
      setError(cancelError.message);
    } finally {
      setCancellingId("");
    }
  };

  const atLatestMonth = year > maxYear || (year === maxYear && month >= maxMonth);

  return (
    <>
      <section className="card border-0 shadow-sm mb-4" aria-label="My attendance requests">
        <div className="card-body">
          <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3">
            <div>
              <h4 className="mb-1">My Attendance Requests</h4>
              <small className="text-muted">Your request moves through Reporting Manager, Line Manager, HOD and final HR Admin review. Attendance changes only after final HR Admin approval.</small>
            </div>
            <button type="button" className="btn btn-primary" onClick={openForm} disabled={!calendar}>
              <i className="bi bi-calendar-plus me-2" aria-hidden="true" />Attendance Request
            </button>
          </div>
          {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
          {success && <div className="alert alert-success py-2" role="status">{success}</div>}
          <div className="btn-group mb-3 w-100 w-sm-auto" role="group" aria-label="Attendance request history">
            <button type="button" className={`btn ${requestHistoryTab === "submitted" ? "btn-primary" : "btn-outline-primary"}`} onClick={() => { setRequestHistoryTab("submitted"); setRequestListStatusFilter("all"); }}>Submitted Request Status</button>
            <button type="button" className={`btn ${requestHistoryTab === "finished" ? "btn-primary" : "btn-outline-primary"}`} onClick={() => { setRequestHistoryTab("finished"); setRequestListStatusFilter("all"); }}>Finished Request</button>
          </div>
          <div className="row g-2 align-items-end mb-3" aria-label="Filter attendance requests">
            <div className="col-12 col-sm-6 col-lg-3">
              <label className="form-label small mb-1" htmlFor="my-ar-status-filter">Status</label>
              <select id="my-ar-status-filter" className="form-select form-select-sm" value={requestListStatusFilter} onChange={(event) => setRequestListStatusFilter(event.target.value)}>
                <option value="all">All Statuses</option>
                {Object.entries(REQUEST_STATUS_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </div>
            <div className="col-12 col-sm-6 col-lg-3">
              <label className="form-label small mb-1" htmlFor="my-ar-submitted-date">Submitted Date</label>
              <input id="my-ar-submitted-date" type="date" className="form-control form-control-sm" value={submittedDateFilter} onChange={(event) => setSubmittedDateFilter(event.target.value)} />
            </div>
            <div className="col-12 col-sm-6 col-lg-3">
              <label className="form-label small mb-1" htmlFor="my-ar-response-date">Response Date</label>
              <input id="my-ar-response-date" type="date" className="form-control form-control-sm" value={responseDateFilter} onChange={(event) => setResponseDateFilter(event.target.value)} />
            </div>
            <div className="col-12 col-sm-6 col-lg-3 d-flex align-items-end">
              <button type="button" className="btn btn-outline-secondary btn-sm w-100" onClick={resetRequestListFilters} disabled={requestListStatusFilter === "all" && !submittedDateFilter && !responseDateFilter}>
                <i className="bi bi-arrow-counterclockwise me-1" aria-hidden="true" />Reset
              </button>
            </div>
          </div>
          <div className="small text-muted mb-2">{filteredRequests.length} of {requests.length} request(s)</div>
          <div className="my-attendance-requests-scroll">
            <div className="table-responsive">
            <table className="table table-hover align-middle mb-0">
              <thead className="table-light">
                <tr><th>Request</th><th>Submitted</th><th>Dates and decisions</th><th>Status</th><th>Response</th><th /></tr>
              </thead>
              <tbody>
                {loading ? (
                  <tr><td colSpan="6" className="text-center text-muted py-4">Loading requests...</td></tr>
                ) : requests.length === 0 ? (
                  <tr><td colSpan="6" className="text-center text-muted py-4">You have not submitted any attendance requests.</td></tr>
                ) : filteredRequests.length === 0 ? (
                  <tr><td colSpan="6" className="text-center text-muted py-4">No attendance requests match the selected filters.</td></tr>
                ) : filteredRequests.map((request) => (
                  <tr key={request.id}>
                    <td className="fw-semibold">{request.request_number}</td>
                    <td className="small">{formatRequestDateTime(request.submitted_at)}</td>
                    <td style={{ minWidth: 220 }}><DateDecisionList dates={request.dates} /></td>
                    <td><span className={`badge ${REQUEST_STATUS_BADGES[request.status] || "text-bg-secondary"}`}>{REQUEST_STATUS_LABELS[request.status] || request.status}</span></td>
                    <td className="small">
                      {request.reviewed_at ? <>{formatRequestDateTime(request.reviewed_at)}<div className="text-muted">by {request.reviewed_by_name || "HR Admin"}</div></> : "—"}
                      {request.review_comments && <div className="mt-1">Remarks: {request.review_comments}</div>}
                      {(request.approval_history || []).map((step, index) => <div className="mt-1 border-start ps-2" key={`${request.id}-history-${index}`}>
                        <span className="fw-semibold">{step.label || step.stage}</span> · {step.approver_name || "Approver"} · {step.decision}
                        {step.comments && <div className="text-muted">“{step.comments}”</div>}
                        <div className="text-muted">{formatRequestDateTime(step.at)}</div>
                      </div>)}
                      {request.current_approver_id && (() => { const approver = (request.approval_chain || []).find((step) => String(step.user_id) === String(request.current_approver_id)); return <div className="mt-1 text-primary">Awaiting: {approver?.name || approver?.label || "Assigned approver"}{approver?.label ? ` · ${approver.label}` : ""} · Employee ID: {approver?.employee_id || request.current_approver_id}</div>; })()}
                    </td>
                    <td className="text-end">
                      {request.status === "pending" && (
                        <div className="d-flex justify-content-end gap-1">
                          <button type="button" className={`btn btn-sm ${confirmCancelId === request.id ? "btn-danger" : "btn-outline-danger"}`} disabled={cancellingId === request.id} onClick={() => cancelRequest(request)}>
                            {cancellingId === request.id ? "Cancelling..." : confirmCancelId === request.id ? "Confirm cancel" : "Cancel"}
                          </button>
                          {confirmCancelId === request.id && (
                            <button type="button" className="btn btn-sm btn-light border" onClick={() => setConfirmCancelId("")}>Keep</button>
                          )}
                        </div>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            </div>
          </div>
        </div>
      </section>

      {open && (
        <div className="modal d-block" tabIndex="-1" role="dialog" aria-modal="true" aria-labelledby="attendance-request-title" style={{ backgroundColor: "rgba(0, 0, 0, 0.5)" }}>
          <div className="modal-dialog modal-xl modal-dialog-centered modal-dialog-scrollable modal-fullscreen-md-down">
            <form className="modal-content" onSubmit={submit} noValidate>
              <div className="modal-header">
                <h5 className="modal-title" id="attendance-request-title">Attendance Request</h5>
                <button type="button" className="btn-close" aria-label="Close" onClick={closeForm} disabled={submitting} />
              </div>
              <div className="modal-body">
                <div className="row g-2 align-items-end mb-3">
                  <div className="col-12 col-md-5">
                    <span className="form-label small d-block mb-1">Month</span>
                    <div className="d-flex align-items-center gap-2">
                      <button type="button" className="btn btn-outline-secondary btn-sm" onClick={() => shiftMonth(-1)} disabled={submitting} aria-label="Previous month"><i className="bi bi-chevron-left" aria-hidden="true" /></button>
                      <strong className="flex-grow-1 text-center">{MONTH_NAMES[month - 1]} {year}</strong>
                      <button type="button" className="btn btn-outline-secondary btn-sm" onClick={() => shiftMonth(1)} disabled={submitting || atLatestMonth} aria-label="Next month"><i className="bi bi-chevron-right" aria-hidden="true" /></button>
                    </div>
                  </div>
                  <div className="col-6 col-md-3">
                    <label className="form-label small mb-1" htmlFor="ar-status-filter">Attendance status</label>
                    <select id="ar-status-filter" className="form-select form-select-sm" value={statusFilter} disabled={Boolean(dateFilter)} onChange={(e) => setStatusFilter(e.target.value)}>
                      {STATUS_FILTERS.map((value) => <option key={value} value={value}>{value === "all" ? "All eligible dates" : value === "Attendance Issue" ? "⚠ Issue Date (Attendance Issue)" : value === "Casual Leave" ? "Casual Leave (CL)" : value === "Medical Leave" ? "Medical Leave (ML)" : value}</option>)}
                    </select>
                  </div>
                  <div className="col-6 col-md-4">
                    <label className="form-label small mb-1" htmlFor="ar-date-filter">Find a date</label>
                    <div className="d-flex gap-1">
                      <input id="ar-date-filter" type="date" className="form-control form-control-sm" value={dateFilter} onChange={(e) => jumpToDate(e.target.value)} />
                      {dateFilter && <button type="button" className="btn btn-sm btn-light border" onClick={() => setDateFilter("")}>Clear</button>}
                    </div>
                  </div>
                </div>

                {limits && (
                  <div className="small text-muted mb-2">
                    This month: Weekly Off {limits.weekly_off_used} of {limits.weekly_off_limit} used. CL and ML availability is checked against Leave Management balances.
                  </div>
                )}

                {Object.values(selected).some((entry) => entry.day.status === "Attendance Issue") && (
                  <div className="alert alert-warning py-2 small mb-2" role="note">
                    <span className="attendance-issue-symbol me-1" aria-hidden="true">⚠</span>
                    Attendance Issue dates have a check-in but no check-out. You may request Present, Half-Day Present, Absent, Casual Leave, or Medical Leave. HR Admin must approve the request; for Present, they must enter the missing check-out time.
                  </div>
                )}

                {[...new Set(visibleDays.filter((day) => day.eligible_for_request).flatMap((day) => day.option_notes))].map((note) => (
                  <div key={note} className="alert alert-warning py-2 small mb-2">{note}</div>
                ))}

                {visibleDays.length === 0 ? (
                  <div className="alert alert-light border mb-0">No eligible dates match this filter in {MONTH_NAMES[month - 1]} {year}.</div>
                ) : (
                  <div className="table-responsive border rounded">
                    <table className="table table-sm align-middle mb-0">
                      <thead className="table-light">
                        <tr><th style={{ width: 40 }}><span className="visually-hidden">Select</span></th><th>Date</th><th>Current attendance</th><th>Requested status</th><th>Requested times</th></tr>
                      </thead>
                      <tbody>
                        {visibleDays.map((day) => {
                          const iso = day.attendance_date;
                          const entry = selected[iso];
                          const problem = entry ? rowProblem(entry) : "";
                          const maxRequestedClock = day.is_today
                            ? new Intl.DateTimeFormat("en-GB", { timeZone: getOrganizationTimezone(), hour: "2-digit", minute: "2-digit", hourCycle: "h23" }).format(new Date())
                            : undefined;
                          return (
                            <tr key={iso} className={day.eligible_for_request ? (day.status === "Attendance Issue" ? "table-warning" : "") : "text-muted"}>
                              <td>
                                <input type="checkbox" className="form-check-input" id={`request-${iso}`} checked={Boolean(entry)}
                                  disabled={!day.eligible_for_request || submitting} onChange={(e) => toggleDate(day, e.target.checked)} />
                              </td>
                              <td className="text-nowrap"><label htmlFor={`request-${iso}`} className="mb-0">{formatRequestDate(iso)}</label></td>
                              <td>
                                <div>
                                  {day.status === "Attendance Issue" && <span className="attendance-issue-symbol me-1" aria-hidden="true" title="Attendance Issue: check-in without check-out">⚠</span>}
                                  {day.status_label || day.status}
                                </div>
                                {day.status === "Attendance Issue" && <div className="small text-muted">Check-out missing</div>}
                                {(day.check_in_time || day.check_out_time) && <div className="small text-muted">{formatTimeRange(day.check_in_time, day.check_out_time)}</div>}
                                {!day.eligible_for_request && <div className="small">{day.ineligible_reason}</div>}
                              </td>
                              <td style={{ minWidth: 160 }}>
                                {entry ? (
                                  <select className={`form-select form-select-sm ${entry.requested_status ? "" : "border-warning"}`} aria-label={`Requested status for ${iso}`}
                                    value={entry.requested_status} disabled={submitting}
                                    onChange={(e) => updateEntry(iso, { requested_status: e.target.value })}>
                                    <option value="">Select status...</option>
                                    {day.request_options.map((option) => <option key={option} value={option}>{option === "Casual Leave" ? "Casual Leave (CL)" : option === "Medical Leave" ? "Medical Leave (ML)" : option}</option>)}
                                  </select>
                                ) : null}
                              </td>
                              <td style={{ minWidth: 200 }}>
                                {entry?.requested_status === "Casual Leave" ? (
                                  <div>
                                    <label className="small mb-1 w-100">Casual Leave day part
                                      <select className="form-select form-select-sm" value={entry.requested_leave_day_part || "full_day"} disabled={submitting}
                                        onChange={(e) => updateEntry(iso, { requested_leave_day_part: e.target.value })}>
                                        <option value="full_day" disabled={Number(day.casual_leave_available || 0) < 1}>Full Day (1.0 CL)</option>
                                        <option value="first_half">First Half (0.5 CL)</option>
                                        <option value="second_half">Second Half (0.5 CL)</option>
                                      </select>
                                    </label>
                                    <div className="small text-muted">{Number(day.casual_leave_available || 0).toFixed(1)} CL day(s) available for this month.</div>
                                  </div>
                                ) : entry?.requested_status === "Half-Day Present" ? (
                                  <div className="d-grid gap-2">
                                    {[
                                      ["first", "First Half"],
                                      ["second", "Second Half"],
                                    ].map(([side, label]) => {
                                      const statusKey = `${side}_half_status`;
                                      const inKey = `${side}_half_check_in`;
                                      const outKey = `${side}_half_check_out`;
                                      const approvedLeaveSide = Boolean(entry.day.approved_half_leave && entry.day.leave_day_part === `${side}_half`);
                                      return (
                                        <fieldset className="border rounded p-2" key={side}>
                                          <legend className="float-none w-auto px-1 small fw-semibold mb-1">{label}</legend>
                                          <label className="small w-100">Status
                                            <select className="form-select form-select-sm" value={entry[statusKey] || ""} disabled={submitting || approvedLeaveSide}
                                              onChange={(e) => updateEntry(iso, { [statusKey]: e.target.value })}>
                                              <option value="">Select status...</option>
                                              {["Present", "Absent", "Leave", "Medical Leave", "Holiday", "Weekly Off"].map((value) => <option key={value}>{value}</option>)}
                                            </select>
                                          </label>
                                          {approvedLeaveSide && <div className="small text-success">Approved leave – this half is locked. Only the remaining half can be corrected.</div>}
                                          {entry[statusKey] === "Present" && (
                                            <div className="d-flex flex-wrap gap-2 mt-2">
                                              <label className="small mb-0 flex-fill">Check-in
                                                <input type="time" className="form-control form-control-sm" value={entry[inKey] || ""} max={maxRequestedClock} disabled={submitting}
                                                  onChange={(e) => updateEntry(iso, { [inKey]: e.target.value })} />
                                              </label>
                                              <label className="small mb-0 flex-fill">Check-out
                                                <input type="time" className="form-control form-control-sm" value={entry[outKey] || ""} max={maxRequestedClock} disabled={submitting}
                                                  onChange={(e) => updateEntry(iso, { [outKey]: e.target.value })} />
                                              </label>
                                            </div>
                                          )}
                                        </fieldset>
                                      );
                                    })}
                                    <div className="small text-muted">Total Duration: <strong>{totalDurationForEntry(entry)}</strong> (Check-out − Check-in)</div>
                                  </div>
                                ) : entry?.requested_status === "Permission" ? (
                                  <div className="d-flex flex-wrap gap-2">
                                    <label className="small mb-0">Permission start<input type="time" className="form-control form-control-sm" value={entry.permission_start || ""} max={maxRequestedClock} disabled={submitting} onChange={(e) => updateEntry(iso, { permission_start: e.target.value })} /></label>
                                    <label className="small mb-0">Permission end<input type="time" className="form-control form-control-sm" value={entry.permission_end || ""} max={maxRequestedClock} disabled={submitting} onChange={(e) => updateEntry(iso, { permission_end: e.target.value })} /></label>
                                    <label className="small mb-0 w-100">Reason<input type="text" className="form-control form-control-sm" value={entry.permission_reason || ""} disabled={submitting} onChange={(e) => updateEntry(iso, { permission_reason: e.target.value })} /></label>
                                  </div>
                                ) : entry?.requested_status === "Present" ? (
                                  <div className="d-flex flex-wrap gap-2">
                                    <label className="small mb-0">Check-in
                                      <input type="time" className="form-control form-control-sm" value={entry.check_in} max={maxRequestedClock} disabled={submitting}
                                        onChange={(e) => updateEntry(iso, { check_in: e.target.value })} />
                                    </label>
                                    <label className="small mb-0">Check-out
                                      <input type="time" className="form-control form-control-sm" value={entry.check_out} max={maxRequestedClock} disabled={submitting}
                                        onChange={(e) => updateEntry(iso, { check_out: e.target.value })} />
                                    </label>
                                    <div className="small text-muted w-100">Total Duration: <strong>{durationForClockPair(entry.check_in, entry.check_out)}</strong> (Check-out − Check-in)</div>
                                  </div>
                                ) : <span className="small text-muted">—</span>}
                                {problem && entry?.requested_status && <div className="small text-danger mt-1">{problem}</div>}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}

                <div className="mt-3"><strong>{selectedDates.length} date(s) selected</strong></div>
                {selectedDates.length > 0 && (
                  <div className="d-flex flex-wrap gap-2 mt-2">
                    {selectedDates.map((iso) => (
                      <span key={iso} className="badge text-bg-light border d-inline-flex align-items-center gap-1 text-wrap text-start">
                        {formatRequestDate(iso)} · {selected[iso].requested_status || "status not selected"}
                        {selected[iso].requested_status === "Present" && timeSuffix(selected[iso].check_in, selected[iso].check_out)}
                        {selected[iso].requested_status === "Half-Day Present" && ` · First ${selected[iso].first_half_status || "—"} · Second ${selected[iso].second_half_status || "—"}`}
                        <button type="button" className="btn-close" style={{ fontSize: 8 }} aria-label={`Remove ${iso}`} onClick={() => toggleDate(selected[iso].day, false)} disabled={submitting} />
                      </span>
                    ))}
                  </div>
                )}

                <label htmlFor="attendance-request-remarks" className="form-label mt-3">Reason / remarks</label>
                <textarea id="attendance-request-remarks" className="form-control" rows={2} maxLength={1000} value={remarks}
                  placeholder="Explain why this attendance needs correction" onChange={(e) => setRemarks(e.target.value)} disabled={submitting} />
                {formError && <div className="alert alert-danger py-2 mt-3 mb-0" role="alert">{formError}</div>}
              </div>
              <div className="modal-footer">
                <button type="button" className="btn btn-light border" onClick={closeForm} disabled={submitting}>Close</button>
                <button type="submit" className="btn btn-primary" disabled={submitting || !selectedDates.length}>
                  {submitting ? "Submitting..." : `Submit Request (${selectedDates.length})`}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </>
  );
}

export default MyAttendanceRequests;
