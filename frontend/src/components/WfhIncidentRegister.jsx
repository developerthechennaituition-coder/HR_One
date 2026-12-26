import { useCallback, useEffect, useRef, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { isNativeApp } from "../services/pdfFiles.js";
import { saveFileInApp } from "../services/nativeFiles.js";
import { formatDuration } from "./WfhCompliancePanel.jsx";
import useLiveRefresh from "../services/useLiveRefresh.js";

const API = `${HRONE_API_BASE}/api/attendance/wfh/incidents`;
const PAGE_SIZE = 25;

const TYPE_ICONS = {
  geofence: "bi-geo-alt-fill text-danger",
  mock_location: "bi-shield-exclamation text-danger",
  location_disabled: "bi-geo text-warning",
  permission_revoked: "bi-slash-circle text-warning",
};

const CLOSED_REASONS = { gps_track_off: "GPS Track switched off",
  returned: "Returned / restored",
  at_checkout: "Ended at check-out",
  checkout: "Ended at check-out",
  logout: "Ended at logout",
};

function ist(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata", day: "2-digit", month: "short",
    hour: "2-digit", minute: "2-digit", hour12: true,
  }).format(date);
}

function errorText(body, fallback) {
  const detail = body?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail[0]?.msg) return String(detail[0].msg).replace(/^Value error, /, "");
  return fallback;
}

function ReviewBadge({ incident }) {
  if (incident.status === "active") return <span className="badge text-bg-warning"><i className="bi bi-hourglass-split me-1" />In progress</span>;
  if (incident.review_status === "justified") return <span className="badge text-bg-success">Justified</span>;
  if (incident.review_status === "unjustified") return <span className="badge text-bg-danger">Unjustified</span>;
  return <span className="badge text-bg-light border text-dark">Pending review</span>;
}

function IncidentDialog({ incidentId, token, onClose, onChanged }) {
  const [incident, setIncident] = useState(null);
  const [error, setError] = useState("");
  const [comment, setComment] = useState("");
  const [decision, setDecision] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  const request = useCallback(async (path = "", body) => {
    const response = await fetch(`${API}/${encodeURIComponent(incidentId)}${path}`, {
      method: body ? "POST" : "GET",
      headers: { Authorization: `Bearer ${token}`, Accept: "application/json", ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(errorText(data, "The request could not be completed."));
    return data;
  }, [incidentId, token]);

  useEffect(() => {
    request().then(setIncident).catch((err) => setError(err.message));
  }, [request]);

  useEffect(() => {
    const onKey = (event) => { if (event.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const submit = async (path, body, reset) => {
    setBusy(true); setError("");
    try {
      setIncident(await request(path, body));
      reset();
      onChanged();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="wfh-session-modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <section className="wfh-session-modal" role="dialog" aria-modal="true" aria-labelledby="wfh-incident-title">
        <header className="d-flex justify-content-between align-items-start gap-3">
          <div className="min-w-0">
            <h3 id="wfh-incident-title" className="h5 mb-1">{incident?.incident_label || "Incident"}</h3>
            {incident && <div className="small text-muted">{incident.employee_name}{incident.employee_id ? ` · ${incident.employee_id}` : ""} · {incident.attendance_date} · Session {incident.session_number || 1}</div>}
          </div>
          <button type="button" className="btn-close flex-shrink-0" aria-label="Close incident" onClick={onClose} />
        </header>
        <div className="wfh-session-modal-content">
          {error && <div className="alert alert-warning py-2">{error}</div>}
          {!incident && !error && <div className="text-center py-3"><span className="spinner-border spinner-border-sm me-2" />Loading incident…</div>}
          {incident && <>
            <div className="row g-2 small mb-3">
              <div className="col-6 col-md-3"><span className="text-muted d-block">Started</span><strong>{ist(incident.started_at)}</strong></div>
              <div className="col-6 col-md-3"><span className="text-muted d-block">Ended</span><strong>{incident.status === "active" ? "Still in progress" : ist(incident.ended_at)}</strong></div>
              <div className="col-6 col-md-3"><span className="text-muted d-block">Duration</span><strong>{incident.duration_seconds == null ? "—" : formatDuration(incident.duration_seconds)}</strong></div>
              <div className="col-6 col-md-3"><span className="text-muted d-block">Review</span><ReviewBadge incident={incident} /></div>
              {incident.incident_type === "geofence" && <div className="col-6 col-md-3"><span className="text-muted d-block">Distance / radius</span><strong>{incident.distance_m == null ? "—" : `${Math.round(incident.distance_m)} m`} / {incident.radius_m == null ? "—" : `${Math.round(incident.radius_m)} m`}</strong></div>}
              {incident.closed_reason && <div className="col-6 col-md-3"><span className="text-muted d-block">Closed by</span><strong>{CLOSED_REASONS[incident.closed_reason] || incident.closed_reason}</strong></div>}
              <div className="col-12 col-md-6"><span className="text-muted d-block">Alerted</span><strong>{incident.alerted?.length ? incident.alerted.join(", ") : "No alerts sent"}</strong></div>
            </div>
            {incident.review && <div className={`alert py-2 small ${incident.review_status === "justified" ? "alert-success" : "alert-danger"}`}>
              <strong>{incident.review_status === "justified" ? "Justified" : "Unjustified"}</strong> by {incident.review.reviewed_by_name} on {ist(incident.review.reviewed_at)}: {incident.review.note}
            </div>}

            <h4 className="h6">Comments</h4>
            <ul className="list-unstyled small mb-2">
              {incident.comments.map((item, index) => <li key={index} className={`border rounded p-2 mb-2 ${item.is_employee_explanation ? "border-primary bg-light" : ""}`}>
                <div className="text-muted">{item.author_name}{item.author_role ? ` · ${item.author_role}` : ""} · {ist(item.created_at)}</div>
                <div style={{ whiteSpace: "pre-wrap" }}>{item.text}</div>
              </li>)}
              {!incident.comments.length && <li className="text-muted">No comments yet.</li>}
            </ul>
            <form className="mb-3" onSubmit={(event) => { event.preventDefault(); if (comment.trim()) submit("/comments", { text: comment }, () => setComment("")); }}>
              <label className="form-label small fw-semibold" htmlFor="wfh-incident-comment">Add a comment</label>
              <textarea id="wfh-incident-comment" className="form-control form-control-sm mb-2" rows="2" maxLength={1000} value={comment} onChange={(event) => setComment(event.target.value)} placeholder="For example: employee called to say there was a power cut" />
              <button type="submit" className="btn btn-sm btn-outline-primary" disabled={busy || !comment.trim()}>Add comment</button>
            </form>

            {incident.can_review && <form className="border-top pt-3" onSubmit={(event) => { event.preventDefault(); submit("/review", { decision, note }, () => { setDecision(""); setNote(""); }); }}>
              <h4 className="h6">{incident.review ? "Change HR decision" : "HR decision"}</h4>
              <div className="d-flex gap-3 mb-2">
                {[["justified", "Justified"], ["unjustified", "Unjustified"]].map(([value, label]) => (
                  <div className="form-check" key={value}>
                    <input className="form-check-input" type="radio" name="wfh-incident-decision" id={`wfh-decision-${value}`} value={value} checked={decision === value} onChange={() => setDecision(value)} />
                    <label className="form-check-label" htmlFor={`wfh-decision-${value}`}>{label}</label>
                  </div>
                ))}
              </div>
              <label className="form-label small fw-semibold" htmlFor="wfh-incident-note">Reason (required)</label>
              <textarea id="wfh-incident-note" className="form-control form-control-sm mb-2" rows="2" maxLength={1000} value={note} onChange={(event) => setNote(event.target.value)} />
              <button type="submit" className="btn btn-sm btn-primary" disabled={busy || !decision || note.trim().length < 3}>Save decision</button>
              <p className="small text-muted mt-2 mb-0">The decision is recorded only. It does not change attendance.</p>
            </form>}
            {!incident.can_review && incident.status === "active" && <p className="small text-muted border-top pt-3 mb-0">HR Admin can review this incident once it closes.</p>}

            {incident.review_history?.length > 1 && <details className="small mt-3">
              <summary>Earlier decisions</summary>
              <ul className="mb-0 mt-2">{incident.review_history.slice(0, -1).map((item, index) => <li key={index}>{item.decision} by {item.reviewed_by_name} on {ist(item.reviewed_at)}: {item.note}</li>)}</ul>
            </details>}
          </>}
        </div>
        <footer className="d-flex justify-content-end mt-3"><button type="button" className="btn btn-primary" onClick={onClose}>Close</button></footer>
      </section>
    </div>
  );
}

export default function WfhIncidentRegister({ token, employees }) {
  const [filters, setFilters] = useState({ date_from: "", date_to: "", incident_type: "", review_status: "", employee_id: "" });
  const [page, setPage] = useState(1);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [openId, setOpenId] = useState(null);
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState("");

  // Same filters as the table; the server limits an export to 31 days.
  const exportReport = async () => {
    setExporting(true); setExportError("");
    const params = new URLSearchParams();
    Object.entries(filters).forEach(([key, value]) => { if (value) params.set(key, value); });
    try {
      const response = await fetch(`${HRONE_API_BASE}/api/attendance/wfh/reports/export.xlsx?${params}`, {
        headers: { Authorization: `Bearer ${token}` }, cache: "no-store",
      });
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(errorText(body, "The report could not be generated."));
      }
      const blob = await response.blob();
      const disposition = response.headers.get("Content-Disposition") || "";
      const filename = disposition.match(/filename="?([^";]+)"?/i)?.[1] || "WFH_GPS_Report.xlsx";
      if (isNativeApp()) {
        await saveFileInApp(blob, filename);
        return;
      }
      const url = window.URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
    } catch (err) {
      setExportError(err.message);
    } finally {
      setExporting(false);
    }
  };

  const registerLoadRef = useRef(0);
  const load = useCallback(async ({ silent = false } = {}) => {
    const requestId = ++registerLoadRef.current;
    if (!silent) setLoading(true);
    const params = new URLSearchParams({ page: String(page), page_size: String(PAGE_SIZE) });
    Object.entries(filters).forEach(([key, value]) => { if (value) params.set(key, value); });
    try {
      const response = await fetch(`${API}?${params}`, { headers: { Authorization: `Bearer ${token}`, Accept: "application/json" }, cache: "no-store" });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(errorText(body, "Unable to load the incident register."));
      if (requestId !== registerLoadRef.current) return;
      setData(body);
      setError("");
    } catch (err) {
      if (!silent && requestId === registerLoadRef.current) setError(err.message);
    } finally {
      if (requestId === registerLoadRef.current) setLoading(false);
    }
  }, [filters, page, token]);

  useEffect(() => { load(); }, [load]);
  // Incidents are raised by the server's GPS monitor, so also poll gently.
  useLiveRefresh(() => load({ silent: true }), { enabled: Boolean(token), intervalMs: 60000 });

  const setFilter = (key, value) => { setFilters((current) => ({ ...current, [key]: value })); setPage(1); };
  const totalPages = data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : 1;
  const counts = data?.counts;

  return (
    <section className="card border-0 shadow-sm">
      <div className="card-body">
        <h3 className="h6 mb-1">Incident register</h3>
        <p className="small text-muted mb-3">
          Times an employee left the approved area, used a fake GPS location, or switched off Location or its permission during a WFH session.
          {data?.can_review ? " As HR Admin you can mark closed incidents justified or unjustified." : " Managers can add comments; HR Admin records the decision."}
          {" "}Nothing here changes attendance automatically.
        </p>
        <div className="row g-2 align-items-end mb-3">
          <div className="col-6 col-md-4 col-xl-2"><label className="form-label small fw-semibold" htmlFor="wfh-inc-from">From</label><input id="wfh-inc-from" type="date" className="form-control form-control-sm" value={filters.date_from || data?.date_from || ""} onChange={(event) => setFilter("date_from", event.target.value)} /></div>
          <div className="col-6 col-md-4 col-xl-2"><label className="form-label small fw-semibold" htmlFor="wfh-inc-to">To</label><input id="wfh-inc-to" type="date" className="form-control form-control-sm" value={filters.date_to || data?.date_to || ""} onChange={(event) => setFilter("date_to", event.target.value)} /></div>
          <div className="col-12 col-md-4 col-xl-2"><label className="form-label small fw-semibold" htmlFor="wfh-inc-type">Type</label><select id="wfh-inc-type" className="form-select form-select-sm" value={filters.incident_type} onChange={(event) => setFilter("incident_type", event.target.value)}><option value="">All types</option>{(data?.types || []).map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}</select></div>
          <div className="col-12 col-md-6 col-xl-3"><label className="form-label small fw-semibold" htmlFor="wfh-inc-review">Review status</label><select id="wfh-inc-review" className="form-select form-select-sm" value={filters.review_status} onChange={(event) => setFilter("review_status", event.target.value)}><option value="">All</option><option value="active">In progress</option><option value="pending">Pending review</option><option value="justified">Justified</option><option value="unjustified">Unjustified</option></select></div>
          <div className="col-12 col-md-6 col-xl-3"><label className="form-label small fw-semibold" htmlFor="wfh-inc-employee">Employee</label><select id="wfh-inc-employee" className="form-select form-select-sm" value={filters.employee_id} onChange={(event) => setFilter("employee_id", event.target.value)}><option value="">All employees</option>{[...employees].sort((a, b) => String(a.employee_name || "").localeCompare(String(b.employee_name || ""))).map((item) => <option key={item.user_id} value={String(item.user_id)}>{item.employee_name || "Employee"}{item.employee_id ? ` · ${item.employee_id}` : ""}</option>)}</select></div>
        </div>
        <div className="d-flex flex-wrap align-items-center gap-2 mb-2">
          <button type="button" className="btn btn-sm btn-outline-success" onClick={exportReport} disabled={exporting}>
            {exporting ? <span className="spinner-border spinner-border-sm me-1" aria-hidden="true" /> : <i className="bi bi-file-earmark-excel me-1" aria-hidden="true" />}
            Export to Excel
          </button>
          <span className="small text-muted">Summary, incidents and daily compliance for the dates above (up to 31 days). Exact coordinates are not included.</span>
        </div>
        {exportError && <div className="alert alert-warning py-2">{exportError}</div>}
        {counts && <div className="d-flex flex-wrap gap-2 mb-3 small">
          <span className="badge rounded-pill text-bg-light border text-dark">{counts.total} total</span>
          <span className="badge rounded-pill text-bg-warning">{counts.active} in progress</span>
          <span className="badge rounded-pill text-bg-light border text-dark">{counts.pending_review} pending review</span>
          <span className="badge rounded-pill text-bg-success">{counts.justified} justified</span>
          <span className="badge rounded-pill text-bg-danger">{counts.unjustified} unjustified</span>
        </div>}
        {error && <div className="alert alert-warning py-2">{error}</div>}
        <div className="table-responsive">
          <table className="table table-sm table-hover align-middle mb-0">
            <thead><tr><th>Employee</th><th>Type</th><th>Date</th><th>Started</th><th>Duration</th><th>Alerted</th><th>Review</th><th /></tr></thead>
            <tbody>
              {loading && !data && <tr><td colSpan="8" className="text-center text-muted py-4"><span className="spinner-border spinner-border-sm me-2" />Loading incidents…</td></tr>}
              {(data?.items || []).map((item) => <tr key={item.incident_id}>
                <td><div className="fw-semibold">{item.employee_name}</div><div className="small text-muted">{item.employee_id}{item.department ? ` · ${item.department}` : ""}</div></td>
                <td className="text-nowrap"><i className={`bi ${TYPE_ICONS[item.incident_type] || "bi-exclamation-circle"} me-1`} aria-hidden="true" />{item.incident_label}</td>
                <td className="text-nowrap">{item.attendance_date}<div className="small text-muted">Session {item.session_number || 1}</div></td>
                <td className="text-nowrap">{ist(item.started_at)}</td>
                <td className="text-nowrap">{item.duration_seconds == null ? "—" : formatDuration(item.duration_seconds)}</td>
                <td className="small">{item.alerted?.length ? item.alerted.join(", ") : "—"}</td>
                <td><ReviewBadge incident={item} />{item.comment_count > 0 && <div className="small text-muted mt-1"><i className="bi bi-chat-left-text me-1" />{item.comment_count}</div>}</td>
                <td><button type="button" className="btn btn-sm btn-outline-primary" onClick={() => setOpenId(item.incident_id)}>Open</button></td>
              </tr>)}
              {data && !data.items.length && <tr><td colSpan="8" className="text-center text-muted py-4">No incidents match these filters.</td></tr>}
            </tbody>
          </table>
        </div>
        {totalPages > 1 && <nav className="d-flex justify-content-center align-items-center gap-2 mt-3" aria-label="Incident pages">
          <button type="button" className="btn btn-sm btn-outline-secondary" disabled={page <= 1} onClick={() => setPage((value) => value - 1)}>Previous</button>
          <span className="small text-muted">Page {page} of {totalPages}</span>
          <button type="button" className="btn btn-sm btn-outline-secondary" disabled={page >= totalPages} onClick={() => setPage((value) => value + 1)}>Next</button>
        </nav>}
      </div>
      {openId && <IncidentDialog incidentId={openId} token={token} onClose={() => setOpenId(null)} onChanged={load} />}
    </section>
  );
}
