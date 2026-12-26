// Performance Improvement Plans: employee view, manager view, HR Admin queue and dashboard.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";
import { isNativeApp } from "../services/pdfFiles.js";
import { saveFileInApp } from "../services/nativeFiles.js";
import useLiveRefresh from "../services/useLiveRefresh.js";

const API_URL = `${HRONE_API_BASE}/api/pip`;

const STATUS_LABELS = {
  pending_hr_review: ["Awaiting HR review", "warning"],
  changes_requested: ["Changes requested", "info"],
  rejected: ["Rejected", "secondary"],
  withdrawn: ["Withdrawn", "secondary"],
  active: ["Active", "primary"],
  pending_final_review: ["Final review", "warning"],
  closed: ["Closed", "dark"],
};
const ACK_LABELS = { pending: "Awaiting acknowledgement", acknowledged: "Acknowledged", not_acknowledged: "Issued, not acknowledged" };
const RATING_LABELS = { on_track: ["On track", "success"], at_risk: ["At risk", "warning"], off_track: ["Off track", "danger"] };
const OUTCOME_LABELS = { successful: "Successful", not_met: "Goals not met" };
const RECOMMEND_LABELS = { ...OUTCOME_LABELS, extend: "Extend the plan" };
const FLAG_LABELS = {
  awaiting_hr_review: ["Awaiting HR review", "warning"],
  awaiting_final_review: ["Awaiting final review", "warning"],
  not_acknowledged: ["Not acknowledged", "secondary"],
  check_in_overdue: ["Check-in overdue", "danger"],
  past_end_date: ["Past end date", "danger"],
  ending_soon: ["Ending within 7 days", "info"],
};
const EVIDENCE_COUNTS = [
  ["present", "Present"], ["half_day", "Half-day"], ["absent", "Absent"], ["leave", "Leave"],
  ["attendance_issue", "Attendance issue"], ["not_marked", "Not marked"],
];
const EMPTY_GOAL = { title: "", measure: "", target: "" };

function getToken() {
  try {
    return JSON.parse(sessionStorage.getItem("hrms_session") || "null")?.token || "";
  } catch {
    return "";
  }
}

async function api(path = "", options = {}) {
  const response = await fetch(`${API_URL}${path}`, {
    ...options,
    headers: {
      Authorization: `Bearer ${getToken()}`,
      Accept: "application/json",
      ...(options.body ? { "Content-Type": "application/json" } : {}),
    },
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    const message = Array.isArray(detail)
      ? detail.map((item) => `${(item.loc || []).slice(1).join(" › ")}: ${item.msg}`).join("; ")
      : detail || `Request failed (${response.status})`;
    throw new Error(message);
  }
  return data;
}

const post = (path, body = {}) => api(path, { method: "POST", body: JSON.stringify(body) });

async function downloadPdf(plan) {
  const response = await fetch(`${API_URL}/${plan.id}/pdf`, {
    headers: { Authorization: `Bearer ${getToken()}`, Accept: "application/pdf" },
  });
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    throw new Error(data?.detail || `Download failed (${response.status})`);
  }
  const blob = await response.blob();
  if (isNativeApp()) {
    await saveFileInApp(blob, `${plan.pip_id}.pdf`);
    return;
  }
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${plan.pip_id}.pdf`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function formatDate(value) {
  if (!value) return "—";
  const text = String(value);
  const match = text.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  // Timestamps without an offset are UTC; without the "Z" the browser would read them as local time.
  const hasOffset = /(Z|[+-]\d{2}:?\d{2})$/i.test(text);
  const date = match
    ? new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
    : new Date(hasOffset ? text : `${text}Z`);
  if (Number.isNaN(date.getTime())) return String(value);
  return date.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric", ...(match ? {} : { timeZone: "Asia/Kolkata" }) });
}

function StatusBadge({ status }) {
  const [label, tone] = STATUS_LABELS[status] || [status, "secondary"];
  return <span className={`badge text-bg-${tone}`}>{label}</span>;
}

function personName(person) {
  return person ? `${person.name || "—"}${person.employee_id ? ` (${person.employee_id})` : ""}` : "—";
}

/* ------------------------------------------------------------------ */
/* Create / edit form                                                  */
/* ------------------------------------------------------------------ */

function PlanForm({ context, initial, onCancel, onSaved }) {
  const editing = Boolean(initial);
  const [employeeId, setEmployeeId] = useState(initial?.employee?.id || "");
  const [reason, setReason] = useState(initial?.reason || "");
  const [support, setSupport] = useState(initial?.support || "");
  const [duration, setDuration] = useState(initial?.duration_days || 30);
  const [goals, setGoals] = useState(
    initial?.goals?.map(({ title, measure, target }) => ({ title, measure, target })) || [{ ...EMPTY_GOAL }, { ...EMPTY_GOAL }],
  );
  const [includeEvidence, setIncludeEvidence] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const updateGoal = (index, field, value) =>
    setGoals((current) => current.map((goal, i) => (i === index ? { ...goal, [field]: value } : goal)));

  const submit = async (event) => {
    event.preventDefault();
    setSaving(true);
    setError("");
    const body = { reason, support: support || null, duration_days: Number(duration), goals };
    try {
      const plan = editing
        ? await api(`/${initial.id}`, { method: "PUT", body: JSON.stringify(body) })
        : await post("", { ...body, employee_id: employeeId, include_attendance_evidence: includeEvidence });
      onSaved(plan);
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <form className="card shadow-sm" onSubmit={submit}>
      <div className="card-header d-flex justify-content-between align-items-center">
        <strong>{editing ? `Edit ${initial.pip_id}` : "Start a Performance Improvement Plan"}</strong>
        <button type="button" className="btn btn-sm btn-outline-secondary" onClick={onCancel}>Cancel</button>
      </div>
      <div className="card-body">
        {error && <div className="alert alert-danger" role="alert">{error}</div>}
        <div className="row g-3">
          <div className="col-md-8">
            <label className="form-label" htmlFor="pip-employee">Employee</label>
            {editing ? (
              <input id="pip-employee" className="form-control" value={personName(initial.employee)} disabled />
            ) : (
              <select id="pip-employee" className="form-select" required value={employeeId} onChange={(e) => setEmployeeId(e.target.value)}>
                <option value="">Select a team member…</option>
                {context.eligible_employees.map((person) => (
                  <option key={person.id} value={person.id} disabled={person.has_open_pip || !person.has_hr_admin}>
                    {personName(person)}
                    {person.has_open_pip ? " · open PIP" : !person.has_hr_admin ? " · no HR Admin assigned" : ""}
                  </option>
                ))}
              </select>
            )}
          </div>
          <div className="col-md-4">
            <label className="form-label" htmlFor="pip-duration">Duration</label>
            <select id="pip-duration" className="form-select" value={duration} onChange={(e) => setDuration(e.target.value)}>
              {context.allowed_durations.map((days) => <option key={days} value={days}>{days} days</option>)}
            </select>
          </div>
          <div className="col-12">
            <label className="form-label" htmlFor="pip-reason">Reason / performance concern</label>
            <textarea id="pip-reason" className="form-control" rows={3} required minLength={10} maxLength={3000}
              value={reason} onChange={(e) => setReason(e.target.value)}
              placeholder="Specific, factual description of the gap, with examples and dates." />
          </div>
          <div className="col-12">
            <label className="form-label" htmlFor="pip-support">Support offered <span className="text-muted">(optional)</span></label>
            <textarea id="pip-support" className="form-control" rows={2} maxLength={2000}
              value={support} onChange={(e) => setSupport(e.target.value)}
              placeholder="Training, mentoring, weekly 1:1s…" />
          </div>
          {!editing && (
            <div className="col-12">
              <div className="form-check">
                <input id="pip-evidence" type="checkbox" className="form-check-input" checked={includeEvidence}
                  onChange={(e) => setIncludeEvidence(e.target.checked)} />
                <label className="form-check-label" htmlFor="pip-evidence">
                  Attach attendance evidence (summary of the last 90 days; compared with the plan period at final review)
                </label>
              </div>
            </div>
          )}
        </div>

        <h6 className="mt-4">Goals <span className="text-muted small">(2–5; each must be measurable)</span></h6>
        {goals.map((goal, index) => (
          <div key={index} className="row g-2 align-items-end border rounded p-2 mb-2">
            <div className="col-md-4">
              <label className="form-label small" htmlFor={`goal-title-${index}`}>Goal {index + 1}</label>
              <input id={`goal-title-${index}`} className="form-control" required maxLength={200} value={goal.title} onChange={(e) => updateGoal(index, "title", e.target.value)} />
            </div>
            <div className="col-md-4">
              <label className="form-label small" htmlFor={`goal-measure-${index}`}>How it is measured</label>
              <input id={`goal-measure-${index}`} className="form-control" required maxLength={500} value={goal.measure} onChange={(e) => updateGoal(index, "measure", e.target.value)} />
            </div>
            <div className="col-md-3">
              <label className="form-label small" htmlFor={`goal-target-${index}`}>Target</label>
              <input id={`goal-target-${index}`} className="form-control" required maxLength={300} value={goal.target} onChange={(e) => updateGoal(index, "target", e.target.value)} />
            </div>
            <div className="col-md-1 text-end">
              <button type="button" className="btn btn-outline-danger btn-sm" disabled={goals.length <= 2}
                aria-label={`Remove goal ${index + 1}`} onClick={() => setGoals((current) => current.filter((_, i) => i !== index))}>
                <i className="bi bi-trash" aria-hidden="true" />
              </button>
            </div>
          </div>
        ))}
        <button type="button" className="btn btn-outline-primary btn-sm" disabled={goals.length >= 5}
          onClick={() => setGoals((current) => [...current, { ...EMPTY_GOAL }])}>
          <i className="bi bi-plus-lg" aria-hidden="true" /> Add goal
        </button>
      </div>
      <div className="card-footer text-end">
        <button type="submit" className="btn btn-primary" disabled={saving}>
          {saving ? "Submitting…" : editing ? "Resubmit to HR Admin" : "Submit"}
        </button>
      </div>
    </form>
  );
}

/* ------------------------------------------------------------------ */
/* Detail view                                                         */
/* ------------------------------------------------------------------ */

function ActionBox({ title, children }) {
  return (
    <div className="border rounded p-3 mb-3 bg-light">
      <h6 className="mb-2">{title}</h6>
      {children}
    </div>
  );
}

function PlanDetail({ plan, onChange, onBack, onEdit }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [comment, setComment] = useState("");
  const [checkInNote, setCheckInNote] = useState("");
  const [summary, setSummary] = useState("");
  const [extendReason, setExtendReason] = useState("");
  const [ratings, setRatings] = useState({});
  const [responses, setResponses] = useState({});
  const [outcome, setOutcome] = useState("successful");
  const [closeOutcome, setCloseOutcome] = useState("successful");
  const [extendDays, setExtendDays] = useState(14);
  const actions = plan.actions || {};
  const goalTitles = useMemo(() => Object.fromEntries((plan.goals || []).map((g) => [g.goal_id, g.title])), [plan.goals]);

  const run = async (request) => {
    setBusy(true);
    setError("");
    try {
      onChange(await request());
      setComment("");
      setCheckInNote("");
      setSummary("");
      setExtendReason("");
      setRatings({});
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const ack = plan.acknowledgement;

  return (
    <div className="card shadow-sm">
      <div className="card-header d-flex flex-wrap gap-2 justify-content-between align-items-center">
        <div>
          <button type="button" className="btn btn-sm btn-link px-0 me-2" onClick={onBack}>
            <i className="bi bi-arrow-left" aria-hidden="true" /> Back
          </button>
          <strong>{plan.pip_id}</strong> · {personName(plan.employee)} <StatusBadge status={plan.status} />
        </div>
        <div className="d-flex align-items-center gap-2">
          <small className="text-muted">
            {plan.start_date ? `${formatDate(plan.start_date)} – ${formatDate(plan.end_date)}` : `${plan.duration_days} days (starts when issued)`}
          </small>
          {actions.can_download_pdf && (
            <button type="button" className="btn btn-sm btn-outline-secondary" disabled={busy}
              onClick={() => { setError(""); downloadPdf(plan).catch((err) => setError(err.message)); }}>
              <i className="bi bi-file-earmark-pdf" aria-hidden="true" /> PDF
            </button>
          )}
        </div>
      </div>
      <div className="card-body">
        {error && <div className="alert alert-danger" role="alert">{error}</div>}

        <dl className="row small mb-3">
          <dt className="col-sm-3">Reporting Manager</dt><dd className="col-sm-9">{personName(plan.manager)}</dd>
          <dt className="col-sm-3">HR Admin</dt><dd className="col-sm-9">{personName(plan.hr_admin)}</dd>
          {plan.hod && <><dt className="col-sm-3">HOD</dt><dd className="col-sm-9">{personName(plan.hod)}</dd></>}
          {plan.department && <><dt className="col-sm-3">Department</dt><dd className="col-sm-9">{plan.department}</dd></>}
          {plan.extension && <><dt className="col-sm-3">Extension</dt><dd className="col-sm-9">
            {plan.extension.days} days, from {formatDate(plan.extension.previous_end_date)} to {formatDate(plan.extension.new_end_date)}
            {plan.extension.comment ? <div className="text-muted">{plan.extension.comment}</div> : null}
          </dd></>}
          {ack && <><dt className="col-sm-3">Acknowledgement</dt><dd className="col-sm-9">
            {ACK_LABELS[ack.status] || ack.status}{ack.late ? " (late)" : ""}
            {ack.acknowledged_at ? ` · ${formatDate(ack.acknowledged_at)}` : ""}
            {ack.comment ? <div className="text-muted">“{ack.comment}”</div> : null}
          </dd></>}
          {plan.outcome && <><dt className="col-sm-3">Outcome</dt><dd className="col-sm-9">
            <strong>{OUTCOME_LABELS[plan.outcome.result]}</strong>{plan.outcome.comment ? ` · ${plan.outcome.comment}` : ""}
          </dd></>}
        </dl>

        {plan.review?.comment && plan.status !== "active" && plan.status !== "closed" && (
          <div className="alert alert-info"><strong>HR Admin:</strong> {plan.review.comment}</div>
        )}

        <h6>Reason</h6>
        <p style={{ whiteSpace: "pre-wrap" }}>{plan.reason}</p>
        {plan.support && <><h6>Support offered</h6><p style={{ whiteSpace: "pre-wrap" }}>{plan.support}</p></>}

        <h6>Goals {plan.goals_locked && <i className="bi bi-lock-fill text-muted small" title="Locked" aria-label="Locked" />}</h6>
        <div className="table-responsive mb-3">
          <table className="table table-sm align-middle">
            <thead><tr><th>Goal</th><th>Measure</th><th>Target</th><th>Latest rating</th></tr></thead>
            <tbody>
              {plan.goals.map((goal) => {
                const latest = [...plan.check_ins].reverse().flatMap((c) => c.ratings).find((r) => r.goal_id === goal.goal_id);
                const [label, tone] = latest ? RATING_LABELS[latest.rating] : ["—", "light"];
                return (
                  <tr key={goal.goal_id}>
                    <td>{goal.title}</td><td>{goal.measure}</td><td>{goal.target}</td>
                    <td><span className={`badge text-bg-${tone}`}>{label}</span></td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>

        <EvidencePanel evidence={plan.evidence} />

        {/* ---- Actions ---- */}
        {actions.can_review && (
          <ActionBox title="HR review">
            <textarea className="form-control mb-2" rows={2} placeholder="Comment (required to reject or request changes)"
              aria-label="Review comment" value={comment} onChange={(e) => setComment(e.target.value)} />
            <div className="d-flex gap-2 flex-wrap">
              <button className="btn btn-success btn-sm" disabled={busy} onClick={() => run(() => post(`/${plan.id}/review`, { decision: "approve", comment }))}>Approve &amp; issue</button>
              <button className="btn btn-outline-primary btn-sm" disabled={busy} onClick={() => run(() => post(`/${plan.id}/review`, { decision: "request_changes", comment }))}>Request changes</button>
              <button className="btn btn-outline-danger btn-sm" disabled={busy} onClick={() => run(() => post(`/${plan.id}/review`, { decision: "reject", comment }))}>Reject</button>
            </div>
          </ActionBox>
        )}

        {(actions.can_edit || actions.can_withdraw) && (
          <div className="d-flex gap-2 mb-3">
            {actions.can_edit && <button className="btn btn-primary btn-sm" onClick={() => onEdit(plan)}>Edit &amp; resubmit</button>}
            {actions.can_withdraw && (
              <button className="btn btn-outline-danger btn-sm" disabled={busy}
                onClick={() => window.confirm(`Withdraw ${plan.pip_id}?`) && run(() => post(`/${plan.id}/withdraw`))}>Withdraw</button>
            )}
          </div>
        )}

        {actions.can_acknowledge && (
          <ActionBox title="Acknowledge this plan">
            <p className="small text-muted mb-2">Acknowledging confirms you have read the plan. It does not mean you agree; add your comments below.</p>
            <textarea className="form-control mb-2" rows={2} placeholder="Your comments (optional)" aria-label="Acknowledgement comment"
              value={comment} onChange={(e) => setComment(e.target.value)} />
            <button className="btn btn-primary btn-sm" disabled={busy} onClick={() => run(() => post(`/${plan.id}/acknowledge`, { comment }))}>Acknowledge</button>
          </ActionBox>
        )}

        {actions.can_check_in && (
          <ActionBox title="Record a check-in">
            {plan.goals.map((goal) => (
              <div key={goal.goal_id} className="d-flex flex-wrap align-items-center gap-2 mb-2">
                <span className="flex-grow-1 small">{goal.title}</span>
                <select className="form-select form-select-sm w-auto" aria-label={`Rating for ${goal.title}`}
                  value={ratings[goal.goal_id] || ""} onChange={(e) => setRatings((r) => ({ ...r, [goal.goal_id]: e.target.value }))}>
                  <option value="">Rate…</option>
                  {Object.entries(RATING_LABELS).map(([value, [label]]) => <option key={value} value={value}>{label}</option>)}
                </select>
              </div>
            ))}
            <textarea className="form-control mb-2" rows={2} placeholder="Check-in notes" aria-label="Check-in notes"
              value={checkInNote} onChange={(e) => setCheckInNote(e.target.value)} />
            <button className="btn btn-primary btn-sm"
              disabled={busy || !checkInNote.trim() || plan.goals.some((g) => !ratings[g.goal_id])}
              onClick={() => run(() => post(`/${plan.id}/check-ins`, {
                note: checkInNote, ratings: plan.goals.map((g) => ({ goal_id: g.goal_id, rating: ratings[g.goal_id] })),
              }))}>Save check-in</button>
          </ActionBox>
        )}

        {actions.can_recommend && (
          <ActionBox title="Recommend final outcome">
            <select className="form-select form-select-sm w-auto mb-2" aria-label="Recommended outcome" value={outcome} onChange={(e) => setOutcome(e.target.value)}>
              {Object.entries(RECOMMEND_LABELS)
                .filter(([value]) => value !== "extend" || !plan.extension)
                .map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
            <textarea className="form-control mb-2" rows={2} placeholder="Summary of performance over the plan" aria-label="Outcome summary"
              value={summary} onChange={(e) => setSummary(e.target.value)} />
            <button className="btn btn-primary btn-sm" disabled={busy || !summary.trim()}
              onClick={() => run(() => post(`/${plan.id}/recommend`, { outcome, summary }))}>Send to HR Admin</button>
          </ActionBox>
        )}

        {plan.recommendation && (
          <div className="alert alert-secondary small">
            <strong>Recommended outcome:</strong> {RECOMMEND_LABELS[plan.recommendation.outcome]} — {plan.recommendation.summary}
          </div>
        )}

        {actions.can_close && (
          <ActionBox title="Close plan">
            <select className="form-select form-select-sm w-auto mb-2" aria-label="Final outcome" value={closeOutcome} onChange={(e) => setCloseOutcome(e.target.value)}>
              {Object.entries(OUTCOME_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
            <textarea className="form-control mb-2" rows={2} placeholder="Closing comment (optional)" aria-label="Closing comment"
              value={comment} onChange={(e) => setComment(e.target.value)} />
            <button className="btn btn-dark btn-sm" disabled={busy}
              onClick={() => window.confirm(`Close ${plan.pip_id} as "${OUTCOME_LABELS[closeOutcome]}"? This cannot be undone.`) &&
                run(() => post(`/${plan.id}/close`, { outcome: closeOutcome, comment }))}>Close plan</button>
          </ActionBox>
        )}

        {actions.can_extend && (
          <ActionBox title="…or extend the plan (allowed once)">
            <div className="d-flex flex-wrap align-items-center gap-2 mb-2">
              <label className="small" htmlFor="pip-extend-days">Extend by</label>
              <input id="pip-extend-days" type="number" min={1} max={actions.max_extension_days} className="form-control form-control-sm"
                style={{ width: 90 }} value={extendDays} onChange={(e) => setExtendDays(e.target.value)} />
              <span className="small">days (max {actions.max_extension_days})</span>
            </div>
            <textarea className="form-control mb-2" rows={2} placeholder="Why the plan is being extended (required)" aria-label="Extension reason"
              value={extendReason} onChange={(e) => setExtendReason(e.target.value)} />
            <button className="btn btn-outline-primary btn-sm"
              disabled={busy || !extendReason.trim() || !(Number(extendDays) >= 1 && Number(extendDays) <= actions.max_extension_days)}
              onClick={() => run(() => post(`/${plan.id}/extend`, { days: Number(extendDays), comment: extendReason }))}>Extend plan</button>
          </ActionBox>
        )}

        {/* ---- Check-in timeline ---- */}
        <h6 className="mt-3">Check-ins ({plan.check_ins.length})</h6>
        {plan.check_ins.length === 0 && <p className="text-muted small">No check-ins yet.</p>}
        <ul className="list-unstyled">
          {[...plan.check_ins].reverse().map((checkIn) => (
            <li key={checkIn.check_in_id} className="border-start border-3 ps-3 mb-3">
              <div className="small text-muted">{formatDate(checkIn.date)} · {checkIn.by?.name}</div>
              <div className="d-flex flex-wrap gap-1 my-1">
                {checkIn.ratings.map((r) => {
                  const [label, tone] = RATING_LABELS[r.rating];
                  return <span key={r.goal_id} className={`badge text-bg-${tone}`}>{goalTitles[r.goal_id]}: {label}</span>;
                })}
              </div>
              <div style={{ whiteSpace: "pre-wrap" }}>{checkIn.note}</div>
              {checkIn.employee_response ? (
                <div className="mt-1 small bg-light rounded p-2"><strong>Employee:</strong> {checkIn.employee_response}</div>
              ) : actions.can_respond ? (
                <div className="mt-2 d-flex gap-2">
                  <input className="form-control form-control-sm" placeholder="Your response" aria-label="Your response"
                    value={responses[checkIn.check_in_id] || ""}
                    onChange={(e) => setResponses((r) => ({ ...r, [checkIn.check_in_id]: e.target.value }))} />
                  <button className="btn btn-sm btn-outline-primary" disabled={busy || !(responses[checkIn.check_in_id] || "").trim()}
                    onClick={() => run(() => post(`/${plan.id}/check-ins/${checkIn.check_in_id}/response`, { response: responses[checkIn.check_in_id] }))}>Reply</button>
                </div>
              ) : null}
            </li>
          ))}
        </ul>

        {/* ---- Audit trail ---- */}
        <details className="mt-3">
          <summary className="small text-muted">History ({plan.history.length})</summary>
          <ul className="small mt-2">
            {plan.history.map((event, index) => (
              <li key={index}>
                {formatDate(event.at)} · {event.by_name} · {event.action.replaceAll("_", " ")}
                {event.comment ? ` — ${event.comment}` : ""}
              </li>
            ))}
          </ul>
        </details>
      </div>
    </div>
  );
}

function EvidencePanel({ evidence }) {
  const snapshots = [
    ["Before the plan", evidence?.attendance_baseline],
    ["During the plan", evidence?.attendance_during_plan],
  ].filter(([, snap]) => snap);
  if (!snapshots.length) return null;
  return (
    <>
      <h6>Attendance evidence</h6>
      <div className="table-responsive mb-1">
        <table className="table table-sm align-middle small">
          <thead>
            <tr><th>Period</th>{EVIDENCE_COUNTS.map(([, label]) => <th key={label}>{label}</th>)}<th>Attendance rate</th></tr>
          </thead>
          <tbody>
            {snapshots.map(([label, snap]) => (
              <tr key={label}>
                <td>{label}<div className="text-muted">{formatDate(snap.from_date)} – {formatDate(snap.to_date)}</div></td>
                {EVIDENCE_COUNTS.map(([key]) => <td key={key}>{snap.counts?.[key] ?? 0}</td>)}
                <td className="fw-semibold">{snap.attendance_rate == null ? "—" : `${snap.attendance_rate}%`}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="text-muted small mb-3">Evidence only. Attendance rate = (present + half of half-days) ÷ working days with a record.</p>
    </>
  );
}

function Dashboard({ onOpen }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    api("/dashboard").then(setData).catch((err) => setError(err.message));
  }, []);

  if (error) return <div className="alert alert-danger" role="alert">{error}</div>;
  if (!data) {
    return <div className="text-center py-5" role="status"><span className="spinner-border" aria-hidden="true" /><span className="visually-hidden">Loading…</span></div>;
  }

  const { totals } = data;
  const tiles = [
    ["Open plans", totals.open],
    ["Active", totals.active],
    ["Awaiting HR review", totals.by_status.pending_hr_review || 0],
    ["Awaiting final review", totals.by_status.pending_final_review || 0],
    ["Success rate", totals.success_rate == null ? "—" : `${totals.success_rate}%`,
      `${totals.outcomes.successful} successful · ${totals.outcomes.not_met} not met`],
  ];

  return (
    <>
      <div className="row g-3 mb-4">
        {tiles.map(([label, value, hint]) => (
          <div key={label} className="col-6 col-md">
            <div className="card h-100 shadow-sm">
              <div className="card-body py-3">
                <div className="text-muted small">{label}</div>
                <div className="fs-3 fw-semibold">{value}</div>
                {hint && <div className="text-muted small">{hint}</div>}
              </div>
            </div>
          </div>
        ))}
      </div>

      <h6>Needs attention ({data.attention.length})</h6>
      {data.attention.length === 0 ? (
        <p className="text-muted small">Nothing needs attention right now.</p>
      ) : (
        <div className="table-responsive mb-4">
          <table className="table table-hover align-middle">
            <thead><tr><th>PIP</th><th>Employee</th><th>Department</th><th>Ends</th><th>Last check-in</th><th>Flags</th></tr></thead>
            <tbody>
              {data.attention.map((plan) => (
                <tr key={plan.id} role="button" onClick={() => onOpen(plan.id)}>
                  <td className="fw-semibold">{plan.pip_id}</td>
                  <td>{personName(plan.employee)}</td>
                  <td>{plan.department || "—"}</td>
                  <td className="small">{formatDate(plan.end_date)}</td>
                  <td className="small">{formatDate(plan.last_check_in_date)}</td>
                  <td>
                    <div className="d-flex flex-wrap gap-1">
                      {plan.flags.map((flag) => {
                        const [label, tone] = FLAG_LABELS[flag] || [flag, "secondary"];
                        return <span key={flag} className={`badge text-bg-${tone}`}>{label}</span>;
                      })}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <h6>By department</h6>
      {data.departments.length === 0 ? (
        <p className="text-muted small">No plans yet.</p>
      ) : (
        <div className="table-responsive">
          <table className="table table-sm align-middle">
            <thead><tr><th>Department</th><th className="text-end">Open</th><th className="text-end">Active</th><th className="text-end">Closed: successful</th><th className="text-end">Closed: not met</th></tr></thead>
            <tbody>
              {data.departments.map((row) => (
                <tr key={row.department}>
                  <td>{row.department}</td>
                  <td className="text-end">{row.open}</td>
                  <td className="text-end">{row.active}</td>
                  <td className="text-end">{row.closed_successful}</td>
                  <td className="text-end">{row.closed_not_met}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

/* ------------------------------------------------------------------ */
/* Page                                                                */
/* ------------------------------------------------------------------ */

export default function PerformancePlans() {
  const [context, setContext] = useState(null);
  const [tab, setTab] = useState("");
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [selected, setSelected] = useState(null);
  const [form, setForm] = useState(null); // null | "new" | plan being edited

  const tabs = useMemo(() => {
    if (!context) return [];
    const list = [];
    if (context.has_own_pip) list.push(["my", "My PIP"]);
    if (context.can_initiate || context.manages_pips) list.push(["team", "Team PIPs"]);
    if (context.is_hr_reviewer) list.push(["hr", "PIP Queue"], ["dashboard", "Dashboard"]);
    return list.length ? list : [["my", "My PIP"]];
  }, [context]);

  useEffect(() => {
    api("/context").then(setContext).catch((err) => { setError(err.message); setLoading(false); });
  }, []);

  useEffect(() => {
    if (tabs.length && !tabs.some(([key]) => key === tab)) setTab(tabs[0][0]);
  }, [tabs, tab]);

  // Only the latest load may update the list, so a background refresh that
  // started before a tab switch cannot overwrite the new tab's plans.
  const listRequestRef = useRef(0);
  const loadList = useCallback(async ({ silent = false } = {}) => {
    const requestId = ++listRequestRef.current;
    if (!tab || tab === "dashboard") { setLoading(false); return; }
    if (!silent) {
      setLoading(true);
      setError("");
    }
    try {
      const result = await api(`?scope=${tab}`);
      if (requestId === listRequestRef.current) setItems(result.items);
    } catch (err) {
      if (!silent && requestId === listRequestRef.current) setError(err.message);
    } finally {
      if (requestId === listRequestRef.current) setLoading(false);
    }
  }, [tab]);

  useEffect(() => { loadList(); }, [loadList]);
  // Approvals, acknowledgements and reviews by others appear without a reload.
  useLiveRefresh(() => loadList({ silent: true }));

  const open = async (id) => {
    setError("");
    try {
      setSelected(await api(`/${id}`));
    } catch (err) {
      setError(err.message);
    }
  };

  const refreshContext = () => api("/context").then(setContext).catch(() => {});

  if (form) {
    return (
      <div className="container-fluid py-3">
        <PlanForm
          context={context}
          initial={form === "new" ? null : form}
          onCancel={() => setForm(null)}
          onSaved={(plan) => { setForm(null); setSelected(plan); refreshContext(); loadList(); }}
        />
      </div>
    );
  }

  if (selected) {
    return (
      <div className="container-fluid py-3">
        <PlanDetail
          plan={selected}
          onChange={(plan) => { setSelected(plan); refreshContext(); loadList(); }}
          onBack={() => setSelected(null)}
          onEdit={(plan) => setForm(plan)}
        />
      </div>
    );
  }

  return (
    <div className="container-fluid py-3">
      <div className="d-flex flex-wrap justify-content-between align-items-center mb-3 gap-2">
        <div>
          <h4 className="mb-0">Performance Improvement Plans</h4>
          <small className="text-muted">Confidential: visible only to the employee, their managers, assigned HR Admin and HOD.</small>
        </div>
        {context?.can_initiate && (
          <button className="btn btn-primary" onClick={() => setForm("new")}>
            <i className="bi bi-plus-lg" aria-hidden="true" /> Start a PIP
          </button>
        )}
      </div>

      {tabs.length > 1 && (
        <ul className="nav nav-tabs mb-3">
          {tabs.map(([key, label]) => (
            <li key={key} className="nav-item">
              <button type="button" className={`nav-link ${tab === key ? "active" : ""}`} aria-current={tab === key ? "page" : undefined}
                onClick={() => setTab(key)}>{label}</button>
            </li>
          ))}
        </ul>
      )}

      {error && <div className="alert alert-danger" role="alert">{error}</div>}

      {tab === "dashboard" ? (
        <Dashboard onOpen={open} />
      ) : loading ? (
        <div className="text-center py-5" role="status"><span className="spinner-border" aria-hidden="true" /><span className="visually-hidden">Loading…</span></div>
      ) : items.length === 0 ? (
        <div className="text-center text-muted py-5">
          <i className="bi bi-clipboard-data fs-1 d-block mb-2" aria-hidden="true" />
          {tab === "my" ? "You have no performance improvement plans." : "No performance improvement plans here yet."}
        </div>
      ) : (
        <div className="table-responsive">
          <table className="table table-hover align-middle">
            <thead>
              <tr><th>PIP</th><th>Employee</th><th>Status</th><th>Period</th><th>Acknowledgement</th><th>Check-ins</th><th /></tr>
            </thead>
            <tbody>
              {items.map((plan) => (
                <tr key={plan.id} role="button" onClick={() => open(plan.id)}>
                  <td className="fw-semibold">{plan.pip_id}</td>
                  <td>{personName(plan.employee)}</td>
                  <td><StatusBadge status={plan.status} /></td>
                  <td className="small">{plan.start_date ? `${formatDate(plan.start_date)} – ${formatDate(plan.end_date)}` : `${plan.duration_days} days`}</td>
                  <td className="small">{plan.acknowledgement ? ACK_LABELS[plan.acknowledgement.status] : "—"}</td>
                  <td>{plan.check_in_count}</td>
                  <td className="text-end"><i className="bi bi-chevron-right" aria-hidden="true" /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
