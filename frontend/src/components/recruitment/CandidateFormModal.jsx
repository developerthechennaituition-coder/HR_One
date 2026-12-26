import { useEffect, useState } from "react";
import { addToJob, checkDuplicates, createCandidate, listJobs, parseResume, updateCandidate, uploadResume } from "../../services/recruitmentApi.js";

// Fields the AI can suggest, with labels for the "filled in" note.
const AI_FIELDS = {
  name: "Name", mobile: "Mobile", alternate_mobile: "Alternate mobile", email: "Email", current_company: "Company",
  current_designation: "Designation", total_experience: "Experience", current_ctc: "Current CTC", expected_ctc: "Expected CTC",
  notice_period_days: "Notice period", current_location: "Current location", preferred_location: "Preferred location",
};
import { Modal, StageBadge, StatusBadge } from "./shared.jsx";

const NUMBER_FIELDS = ["total_experience", "relevant_experience", "current_ctc", "expected_ctc", "notice_period_days"];

function initialForm(candidate, jobId) {
  return {
    name: candidate?.name || "",
    mobile: candidate?.mobile || "",
    alternate_mobile: candidate?.alternate_mobile || "",
    email: candidate?.email || "",
    current_company: candidate?.current_company || "",
    current_designation: candidate?.current_designation || "",
    total_experience: candidate?.total_experience ?? "",
    relevant_experience: candidate?.relevant_experience ?? "",
    current_ctc: candidate?.current_ctc ?? "",
    expected_ctc: candidate?.expected_ctc ?? "",
    notice_period_days: candidate?.notice_period_days ?? "",
    current_location: candidate?.current_location || "",
    preferred_location: candidate?.preferred_location || "",
    source: candidate?.source || "Naukri",
    source_detail: candidate?.source_detail || "",
    skills: (candidate?.skills || []).join(", "),
    notes: candidate?.notes || "",
    consent_given: Boolean(candidate?.consent_at),
    job_id: jobId || "",
  };
}

function DuplicateList({ duplicates, jobId, onOpen, onAdded }) {
  const [busyId, setBusyId] = useState("");
  const [error, setError] = useState("");
  if (!duplicates.length) return null;
  const add = async (candidateId) => {
    setBusyId(candidateId);
    setError("");
    try {
      const application = await addToJob(candidateId, jobId);
      onAdded?.(candidateId, application);
    } catch (addError) {
      setError(addError.message);
    } finally {
      setBusyId("");
    }
  };
  return (
    <div className="alert alert-warning py-2" role="alert">
      <strong>Possible duplicate.</strong> This mobile number or email already belongs to:
      {error && <div className="text-danger small mt-1">{error}</div>}
      <ul className="list-unstyled mb-0 mt-2 d-grid gap-2">
        {duplicates.map((item) => (
          <li key={item.id} className="bg-white rounded p-2 border">
            <div className="d-flex flex-wrap justify-content-between gap-2 align-items-center">
              <div>
                <div className="fw-semibold">{item.name}</div>
                <div className="small text-muted">{item.mobile}{item.email ? ` · ${item.email}` : ""}</div>
              </div>
              <div className="d-flex gap-1">
                <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => onOpen?.(item.id)}>Open profile</button>
                {jobId && !item.applications.some((app) => app.job_id === jobId) && (
                  <button type="button" className="btn btn-sm btn-primary" disabled={busyId === item.id} onClick={() => add(item.id)}>Add to this job</button>
                )}
              </div>
            </div>
            {item.applications.length > 0 && (
              <ul className="small mb-0 mt-1 ps-3">
                {item.applications.map((app) => (
                  <li key={app.id}>{app.job_title} ({app.job_code}) — <StageBadge stage={app.stage} label={app.stage_label} /> <StatusBadge status={app.status} label={app.status_label} /></li>
                ))}
              </ul>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

export default function CandidateFormModal({ lookups, candidate = null, jobId = "", onClose, onSaved, onOpenCandidate }) {
  const editing = Boolean(candidate);
  const [form, setForm] = useState(() => initialForm(candidate, jobId));
  const [resume, setResume] = useState(null);
  const [openJobs, setOpenJobs] = useState([]);
  const [duplicates, setDuplicates] = useState([]);
  const aiEnabled = Boolean(lookups.integrations?.resume_parsing?.enabled) && !editing;
  const [parsing, setParsing] = useState(false);
  const [aiNote, setAiNote] = useState(null); // {filled: [], warnings: []}
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (editing) return;
    listJobs({ status: "open" }).then((data) => setOpenJobs(data.items || [])).catch(() => setOpenJobs([]));
  }, [editing]);

  const set = (field) => (event) => {
    const value = event.target.type === "checkbox" ? event.target.checked : event.target.value;
    setForm((current) => ({ ...current, [field]: value }));
  };

  const runDuplicateCheck = async () => {
    const mobileDigits = form.mobile.replace(/\D/g, "");
    if (mobileDigits.length < 10 && !form.email.includes("@")) return;
    try {
      const data = await checkDuplicates({ mobile: mobileDigits.length >= 10 ? form.mobile : "", email: form.email, exclude_id: candidate?.id });
      setDuplicates(data.items || []);
    } catch {
      // Duplicate check is advisory; the server re-checks on save.
    }
  };

  const autofill = async () => {
    if (!resume) return;
    setParsing(true);
    setError("");
    setAiNote(null);
    try {
      const result = await parseResume(resume);
      const suggested = result.fields || {};
      const filled = [];
      setForm((current) => {
        const next = { ...current };
        Object.entries(AI_FIELDS).forEach(([key, label]) => {
          // Never overwrite what HR already typed.
          if (suggested[key] !== undefined && suggested[key] !== null && String(current[key] ?? "").trim() === "") {
            next[key] = String(suggested[key]);
            filled.push(label);
          }
        });
        if (suggested.skills?.length && !current.skills.trim()) { next.skills = suggested.skills.join(", "); filled.push("Skills"); }
        if (suggested.summary && !current.notes.trim()) { next.notes = suggested.summary; filled.push("Notes"); }
        return next;
      });
      setAiNote({ filled, warnings: result.warnings || [] });
      if (result.duplicates?.length) setDuplicates(result.duplicates);
    } catch (parseError) {
      setError(parseError.message);
    } finally {
      setParsing(false);
    }
  };

  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    const payload = { ...form, skills: form.skills.split(",").map((skill) => skill.trim()).filter(Boolean) };
    NUMBER_FIELDS.forEach((field) => { payload[field] = payload[field] === "" ? null : Number(payload[field]); });
    ["alternate_mobile", "email", "current_company", "current_designation", "current_location", "preferred_location", "source_detail", "notes"].forEach((field) => {
      payload[field] = payload[field]?.trim() ? payload[field].trim() : null;
    });
    if (editing) delete payload.job_id;
    else payload.job_id = payload.job_id || null;
    try {
      const saved = editing ? await updateCandidate(candidate.id, payload) : await createCandidate(payload);
      if (resume) {
        try {
          await uploadResume(saved.id, resume);
        } catch (uploadError) {
          onSaved?.(saved);
          setError(`Candidate saved, but the resume upload failed: ${uploadError.message}`);
          setBusy(false);
          return;
        }
      }
      onSaved?.(saved);
      onClose();
    } catch (saveError) {
      if (saveError.status === 409 && Array.isArray(saveError.detail?.duplicates)) setDuplicates(saveError.detail.duplicates);
      setError(saveError.message);
    } finally {
      setBusy(false);
    }
  };

  const field = (name, label, props = {}) => (
    <div className={props.col || "col-12 col-md-6"}>
      <label className="form-label" htmlFor={`cand-${name}`}>{label}{props.required && <span className="text-danger"> *</span>}</label>
      <input id={`cand-${name}`} className="form-control" value={form[name]} onChange={set(name)}
        {...Object.fromEntries(Object.entries(props).filter(([key]) => key !== "col"))} />
    </div>
  );

  return (
    <Modal title={editing ? `Edit ${candidate.name}` : "Add candidate"} onClose={onClose} size="xl" labelId="candidate-form-title"
      footer={<>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="candidate-form" className="btn btn-primary" disabled={busy}>{busy ? "Saving..." : editing ? "Save changes" : "Add candidate"}</button>
      </>}>
      <form id="candidate-form" onSubmit={submit}>
        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        {aiEnabled && (
          <div className="border rounded p-2 p-md-3 mb-3 bg-light">
            <label className="form-label fw-semibold" htmlFor="cand-resume-ai"><i className="bi bi-stars me-1" aria-hidden="true" />Start from a resume</label>
            <div className="d-flex flex-wrap gap-2">
              <input id="cand-resume-ai" type="file" className="form-control" style={{ maxWidth: 420 }} accept=".pdf,.doc,.docx"
                onChange={(event) => { setResume(event.target.files?.[0] || null); setAiNote(null); }} />
              <button type="button" className="btn btn-outline-primary" disabled={!resume || parsing} onClick={autofill}>
                {parsing ? <><span className="spinner-border spinner-border-sm me-1" aria-hidden="true" />Reading resume…</> : "Auto-fill from resume"}
              </button>
            </div>
            <div className="form-text">PDF or DOCX. Empty fields are filled in for you to check — nothing is saved until you click Add candidate. The resume is processed by an AI service.</div>
            {aiNote && (
              <div className="small mt-2" role="status">
                {aiNote.filled.length
                  ? <span className="text-success"><i className="bi bi-check-circle me-1" aria-hidden="true" />Filled in: {aiNote.filled.join(", ")}. Please check them — AI can make mistakes.</span>
                  : <span className="text-muted">Nothing new to fill in.</span>}
                {aiNote.warnings.map((warning) => <div key={warning} className="text-warning">{warning}</div>)}
              </div>
            )}
          </div>
        )}
        <DuplicateList duplicates={duplicates} jobId={form.job_id}
          onOpen={(id) => { onClose(); onOpenCandidate?.(id); }}
          onAdded={(id) => { onSaved?.({ id }); onClose(); onOpenCandidate?.(id); }} />
        <div className="row g-3">
          {field("name", "Full name", { required: true, maxLength: 120, autoFocus: true })}
          {field("mobile", "Mobile", { required: true, inputMode: "tel", maxLength: 20, onBlur: runDuplicateCheck, col: "col-6 col-md-3" })}
          {field("alternate_mobile", "Alternate mobile", { inputMode: "tel", maxLength: 20, col: "col-6 col-md-3" })}
          {field("email", "Email", { type: "email", maxLength: 160, onBlur: runDuplicateCheck })}
          <div className="col-12 col-md-6">
            <label className="form-label" htmlFor="cand-source">Source <span className="text-danger">*</span></label>
            <div className="input-group">
              <select id="cand-source" className="form-select" value={form.source} onChange={set("source")}>
                {lookups.sources.map((source) => <option key={source} value={source}>{source}</option>)}
              </select>
              <input aria-label="Source detail" className="form-control" placeholder={form.source === "Referral" ? "Referred by" : form.source === "Consultant" ? "Consultant name" : "Detail (optional)"}
                value={form.source_detail} maxLength={150} onChange={set("source_detail")} />
            </div>
          </div>
          {field("current_company", "Current company", { maxLength: 150 })}
          {field("current_designation", "Current designation", { maxLength: 150 })}
          {field("total_experience", "Total exp. (yrs)", { type: "number", min: 0, max: 60, step: 0.5, col: "col-6 col-md-3" })}
          {field("relevant_experience", "Relevant exp. (yrs)", { type: "number", min: 0, max: 60, step: 0.5, col: "col-6 col-md-3" })}
          {field("current_ctc", "Current CTC (₹/yr)", { type: "number", min: 0, step: 1000, col: "col-6 col-md-3" })}
          {field("expected_ctc", "Expected CTC (₹/yr)", { type: "number", min: 0, step: 1000, col: "col-6 col-md-3" })}
          {field("notice_period_days", "Notice period (days)", { type: "number", min: 0, max: 365, col: "col-6 col-md-3" })}
          {field("current_location", "Current location", { maxLength: 150, col: "col-6 col-md-3" })}
          {field("preferred_location", "Preferred location", { maxLength: 150 })}
          {field("skills", "Skills (comma separated)", { maxLength: 2000, col: "col-12" })}
          <div className="col-12">
            <label className="form-label" htmlFor="cand-notes">Notes</label>
            <textarea id="cand-notes" className="form-control" rows={2} maxLength={5000} value={form.notes} onChange={set("notes")} />
          </div>
          {!editing && (
            <div className="col-12 col-md-6">
              <label className="form-label" htmlFor="cand-job">Add to job</label>
              <select id="cand-job" className="form-select" value={form.job_id} onChange={set("job_id")}>
                <option value="">Talent pool only (no job yet)</option>
                {openJobs.map((job) => <option key={job.id} value={job.id}>{job.job_code} · {job.title}</option>)}
              </select>
            </div>
          )}
          {!aiEnabled && <div className="col-12 col-md-6">
            <label className="form-label" htmlFor="cand-resume">{editing && candidate.resume ? "Replace resume" : "Resume"} (PDF, DOC, DOCX · max 5 MB)</label>
            <input id="cand-resume" type="file" className="form-control" accept=".pdf,.doc,.docx"
              onChange={(event) => setResume(event.target.files?.[0] || null)} />
          </div>}
          <div className="col-12">
            <div className="form-check">
              <input id="cand-consent" type="checkbox" className="form-check-input" checked={form.consent_given} onChange={set("consent_given")} disabled={editing && Boolean(candidate.consent_at)} />
              <label className="form-check-label" htmlFor="cand-consent">Candidate consented to us storing their details for recruitment</label>
            </div>
          </div>
        </div>
      </form>
    </Modal>
  );
}
