import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";

import { BulkActionBar, RowCheckbox, useBulkSelection } from "./BulkApproval";

const API_URL = `${HRONE_API_BASE}/api/attendance-requests/weekly-offs`;
const LEAVE_API_URL = `${HRONE_API_BASE}/api/leave`;

function getToken() {
  try {
    const session = JSON.parse(sessionStorage.getItem("hrms_session") || "null");
    return session?.token || session?.access_token || "";
  } catch {
    return "";
  }
}

async function apiRequest(path, options = {}) {
  const token = getToken();
  const response = await fetch(`${API_URL}${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(options.headers || {}),
    },
  });
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (!response.ok) {
    throw new Error(data?.detail || "Unable to complete the Weekly Off request.");
  }
  return data;
}

function dateLabel(value) {
  if (!value) return "—";
  return new Date(`${value}T00:00:00`).toLocaleDateString("en-IN", {
    weekday: "short",
    day: "2-digit",
    month: "short",
    year: "numeric",
  });
}

function statusClass(status) {
  const value = String(status || "").toLowerCase();
  if (value === "approved") return "badge bg-success";
  if (value === "rejected") return "badge bg-danger";
  if (value === "cancelled") return "badge bg-secondary";
  return "badge bg-warning text-dark";
}

function displayStatus(request) {
  if (request?.cancellation?.status === "pending") return "Cancellation Pending";
  if (request?.status === "pending") {
    return request?.approval_stage === "line_manager"
      ? "Pending Line Manager Approval"
      : request?.approval_stage === "hr_admin"
        ? "Pending HR Admin Approval"
        : "Pending Reporting Manager Approval";
  }
  return String(request?.status || "Unknown").replace(/_/g, " ");
}

function WeeklyOffSelection({ user, approvalOnly = false, showApprovalQueue = true }) {
  const isHrAdmin = ["hr admin", "administrator"].includes(String(user?.role || "").trim().toLowerCase());
  const [data, setData] = useState(null);
  const [pending, setPending] = useState([]);
  const [selectedDates, setSelectedDates] = useState([]);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [processingId, setProcessingId] = useState("");
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const messageTimerRef = useRef(null);
  useEffect(() => {
    if (messageTimerRef.current) window.clearTimeout(messageTimerRef.current);
    if (!error && !success) return undefined;
    messageTimerRef.current = window.setTimeout(() => { setError(""); setSuccess(""); messageTimerRef.current = null; }, 10000);
    return () => { if (messageTimerRef.current) window.clearTimeout(messageTimerRef.current); messageTimerRef.current = null; };
  }, [error, success]);
  const [approvalStatus, setApprovalStatus] = useState(null);
  const [statusLoading, setStatusLoading] = useState(false);
  const [queueSearch, setQueueSearch] = useState("");
  const [queueMonth, setQueueMonth] = useState("");
  const [queueKind, setQueueKind] = useState("all");

  const openApprovalStatus = async (requestId) => {
    setStatusLoading(true);
    setApprovalStatus({ loading: true });
    try {
      const token = getToken();
      const response = await fetch(`${LEAVE_API_URL}/approval-status/weekly_off/${encodeURIComponent(requestId)}`, {
        headers: { Authorization: `Bearer ${token}`, Accept: "application/json" },
      });
      const result = await response.json().catch(() => null);
      if (!response.ok) throw new Error(result?.detail || "Unable to load approval status.");
      setApprovalStatus(result);
    } catch (requestError) {
      setApprovalStatus({ error: requestError.message || "Unable to load approval status." });
    } finally {
      setStatusLoading(false);
    }
  };

  const loadData = useCallback(async () => {
    try {
      const [employeeData, pendingData] = await Promise.all([
        apiRequest("/my"),
        apiRequest("/pending"),
      ]);
      setData(employeeData);
      setPending(Array.isArray(pendingData) ? pendingData : []);
    } catch (requestError) {
      setError(requestError.message || "Unable to load Weekly Off selections.");
    } finally {
      setLoading(false);
    }
  }, [isHrAdmin]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  const monthEntitlements = useMemo(
    () => new Map((data?.monthly_entitlements || []).map((item) => [item.period, item])),
    [data?.monthly_entitlements],
  );
  const selectedPerMonth = useMemo(() => selectedDates.reduce((counts, iso) => {
    const period = iso.slice(0, 7);
    counts[period] = (counts[period] || 0) + 1;
    return counts;
  }, {}), [selectedDates]);

  const toggleDate = (item) => {
    setError("");
    if (!item.can_select || ["Leave", "Casual Leave", "Medical Leave", "Holiday"].includes(String(item.current_status || ""))) return;
    if (selectedDates.includes(item.attendance_date)) {
      setSelectedDates(selectedDates.filter((value) => value !== item.attendance_date));
      return;
    }
    const monthRemaining = monthEntitlements.get(item.period)?.remaining || 0;
    if ((selectedPerMonth[item.period] || 0) >= monthRemaining) {
      setError(`No remaining Weekly Off entitlement for ${item.period}.`);
      return;
    }
    setSelectedDates([...selectedDates, item.attendance_date].sort());
  };

  const submitSelections = async (event) => {
    event.preventDefault();
    if (!selectedDates.length) {
      setError("Select at least one eligible date.");
      return;
    }
    setSubmitting(true);
    setError("");
    setSuccess("");
    try {
      const saved = await apiRequest("", {
        method: "POST",
        body: JSON.stringify({ attendance_dates: selectedDates }),
      });
      setSelectedDates([]);
      const requests = Array.isArray(saved?.requests) ? saved.requests : [];
      const firstRequest = requests[0];
      const chain = Array.isArray(firstRequest?.approval_chain) ? firstRequest.approval_chain : [];
      const sequence = chain.map((step) => `${step.approver_name || ({ reporting_manager: "Reporting Manager", line_manager: "Line Manager", hod: "HOD", hr_admin: "HR Admin" }[step.stage] || step.stage)}${step.approver_employee_id ? ` (Employee ID: ${step.approver_employee_id})` : ""}`).filter(Boolean);
      const approvalMessage = sequence.length
        ? `Your Weekly Off request has been submitted successfully. Approval sequence: ${sequence.join(" → ")}. It is currently awaiting ${sequence[0]}'s approval; ${sequence[sequence.length - 1]} is the final authority.`
        : "Your Weekly Off request has been submitted successfully and requires Reporting Manager and Line Manager approval.";
      setSuccess(
        saved?.notification_sent === false
          ? `${approvalMessage} The notification could not be delivered; the request remains in the approver's queue.`
          : approvalMessage,
      );
      await loadData();
    } catch (requestError) {
      setError(requestError.message || "Unable to save Weekly Off selections.");
    } finally {
      setSubmitting(false);
    }
  };

  const cancelSelection = async (request) => {
    const approved = request.status === "approved";
    const needsApproval = approved;
    const confirmation = needsApproval
      ? "Submit this Weekly Off cancellation to the person who originally approved it?"
      : approved
        ? "Submit a cancellation request for this approved Weekly Off?"
        : "Cancel this pending Weekly Off request?";
    if (!window.confirm(confirmation)) return;
    setProcessingId(request.id);
    setError("");
    setSuccess("");
    try {
      const saved = await apiRequest(`/my/${request.id}`, { method: "DELETE" });
      setSuccess(needsApproval
        ? `Cancellation request for ${dateLabel(request.attendance_date)} has been submitted to the original approving authority.`
        : `Weekly Off request for ${dateLabel(request.attendance_date)} cancelled.`);
      if (needsApproval && saved?.notification_sent === false) {
        setSuccess("Cancellation request saved, but the original approver could not be notified. It remains in the approval queue.");
      }
      await loadData();
      if (saved?.cancellation?.status === "pending") setSuccess("Cancellation request is waiting for approval from the original approving authority.");
    } catch (requestError) {
      setError(requestError.message || "Unable to cancel this Weekly Off selection.");
    } finally {
      setProcessingId("");
    }
  };

  const filteredPending = useMemo(() => {
    const keyword = queueSearch.trim().toLowerCase();
    return pending.filter((request) => {
      const cancellation = request.status === "approved" && request.cancellation?.status === "pending";
      if (queueKind === "requests" && cancellation) return false;
      if (queueKind === "cancellations" && !cancellation) return false;
      if (queueMonth && !String(request.attendance_date || "").startsWith(queueMonth)) return false;
      return !keyword || [request.employee_name, request.employee_id, request.request_number, request.department]
        .some((value) => String(value || "").toLowerCase().includes(keyword));
    });
  }, [pending, queueSearch, queueMonth, queueKind]);
  // Bulk actions cover new Weekly Off requests; cancellations stay one by one.
  const bulkIds = useMemo(() => filteredPending.filter((request) => request.status === "pending").map((request) => request.id), [filteredPending]);
  const selection = useBulkSelection(bulkIds);
  const labelFor = useCallback((id) => {
    const request = pending.find((item) => item.id === id);
    return request ? `${request.employee_name || "Employee"} (${request.employee_id}) · ${dateLabel(request.attendance_date)} · ${request.request_number}` : id;
  }, [pending]);

  const decide = async (request, action, cancellation = false) => {
    const title = cancellation ? "cancellation" : "Weekly Off request";
    const remarks = window.prompt(`${action === "approve" ? "Approval" : "Rejection"} remarks for this ${title} (optional):`, "");
    if (remarks === null) return;
    setProcessingId(request.id);
    setError("");
    setSuccess("");
    try {
      await apiRequest(`/${request.id}/${cancellation ? "cancellation-decision" : "decision"}`, {
        method: "PUT",
        body: JSON.stringify({ action, remarks: remarks.trim() || null }),
      });
      window.dispatchEvent(new Event("hrms-notifications-updated"));
      setSuccess(`${cancellation ? "Cancellation" : "Weekly Off request"} ${action === "approve" ? "approved" : "rejected"}.`);
      await loadData();
    } catch (requestError) {
      setError(requestError.message || `Unable to process the ${title}.`);
    } finally {
      setProcessingId("");
    }
  };

  return (
    <section aria-labelledby="weekly-off-heading">
      {!approvalOnly && <div className="mb-3">
        <h3 id="weekly-off-heading" className="h4 mb-1">Weekly Off Selection</h3>
        <p className="text-muted mb-0">Choose from today through {dateLabel(data?.last_date)}. You can select dates within your remaining monthly entitlement.</p>
      </div>}
      {error ? <div className="alert alert-danger" role="alert">{error}</div> : success ? <div className="alert alert-success" role="status">{success}</div> : null}
      {loading ? (
        <div className="card border-0 shadow-sm"><div className="card-body text-center py-5"><span className="spinner-border spinner-border-sm me-2" role="status" />Loading Weekly Off details...</div></div>
      ) : (
        <>
          {!approvalOnly && <>
          <div className="row g-3 mb-4">
            {(data?.monthly_entitlements || []).map((item) => (
              <div className="col-12 col-sm-6 col-lg-4" key={item.period}>
                <div className="card border-0 shadow-sm h-100"><div className="card-body">
                  <div className="d-flex justify-content-between align-items-start gap-2">
                    <strong>{new Date(`${item.period}-01T00:00:00`).toLocaleDateString("en-IN", { month: "long", year: "numeric" })}</strong>
                    <span className="badge text-bg-primary">{item.remaining} remaining</span>
                  </div>
                  <div className="small text-muted mt-2">{item.used} of {item.limit} Weekly Off day(s) used</div>
                  {item.payroll_locked && <div className="small text-danger mt-2">Payroll is {item.payroll_status}; selections are locked.</div>}
                </div></div>
              </div>
            ))}
          </div>

          {selectedDates.length > 0 && <div className="alert alert-info mb-3" role="status">
            <strong>Approval flow preview</strong>
            <div className="small mt-1">{selectedDates.length} Weekly Off date(s) selected. General requests require Reporting Manager followed by Line Manager approval. Dates flagged for HR Admin review follow the HR Admin rule.</div>
            {(data?.eligible_dates || []).filter((item) => selectedDates.includes(item.attendance_date)).map((item) => <div className="small mt-2" key={`preview-${item.attendance_date}`}><strong>{dateLabel(item.attendance_date)}:</strong>{(item.approval_chain || []).length ? (item.approval_chain || []).map((step, index) => <div className="ms-2" key={`${step.stage}-${step.approver_id}`}>{index + 1}. {step.approver_name || step.stage}{step.approver_employee_id ? ` · Employee ID: ${step.approver_employee_id}` : ""} ({String(step.stage).replaceAll("_", " ")})</div>) : <span className="text-danger">{item.approval_reason || "Approver assignment is unavailable. Contact HR Admin."}</span>}</div>)}
          </div>}
          <div className="card border-0 shadow-sm mb-4">
            <div className="card-header bg-white"><h4 className="h5 mb-0">Select dates</h4></div>
            <div className="card-body">
              <form onSubmit={submitSelections}>
                <div className="row g-2">
                  {(data?.eligible_dates || []).map((item) => {
                    const checked = selectedDates.includes(item.attendance_date);
                    const remaining = monthEntitlements.get(item.period)?.remaining || 0;
                    const monthlyLimitReached = !checked && (selectedPerMonth[item.period] || 0) >= remaining;
                    const leaveDate = ["Leave", "Casual Leave", "Medical Leave"].includes(String(item.current_status || ""));
                    const disabled = !item.can_select || leaveDate || (monthlyLimitReached && remaining > 0) || submitting;
                    return (
                      <div className="col-12 col-sm-6 col-lg-4" key={item.attendance_date}>
                        <label className={`border rounded p-3 h-100 d-flex gap-2 align-items-start ${disabled ? "bg-light text-muted" : "cursor-pointer"}`}>
                          <input
                            className="form-check-input mt-1 flex-shrink-0"
                            type="checkbox"
                            checked={checked}
                            disabled={disabled}
                            onChange={() => toggleDate(item)}
                            aria-label={`Select Weekly Off for ${dateLabel(item.attendance_date)}`}
                          />
                          <span className="flex-grow-1">
                            <span className="fw-semibold d-block">{dateLabel(item.attendance_date)}</span>
                            <span className="small d-block">Attendance: {item.current_status}</span>
                            {item.can_select && <span className="small text-warning-emphasis d-block">{item.approval_reason ? "Requires HR Admin approval" : "Requires Reporting Manager and Line Manager approval"}</span>}
                            {leaveDate && <span className="small text-danger d-block">Leave – Not Selectable</span>}
                            {!item.can_select && !leaveDate && <span className="small text-danger d-block">{item.is_holiday ? `Company Holiday – Not Selectable${item.holiday_name ? `: ${item.holiday_name}` : ""}` : item.reason}</span>}
                          </span>
                        </label>
                      </div>
                    );
                  })}
                </div>
                <div className="d-flex flex-wrap align-items-center gap-3 mt-3">
                  <button type="submit" className="btn btn-primary" disabled={submitting || selectedDates.length === 0}>
                    {submitting ? <><span className="spinner-border spinner-border-sm me-2" role="status" />Saving...</> : "Save Weekly Off dates"}
                  </button>
                  <span className="small text-muted">Normal Weekly Off requests require Reporting Manager and Line Manager approval. HR Admin approval is required for dates immediately before or after an approved holiday, an already recorded Weekly Off or Leave date, or another Weekly Off selected within 3 calendar days. Cancellation requests must be approved by the person who originally approved the Weekly Off.</span>
                </div>
              </form>
            </div>
          </div>

          <div className="card border-0 shadow-sm mb-4">
            <div className="card-header bg-white"><h4 className="h5 mb-0">My Weekly Off selections and requests</h4></div>
            <div className="card-body">
              {(data?.requests || []).length ? <div className="weekly-off-scroll-list" aria-label="My Weekly Off selections and requests">
                {data.requests.map((request) => {
                    const cancellationPending = request.cancellation?.status === "pending";
                    const canCancel = ["pending", "approved"].includes(request.status) && !cancellationPending;
                    return <article className="weekly-off-request-card" key={request.id}>
                      <div className="weekly-off-request-card__details">
                        <div className="fw-semibold">{dateLabel(request.attendance_date)}</div>
                        <div className="small text-muted">Attendance at selection: {request.original_status}</div>
                        {request.previous_weekly_off_date && <div className="small text-muted mt-1">Previous Weekly Off: {dateLabel(request.previous_weekly_off_date)}</div>}
                        <div className="mt-2"><span className={statusClass(request.status)}>{displayStatus(request)}</span>{cancellationPending && <span className="small text-warning-emphasis ms-2">{request.cancellation.routing_problem && !request.cancellation.approver_id ? `Cancellation awaiting approver assignment: ${request.cancellation.routing_problem}` : request.cancellation.approver_name ? `Cancellation pending approval by ${request.cancellation.approver_name}` : "Cancellation pending original approver approval"}</span>}</div>
                        {request.cancellation?.status && !cancellationPending && <div className="small text-muted mt-1">Cancellation {request.cancellation.status}{request.cancellation.reviewed_by_name ? ` by ${request.cancellation.reviewed_by_name}` : ""}</div>}
                        <div className="small text-muted mt-2">
                          {request.status === "rejected"
                            ? `Rejection reason: ${request.review_comments || "No reason provided"}`
                            : request.status === "pending" && request.routing_problem && !request.approver_id
                              ? `Awaiting approver assignment: ${request.routing_problem}`
                            : request.status === "pending"
                              ? `Pending ${({ line_manager: "Line Manager", hod: "HOD", hr_admin: "HR Admin" })[request.approval_stage] || "Reporting Manager"} approval${request.approver_name ? ` · ${request.approver_name}` : ""}`
                              : request.approval_reason || request.cancellation?.remarks || "Weekly Off request processed."}
                        </div>
                      </div>
                      <div className="weekly-off-request-card__actions d-flex flex-wrap gap-2">
                        <button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus(request.id)} disabled={statusLoading}>Status</button>
                        {canCancel && <button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => cancelSelection(request)}>{processingId === request.id ? "Processing..." : request.status === "approved" ? "Request cancellation" : "Cancel selection"}</button>}
                      </div>
                    </article>;
                  })}
              </div> : <div className="text-center text-muted py-4">No Weekly Off selections or requests yet.</div>}
            </div>
          </div>

          </>}
          {showApprovalQueue && (approvalOnly || isHrAdmin || pending.length > 0) && <div className="card border-0 shadow-sm">
            <div className="card-header bg-white d-flex flex-wrap justify-content-between align-items-center gap-2">
              <div><h4 className="h5 mb-0">Weekly Off Approvals</h4><small className="text-muted">Review Weekly Off requests and cancellation requests assigned to you.</small></div>
              <span className="badge text-bg-warning">{pending.length} awaiting review{filteredPending.length !== pending.length ? ` · ${filteredPending.length} shown` : ""}</span>
            </div>
            <div className="card-body">
              {pending.length > 0 && <div className="row g-2 align-items-end mb-3">
                <div className="col-12 col-md-5"><label className="form-label small mb-1" htmlFor="wo-queue-search">Employee</label><input id="wo-queue-search" className="form-control form-control-sm" placeholder="Name, employee ID or request number" value={queueSearch} onChange={(event) => setQueueSearch(event.target.value)} /></div>
                <div className="col-6 col-md-3"><label className="form-label small mb-1" htmlFor="wo-queue-month">Month</label><input id="wo-queue-month" type="month" className="form-control form-control-sm" value={queueMonth} onChange={(event) => setQueueMonth(event.target.value)} /></div>
                <div className="col-6 col-md-3"><label className="form-label small mb-1" htmlFor="wo-queue-kind">Type</label><select id="wo-queue-kind" className="form-select form-select-sm" value={queueKind} onChange={(event) => setQueueKind(event.target.value)}><option value="all">All</option><option value="requests">New requests</option><option value="cancellations">Cancellations</option></select></div>
                {(queueSearch || queueMonth || queueKind !== "all") && <div className="col-12 col-md-1"><button type="button" className="btn btn-light border btn-sm w-100" onClick={() => { setQueueSearch(""); setQueueMonth(""); setQueueKind("all"); }}>Reset</button></div>}
              </div>}
              <BulkActionBar module="weeklyOff" idPrefix="weekly-off" itemName="Weekly Off request" selection={selection} labelFor={labelFor} onDone={loadData} note="Cancellation requests are not included; decide those one at a time." />
              {pending.length && !filteredPending.length ? <div className="text-center text-muted py-4">No Weekly Off requests match these filters.</div> : pending.length ? <div className="weekly-off-scroll-list weekly-off-scroll-list--queue" aria-label="My Weekly Off approval queue">
                {filteredPending.map((request) => {
                    const cancellation = request.status === "approved" && request.cancellation?.status === "pending";
                    return <article className="weekly-off-request-card" key={request.id}>
                      <div className="weekly-off-request-card__details">
                        <div className="fw-semibold d-flex align-items-center gap-2">{bulkIds.includes(request.id) && <RowCheckbox selection={selection} id={request.id} label={`Select ${request.request_number}`} />}<span>{request.employee_name || "Employee"} <span className="text-muted fw-normal">({request.employee_id})</span></span></div>
                        <div className="small mt-1">{dateLabel(request.attendance_date)} · Current attendance: {request.original_status}</div>
                        {request.previous_weekly_off_date && <div className="small text-muted mt-1">Previous Weekly Off: {dateLabel(request.previous_weekly_off_date)}</div>}
                        <div className="small text-muted mt-2">{cancellation ? "Cancellation request from original approver" : request.approval_reason || `Pending ${request.approval_stage === "line_manager" ? "Line Manager" : request.approval_stage === "hr_admin" ? "HR Admin" : "Reporting Manager"} approval`} · {request.request_number}</div>
                      </div>
                      <div className="weekly-off-request-card__actions"><div className="d-flex flex-wrap gap-2">
                        <button type="button" className="btn btn-sm btn-outline-info" onClick={() => openApprovalStatus(request.id)} disabled={statusLoading}>Status</button>
                        <button className="btn btn-sm btn-success" disabled={processingId === request.id} onClick={() => decide(request, "approve", cancellation)}>{cancellation ? "Approve cancellation" : "Approve"}</button>
                        <button className="btn btn-sm btn-outline-danger" disabled={processingId === request.id} onClick={() => decide(request, "reject", cancellation)}>{cancellation ? "Reject cancellation" : "Reject"}</button>
                      </div></div>
                    </article>;
                  })}
              </div> : <div className="text-center text-muted py-4">No Weekly Off requests are waiting for review.</div>}
            </div>
          </div>}
        </>
      )}
      {approvalStatus && <div className="position-fixed top-0 start-0 w-100 h-100 d-flex align-items-center justify-content-center p-2 p-md-4" style={{ zIndex: 1090, background: "rgba(15, 23, 42, 0.65)" }} role="dialog" aria-modal="true" aria-label="Weekly Off approval status"><div className="bg-white rounded shadow-lg w-100" style={{ maxWidth: "700px", maxHeight: "90vh", overflowY: "auto" }}><div className="d-flex justify-content-between align-items-center border-bottom p-3"><h5 className="mb-0">Weekly Off Approval Status</h5><button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setApprovalStatus(null)}>Close</button></div><div className="p-3">{approvalStatus.loading || statusLoading ? <div className="text-center py-3">Loading...</div> : approvalStatus.error ? <div className="alert alert-danger mb-0">{approvalStatus.error}</div> : <><div className="rounded-3 border bg-light p-3 mb-3"><div className="d-flex flex-wrap justify-content-between gap-2 mb-2"><strong>Request details</strong><span className={statusClass(approvalStatus.status)}>{String(approvalStatus.status || "Unknown").replaceAll("_", " ")}</span></div><div className="row g-3 small"><div className="col-6 col-md-4"><div className="text-muted">Employee</div><strong>{approvalStatus.employee_name || "—"}</strong></div><div className="col-6 col-md-4"><div className="text-muted">Employee ID</div><strong>{approvalStatus.employee_id || "—"}</strong></div><div className="col-6 col-md-4"><div className="text-muted">Request number</div><strong>{approvalStatus.request_number || "—"}</strong></div><div className="col-6 col-md-4"><div className="text-muted">Weekly Off date</div><strong>{dateLabel(approvalStatus.attendance_date)}</strong></div><div className="col-6 col-md-4"><div className="text-muted">Previous attendance status</div><strong>{approvalStatus.original_status || "—"}</strong></div><div className="col-6 col-md-4"><div className="text-muted">Previous Weekly Off</div><strong>{dateLabel(approvalStatus.previous_weekly_off_date)}</strong></div><div className="col-6 col-md-4"><div className="text-muted">Approved on</div><strong>{approvalStatus.approved_at ? new Date(approvalStatus.approved_at).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short", timeZone: "Asia/Kolkata" }) + " IST" : "—"}</strong></div><div className="col-12"><div className="text-muted">Request reason</div><strong className="text-break">{approvalStatus.approval_reason || approvalStatus.reason || "—"}</strong></div></div></div><div className="mb-3"><strong>Approval progress</strong><div className="small text-muted">Currently awaiting: {approvalStatus.status === "approved" || approvalStatus.status === "rejected" ? "Completed" : String(approvalStatus.approval_stage || "Approval pending").replaceAll("_", " ")}</div></div><div className="list-group">{(approvalStatus.approval_chain || []).map((step, index) => { const action = (approvalStatus.approval_history || []).filter((entry) => entry.stage === step.stage && String(entry.approver_id || "") === String(step.approver_id || "")).slice(-1)[0]; const current = String(approvalStatus.current_approver_id || "") === String(step.approver_id || "") && approvalStatus.status === "pending"; return <div className="list-group-item" key={`${step.stage}-${step.approver_id}-${index}`}><div className="d-flex justify-content-between flex-wrap gap-2"><div><strong>{step.approver_name || step.stage}</strong><div className="small text-muted">{step.approver_employee_id ? `Employee ID: ${step.approver_employee_id} · ` : ""}{String(step.stage || "").replaceAll("_", " ")}</div></div><span className={`badge ${action?.action === "approved" || action?.action === "forwarded" ? "bg-success" : action?.action?.includes("reject") ? "bg-danger" : current ? "bg-primary" : "bg-secondary"}`}>{action?.action || (current ? "Currently Awaiting Approval" : "Pending")}</span></div>{action?.remarks && <div className="small mt-2">Response: {action.remarks}</div>}{action?.at && <div className="small text-muted">{new Date(action.at).toLocaleString("en-IN")}</div>}</div>; })}</div>{(approvalStatus.approval_history || []).map((entry, index) => <div className="small border-bottom py-2" key={`history-${index}`}><strong>{entry.approver_name || entry.stage}</strong> · {entry.action}{entry.remarks ? ` — ${entry.remarks}` : ""}</div>)}</>}</div></div></div>}
    </section>
  );
}

export default WeeklyOffSelection;
