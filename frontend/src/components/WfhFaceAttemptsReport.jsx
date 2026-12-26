import { useCallback, useEffect, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { formatIST } from "../services/attendanceHistoryFormat";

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
  liveness: "Head turn / liveness",
  face_match: "Face did not match",
  save: "Verified, but not saved",
  server: "Server error",
  client_error: "App error",
  verified: "Verified",
  unknown: "Unknown",
};
const PURPOSE_LABELS = { check_in: "Check-In", check_out: "Check-Out", register: "Registration", register_device: "Registration (another device)" };
const PLATFORM_LABELS = {
  "android-app": "Android app",
  "ios-app": "iOS app",
  "web-mobile": "Mobile browser",
  "web-desktop": "Laptop / desktop",
  unknown: "Unknown device",
};

const todayIso = () => {
  const now = new Date();
  return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
};
const daysAgoIso = (days) => {
  const now = new Date(Date.now() - days * 86400000);
  return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
};
const stageList = (stages) => Object.entries(stages || {})
  .sort((a, b) => b[1] - a[1])
  .map(([stage, count]) => `${STAGE_LABELS[stage] || stage} × ${count}`)
  .join(", ");
const distance = (value) => (Number.isFinite(value) ? value.toFixed(3) : "—");

function WfhFaceAttemptsReport({ session }) {
  const token = session?.token;
  const [dateFrom, setDateFrom] = useState(daysAgoIso(6));
  const [dateTo, setDateTo] = useState(todayIso());
  const [purpose, setPurpose] = useState("");
  const [report, setReport] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [detail, setDetail] = useState(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const request = useCallback(async (path) => {
    if (!token) throw new Error("Login session not found. Please login again.");
    const response = await fetch(`${API_BASE_URL}/api/attendance${path}`, {
      headers: { Authorization: `Bearer ${token}` },
      cache: "no-store",
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : "Unable to load verification attempts.");
    return data;
  }, [token]);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const query = new URLSearchParams({ date_from: dateFrom, date_to: dateTo });
      if (purpose) query.set("purpose", purpose);
      setReport(await request(`/wfh/admin/face-attempts?${query}`));
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setLoading(false);
    }
  }, [dateFrom, dateTo, purpose, request]);

  useEffect(() => { load(); }, [load]);

  const openDetail = async (row) => {
    setDetail({ employee: { name: row.name, employee_id: row.employee_id }, attempts: [] });
    setDetailLoading(true);
    try {
      const query = new URLSearchParams({ date_from: dateFrom, date_to: dateTo });
      setDetail(await request(`/wfh/admin/face-attempts/${encodeURIComponent(row.user_id)}?${query}`));
    } catch (requestError) {
      setDetail((current) => ({ ...current, error: requestError.message }));
    } finally {
      setDetailLoading(false);
    }
  };

  const summary = report?.summary;
  const employees = report?.employees || [];

  return (
    <section className="card border-0 shadow-sm mb-4">
      <div className="card-body">
        <div className="d-flex flex-wrap justify-content-between align-items-start gap-2 mb-3">
          <div>
            <h3 className="h5 mb-1">Face Verification Attempts</h3>
            <p className="text-muted small mb-0">
              How many tries each employee needed to check in or out, and which step failed. Only the step and match scores are kept, never images.
            </p>
          </div>
          <button className="btn btn-outline-secondary btn-sm" type="button" onClick={load} disabled={loading}>Refresh</button>
        </div>

        <div className="row g-3 mb-3 align-items-end">
          <div className="col-6 col-md-3 col-xl-2">
            <label className="form-label" htmlFor="wfh-attempts-from">From</label>
            <input id="wfh-attempts-from" type="date" className="form-control" value={dateFrom} max={dateTo} onChange={(e) => setDateFrom(e.target.value)} />
          </div>
          <div className="col-6 col-md-3 col-xl-2">
            <label className="form-label" htmlFor="wfh-attempts-to">To</label>
            <input id="wfh-attempts-to" type="date" className="form-control" value={dateTo} min={dateFrom} onChange={(e) => setDateTo(e.target.value)} />
          </div>
          <div className="col-6 col-md-3 col-xl-2">
            <label className="form-label" htmlFor="wfh-attempts-purpose">Action</label>
            <select id="wfh-attempts-purpose" className="form-select" value={purpose} onChange={(e) => setPurpose(e.target.value)}>
              <option value="">All actions</option>
              <option value="check_in">Check-In</option>
              <option value="check_out">Check-Out</option>
              <option value="register">Registration</option>
              <option value="register_device">Registration (another device)</option>
            </select>
          </div>
        </div>

        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}

        {summary && (
          <div className="row g-2 mb-3">
            {[
              ["Attempts", summary.attempts],
              ["Succeeded first try", summary.first_try_success_pct == null ? "—" : `${summary.first_try_success_pct}%`],
              ["Failed attempts", summary.failures],
              ["Days never verified", summary.unresolved],
            ].map(([label, value]) => (
              <div className="col-6 col-lg-3" key={label}>
                <div className="border rounded-3 p-2 h-100">
                  <div className="small text-muted">{label}</div>
                  <div className="fs-5 fw-semibold">{value}</div>
                </div>
              </div>
            ))}
            {summary.failures > 0 && (
              <div className="col-12 small text-muted">Failures by step: {stageList(summary.failed_stages)}</div>
            )}
            {Object.keys(summary.capture_modes || {}).length > 0 && (
              <div className="col-12 small text-muted">
                Camera attempts that succeeded:{" "}
                {Object.entries(summary.capture_modes).map(([mode, bucket]) => (
                  `${mode === "guided" ? "with live guide" : "timed capture (older app or guide unavailable)"} ${bucket.success_pct ?? "—"}% of ${bucket.attempts}`
                )).join(" · ")}
              </div>
            )}
          </div>
        )}

        {employees.length > 0 && (
          <p className="small text-muted mb-2">
            {employees.length} employee{employees.length === 1 ? "" : "s"}{employees.length > 4 ? ". Scroll inside the list to see everyone." : ""}
          </p>
        )}
        <div className="wfh-attempts-list is-scroll" role="region" aria-label="Face verification attempts by employee" tabIndex={0}>
          <table className="table table-sm table-hover align-middle mb-0">
            <thead>
              <tr>
                <th>Employee</th>
                <th className="text-end">Attempts</th>
                <th className="text-end">Failed</th>
                <th className="text-end">First try</th>
                <th className="text-end">Most tries in a day</th>
                <th className="text-end">Longest to succeed</th>
                <th>Failed steps</th>
                <th>Devices</th>
                <th><span className="visually-hidden">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {loading && !employees.length && (
                <tr><td colSpan="9" className="text-muted text-center py-3">Loading…</td></tr>
              )}
              {!loading && !employees.length && (
                <tr><td colSpan="9" className="text-muted text-center py-3">No verification attempts in this period.</td></tr>
              )}
              {employees.map((row) => (
                <tr key={row.user_id}>
                  <td className="is-title">
                    <div className="fw-semibold">{row.name || "—"}</div>
                    <div className="small text-muted">{row.employee_id}</div>
                  </td>
                  <td className="text-end" data-label="Attempts">{row.attempts}</td>
                  <td className="text-end" data-label="Failed">{row.failures ? <span className="text-danger fw-semibold">{row.failures}</span> : 0}</td>
                  <td className="text-end" data-label="First try">{row.first_try_success_pct == null ? "—" : `${row.first_try_success_pct}%`}</td>
                  <td className="text-end is-half" data-label="Most tries in a day">
                    <div>{row.max_attempts_in_session}</div>
                    {row.worst_session && (
                      <div className="small text-muted">
                        <span className="text-nowrap">{row.worst_session.attendance_date}</span> · <span className="text-nowrap">{PURPOSE_LABELS[row.worst_session.purpose] || row.worst_session.purpose}</span>
                        {!row.worst_session.succeeded && " · not verified"}
                      </div>
                    )}
                  </td>
                  <td className="text-end is-half" data-label="Longest to succeed">{row.max_minutes_to_success == null ? "—" : `${row.max_minutes_to_success} min`}</td>
                  <td className="small is-wide" data-label="Failed steps">{stageList(row.failed_stages) || "—"}</td>
                  <td className="small is-wide" data-label="Devices">{Object.keys(row.platforms || {}).map((key) => PLATFORM_LABELS[key] || key).join(", ")}</td>
                  <td className="text-end is-action"><button type="button" className="btn btn-outline-primary btn-sm" onClick={() => openDetail(row)} aria-label={`Details for ${row.name || "employee"}`}>Details</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      {detail && (
        <div
          className="modal d-block"
          role="dialog"
          aria-modal="true"
          aria-labelledby="wfh-attempts-detail-title"
          style={{ background: "rgba(0, 0, 0, 0.55)", zIndex: 1060 }}
          onClick={(event) => { if (event.target === event.currentTarget) setDetail(null); }}
        >
          <div className="modal-dialog modal-dialog-centered modal-dialog-scrollable modal-xl">
            <div className="modal-content">
              <div className="modal-header">
                <div>
                  <h2 className="modal-title h5 mb-1" id="wfh-attempts-detail-title">Verification Attempts</h2>
                  <div className="small text-muted">
                    {detail.employee?.name || "Employee"}{detail.employee?.employee_id ? ` · ${detail.employee.employee_id}` : ""}
                  </div>
                </div>
                <button type="button" className="btn-close" aria-label="Close" onClick={() => setDetail(null)} />
              </div>
              <div className="modal-body">
                {detailLoading ? (
                  <div className="text-muted py-4 text-center">Loading attempts…</div>
                ) : detail.error ? (
                  <div className="alert alert-danger mb-0" role="alert">{detail.error}</div>
                ) : (
                  <div className="wfh-attempts-list">
                    <table className="table table-sm align-middle mb-0">
                      <thead>
                        <tr>
                          <th>Started</th>
                          <th>Action</th>
                          <th>Device</th>
                          <th>Result</th>
                          <th>Message shown</th>
                          <th className="text-end" title="Must be at most the limit shown">Match (median)</th>
                          <th className="text-end" title="Worst sampled frame; must be at most the limit shown">Match (worst frame)</th>
                          <th className="text-end">Duration</th>
                        </tr>
                      </thead>
                      <tbody>
                        {!detail.attempts?.length && (
                          <tr><td colSpan="8" className="text-muted text-center py-3">No attempts in this period.</td></tr>
                        )}
                        {(detail.attempts || []).map((attempt) => {
                          const metrics = attempt.face_metrics || {};
                          return (
                            <tr key={attempt.attempt_id}>
                              <td className="small text-nowrap is-title">{attempt.started_at ? formatIST(attempt.started_at) : "—"}</td>
                              <td className="is-half" data-label="Action"><span className={attempt.purpose?.startsWith("check_") ? "text-nowrap" : undefined}>{PURPOSE_LABELS[attempt.purpose] || attempt.purpose}</span></td>
                              <td className="small is-half" data-label="Device">
                                <div>{PLATFORM_LABELS[attempt.client_platform || "unknown"]}</div>
                                {attempt.capture_mode && <div className="text-muted">{attempt.capture_mode === "guided" ? "Live guide" : "Timed capture"}</div>}
                              </td>
                              <td className="is-wide" data-label="Result">
                                {attempt.result === "success"
                                  ? <span className="badge text-bg-success">Verified</span>
                                  : <span className="badge text-bg-danger">{STAGE_LABELS[attempt.failed_stage] || attempt.failed_stage || "Failed"}</span>}
                              </td>
                              <td className="small is-wide" data-label="Message shown">{attempt.reason || "—"}</td>
                              <td className="text-end small" data-label="Match (median)">{distance(metrics.median_distance)}{Number.isFinite(metrics.median_limit) ? ` / ${metrics.median_limit}` : ""}</td>
                              <td className="text-end small" data-label="Match (worst frame)">{distance(metrics.worst_distance)}{Number.isFinite(metrics.worst_limit) ? ` / ${metrics.worst_limit}` : ""}</td>
                              <td className="text-end small" data-label="Duration">{Number.isFinite(attempt.client_elapsed_ms) ? `${Math.round(attempt.client_elapsed_ms / 1000)} s` : "—"}</td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>
              <div className="modal-footer">
                <button type="button" className="btn btn-secondary" onClick={() => setDetail(null)}>Close</button>
              </div>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}

export default WfhFaceAttemptsReport;
