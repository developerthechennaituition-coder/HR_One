import { useCallback, useEffect, useRef, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { formatDuration } from "./WfhCompliancePanel.jsx";
import useLiveRefresh from "../services/useLiveRefresh.js";

const API = `${HRONE_API_BASE}/api/attendance/wfh/incidents/mine`;
const PAGE_SIZE = 10;

function ist(value) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Kolkata", day: "2-digit", month: "short",
    hour: "2-digit", minute: "2-digit", hour12: true,
  }).format(date);
}

function StatusBadge({ incident }) {
  if (incident.status === "active") return <span className="badge text-bg-warning">In progress</span>;
  if (incident.review_status === "justified") return <span className="badge text-bg-success">Justified by HR</span>;
  if (incident.review_status === "unjustified") return <span className="badge text-bg-danger">Unjustified by HR</span>;
  return <span className="badge text-bg-light border text-dark">Awaiting HR review</span>;
}

function IncidentItem({ incident, token, onUpdated }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const submit = async (event) => {
    event.preventDefault();
    setBusy(true); setError("");
    try {
      const response = await fetch(`${API}/${encodeURIComponent(incident.incident_id)}/explanation`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({ text }),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof body?.detail === "string" ? body.detail : "Your explanation could not be saved.");
      setText("");
      onUpdated(body);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <li className="border rounded p-2 mb-2">
      <div className="d-flex flex-wrap justify-content-between align-items-start gap-2">
        <div>
          <div className="fw-semibold">{incident.incident_label}</div>
          <div className="small text-muted">
            {incident.attendance_date} · Session {incident.session_number || 1} · started {ist(incident.started_at)}
            {incident.duration_seconds != null && ` · ${incident.status === "active" ? "so far " : ""}${formatDuration(incident.duration_seconds)}`}
          </div>
        </div>
        <div className="d-flex align-items-center gap-2">
          <StatusBadge incident={incident} />
          <button type="button" className="btn btn-sm btn-link p-0" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
            {open ? "Hide" : incident.can_explain ? "Details / explain" : "Details"}
          </button>
        </div>
      </div>
      {open && <div className="small mt-2">
        {incident.incident_type === "geofence" && incident.distance_m != null && (
          <p className="mb-2">Your phone was about {Math.round(incident.distance_m)} m from your approved location (allowed radius {Math.round(incident.radius_m || 0)} m).</p>
        )}
        {incident.review && <div className={`alert py-2 mb-2 ${incident.review_status === "justified" ? "alert-success" : "alert-danger"}`}>
          HR decision on {ist(incident.review.reviewed_at)}: <strong>{incident.review_status === "justified" ? "Justified" : "Unjustified"}</strong>. {incident.review.note}
        </div>}
        {incident.explanations.length > 0 && <>
          <div className="text-muted mb-1">Your explanation{incident.explanations.length > 1 ? "s" : ""}</div>
          <ul className="list-unstyled mb-2">
            {incident.explanations.map((item, index) => <li key={index} className="bg-light rounded p-2 mb-1">
              <div style={{ whiteSpace: "pre-wrap" }}>{item.text}</div>
              <div className="text-muted">{ist(item.created_at)}</div>
            </li>)}
          </ul>
        </>}
        {incident.can_explain && incident.explanations.length < 5 && <form onSubmit={submit}>
          <label className="form-label fw-semibold" htmlFor={`explain-${incident.incident_id}`}>Explain what happened</label>
          <textarea id={`explain-${incident.incident_id}`} className="form-control form-control-sm mb-2" rows="2" maxLength={1000}
            value={text} onChange={(event) => setText(event.target.value)}
            placeholder="For example: there was a power cut, so I worked from a neighbour's house for 20 minutes" />
          {error && <div className="text-danger mb-2">{error}</div>}
          <button type="submit" className="btn btn-sm btn-outline-primary" disabled={busy || !text.trim()}>Send to HR</button>
          <span className="text-muted ms-2">Your manager and HR Admin will see this before HR decides.</span>
        </form>}
      </div>}
    </li>
  );
}

// The signed-in employee's own location incidents and HR decisions.
export default function MyWfhIncidents({ token, showWhenEmpty = false }) {
  const [data, setData] = useState(null);
  const [page, setPage] = useState(1);
  const [error, setError] = useState("");

  const loadRef = useRef(0);
  const load = useCallback(async () => {
    if (!token) return;
    const requestId = ++loadRef.current;
    try {
      const response = await fetch(`${API}?page=${page}&page_size=${PAGE_SIZE}`, {
        headers: { Authorization: `Bearer ${token}`, Accept: "application/json" }, cache: "no-store",
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(typeof body?.detail === "string" ? body.detail : "Unable to load your location incidents.");
      if (requestId !== loadRef.current) return;
      setData(body);
      setError("");
    } catch (err) {
      setError(err.message);
    }
  }, [page, token]);

  useEffect(() => { load(); }, [load]);
  // Incidents are raised by the server's GPS monitor, so also poll gently.
  useLiveRefresh(load, { enabled: Boolean(token), intervalMs: 60000 });

  if (!data && !error) return null;
  if (data && !data.total && !showWhenEmpty) return null;
  const totalPages = data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : 1;
  const replace = (updated) => setData((current) => ({
    ...current,
    items: current.items.map((item) => item.incident_id === updated.incident_id ? updated : item),
  }));

  return (
    <section className="card border-0 shadow-sm mb-3" aria-labelledby="my-wfh-incidents-title">
      <div className="card-body">
        <h2 className="h6 mb-1" id="my-wfh-incidents-title">My location incidents</h2>
        <p className="small text-muted mb-3">
          Times in the last 90 days when your phone was outside your approved WFH area, reported a fake location, or had Location or its permission switched off during a session.
          You can explain each one before HR Admin reviews it. Incidents do not change your attendance.
        </p>
        {error && <div className="alert alert-warning py-2">{error}</div>}
        {data && !data.total && <p className="small text-muted mb-0">No incidents. Keep your phone's Location on during WFH sessions.</p>}
        {data && data.total > 0 && <ul className="list-unstyled mb-0">
          {data.items.map((incident) => <IncidentItem key={incident.incident_id} incident={incident} token={token} onUpdated={replace} />)}
        </ul>}
        {totalPages > 1 && <nav className="d-flex justify-content-center align-items-center gap-2 mt-2" aria-label="My incident pages">
          <button type="button" className="btn btn-sm btn-outline-secondary" disabled={page <= 1} onClick={() => setPage((value) => value - 1)}>Previous</button>
          <span className="small text-muted">Page {page} of {totalPages}</span>
          <button type="button" className="btn btn-sm btn-outline-secondary" disabled={page >= totalPages} onClick={() => setPage((value) => value + 1)}>Next</button>
        </nav>}
      </div>
    </section>
  );
}
