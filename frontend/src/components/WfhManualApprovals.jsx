import { useCallback, useEffect, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { formatIST } from "../services/attendanceHistoryFormat";
import { SERVER_DATA_CHANGED_EVENT } from "../services/useLiveRefresh.js";

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || HRONE_API_BASE).replace(/\/+$/, "");

const STAGE_LABELS = {
  eligibility: "Not allowed now",
  gps: "GPS on device",
  location: "Location check",
  camera: "Camera",
  capture: "Camera capture",
  network: "Connection",
  timeout: "Server timeout",
  challenge_expired: "Session expired",
  face_not_detected: "Face not detected",
  multiple_faces: "More than one face",
  liveness: "Head turn",
  face_match: "Face did not match",
  save: "Verified, but not saved",
  server: "Server error",
  client_error: "App error",
};

const token = () => {
  try {
    return JSON.parse(sessionStorage.getItem("hrms_session") || "null")?.token || "";
  } catch {
    return "";
  }
};

async function request(path, options = {}) {
  const response = await fetch(`${API_BASE_URL}/api/attendance/wfh/manual${path}`, {
    cache: "no-store",
    ...options,
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token()}`, ...(options.headers || {}) },
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : "Unable to complete the request.");
  return data;
}

const formatDate = (iso) => {
  if (!iso) return "—";
  const [year, month, day] = String(iso).split("-").map(Number);
  return new Date(year, month - 1, day).toLocaleDateString("en-IN", { weekday: "short", day: "2-digit", month: "short", year: "numeric" });
};

function Photo({ requestId }) {
  const [state, setState] = useState({ loading: true });
  useEffect(() => {
    let active = true;
    request(`/${encodeURIComponent(requestId)}/photo`)
      .then((data) => { if (active) setState({ url: data.photograph_data_url }); })
      .catch((error) => { if (active) setState({ error: error.message }); });
    return () => { active = false; };
  }, [requestId]);
  if (state.loading) return <div className="text-muted small">Loading photo…</div>;
  if (state.error) return <div className="text-muted small">{state.error}</div>;
  return <img src={state.url} alt="Taken during the employee's last face verification attempt" className="img-fluid rounded border" style={{ maxHeight: 220, objectFit: "contain" }} />;
}

/**
 * Manual WFH check-ins / check-outs waiting for the current user's decision.
 * Shown in the Leave Approval Queue; renders nothing when none are waiting.
 */
export default function WfhManualApprovals() {
  const [items, setItems] = useState([]);
  const [error, setError] = useState("");
  const [open, setOpen] = useState(null);
  const [remarks, setRemarks] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");

  const load = useCallback(async () => {
    try {
      const data = await request("/approvals");
      setItems(data.requests || []);
      setError("");
    } catch (loadError) {
      setError(loadError.message);
    }
  }, []);

  useEffect(() => {
    load();
    window.addEventListener(SERVER_DATA_CHANGED_EVENT, load);
    return () => window.removeEventListener(SERVER_DATA_CHANGED_EVENT, load);
  }, [load]);

  const decide = async (action) => {
    if (!open) return;
    if (action === "reject" && !remarks.trim()) {
      setError("Please give a reason for rejecting this request.");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const result = await request(`/${encodeURIComponent(open.id)}/decision`, {
        method: "POST",
        body: JSON.stringify({ action, remarks: remarks.trim() || null }),
      });
      setNotice(
        result.status === "approved" ? `Approved ${open.employee_name}'s manual ${open.purpose_label}.`
          : result.status === "rejected" ? `Rejected ${open.employee_name}'s manual ${open.purpose_label}. The session has been removed from their attendance.`
            : `Sent ${open.employee_name}'s manual ${open.purpose_label} to the ${result.approval_level || "next approver"}.`,
      );
      setOpen(null);
      setRemarks("");
      await load();
    } catch (decisionError) {
      setError(decisionError.message);
    } finally {
      setBusy(false);
    }
  };

  if (!items.length && !notice && !error) return null;

  return (
    <div className="card border-0 shadow-sm mb-4">
      <div className="card-header bg-white d-flex justify-content-between align-items-center">
        <div>
          <h5 className="mb-0">Manual WFH Attendance</h5>
          <div className="small text-muted">
            Employees who could not pass face verification after 3 tries were checked in or out manually. Approve to confirm the session; reject to remove it (the day becomes Absent if it was the only session).
          </div>
        </div>
        <button type="button" className="btn btn-sm btn-outline-secondary" onClick={load}>Refresh</button>
      </div>
      <div className="card-body">
        {error && <div className="alert alert-danger py-2">{error}</div>}
        {notice && <div className="alert alert-success py-2">{notice}</div>}
        {!items.length ? <div className="text-muted">No manual WFH attendance is waiting for your decision.</div> : (
          <div className="table-responsive">
            <table className="table table-hover align-middle mb-0">
              <thead className="table-light">
                <tr><th>Employee</th><th>Action</th><th>Date</th><th>Recorded time</th><th>Location</th><th>Failed tries</th><th>Stage</th><th /></tr>
              </thead>
              <tbody>
                {items.map((item) => (
                  <tr key={item.id}>
                    <td>{item.employee_name}<div className="small text-muted">{item.employee_id}</div>
                      <div className="small text-muted">Manual requests this month: {item.month_usage?.used ?? "—"} of {item.month_usage?.limit ?? 3}</div></td>
                    <td><span className="badge text-bg-warning">Manual {item.purpose_label}</span>{item.finish_day ? <div className="small text-muted">Finished the day</div> : null}</td>
                    <td>{formatDate(item.attendance_date)}</td>
                    <td>{item.event_time}</td>
                    <td className="small">{item.location ? `${item.location.distance_meters} m from ${item.location.location_name || "approved place"} (limit ${item.location.allowed_radius} m)` : "—"}</td>
                    <td>{item.failed_attempts?.length || 0}</td>
                    <td className="small">{item.approval_level}</td>
                    <td className="text-end"><button type="button" className="btn btn-sm btn-primary" onClick={() => { setOpen(item); setRemarks(""); setError(""); setNotice(""); }}>Review</button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {open && (
        <div className="modal d-block" role="dialog" aria-modal="true" aria-labelledby="wfh-manual-review-title" style={{ background: "rgba(0,0,0,.55)", zIndex: 1060 }}
          onClick={(event) => { if (event.target === event.currentTarget && !busy) setOpen(null); }}>
          <div className="modal-dialog modal-dialog-centered modal-dialog-scrollable modal-lg">
            <div className="modal-content">
              <div className="modal-header">
                <div>
                  <h2 className="modal-title h5 mb-1" id="wfh-manual-review-title">Manual WFH {open.purpose_label}</h2>
                  <div className="small text-muted">{open.employee_name} · {open.employee_id} · {formatDate(open.attendance_date)} at {open.event_time}</div>
                </div>
                <button type="button" className="btn-close" aria-label="Close" onClick={() => setOpen(null)} disabled={busy} />
              </div>
              <div className="modal-body">
                <div className="row g-3">
                  <div className="col-md-5 text-center">
                    {open.has_photo ? <Photo requestId={open.id} /> : <div className="border rounded bg-light text-muted p-4 small">No photo: the camera did not capture one.</div>}
                    <div className="small text-muted mt-2">Photo from the employee&apos;s last face verification attempt.</div>
                  </div>
                  <div className="col-md-7">
                    <dl className="row mb-0 small">
                      <dt className="col-5">Employee&apos;s reason</dt><dd className="col-7 text-break">{open.reason}</dd>
                      <dt className="col-5">Recorded time</dt><dd className="col-7">{open.event_time} (start of the first failed attempt)</dd>
                      <dt className="col-5">Location</dt><dd className="col-7">{open.location ? `Inside the approved area: ${open.location.distance_meters} m from ${open.location.location_name || "the approved place"} (GPS accuracy ±${Math.round(open.location.accuracy_meters || 0)} m)` : "—"}</dd>
                      <dt className="col-5">This month</dt><dd className="col-7">{open.month_usage?.used ?? "—"} of {open.month_usage?.limit ?? 3} manual requests used</dd>
                      <dt className="col-5">Submitted</dt><dd className="col-7">{open.created_at ? formatIST(open.created_at) : "—"}</dd>
                    </dl>
                  </div>
                </div>
                <h3 className="h6 mt-4">Failed face verification attempts</h3>
                <ul className="small mb-3">
                  {(open.failed_attempts || []).map((attempt, index) => (
                    <li key={`${attempt.started_at}-${index}`}>
                      {attempt.started_at ? formatIST(attempt.started_at) : "—"}: {STAGE_LABELS[attempt.failed_stage] || attempt.failed_stage || "Failed"}
                      {attempt.reason ? <span className="text-muted"> — {attempt.reason}</span> : null}
                    </li>
                  ))}
                </ul>
                <label className="form-label" htmlFor="wfh-manual-remarks">Remarks {open && <span className="text-muted small">(required to reject)</span>}</label>
                <textarea id="wfh-manual-remarks" className="form-control" rows="2" maxLength={500} value={remarks} onChange={(event) => setRemarks(event.target.value)} />
                <div className="small text-muted mt-2">Rejecting removes this working session from the employee&apos;s attendance. If it is their only session today, the day is marked Absent. The employee and HR Admin are notified.</div>
                {error && <div className="alert alert-danger py-2 mt-3 mb-0">{error}</div>}
              </div>
              <div className="modal-footer">
                <button type="button" className="btn btn-outline-danger" disabled={busy} onClick={() => decide("reject")}>Reject</button>
                <button type="button" className="btn btn-success" disabled={busy} onClick={() => decide("approve")}>{busy ? "Saving…" : "Approve"}</button>
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
