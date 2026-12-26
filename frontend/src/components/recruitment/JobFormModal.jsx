import { useState } from "react";
import { createJob, updateJob } from "../../services/recruitmentApi.js";
import { Modal } from "./shared.jsx";
import { PanelPicker } from "./InterviewParts.jsx";

const roundRow = (round) => ({
  key: round.key || "",
  name: round.name || "",
  mode: round.mode || "video",
  duration_minutes: round.duration_minutes || 60,
  default_panel_ids: round.default_panel_ids || [],
  criteria: (round.criteria || []).join(", "),
});

function RoundsEditor({ lookups, rounds, onChange }) {
  const update = (index, field, value) => onChange(rounds.map((round, position) => position === index ? { ...round, [field]: value } : round));
  const move = (index, delta) => {
    const next = [...rounds];
    const [item] = next.splice(index, 1);
    next.splice(index + delta, 0, item);
    onChange(next);
  };
  return (
    <div className="d-grid gap-2">
      {rounds.map((round, index) => (
        <div key={round.key || `new-${index}`} className="border rounded p-2">
          <div className="row g-2 align-items-end">
            <div className="col-12 col-md-4">
              <label className="form-label small mb-1" htmlFor={`round-name-${index}`}>{index + 1}. Round name</label>
              <input id={`round-name-${index}`} className="form-control form-control-sm" value={round.name} maxLength={80} required
                onChange={(event) => update(index, "name", event.target.value)} />
            </div>
            <div className="col-6 col-md-3">
              <label className="form-label small mb-1" htmlFor={`round-mode-${index}`}>Mode</label>
              <select id={`round-mode-${index}`} className="form-select form-select-sm" value={round.mode} onChange={(event) => update(index, "mode", event.target.value)}>
                {lookups.interview_modes.map((mode) => <option key={mode.key} value={mode.key}>{mode.label}</option>)}
              </select>
            </div>
            <div className="col-6 col-md-2">
              <label className="form-label small mb-1" htmlFor={`round-duration-${index}`}>Minutes</label>
              <input id={`round-duration-${index}`} type="number" min="15" max="480" step="15" className="form-control form-control-sm" value={round.duration_minutes}
                onChange={(event) => update(index, "duration_minutes", event.target.value)} />
            </div>
            <div className="col-12 col-md-3 d-flex gap-1 justify-content-end">
              <button type="button" className="btn btn-sm btn-outline-secondary" disabled={index === 0} aria-label="Move round up" onClick={() => move(index, -1)}><i className="bi bi-arrow-up" aria-hidden="true" /></button>
              <button type="button" className="btn btn-sm btn-outline-secondary" disabled={index === rounds.length - 1} aria-label="Move round down" onClick={() => move(index, 1)}><i className="bi bi-arrow-down" aria-hidden="true" /></button>
              <button type="button" className="btn btn-sm btn-outline-danger" disabled={rounds.length === 1} aria-label="Remove round" onClick={() => onChange(rounds.filter((_, position) => position !== index))}><i className="bi bi-trash" aria-hidden="true" /></button>
            </div>
            <div className="col-12">
              <label className="form-label small mb-1" htmlFor={`round-criteria-${index}`}>Scorecard criteria (comma separated)</label>
              <input id={`round-criteria-${index}`} className="form-control form-control-sm" value={round.criteria} placeholder={lookups.default_criteria.join(", ")}
                onChange={(event) => update(index, "criteria", event.target.value)} />
            </div>
            <div className="col-12">
              <span className="form-label small mb-1 d-block">Default panel (Managers / HOD)</span>
              <PanelPicker panelists={lookups.panelists} value={round.default_panel_ids} onChange={(value) => update(index, "default_panel_ids", value)} idPrefix={`round-panel-${index}`} />
            </div>
          </div>
        </div>
      ))}
      {rounds.length < 8 && (
        <div>
          <button type="button" className="btn btn-sm btn-outline-primary"
            onClick={() => onChange([...rounds, roundRow({ name: `Round ${rounds.length + 1}`, criteria: lookups.default_criteria })])}>
            <i className="bi bi-plus-lg me-1" aria-hidden="true" />Add round
          </button>
        </div>
      )}
    </div>
  );
}

function initialForm(job, lookups) {
  return {
    title: job?.title || "",
    department_id: job?.department_id || "",
    designation_id: job?.designation_id || "",
    openings: job?.openings ?? 1,
    location: job?.location || "",
    work_mode: job?.work_mode || lookups.work_modes[0],
    employment_type: job?.employment_type || lookups.employment_types[0],
    experience_min: job?.experience_min ?? "",
    experience_max: job?.experience_max ?? "",
    budget_min: job?.budget_min ?? "",
    budget_max: job?.budget_max ?? "",
    skills: (job?.skills || []).join(", "),
    description: job?.description || "",
    recruiter_ids: job?.recruiter_ids?.length ? job.recruiter_ids : [lookups.current_user.id],
    hod_id: job?.hod_id || "",
    priority: job?.priority || "Medium",
    target_date: job?.target_date || "",
    status: job?.status === "draft" ? "draft" : "open",
    rounds: (job?.rounds?.length ? job.rounds : lookups.default_rounds).map(roundRow),
    publish_on_careers: Boolean(job?.publish_on_careers),
  };
}

/**
 * Create or edit a job. `initial` pre-fills a new job (e.g. from an approved
 * manpower request) and `save` replaces the default create call.
 */
export default function JobFormModal({ lookups, job = null, initial = null, save = null, title = null, onClose, onSaved }) {
  const editing = Boolean(job);
  const [form, setForm] = useState(() => ({ ...initialForm(job, lookups), ...(initial || {}) }));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const set = (field) => (event) => setForm((current) => ({ ...current, [field]: event.target.value }));

  const toggleRecruiter = (id) => setForm((current) => ({
    ...current,
    recruiter_ids: current.recruiter_ids.includes(id) ? current.recruiter_ids.filter((value) => value !== id) : [...current.recruiter_ids, id],
  }));

  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    const number = (value) => (value === "" || value === null ? null : Number(value));
    const payload = {
      ...form,
      department_id: form.department_id || null,
      designation_id: form.designation_id || null,
      hod_id: form.hod_id || null,
      openings: Number(form.openings) || 1,
      experience_min: number(form.experience_min),
      experience_max: number(form.experience_max),
      budget_min: number(form.budget_min),
      budget_max: number(form.budget_max),
      skills: form.skills.split(",").map((skill) => skill.trim()).filter(Boolean),
      location: form.location.trim() || null,
      description: form.description.trim() || null,
      target_date: form.target_date || null,
      rounds: form.rounds.map((round) => ({
        key: round.key || null,
        name: round.name.trim(),
        mode: round.mode,
        duration_minutes: Number(round.duration_minutes) || 60,
        default_panel_ids: round.default_panel_ids,
        criteria: round.criteria.split(",").map((value) => value.trim()).filter(Boolean),
      })),
    };
    try {
      const saved = editing ? await updateJob(job.id, payload) : save ? await save(payload) : await createJob(payload);
      onSaved?.(saved);
      onClose();
    } catch (saveError) {
      setError(saveError.message);
    } finally {
      setBusy(false);
    }
  };

  const select = (name, label, options, { required = false, empty = "Select", col = "col-12 col-md-6" } = {}) => (
    <div className={col}>
      <label className="form-label" htmlFor={`job-${name}`}>{label}{required && <span className="text-danger"> *</span>}</label>
      <select id={`job-${name}`} className="form-select" value={form[name]} onChange={set(name)} required={required}>
        {empty !== null && <option value="">{empty}</option>}
        {options.map((option) => typeof option === "string"
          ? <option key={option} value={option}>{option}</option>
          : <option key={option.id} value={option.id}>{option.name}</option>)}
      </select>
    </div>
  );
  const input = (name, label, props = {}) => (
    <div className={props.col || "col-6 col-md-3"}>
      <label className="form-label" htmlFor={`job-${name}`}>{label}{props.required && <span className="text-danger"> *</span>}</label>
      <input id={`job-${name}`} className="form-control" value={form[name]} onChange={set(name)}
        {...Object.fromEntries(Object.entries(props).filter(([key]) => key !== "col"))} />
    </div>
  );

  return (
    <Modal title={editing ? `Edit ${job.job_code}` : title || "New job opening"} onClose={onClose} size="xl" labelId="job-form-title"
      footer={<>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="job-form" className="btn btn-primary" disabled={busy}>{busy ? "Saving..." : editing ? "Save changes" : "Create job"}</button>
      </>}>
      <form id="job-form" onSubmit={submit}>
        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        <div className="row g-3">
          {input("title", "Job title", { required: true, maxLength: 150, autoFocus: true, col: "col-12 col-md-6" })}
          {select("hod_id", "Approving HOD (final selection)", lookups.hods, { required: form.status === "open", empty: "Select HOD" })}
          {select("department_id", "Department", lookups.departments)}
          {select("designation_id", "Designation", lookups.designations)}
          {input("openings", "Openings", { type: "number", min: 1, max: 500, required: true })}
          {select("priority", "Priority", lookups.priorities, { empty: null, col: "col-6 col-md-3" })}
          {input("target_date", "Target date", { type: "date" })}
          {input("location", "Location", { maxLength: 150 })}
          {select("work_mode", "Work mode", lookups.work_modes, { empty: null, col: "col-6 col-md-3" })}
          {select("employment_type", "Employment type", lookups.employment_types, { empty: null, col: "col-6 col-md-3" })}
          {input("experience_min", "Min exp. (yrs)", { type: "number", min: 0, max: 60, step: 0.5 })}
          {input("experience_max", "Max exp. (yrs)", { type: "number", min: 0, max: 60, step: 0.5 })}
          {input("budget_min", "Budget min (₹ CTC/yr)", { type: "number", min: 0, step: 1000 })}
          {input("budget_max", "Budget max (₹ CTC/yr)", { type: "number", min: 0, step: 1000 })}
          {input("skills", "Key skills (comma separated)", { maxLength: 2000, col: "col-12" })}
          <div className="col-12">
            <label className="form-label" htmlFor="job-description">Job description</label>
            <textarea id="job-description" className="form-control" rows={5} maxLength={20000} value={form.description} onChange={set("description")} />
          </div>
          <div className="col-12 col-md-8">
            <span className="form-label d-block">Recruiters</span>
            <div className="d-flex flex-wrap gap-3">
              {lookups.recruiters.map((user) => (
                <div className="form-check" key={user.id}>
                  <input id={`job-recruiter-${user.id}`} className="form-check-input" type="checkbox" checked={form.recruiter_ids.includes(user.id)} onChange={() => toggleRecruiter(user.id)} />
                  <label className="form-check-label" htmlFor={`job-recruiter-${user.id}`}>{user.name}</label>
                </div>
              ))}
            </div>
          </div>
          <div className="col-12">
            <div className="form-check form-switch">
              <input id="job-careers" className="form-check-input" type="checkbox" checked={form.publish_on_careers}
                onChange={(event) => setForm((current) => ({ ...current, publish_on_careers: event.target.checked }))} />
              <label className="form-check-label" htmlFor="job-careers">
                Publish on the public careers page <span className="small text-muted">— title, description, skills, location and experience are shown; budget never is</span>
              </label>
            </div>
          </div>
          <div className="col-12">
            <span className="form-label d-block">Interview rounds <span className="small text-muted fw-normal">— candidates go through these in order; the HOD gives the final decision after the last round</span></span>
            <RoundsEditor lookups={lookups} rounds={form.rounds} onChange={(rounds) => setForm((current) => ({ ...current, rounds }))} />
          </div>
          {(!editing || job.status === "draft") && (
            <div className="col-12 col-md-4">
              <span className="form-label d-block">Save as</span>
              <div className="btn-group" role="group" aria-label="Job status">
                {[["open", "Open"], ["draft", "Draft"]].map(([value, label]) => (
                  <button key={value} type="button" className={`btn btn-sm ${form.status === value ? "btn-primary" : "btn-outline-primary"}`}
                    aria-pressed={form.status === value} onClick={() => setForm((current) => ({ ...current, status: value }))}>{label}</button>
                ))}
              </div>
            </div>
          )}
        </div>
      </form>
    </Modal>
  );
}
