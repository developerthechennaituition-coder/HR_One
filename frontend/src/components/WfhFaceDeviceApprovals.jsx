import { useCallback, useEffect, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { formatIST } from "../services/attendanceHistoryFormat";

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || HRONE_API_BASE).replace(/\/+$/, "");

export const SIMILARITY = {
  likely_same: { label: "Likely the same person", badge: "text-bg-success" },
  uncertain: { label: "Uncertain — compare the photos carefully", badge: "text-bg-warning" },
  likely_different: { label: "Likely a different person", badge: "text-bg-danger" },
  unknown: { label: "Not available", badge: "text-bg-secondary" },
};

const STATUS_BADGES = { pending: "text-bg-warning", active: "text-bg-success", rejected: "text-bg-secondary" };
const STATUS_LABELS = { pending: "Waiting for approval", active: "Approved", rejected: "Rejected" };

export function FaceDeviceStatus({ item }) {
  return <span className={`badge ${STATUS_BADGES[item.status] || "text-bg-secondary"}`}>{STATUS_LABELS[item.status] || item.status}</span>;
}

/**
 * Face registrations for an employee's second kind of device (phone or
 * laptop), waiting for HR Admin. Renders nothing when none are waiting.
 */
export default function WfhFaceDeviceApprovals({ session }) {
  const token = session?.token;
  const [items, setItems] = useState([]);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [remarks, setRemarks] = useState({});
  const [busyId, setBusyId] = useState("");

  const request = useCallback(async (path, options = {}) => {
    const response = await fetch(`${API_BASE_URL}/api/attendance/wfh/face-devices${path}`, {
      cache: "no-store",
      ...options,
      headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}`, ...(options.headers || {}) },
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(typeof data?.detail === "string" ? data.detail : "Unable to complete the request.");
    return data;
  }, [token]);

  const load = useCallback(async () => {
    try {
      setItems((await request("/pending")).requests || []);
      setError("");
    } catch (loadError) {
      setError(loadError.message);
    }
  }, [request]);

  useEffect(() => { load(); }, [load]);

  const decide = async (item, action) => {
    const text = (remarks[item.id] || "").trim();
    if (action === "reject" && !text) {
      setError("Please give a reason for rejecting this face registration.");
      return;
    }
    setBusyId(item.id);
    setError("");
    try {
      await request(`/${encodeURIComponent(item.id)}/decision`, { method: "POST", body: JSON.stringify({ action, remarks: text || null }) });
      setNotice(`${action === "approve" ? "Approved" : "Rejected"} ${item.employee_name}'s face registration for their ${item.device_label}.`);
      await load();
    } catch (decisionError) {
      setError(decisionError.message);
    } finally {
      setBusyId("");
    }
  };

  if (!items.length && !notice && !error) return null;

  return (
    <section className="card border-0 shadow-sm mb-4">
      <div className="card-body">
        <div className="d-flex flex-wrap justify-content-between align-items-start gap-2 mb-3">
          <div>
            <h3 className="h5 mb-1">Face Registrations for Another Device</h3>
            <p className="text-muted small mb-0">
              Employees whose face check fails on their other kind of device (phone or laptop) can register their face there too.
              Approve only if the new photo shows the same person as the first registration.
            </p>
          </div>
          <button className="btn btn-outline-secondary btn-sm" type="button" onClick={load}>Refresh</button>
        </div>
        {error && <div className="alert alert-danger py-2">{error}</div>}
        {notice && <div className="alert alert-success py-2">{notice}</div>}
        {!items.length && <div className="text-muted small">No face registrations are waiting for approval.</div>}
        {items.map((item) => {
          const similarity = SIMILARITY[item.similarity] || SIMILARITY.unknown;
          return (
            <div key={item.id} className="border rounded-3 p-3 mb-3">
              <div className="d-flex flex-wrap justify-content-between gap-2 mb-2">
                <div>
                  <div className="fw-semibold">{item.employee_name || "Employee"} <span className="text-muted small">{item.employee_id}</span></div>
                  <div className="small text-muted">New registration on a {item.device_label} · {item.created_at ? formatIST(item.created_at) : ""}</div>
                </div>
                <div className="text-end">
                  <span className={`badge ${similarity.badge}`}>{similarity.label}</span>
                  {Number.isFinite(item.distance_to_primary) && (
                    <div className="small text-muted mt-1" title="Distance between the two face templates: under 0.48 is very likely the same person, over 0.60 likely not.">
                      Template distance {item.distance_to_primary.toFixed(2)}
                    </div>
                  )}
                </div>
              </div>
              <div className="row g-3">
                {[["First registration", item.primary_photograph_data_url], [`New: ${item.device_label}`, item.photograph_data_url]].map(([label, url]) => (
                  <div className="col-6 text-center" key={label}>
                    <div className="small fw-semibold mb-1">{label}</div>
                    {url
                      ? <img src={url} alt={`${label} photo of ${item.employee_name || "the employee"}`} className="img-fluid rounded border" style={{ maxHeight: 220, objectFit: "contain" }} />
                      : <div className="border rounded bg-light text-muted small p-4">No photo stored</div>}
                  </div>
                ))}
              </div>
              <div className="row g-2 align-items-end mt-2">
                <div className="col-12 col-md">
                  <label className="form-label small mb-1" htmlFor={`face-device-remarks-${item.id}`}>Remarks (required to reject)</label>
                  <input id={`face-device-remarks-${item.id}`} className="form-control form-control-sm" maxLength={500}
                    value={remarks[item.id] || ""} onChange={(event) => setRemarks((current) => ({ ...current, [item.id]: event.target.value }))} />
                </div>
                <div className="col-12 col-md-auto d-flex gap-2">
                  <button type="button" className="btn btn-sm btn-outline-danger" disabled={busyId === item.id} onClick={() => decide(item, "reject")}>Reject</button>
                  <button type="button" className="btn btn-sm btn-success" disabled={busyId === item.id} onClick={() => decide(item, "approve")}>Approve</button>
                </div>
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}
