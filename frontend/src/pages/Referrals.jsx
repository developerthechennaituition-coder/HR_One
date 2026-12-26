import { useCallback, useEffect, useState } from "react";
import { listMyReferrals, listReferralJobs, submitReferral } from "../services/recruitmentApi.js";
import { EmptyState, Modal } from "../components/recruitment/shared.jsx";
import { formatDate } from "../components/recruitment/format.js";
import "../components/recruitment/recruitment.css";

const PROGRESS_TONES = { "Under review": "secondary", Interviewing: "primary", "Final stage": "info", Hired: "success", Closed: "light", "On hold": "warning" };

function ReferModal({ job, onClose, onDone }) {
  const [form, setForm] = useState({ name: "", mobile: "", email: "", relationship: "", note: "" });
  const [resume, setResume] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const set = (field) => (event) => setForm((current) => ({ ...current, [field]: event.target.value }));
  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await submitReferral({ job_id: job.id, ...Object.fromEntries(Object.entries(form).map(([key, value]) => [key, value.trim()])) }, resume);
      onDone(`Thanks! ${form.name.trim()} has been referred for ${job.title}.`);
      onClose();
    } catch (submitError) { setError(submitError.message); } finally { setBusy(false); }
  };
  return (
    <Modal title={`Refer for ${job.title}`} subtitle={job.job_code} onClose={onClose} size="" labelId="refer-title"
      footer={<>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="refer-form" className="btn btn-primary" disabled={busy}>{busy ? "Submitting..." : "Submit referral"}</button>
      </>}>
      <form id="refer-form" onSubmit={submit} className="d-grid gap-2">
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        <div>
          <label className="form-label small mb-1" htmlFor="ref-name">Candidate's full name <span className="text-danger">*</span></label>
          <input id="ref-name" className="form-control" required minLength={2} maxLength={120} value={form.name} onChange={set("name")} autoFocus />
        </div>
        <div className="row g-2">
          <div className="col-6">
            <label className="form-label small mb-1" htmlFor="ref-mobile">Mobile <span className="text-danger">*</span></label>
            <input id="ref-mobile" className="form-control" inputMode="tel" required maxLength={20} value={form.mobile} onChange={set("mobile")} />
          </div>
          <div className="col-6">
            <label className="form-label small mb-1" htmlFor="ref-email">Email</label>
            <input id="ref-email" type="email" className="form-control" maxLength={160} value={form.email} onChange={set("email")} />
          </div>
        </div>
        <div>
          <label className="form-label small mb-1" htmlFor="ref-relation">How do you know them?</label>
          <input id="ref-relation" className="form-control" maxLength={80} placeholder="e.g. Former colleague at Acme" value={form.relationship} onChange={set("relationship")} />
        </div>
        <div>
          <label className="form-label small mb-1" htmlFor="ref-note">Why are they a good fit?</label>
          <textarea id="ref-note" className="form-control" rows={3} maxLength={2000} value={form.note} onChange={set("note")} />
        </div>
        <div>
          <label className="form-label small mb-1" htmlFor="ref-resume">Resume (PDF, DOC, DOCX · max 5 MB)</label>
          <input id="ref-resume" type="file" className="form-control" accept=".pdf,.doc,.docx" onChange={(event) => setResume(event.target.files?.[0] || null)} />
        </div>
        <div className="small text-muted">Please make sure they're happy for you to share their details with HR.</div>
      </form>
    </Modal>
  );
}

export default function Referrals() {
  const [jobs, setJobs] = useState([]);
  const [mine, setMine] = useState({ items: [], hired: 0 });
  const [query, setQuery] = useState("");
  const [referring, setReferring] = useState(null);
  const [expanded, setExpanded] = useState(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [jobList, referrals] = await Promise.all([listReferralJobs(), listMyReferrals()]);
      setJobs(jobList.items || []);
      setMine(referrals);
      setError("");
    } catch (loadError) { setError(loadError.message); } finally { setLoading(false); }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const term = query.trim().toLowerCase();
  const visible = jobs.filter((job) => !term || [job.title, job.department_name, job.location, ...(job.skills || [])].some((value) => String(value || "").toLowerCase().includes(term)));
  return (
    <section className="container-fluid py-3 px-2 px-md-4 recruitment-page">
      <header className="mb-3">
        <h1 className="h3 mb-1">Refer a Candidate</h1>
        <p className="text-muted mb-0">Know someone great? Refer them for an open role and follow their progress here.</p>
      </header>
      {error && <div className="alert alert-danger" role="alert">{error}</div>}
      {notice && <div className="alert alert-success" role="status">{notice}</div>}
      <div className="row g-3">
        <div className="col-12 col-xl-7">
          <div className="card border-0 shadow-sm"><div className="card-body p-3">
            <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-2">
              <h2 className="h6 mb-0">Open positions ({jobs.length})</h2>
              <input aria-label="Search open positions" className="form-control form-control-sm w-auto" placeholder="Search role, skill, location" value={query} onChange={(event) => setQuery(event.target.value)} />
            </div>
            {loading && !jobs.length ? <div className="text-center py-4"><span className="spinner-border" role="status" aria-label="Loading jobs" /></div>
              : !visible.length ? <EmptyState icon="briefcase">No open positions match.</EmptyState> : (
                <ul className="list-group">
                  {visible.map((job) => (
                    <li key={job.id} className="list-group-item">
                      <div className="d-flex flex-wrap justify-content-between gap-2">
                        <div className="min-w-0">
                          <div className="fw-semibold">{job.title}</div>
                          <div className="small text-muted">{[job.department_name, job.location, job.work_mode, job.employment_type,
                            job.experience_min != null || job.experience_max != null ? `${job.experience_min ?? 0}–${job.experience_max ?? "+"} yrs` : null].filter(Boolean).join(" · ")}</div>
                          {job.skills?.length > 0 && <div className="d-flex flex-wrap gap-1 mt-1">{job.skills.slice(0, 6).map((skill) => <span key={skill} className="badge text-bg-light border">{skill}</span>)}</div>}
                          {job.description && (
                            <button type="button" className="btn btn-link btn-sm p-0" aria-expanded={expanded === job.id} onClick={() => setExpanded(expanded === job.id ? null : job.id)}>
                              {expanded === job.id ? "Hide details" : "Job details"}
                            </button>
                          )}
                          {expanded === job.id && <div className="small recruitment-prewrap mt-1">{job.description}</div>}
                        </div>
                        <button type="button" className="btn btn-sm btn-primary align-self-start" onClick={() => setReferring(job)}>Refer</button>
                      </div>
                    </li>
                  ))}
                </ul>
              )}
          </div></div>
        </div>
        <div className="col-12 col-xl-5">
          <div className="card border-0 shadow-sm"><div className="card-body p-3">
            <h2 className="h6">My referrals {mine.hired > 0 && <span className="badge text-bg-success ms-1">{mine.hired} hired</span>}</h2>
            {!mine.items.length ? <EmptyState icon="people">You haven't referred anyone yet.</EmptyState> : (
              <ul className="list-group list-group-flush">
                {mine.items.map((item, index) => (
                  <li key={`${item.candidate_name}-${index}`} className="list-group-item px-0 d-flex justify-content-between gap-2">
                    <div className="min-w-0">
                      <div className="fw-semibold text-truncate">{item.candidate_name}</div>
                      <div className="small text-muted">{item.job_title || "—"} · referred {formatDate(item.referred_at)}</div>
                    </div>
                    <span className={`badge align-self-start text-bg-${PROGRESS_TONES[item.progress] || "secondary"} ${item.progress === "Closed" ? "border" : ""}`}>{item.progress}</span>
                  </li>
                ))}
              </ul>
            )}
            <div className="small text-muted mt-2">For privacy, you'll see progress but not interview feedback.</div>
          </div></div>
        </div>
      </div>
      {referring && <ReferModal job={referring} onClose={() => setReferring(null)} onDone={(message) => { setNotice(message); void load(); }} />}
    </section>
  );
}
