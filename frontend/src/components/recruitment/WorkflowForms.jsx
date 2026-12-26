import { useMemo, useState } from "react";
import { logCall, moveApplication, createFollowup } from "../../services/recruitmentApi.js";
import { Modal } from "./shared.jsx";
import { POST_SELECTION, STAGE_ORDER, followupPresets } from "./format.js";

/**
 * Stage / status change dialog. The backend enforces every rule; this only
 * offers the choices that make sense for the user's role.
 */
export function MoveModal({ application, lookups, preset = {}, isJobHod = false, onClose, onMoved }) {
  const canManage = lookups.current_user.can_manage;
  const [stage, setStage] = useState(preset.stage || application.stage);
  const [status, setStatus] = useState(preset.status || application.status);
  const [reason, setReason] = useState("");
  const [remark, setRemark] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const selected = Boolean(application.selected_at);
  const stageOptions = useMemo(() => lookups.stages.filter(({ key }) => {
    if (key === application.stage) return true;
    if (key === "selected") return isJobHod && ["interview", "hr_round"].includes(application.stage);
    if (!canManage) return false;
    if (POST_SELECTION.has(key)) return selected;
    return true;
  }), [lookups.stages, application.stage, isJobHod, canManage, selected]);
  const statusOptions = lookups.application_statuses.filter(({ key }) => canManage || ["active", "on_hold", "rejected"].includes(key));

  const needsReason = status !== "active" && status !== application.status;
  const clearsSelection = selected && STAGE_ORDER.indexOf(stage) < STAGE_ORDER.indexOf("selected");

  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const payload = {};
      if (stage !== application.stage) payload.stage = stage;
      if (status !== application.status) payload.status = status;
      if (reason) payload.reason = reason;
      if (remark.trim()) payload.remark = remark.trim();
      const updated = await moveApplication(application.id, payload);
      onMoved?.(updated);
      onClose();
    } catch (moveError) {
      setError(moveError.message);
    } finally {
      setBusy(false);
    }
  };

  const name = application.candidate?.name || "Candidate";
  return (
    <Modal title={`Update ${name}`} subtitle={application.job?.title} onClose={onClose} size="" labelId="move-modal-title"
      footer={<>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="move-form" className="btn btn-primary" disabled={busy || (stage === application.stage && status === application.status)}>
          {busy ? "Saving..." : "Save"}
        </button>
      </>}>
      <form id="move-form" onSubmit={submit} className="d-grid gap-3">
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        <div>
          <label className="form-label" htmlFor="move-stage">Stage</label>
          <select id="move-stage" className="form-select" value={stage} onChange={(event) => setStage(event.target.value)}>
            {stageOptions.map(({ key, label }) => <option key={key} value={key}>{label}</option>)}
          </select>
          {stage === "selected" && stage !== application.stage && <div className="form-text text-success">You are giving final selection approval as HOD.</div>}
        </div>
        <div>
          <label className="form-label" htmlFor="move-status">Status</label>
          <select id="move-status" className="form-select" value={status} onChange={(event) => setStatus(event.target.value)}>
            {statusOptions.map(({ key, label }) => <option key={key} value={key}>{label}</option>)}
          </select>
        </div>
        {needsReason && (
          <div>
            <label className="form-label" htmlFor="move-reason">Reason <span className="text-danger">*</span></label>
            <select id="move-reason" className="form-select" value={reason} required onChange={(event) => setReason(event.target.value)}>
              <option value="">Select reason</option>
              {lookups.rejection_reasons.map((item) => <option key={item} value={item}>{item}</option>)}
            </select>
          </div>
        )}
        <div>
          <label className="form-label" htmlFor="move-remark">Remark {clearsSelection && <span className="text-danger">*</span>}</label>
          <textarea id="move-remark" className="form-control" rows={3} maxLength={2000} value={remark}
            required={clearsSelection} onChange={(event) => setRemark(event.target.value)} />
          {clearsSelection && <div className="form-text text-warning">Moving back before Selected clears the HOD's selection.</div>}
        </div>
      </form>
    </Modal>
  );
}

export function FollowupFields({ value, onChange, lookups, idPrefix, showAssignee = true }) {
  const presets = followupPresets();
  return (
    <div className="d-grid gap-2">
      <div className="d-flex flex-wrap gap-1" role="group" aria-label="Quick follow-up time">
        {presets.map((preset) => (
          <button key={preset.label} type="button" className={`btn btn-sm ${value.due_at === preset.value ? "btn-primary" : "btn-outline-primary"}`}
            onClick={() => onChange({ ...value, due_at: preset.value })}>{preset.label}</button>
        ))}
      </div>
      <div className="row g-2">
        <div className="col-12 col-sm-6">
          <label className="form-label small mb-1" htmlFor={`${idPrefix}-due`}>Date &amp; time</label>
          <input id={`${idPrefix}-due`} type="datetime-local" className="form-control form-control-sm" value={value.due_at}
            onChange={(event) => onChange({ ...value, due_at: event.target.value })} required />
        </div>
        <div className="col-6 col-sm-3">
          <label className="form-label small mb-1" htmlFor={`${idPrefix}-type`}>Type</label>
          <select id={`${idPrefix}-type`} className="form-select form-select-sm" value={value.type} onChange={(event) => onChange({ ...value, type: event.target.value })}>
            {lookups.followup_types.map(({ key, label }) => <option key={key} value={key}>{label}</option>)}
          </select>
        </div>
        {showAssignee && (
          <div className="col-6 col-sm-3">
            <label className="form-label small mb-1" htmlFor={`${idPrefix}-assignee`}>Assign to</label>
            <select id={`${idPrefix}-assignee`} className="form-select form-select-sm" value={value.assigned_to || lookups.current_user.id}
              onChange={(event) => onChange({ ...value, assigned_to: event.target.value })}>
              {lookups.recruiters.map((user) => <option key={user.id} value={user.id}>{user.id === lookups.current_user.id ? "Me" : user.name}</option>)}
            </select>
          </div>
        )}
        <div className="col-12">
          <input aria-label="Follow-up note" className="form-control form-control-sm" placeholder="Note (optional)" maxLength={1000}
            value={value.note || ""} onChange={(event) => onChange({ ...value, note: event.target.value })} />
        </div>
      </div>
    </div>
  );
}

const emptyFollowup = (lookups) => ({ due_at: "", type: "call", note: "", assigned_to: lookups.current_user.id });

/** Two-click call logging: pick an outcome, optionally a next follow-up, save. */
export function CallLogForm({ application, lookups, onLogged }) {
  const [outcome, setOutcome] = useState("");
  const [notes, setNotes] = useState("");
  const [duration, setDuration] = useState("");
  const [wantsFollowup, setWantsFollowup] = useState(false);
  const [followup, setFollowup] = useState(() => emptyFollowup(lookups));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState(null);

  const followupRequired = outcome === "call_back";
  const showFollowup = wantsFollowup || followupRequired;

  const submit = async (event) => {
    event.preventDefault();
    if (!outcome) { setError("Select the call outcome."); return; }
    setBusy(true);
    setError("");
    try {
      const response = await logCall(application.id, {
        outcome,
        notes: notes.trim() || null,
        duration_minutes: duration === "" ? null : Number(duration),
        next_followup: showFollowup && followup.due_at ? { ...followup, note: followup.note?.trim() || null } : null,
      });
      setResult(response);
      setOutcome("");
      setNotes("");
      setDuration("");
      setWantsFollowup(false);
      setFollowup(emptyFollowup(lookups));
      onLogged?.(response);
    } catch (callError) {
      setError(callError.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <form onSubmit={submit} className="recruitment-call-form d-grid gap-2" aria-label="Log a call">
      {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
      {result?.suggest_on_hold && (
        <div className="alert alert-warning py-2 mb-0" role="status">
          {result.application.unanswered_calls} calls in a row went unanswered. Consider putting this application on hold.
        </div>
      )}
      <div className="d-flex flex-wrap gap-1" role="radiogroup" aria-label="Call outcome">
        {lookups.call_outcomes.map((item) => (
          <button key={item.key} type="button" role="radio" aria-checked={outcome === item.key}
            className={`btn btn-sm ${outcome === item.key ? (item.connected ? "btn-success" : "btn-secondary") : (item.connected ? "btn-outline-success" : "btn-outline-secondary")}`}
            onClick={() => setOutcome(item.key)}>{item.label}</button>
        ))}
      </div>
      <div className="row g-2">
        <div className="col-12 col-sm-9">
          <textarea aria-label="Call notes" className="form-control form-control-sm" rows={2} maxLength={2000} placeholder="What did the candidate say?"
            value={notes} onChange={(event) => setNotes(event.target.value)} />
        </div>
        <div className="col-12 col-sm-3">
          <input aria-label="Call duration in minutes" type="number" min="0" max="600" className="form-control form-control-sm" placeholder="Minutes"
            value={duration} onChange={(event) => setDuration(event.target.value)} />
        </div>
      </div>
      <div className="form-check">
        <input id={`followup-toggle-${application.id}`} className="form-check-input" type="checkbox" checked={showFollowup}
          disabled={followupRequired} onChange={(event) => setWantsFollowup(event.target.checked)} />
        <label className="form-check-label small" htmlFor={`followup-toggle-${application.id}`}>
          Schedule next follow-up {followupRequired && <span className="text-danger">(required for call back)</span>}
        </label>
      </div>
      {showFollowup && <FollowupFields value={followup} onChange={setFollowup} lookups={lookups} idPrefix={`call-${application.id}`} />}
      <div>
        <button type="submit" className="btn btn-primary btn-sm" disabled={busy || !outcome || (showFollowup && !followup.due_at)}>
          {busy ? "Saving..." : "Save call"}
        </button>
      </div>
    </form>
  );
}

export function FollowupForm({ application, lookups, onCreated }) {
  const [value, setValue] = useState(() => emptyFollowup(lookups));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const created = await createFollowup(application.id, { ...value, note: value.note?.trim() || null });
      setValue(emptyFollowup(lookups));
      onCreated?.(created);
    } catch (createError) {
      setError(createError.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <form onSubmit={submit} className="d-grid gap-2" aria-label="Schedule a follow-up">
      {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
      <FollowupFields value={value} onChange={setValue} lookups={lookups} idPrefix={`fu-${application.id}`} />
      <div><button type="submit" className="btn btn-primary btn-sm" disabled={busy || !value.due_at}>{busy ? "Saving..." : "Add follow-up"}</button></div>
    </form>
  );
}
