import { useEffect, useMemo, useState } from "react";
import { applyForJob, getCareerJob, listCareerJobs } from "../services/careersApi.js";

function experience(job) {
  if (job.experience_min == null && job.experience_max == null) return null;
  if (job.experience_max == null) return `${job.experience_min}+ yrs`;
  return `${job.experience_min ?? 0}–${job.experience_max} yrs`;
}

function ApplyForm({ job, onApplied }) {
  const [form, setForm] = useState({ name: "", mobile: "", email: "", current_company: "", total_experience: "", notice_period_days: "", current_location: "", website: "" });
  const [resume, setResume] = useState(null);
  const [consent, setConsent] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const set = (field) => (event) => setForm((current) => ({ ...current, [field]: event.target.value }));
  const submit = async (event) => {
    event.preventDefault();
    if (!resume) { setError("Please attach your resume."); return; }
    setBusy(true);
    setError("");
    try {
      const result = await applyForJob(job.job_code, { ...Object.fromEntries(Object.entries(form).map(([key, value]) => [key, value.trim()])), consent }, resume);
      onApplied(result.message);
    } catch (applyError) { setError(applyError.message); } finally { setBusy(false); }
  };
  return (
    <form onSubmit={submit} className="d-grid gap-2" aria-label={`Apply for ${job.title}`}>
      {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
      <div className="row g-2">
        <div className="col-12"><label className="form-label small mb-1" htmlFor="ap-name">Full name *</label>
          <input id="ap-name" className="form-control" required minLength={2} maxLength={120} autoComplete="name" value={form.name} onChange={set("name")} /></div>
        <div className="col-12 col-sm-6"><label className="form-label small mb-1" htmlFor="ap-mobile">Mobile *</label>
          <input id="ap-mobile" className="form-control" required inputMode="tel" maxLength={20} autoComplete="tel" value={form.mobile} onChange={set("mobile")} /></div>
        <div className="col-12 col-sm-6"><label className="form-label small mb-1" htmlFor="ap-email">Email *</label>
          <input id="ap-email" type="email" className="form-control" required maxLength={160} autoComplete="email" value={form.email} onChange={set("email")} /></div>
        <div className="col-12 col-sm-6"><label className="form-label small mb-1" htmlFor="ap-company">Current company</label>
          <input id="ap-company" className="form-control" maxLength={150} autoComplete="organization" value={form.current_company} onChange={set("current_company")} /></div>
        <div className="col-6 col-sm-3"><label className="form-label small mb-1" htmlFor="ap-exp">Experience (yrs)</label>
          <input id="ap-exp" type="number" min="0" max="60" step="0.5" className="form-control" value={form.total_experience} onChange={set("total_experience")} /></div>
        <div className="col-6 col-sm-3"><label className="form-label small mb-1" htmlFor="ap-notice">Notice (days)</label>
          <input id="ap-notice" type="number" min="0" max="365" className="form-control" value={form.notice_period_days} onChange={set("notice_period_days")} /></div>
        <div className="col-12 col-sm-6"><label className="form-label small mb-1" htmlFor="ap-location">Current city</label>
          <input id="ap-location" className="form-control" maxLength={150} value={form.current_location} onChange={set("current_location")} /></div>
        <div className="col-12 col-sm-6"><label className="form-label small mb-1" htmlFor="ap-resume">Resume * (PDF, DOC, DOCX · max 5 MB)</label>
          <input id="ap-resume" type="file" className="form-control" required accept=".pdf,.doc,.docx" onChange={(event) => setResume(event.target.files?.[0] || null)} /></div>
        {/* Honeypot: hidden from people, filled by bots. */}
        <div aria-hidden="true" style={{ position: "absolute", left: "-10000px", width: 1, height: 1, overflow: "hidden" }}>
          <label htmlFor="ap-website">Website</label>
          <input id="ap-website" tabIndex={-1} autoComplete="off" value={form.website} onChange={set("website")} />
        </div>
      </div>
      <div className="form-check">
        <input id="ap-consent" type="checkbox" className="form-check-input" checked={consent} onChange={(event) => setConsent(event.target.checked)} required />
        <label className="form-check-label small" htmlFor="ap-consent">
          I agree that my details and resume may be stored and used to evaluate me for this and future openings. I can ask HR to delete them at any time.
        </label>
      </div>
      <div><button type="submit" className="btn btn-primary" disabled={busy || !consent}>{busy ? "Submitting..." : "Submit application"}</button></div>
    </form>
  );
}

export default function Careers() {
  const jobCode = useMemo(() => new URLSearchParams(window.location.search).get("job") || "", []);
  const [company, setCompany] = useState("");
  const [jobs, setJobs] = useState([]);
  const [job, setJob] = useState(null);
  const [query, setQuery] = useState("");
  const [applied, setApplied] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const request = jobCode ? getCareerJob(jobCode).then((data) => { setJob(data.job); setCompany(data.company_name); })
      : listCareerJobs().then((data) => { setJobs(data.items || []); setCompany(data.company_name); });
    request.catch((loadError) => setError(loadError.message)).finally(() => setLoading(false));
  }, [jobCode]);
  useEffect(() => { document.title = job ? `${job.title} — Careers` : `Careers${company ? ` at ${company}` : ""}`; }, [job, company]);

  const term = query.trim().toLowerCase();
  const visible = jobs.filter((item) => !term || [item.title, item.department_name, item.location, ...(item.skills || [])].some((value) => String(value || "").toLowerCase().includes(term)));
  return (
    <main className="min-vh-100 bg-body-tertiary py-4">
      <div className="container" style={{ maxWidth: 960 }}>
        <header className="mb-4">
          <a href="/careers" className="small text-decoration-none">{company || "Careers"}</a>
          <h1 className="h2 mb-1">{job ? job.title : "Join our team"}</h1>
          {!job && <p className="text-muted mb-0">Explore open positions and apply in a couple of minutes.</p>}
        </header>
        {error && <div className="alert alert-warning" role="alert">{error} <a href="/careers">See all open positions</a></div>}
        {loading && <div className="text-center py-5"><span className="spinner-border" role="status" aria-label="Loading" /></div>}
        {!loading && !jobCode && (
          <>
            <input aria-label="Search positions" className="form-control mb-3" placeholder="Search by role, skill or location" value={query} onChange={(event) => setQuery(event.target.value)} />
            {!visible.length ? <div className="text-center text-muted py-5">No open positions right now. Please check back soon.</div> : (
              <div className="d-grid gap-2">
                {visible.map((item) => (
                  <a key={item.id} href={`/careers?job=${encodeURIComponent(item.job_code)}`} className="card border-0 shadow-sm text-decoration-none text-body">
                    <div className="card-body d-flex flex-wrap justify-content-between gap-2">
                      <div>
                        <h2 className="h5 mb-1">{item.title}</h2>
                        <div className="text-muted small">{[item.department_name, item.location, item.work_mode, item.employment_type, experience(item)].filter(Boolean).join(" · ")}</div>
                        {item.skills?.length > 0 && <div className="d-flex flex-wrap gap-1 mt-2">{item.skills.slice(0, 6).map((skill) => <span key={skill} className="badge text-bg-light border">{skill}</span>)}</div>}
                      </div>
                      <span className="btn btn-outline-primary btn-sm align-self-center">View &amp; apply</span>
                    </div>
                  </a>
                ))}
              </div>
            )}
          </>
        )}
        {job && (
          <div className="row g-3">
            <div className="col-12 col-lg-7">
              <section className="card border-0 shadow-sm"><div className="card-body p-3 p-md-4">
                <div className="text-muted mb-2">{[job.department_name, job.location, job.work_mode, job.employment_type, experience(job)].filter(Boolean).join(" · ")}</div>
                {job.skills?.length > 0 && <div className="d-flex flex-wrap gap-1 mb-3">{job.skills.map((skill) => <span key={skill} className="badge text-bg-light border">{skill}</span>)}</div>}
                <div style={{ whiteSpace: "pre-wrap" }}>{job.description || "Details will be shared during the process."}</div>
              </div></section>
            </div>
            <div className="col-12 col-lg-5">
              <section className="card border-0 shadow-sm"><div className="card-body p-3 p-md-4">
                <h2 className="h5">Apply now</h2>
                {applied ? <div className="alert alert-success mb-0" role="status">{applied}</div> : <ApplyForm job={job} onApplied={setApplied} />}
              </div></section>
            </div>
          </div>
        )}
      </div>
    </main>
  );
}
