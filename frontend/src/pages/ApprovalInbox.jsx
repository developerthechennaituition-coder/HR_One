import { useCallback, useEffect, useMemo, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { submitBulkDecision } from "../services/bulkApprovalApi";
import { BulkActionBar, RowCheckbox, SelectAllCheckbox, useBulkSelection } from "../components/BulkApproval.jsx";
import LatePermissionCount from "../components/LatePermissionCount.jsx";
import { SERVER_DATA_CHANGED_EVENT } from "../services/useLiveRefresh.js";

const TABS = [
  { id: "all", label: "All" },
  { id: "leave", label: "Leave" },
  { id: "permission", label: "Permission" },
  { id: "attendance_request", label: "Attendance" },
  { id: "time_adjustment", label: "Time Adjustment" },
  { id: "weekly_off", label: "Weekly Off" },
  { id: "wfh_manual", label: "WFH Manual" },
];
const TYPE_LABELS = Object.fromEntries(TABS.map((tab) => [tab.id, tab.label]));
const TYPE_BADGES = {
  leave: "text-bg-primary",
  permission: "text-bg-info",
  attendance_request: "text-bg-warning",
  time_adjustment: "text-bg-secondary",
  weekly_off: "text-bg-success",
  wfh_manual: "text-bg-danger",
};
// Inbox type -> bulk endpoint key in services/bulkApprovalApi.js
const BULK_MODULE = {
  leave: "leave",
  permission: "permission",
  attendance_request: "attendanceRequest",
  time_adjustment: "timeAdjustment",
  weekly_off: "weeklyOff",
};
const KIND_LABELS = { cancellation: "Cancellation", document_review: "Document review" };
const EMPTY_FILTERS = { search: "", department: "", from: "", to: "", waiting: "", kind: "all" };
const isAdminRole = () => { try { return ["hr admin", "administrator"].includes(String(JSON.parse(sessionStorage.getItem("hrms_session") || "null")?.user?.role || "").trim().toLowerCase()); } catch { return false; } };
const DAY_MS = 86400000;

function token() {
  try {
    const session = JSON.parse(sessionStorage.getItem("hrms_session") || "null");
    return session?.token || session?.access_token || "";
  } catch {
    return "";
  }
}

async function api(path, options = {}, fallback = "Unable to load the approval inbox.") {
  const authToken = token();
  if (!authToken) throw new Error("Your session has expired. Please login again.");
  const response = await fetch(`${HRONE_API_BASE}/api/approvals${path}`, {
    ...options,
    headers: { Authorization: `Bearer ${authToken}`, Accept: "application/json", "Content-Type": "application/json", ...options.headers },
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    if (response.status === 401) throw new Error("Your session has expired. Please login again.");
    const detail = data?.detail;
    const error = new Error(typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map((item) => String(item?.msg || "").replace(/^Value error, /, "")).join(" ") : fallback);
    error.status = response.status;
    throw error;
  }
  return data;
}

const fetchInbox = () => api("/inbox");

function formatDay(iso) {
  if (!iso) return "—";
  const [year, month, day] = String(iso).slice(0, 10).split("-").map(Number);
  if (!year) return iso;
  return new Date(Date.UTC(year, month - 1, day)).toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric", timeZone: "UTC" });
}

// Waiting is counted from when the request reached the current stage.
function waitingDays(item, now) {
  const since = item?.waiting_since || item?.submitted_at;
  const time = since ? new Date(since).getTime() : NaN;
  return Number.isNaN(time) ? null : Math.max(0, Math.floor((now - time) / DAY_MS));
}

function WaitingBadge({ days, escalated }) {
  if (days === null) return <span className="text-muted">—</span>;
  const label = days === 0 ? "Today" : `${days} day${days === 1 ? "" : "s"}`;
  const tone = days >= 7 ? "text-bg-danger" : days >= 3 ? "text-bg-warning" : "text-bg-light border";
  return <>
    <span className={`badge ${tone}`} title="Time at your stage">{label}</span>
    {escalated && <div><span className="badge text-bg-danger mt-1" title={`Escalated ${escalated.at ? new Date(escalated.at).toLocaleString("en-IN") : ""}`}><i className="bi bi-exclamation-triangle me-1" />Escalated</span></div>}
  </>;
}

const HOURS = Array.from({ length: 24 }, (_, hour) => hour);
const hourLabel = (hour) => `${String(hour % 12 || 12)}:00 ${hour < 12 ? "AM" : "PM"}`;

function ReminderSettingsPanel() {
  const [settings, setSettings] = useState(null);
  const [form, setForm] = useState(null);
  const [hidden, setHidden] = useState(false);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState("");
  const [message, setMessage] = useState(null);

  useEffect(() => {
    api("/reminder-settings")
      .then((data) => { setSettings(data); setForm(data); })
      .catch((error) => { if (error.status === 403) setHidden(true); else setMessage({ tone: "danger", text: error.message }); });
  }, []);

  if (hidden || (!settings && !message)) return null;

  const update = (key, value) => setForm((current) => ({ ...current, [key]: value }));
  const save = async (event) => {
    event.preventDefault();
    setBusy("save");
    setMessage(null);
    try {
      const saved = await api("/reminder-settings", { method: "PUT", body: JSON.stringify({
        enabled: Boolean(form.enabled),
        reminder_after_days: Number(form.reminder_after_days),
        escalate_after_days: Number(form.escalate_after_days),
        send_hour: Number(form.send_hour),
      }) }, "Unable to save the reminder settings.");
      setSettings(saved);
      setForm(saved);
      setMessage({ tone: "success", text: "Reminder settings saved." });
    } catch (error) {
      setMessage({ tone: "danger", text: error.message });
    } finally {
      setBusy("");
    }
  };
  const runNow = async () => {
    setBusy("run");
    setMessage(null);
    try {
      const result = await api("/reminders/run", { method: "POST" }, "Unable to send reminders.");
      setMessage({ tone: "success", text: `Checked ${result.pending} pending request(s): ${result.reminders} reminder(s) and ${result.escalations} escalation(s) sent. Reminders already sent today are not repeated.` });
    } catch (error) {
      setMessage({ tone: "danger", text: error.message });
    } finally {
      setBusy("");
    }
  };
  const dirty = settings && form && ["enabled", "reminder_after_days", "escalate_after_days", "send_hour"].some((key) => String(settings[key]) !== String(form[key]));

  return (
    <div className="card border-0 shadow-sm mb-3">
      <div className="card-header bg-white d-flex flex-wrap justify-content-between align-items-center gap-2">
        <div>
          <strong><i className="bi bi-bell me-2" />Reminders & escalation</strong>
          {settings && <div className="small text-muted">
            {settings.enabled
              ? `On · approvers get a daily reminder after ${settings.reminder_after_days} day(s); escalated to HR Admin after ${settings.escalate_after_days} day(s); sent from ${hourLabel(settings.send_hour)}.`
              : "Off · no reminders or escalations are sent."}
          </div>}
        </div>
        <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setOpen((value) => !value)} aria-expanded={open}>{open ? "Close" : "Settings"}</button>
      </div>
      {open && form && (
        <form className="card-body" onSubmit={save}>
          <div className="row g-3 align-items-end">
            <div className="col-12 col-md-3">
              <div className="form-check form-switch">
                <input id="reminders-enabled" className="form-check-input" type="checkbox" role="switch" checked={Boolean(form.enabled)} onChange={(event) => update("enabled", event.target.checked)} />
                <label className="form-check-label" htmlFor="reminders-enabled">Send reminders & escalations</label>
              </div>
            </div>
            <div className="col-6 col-md-2"><label className="form-label small mb-1" htmlFor="reminder-days">Remind after (days)</label><input id="reminder-days" type="number" min="1" max="30" className="form-control form-control-sm" value={form.reminder_after_days} onChange={(event) => update("reminder_after_days", event.target.value)} required /></div>
            <div className="col-6 col-md-2"><label className="form-label small mb-1" htmlFor="escalate-days">Escalate after (days)</label><input id="escalate-days" type="number" min="2" max="60" className="form-control form-control-sm" value={form.escalate_after_days} onChange={(event) => update("escalate_after_days", event.target.value)} required /></div>
            <div className="col-6 col-md-2"><label className="form-label small mb-1" htmlFor="send-hour">Send from</label><select id="send-hour" className="form-select form-select-sm" value={form.send_hour} onChange={(event) => update("send_hour", Number(event.target.value))}>{HOURS.map((hour) => <option key={hour} value={hour}>{hourLabel(hour)}</option>)}</select></div>
            <div className="col-6 col-md-3 d-flex gap-2 justify-content-md-end">
              <button type="button" className="btn btn-sm btn-outline-primary" onClick={runNow} disabled={Boolean(busy) || !settings?.enabled || dirty} title={dirty ? "Save your changes first" : undefined}>{busy === "run" ? "Sending..." : "Send due now"}</button>
              <button type="submit" className="btn btn-sm btn-primary" disabled={Boolean(busy) || !dirty}>{busy === "save" ? "Saving..." : "Save"}</button>
            </div>
          </div>
          <ul className="small text-muted mt-3 mb-0 ps-3">
            <li>Waiting time counts from when a request reached the approver's stage, so a forwarded request starts fresh for the next approver.</li>
            <li>Each approver gets at most one reminder a day, listing all their overdue requests.</li>
            <li>Escalation goes once per request and stage to the employee's assigned HR Admin; when that HR Admin is the one holding the request, it goes to the Administrators. The approver is told too. The approver is never changed automatically.</li>
            {settings?.updated_by_name && <li>Last changed by {settings.updated_by_name}{settings.updated_at ? ` on ${new Date(settings.updated_at).toLocaleString("en-IN")}` : ""}.</li>}
          </ul>
        </form>
      )}
      {message && <div className={`alert alert-${message.tone} py-2 small m-3 mt-0`} role="status">{message.text}</div>}
    </div>
  );
}

export default function ApprovalInbox({ onNavigate }) {
  const [data, setData] = useState({ items: [], counts: {}, errors: [] });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [tab, setTab] = useState("all");
  const [filters, setFilters] = useState(EMPTY_FILTERS);
  const [now, setNow] = useState(() => Date.now());

  const load = useCallback(async ({ silent = false } = {}) => {
    if (!silent) setLoading(true);
    try {
      setData(await fetchInbox());
      setNow(Date.now());
      setError("");
    } catch (loadError) {
      if (!silent) setError(loadError.message);
    } finally {
      if (!silent) setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);
  useEffect(() => {
    const refresh = () => { if (document.visibilityState === "visible") load(); };
    window.addEventListener("hrms-data-mutated", refresh);
    return () => window.removeEventListener("hrms-data-mutated", refresh);
  }, [load]);
  // Requests assigned or decided by others appear without a reload.
  useEffect(() => {
    const refresh = () => { if (document.visibilityState === "visible") load({ silent: true }); };
    window.addEventListener(SERVER_DATA_CHANGED_EVENT, refresh);
    return () => window.removeEventListener(SERVER_DATA_CHANGED_EVENT, refresh);
  }, [load]);

  const items = data.items || [];
  const departments = useMemo(() => [...new Set(items.map((item) => item.department).filter(Boolean))].sort(), [items]);
  const filtersActive = JSON.stringify(filters) !== JSON.stringify(EMPTY_FILTERS);

  // Filters apply to every tab, so the tab counts show what each tab will list.
  const filtered = useMemo(() => {
    const keyword = filters.search.trim().toLowerCase();
    const minWait = filters.waiting === "escalated" ? 0 : Number(filters.waiting || 0);
    return items.filter((item) => {
      if (keyword && ![item.employee_name, item.employee_id, item.department, item.title, item.details, item.reason, item.request_number]
        .some((value) => String(value || "").toLowerCase().includes(keyword))) return false;
      if (filters.department && item.department !== filters.department) return false;
      if (filters.from && String(item.to_date || item.from_date || "") < filters.from) return false;
      if (filters.to && String(item.from_date || "") > filters.to) return false;
      if (minWait && (waitingDays(item, now) ?? 0) < minWait) return false;
      if (filters.waiting === "escalated" && !item.escalated) return false;
      if (filters.kind === "requests" && item.kind !== "request") return false;
      if (filters.kind === "other" && item.kind === "request") return false;
      return true;
    });
  }, [items, filters, now]);

  const tabCounts = useMemo(() => {
    const counts = { all: filtered.length };
    for (const item of filtered) counts[item.type] = (counts[item.type] || 0) + 1;
    return counts;
  }, [filtered]);
  const visible = useMemo(() => (tab === "all" ? filtered : filtered.filter((item) => item.type === tab)), [filtered, tab]);
  const bulkKeys = useMemo(() => visible.filter((item) => item.bulk).map((item) => item.key), [visible]);
  const selection = useBulkSelection(bulkKeys);
  const byKey = useMemo(() => Object.fromEntries(items.map((item) => [item.key, item])), [items]);
  const labelFor = useCallback((key) => {
    const item = byKey[key];
    if (!item) return key;
    const dates = item.from_date ? ` · ${formatDay(item.from_date)}${item.to_date && item.to_date !== item.from_date ? ` – ${formatDay(item.to_date)}` : ""}` : "";
    return `${TYPE_LABELS[item.type]}: ${item.employee_name} (${item.employee_id || "—"}) · ${item.title}${dates}`;
  }, [byKey]);

  // Selected rows can mix request types: send one bulk call per type and
  // merge the results back onto the inbox keys.
  const submitMixed = useCallback(async (keys, action, remarks) => {
    const groups = {};
    for (const key of keys) {
      const item = byKey[key];
      if (item) (groups[item.type] ||= []).push(item);
    }
    const results = [];
    for (const [type, group] of Object.entries(groups)) {
      const keyFor = Object.fromEntries(group.map((item) => [item.id, item.key]));
      try {
        const outcome = await submitBulkDecision(BULK_MODULE[type], { ids: group.map((item) => item.id), action, remarks });
        for (const result of outcome.results || []) results.push({ ...result, id: keyFor[result.id] || result.id });
      } catch (submitError) {
        for (const item of group) results.push({ id: item.key, ok: false, error: submitError.message || "Unable to process this request." });
      }
    }
    const succeeded = results.filter((result) => result.ok).length;
    return { action, total: results.length, succeeded, failed: results.length - succeeded, results };
  }, [byKey]);

  const openItem = (item) => {
    if (item.type === "attendance_request") {
      sessionStorage.setItem("hrms_attendance_requests_tab", "attendance");
      sessionStorage.setItem("hrms_open_attendance_request", item.id);
      onNavigate?.("attendance-requests");
    } else if (item.type === "time_adjustment") {
      sessionStorage.setItem("hrms_attendance_requests_tab", "time");
      onNavigate?.("attendance-requests");
    } else {
      onNavigate?.("leave-approvals");
    }
  };

  const setFilter = (key, value) => setFilters((current) => ({ ...current, [key]: value }));
  const counts = data.counts || {};
  const overdue = items.filter((item) => (waitingDays(item, now) ?? 0) >= 3).length;

  return (
    <div className="container-fluid py-3">
      <div className="d-flex flex-wrap justify-content-between align-items-start gap-2 mb-3">
        <div>
          <h2 className="mb-1">Approval Inbox</h2>
          <div className="text-muted">Everything waiting for your decision, oldest first: Leave, Permission, Attendance, Time Adjustment and Weekly Off.</div>
        </div>
        <button type="button" className="btn btn-outline-secondary" onClick={load} disabled={loading}>
          <i className="bi bi-arrow-clockwise me-1" />{loading ? "Loading..." : "Refresh"}
        </button>
      </div>

      <div className="row g-3 mb-3">
        <div className="col-6 col-md-3"><div className="card border-0 shadow-sm h-100"><div className="card-body py-3"><div className="small text-muted">Waiting for you</div><div className="h3 mb-0">{counts.total ?? 0}</div></div></div></div>
        <div className="col-6 col-md-3"><div className="card border-0 shadow-sm h-100"><div className="card-body py-3"><div className="small text-muted">Can be bulk approved</div><div className="h3 mb-0">{counts.bulk ?? 0}</div></div></div></div>
        <div className="col-6 col-md-3"><div className="card border-0 shadow-sm h-100"><div className="card-body py-3"><div className="small text-muted">Waiting 3+ days</div><div className={`h3 mb-0 ${overdue ? "text-danger" : ""}`}>{overdue}</div></div></div></div>
        <div className="col-6 col-md-3"><button type="button" className="card border-0 shadow-sm h-100 w-100 text-start" onClick={() => setFilters({ ...EMPTY_FILTERS, waiting: "escalated" })} title="Show escalated requests"><div className="card-body py-3"><div className="small text-muted">Escalated</div><div className={`h3 mb-0 ${counts.escalated ? "text-danger" : ""}`}>{counts.escalated ?? 0}</div></div></button></div>
      </div>

      {isAdminRole() && <ReminderSettingsPanel />}

      {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
      {(data.errors || []).length > 0 && (
        <div className="alert alert-warning py-2" role="alert">
          Some items could not be loaded: {data.errors.map((item) => `${TYPE_LABELS[item.type] || item.type} (${item.error})`).join("; ")}
        </div>
      )}

      <div className="card border-0 shadow-sm">
        <div className="card-header bg-white">
          <ul className="nav nav-tabs card-header-tabs flex-nowrap overflow-auto" role="tablist">
            {TABS.map((item) => (
              <li className="nav-item" key={item.id} role="presentation">
                <button type="button" role="tab" aria-selected={tab === item.id} className={`nav-link text-nowrap ${tab === item.id ? "active" : ""}`} onClick={() => setTab(item.id)}>
                  {item.label} <span className={`badge rounded-pill ms-1 ${tabCounts[item.id] ? "text-bg-primary" : "text-bg-light border"}`}>{tabCounts[item.id] || 0}</span>
                </button>
              </li>
            ))}
          </ul>
        </div>
        <div className="card-body">
          <div className="row g-2 align-items-end mb-3">
            <div className="col-12 col-lg-3"><label className="form-label small mb-1" htmlFor="inbox-search">Search</label><input id="inbox-search" className="form-control form-control-sm" placeholder="Employee, ID, request number or reason" value={filters.search} onChange={(event) => setFilter("search", event.target.value)} /></div>
            <div className="col-6 col-lg-2"><label className="form-label small mb-1" htmlFor="inbox-department">Department</label><select id="inbox-department" className="form-select form-select-sm" value={filters.department} onChange={(event) => setFilter("department", event.target.value)}><option value="">All departments</option>{departments.map((name) => <option key={name} value={name}>{name}</option>)}</select></div>
            <div className="col-6 col-lg-2"><label className="form-label small mb-1" htmlFor="inbox-from">From date</label><input id="inbox-from" type="date" className="form-control form-control-sm" value={filters.from} onChange={(event) => setFilter("from", event.target.value)} /></div>
            <div className="col-6 col-lg-2"><label className="form-label small mb-1" htmlFor="inbox-to">To date</label><input id="inbox-to" type="date" className="form-control form-control-sm" min={filters.from || undefined} value={filters.to} onChange={(event) => setFilter("to", event.target.value)} /></div>
            <div className="col-6 col-lg-1"><label className="form-label small mb-1" htmlFor="inbox-waiting">Waiting</label><select id="inbox-waiting" className="form-select form-select-sm" value={filters.waiting} onChange={(event) => setFilter("waiting", event.target.value)}><option value="">Any</option><option value="3">3+ days</option><option value="7">7+ days</option><option value="escalated">Escalated</option></select></div>
            <div className="col-6 col-lg-1"><label className="form-label small mb-1" htmlFor="inbox-kind">Kind</label><select id="inbox-kind" className="form-select form-select-sm" value={filters.kind} onChange={(event) => setFilter("kind", event.target.value)}><option value="all">All</option><option value="requests">Requests</option><option value="other">Cancellations & reviews</option></select></div>
            <div className="col-6 col-lg-1"><button type="button" className="btn btn-light border btn-sm w-100" disabled={!filtersActive} onClick={() => setFilters(EMPTY_FILTERS)}>Reset</button></div>
          </div>

          <BulkActionBar
            idPrefix="approval-inbox"
            itemName="request"
            selection={selection}
            labelFor={labelFor}
            onSubmit={submitMixed}
            onDone={load}
            note="Selected requests can be of different types. Leave balance, overlap, payroll lock and approval-stage checks run for each one. A request with more approval stages moves on to the next approver. Attendance requests are approved exactly as the employee asked; any that need a different status are skipped. Cancellations and document reviews cannot be selected — open them to decide."
          />

          <div className="table-responsive" style={{ maxHeight: "60vh", overflowY: "auto", overscrollBehavior: "contain" }}>
            <table className="table table-hover align-middle mb-0">
              <thead className="table-light position-sticky top-0" style={{ zIndex: 1 }}>
                <tr>
                  <th style={{ width: 36 }}><SelectAllCheckbox selection={selection} id="approval-inbox-select-all-header" label="Select all requests shown" /></th>
                  <th>Type</th><th>Employee</th><th>Request</th><th>Date(s)</th><th title="Time at your stage">Waiting</th><th>Your stage</th><th className="text-end">Action</th>
                </tr>
              </thead>
              <tbody>
                {loading && !items.length ? (
                  <tr><td colSpan="8" className="text-center text-muted py-5"><span className="spinner-border spinner-border-sm me-2" />Loading your approvals...</td></tr>
                ) : !items.length ? (
                  <tr><td colSpan="8" className="text-center text-muted py-5"><i className="bi bi-check2-circle fs-3 d-block mb-2 text-success" />Nothing is waiting for your approval.</td></tr>
                ) : !visible.length ? (
                  <tr><td colSpan="8" className="text-center text-muted py-4">No items match these filters.</td></tr>
                ) : visible.map((item) => (
                  <tr key={item.key} className={selection.isSelected(item.key) ? "table-active" : undefined}>
                    <td>{item.bulk
                      ? <RowCheckbox selection={selection} id={item.key} label={`Select ${labelFor(item.key)}`} />
                      : <span className="text-muted" title="Open this item to decide it"><i className="bi bi-dash" /></span>}</td>
                    <td className="text-nowrap">
                      <span className={`badge ${TYPE_BADGES[item.type] || "text-bg-secondary"}`}>{TYPE_LABELS[item.type] || item.type}</span>
                      {item.kind !== "request" && <div><span className="badge text-bg-light border mt-1">{KIND_LABELS[item.kind] || item.kind}</span></div>}
                    </td>
                    <td><strong>{item.employee_name}</strong><div className="small text-muted">{item.employee_id || "—"}{item.department ? ` · ${item.department}` : ""}</div></td>
                    <td style={{ minWidth: 200 }}>
                      <div className="fw-semibold">{item.title}{item.request_number ? <span className="text-muted fw-normal small"> · {item.request_number}</span> : null}</div>
                      <div className="small text-muted">{item.details}</div>
                      {item.late_permission_month_summary && <LatePermissionCount summary={item.late_permission_month_summary} className="mt-1" />}
                      {item.reason && <div className="small text-break text-secondary" style={{ maxWidth: 320 }}>{item.reason}</div>}
                    </td>
                    <td className="text-nowrap small">{formatDay(item.from_date)}{item.to_date && item.to_date !== item.from_date ? <> –<br />{formatDay(item.to_date)}</> : null}</td>
                    <td><WaitingBadge days={waitingDays(item, now)} escalated={item.escalated} /></td>
                    <td className="small">{item.stage || "—"}</td>
                    <td className="text-end"><button type="button" className="btn btn-sm btn-outline-primary text-nowrap" onClick={() => openItem(item)}>{item.kind === "request" ? "Review" : "Open"}</button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {visible.length > 0 && <div className="small text-muted mt-2">Showing {visible.length} of {items.length}. "Review" opens the request on its own screen for a detailed, one-by-one decision.</div>}
        </div>
      </div>
    </div>
  );
}
