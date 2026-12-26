import { useEffect, useMemo, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";

export function formatDuration(seconds) {
  const total = Math.max(0, Math.round(Number(seconds) || 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  if (hours) return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  if (minutes) return `${minutes}m ${String(total % 60).padStart(2, "0")}s`;
  return `${total}s`;
}

// Stacked inside / outside / no-GPS bar. Information only.
export function ComplianceBar({ score, compact = false }) {
  if (!score) return <span className="small text-muted">No WFH session time recorded</span>;
  const parts = [
    { key: "inside", label: "Inside", pct: score.inside_pct, seconds: score.inside_seconds, cls: "bg-success" },
    { key: "outside", label: "Outside", pct: score.outside_pct, seconds: score.outside_seconds, cls: "bg-danger" },
    { key: "no_gps", label: "No GPS", pct: score.no_gps_pct, seconds: score.no_gps_seconds, cls: "bg-secondary" },
  ];
  const summary = parts.map((part) => `${part.label} ${part.pct}%`).join(", ");
  return (
    <div className="wfh-compliance">
      <div className="progress" style={{ height: compact ? 8 : 14 }} role="img" aria-label={`Location compliance: ${summary}`}>
        {parts.map((part) => part.pct > 0 && (
          <div key={part.key} className={`progress-bar ${part.cls}`} style={{ width: `${part.pct}%` }}
            title={`${part.label}: ${part.pct}% (${formatDuration(part.seconds)})`} />
        ))}
      </div>
      <div className="d-flex flex-wrap gap-3 small mt-1">
        {parts.map((part) => (
          <span key={part.key}>
            <i className={`bi bi-square-fill me-1 ${part.cls.replace("bg-", "text-")}`} aria-hidden="true" />
            {part.label} <strong>{part.pct}%</strong>{!compact && <span className="text-muted"> · {formatDuration(part.seconds)}</span>}
          </span>
        ))}
      </div>
    </div>
  );
}

function currentMonth() {
  return new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit" }).format(new Date());
}

function monthRange(month) {
  const [year, monthIndex] = month.split("-").map(Number);
  const last = new Date(Date.UTC(year, monthIndex, 0)).getUTCDate();
  return { from: `${month}-01`, to: `${month}-${String(last).padStart(2, "0")}` };
}

export default function WfhCompliancePanel({ token, employees }) {
  const options = useMemo(() => [...employees].sort((a, b) =>
    String(a.employee_name || "").localeCompare(String(b.employee_name || ""))), [employees]);
  const [employeeId, setEmployeeId] = useState("");
  const [month, setMonth] = useState(currentMonth);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!employeeId && options.length) setEmployeeId(String(options[0].user_id));
  }, [employeeId, options]);

  useEffect(() => {
    if (!employeeId || !month) return undefined;
    let cancelled = false;
    const today = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date());
    const range = monthRange(month);
    const to = range.to > today ? today : range.to;
    setLoading(true); setError("");
    fetch(`${HRONE_API_BASE}/api/attendance/wfh/compliance/${encodeURIComponent(employeeId)}?date_from=${range.from}&date_to=${to}`, {
      headers: { Authorization: `Bearer ${token}`, Accept: "application/json" }, cache: "no-store",
    })
      .then(async (response) => {
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(typeof body?.detail === "string" ? body.detail : "Unable to load the compliance score.");
        return body;
      })
      .then((body) => { if (!cancelled) setData(body); })
      .catch((err) => { if (!cancelled) { setData(null); setError(err.message); } })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [employeeId, month, token]);

  return (
    <section className="card border-0 shadow-sm">
      <div className="card-body">
        <h3 className="h6 mb-1">Daily location compliance</h3>
        <p className="small text-muted mb-3">
          Share of WFH session time spent inside the approved area, outside it, or without a usable GPS reading.
          This is information only and never changes attendance, half-days or payroll.
        </p>
        <div className="row g-2 align-items-end mb-3">
          <div className="col-12 col-md-6 col-xl-4">
            <label className="form-label small fw-semibold" htmlFor="wfh-compliance-employee">Employee</label>
            <select id="wfh-compliance-employee" className="form-select form-select-sm" value={employeeId} onChange={(event) => setEmployeeId(event.target.value)}>
              {!options.length && <option value="">No employees in your scope</option>}
              {options.map((item) => <option key={item.user_id} value={String(item.user_id)}>{item.employee_name || "Employee"}{item.employee_id ? ` · ${item.employee_id}` : ""}</option>)}
            </select>
          </div>
          <div className="col-6 col-md-3 col-xl-2">
            <label className="form-label small fw-semibold" htmlFor="wfh-compliance-month">Month</label>
            <input id="wfh-compliance-month" type="month" className="form-control form-control-sm" value={month} max={currentMonth()} onChange={(event) => setMonth(event.target.value || currentMonth())} />
          </div>
        </div>
        {error && <div className="alert alert-warning py-2">{error}</div>}
        {loading ? <div className="text-center text-muted py-4"><span className="spinner-border spinner-border-sm me-2" />Loading compliance…</div> : data && <>
          <div className="border rounded p-3 mb-3">
            <div className="small fw-semibold mb-2">Month total{data.summary ? ` · ${formatDuration(data.summary.session_seconds)} of WFH session time` : ""}</div>
            <ComplianceBar score={data.summary} />
          </div>
          <div className="table-responsive">
            <table className="table table-sm align-middle mb-0">
              <thead><tr><th>Date</th><th>Session time</th><th style={{ minWidth: 260 }}>Inside / outside / no GPS</th></tr></thead>
              <tbody>
                {data.items.map((row) => <tr key={row.attendance_date}>
                  <td className="text-nowrap">{row.attendance_date}</td>
                  <td className="text-nowrap">{formatDuration(row.session_seconds)}</td>
                  <td><ComplianceBar score={row} compact /></td>
                </tr>)}
                {!data.items.length && <tr><td colSpan="3" className="text-center text-muted py-4">No WFH sessions with GPS tracking in this month.</td></tr>}
              </tbody>
            </table>
          </div>
          <p className="small text-muted mt-2 mb-0">GPS points are kept for 90 days, so older months may show less detail.</p>
        </>}
      </div>
    </section>
  );
}
