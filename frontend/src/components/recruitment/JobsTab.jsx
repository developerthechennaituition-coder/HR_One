import { useCallback, useEffect, useState } from "react";
import { changeJobStatus, getJob, listJobs } from "../../services/recruitmentApi.js";
import { EmptyState, Modal } from "./shared.jsx";
import { formatCtc, formatDate } from "./format.js";
import JobFormModal from "./JobFormModal.jsx";
import JobPipeline from "./JobPipeline.jsx";

const STATUS_TONES = { draft: "secondary", open: "success", on_hold: "warning", closed: "dark", filled: "primary" };
const PRIORITY_TONES = { Low: "secondary", Medium: "info", High: "warning", Critical: "danger" };
const SELECTED_JOB_KEY = "hrms_recruitment_job_id";

function JobStatusModal({ job, lookups, onClose, onSaved }) {
  const options = lookups.job_statuses.filter((item) => item.key !== job.status && item.key !== "filled");
  const [status, setStatus] = useState(options[0]?.key || "open");
  const [remark, setRemark] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      onSaved(await changeJobStatus(job.id, { status, remark: remark.trim() || null }));
      onClose();
    } catch (saveError) {
      setError(saveError.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal title={`Change status · ${job.job_code}`} subtitle={job.title} onClose={onClose} size="" labelId="job-status-title"
      footer={<>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="job-status-form" className="btn btn-primary" disabled={busy}>{busy ? "Saving..." : "Save"}</button>
      </>}>
      <form id="job-status-form" onSubmit={submit} className="d-grid gap-3">
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        <div>
          <label className="form-label" htmlFor="job-status-select">New status</label>
          <select id="job-status-select" className="form-select" value={status} onChange={(event) => setStatus(event.target.value)}>
            {options.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
          </select>
        </div>
        <div>
          <label className="form-label" htmlFor="job-status-remark">Remark {["on_hold", "closed"].includes(status) && <span className="text-danger">*</span>}</label>
          <textarea id="job-status-remark" className="form-control" rows={3} maxLength={500} value={remark} required={["on_hold", "closed"].includes(status)} onChange={(event) => setRemark(event.target.value)} />
        </div>
      </form>
    </Modal>
  );
}

export default function JobsTab({ lookups, onOpenCandidate, refreshKey, onChanged }) {
  const canManage = lookups.current_user.can_manage;
  const [jobs, setJobs] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("open");
  const [search, setSearch] = useState("");
  const [editing, setEditing] = useState(null); // {} for new, job for edit
  const [statusJob, setStatusJob] = useState(null);
  const [selectedJob, setSelectedJob] = useState(null);

  const load = useCallback(async (signal) => {
    setLoading(true);
    try {
      const data = await listJobs({ status, q: search.trim() }, { signal });
      setJobs(data.items || []);
      setError("");
    } catch (loadError) {
      if (loadError?.name !== "AbortError") setError(loadError.message);
    } finally {
      setLoading(false);
    }
  }, [status, search]);

  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => void load(controller.signal), 250);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [load, refreshKey]);

  // Restore the open pipeline across refreshes of the page.
  useEffect(() => {
    const savedId = sessionStorage.getItem(SELECTED_JOB_KEY);
    if (savedId) getJob(savedId).then(setSelectedJob).catch(() => sessionStorage.removeItem(SELECTED_JOB_KEY));
  }, []);
  useEffect(() => {
    if (!selectedJob) return;
    getJob(selectedJob.id).then(setSelectedJob).catch(() => {});
  }, [refreshKey]); // eslint-disable-line react-hooks/exhaustive-deps

  const openPipeline = (job) => { sessionStorage.setItem(SELECTED_JOB_KEY, job.id); setSelectedJob(job); };
  const closePipeline = () => { sessionStorage.removeItem(SELECTED_JOB_KEY); setSelectedJob(null); };

  const modals = (
    <>
      {editing && <JobFormModal lookups={lookups} job={editing.id ? editing : null} onClose={() => setEditing(null)}
        onSaved={(saved) => { onChanged(); if (selectedJob?.id === saved.id) setSelectedJob(saved); }} />}
      {statusJob && <JobStatusModal job={statusJob} lookups={lookups} onClose={() => setStatusJob(null)} onSaved={() => onChanged()} />}
    </>
  );

  if (selectedJob) {
    return (
      <>
        <JobPipeline job={selectedJob} lookups={lookups} onBack={closePipeline} onOpenCandidate={onOpenCandidate}
          refreshKey={refreshKey} onChanged={onChanged} onEdit={() => setEditing(selectedJob)} />
        {modals}
      </>
    );
  }

  return (
    <div className="card border-0 shadow-sm">
      <div className="card-body p-3 p-md-4">
        <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3">
          <div className="d-flex flex-wrap gap-2">
            <select aria-label="Filter by job status" className="form-select form-select-sm w-auto" value={status} onChange={(event) => setStatus(event.target.value)}>
              <option value="all">All statuses</option>
              {lookups.job_statuses.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
            </select>
            <input aria-label="Search jobs" className="form-control form-control-sm w-auto" placeholder="Search title, code, department" value={search} onChange={(event) => setSearch(event.target.value)} />
          </div>
          {canManage && <button type="button" className="btn btn-primary btn-sm" onClick={() => setEditing({})}><i className="bi bi-plus-lg me-1" aria-hidden="true" />New job</button>}
        </div>
        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        <div className="table-responsive">
          <table className="table align-middle mb-0 recruitment-table">
            <thead>
              <tr>
                <th scope="col">Job</th>
                <th scope="col">Department</th>
                <th scope="col">Openings</th>
                <th scope="col">Pipeline</th>
                <th scope="col">Budget</th>
                <th scope="col">HOD</th>
                <th scope="col">Status</th>
                <th scope="col" className="text-end"><span className="visually-hidden">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {jobs.map((job) => (
                <tr key={job.id} className="recruitment-row" onClick={() => openPipeline(job)}>
                  <td>
                    <div className="fw-semibold">{job.title}</div>
                    <div className="small text-muted">
                      {job.job_code} · <span className={`text-${PRIORITY_TONES[job.priority] || "secondary"}`}>{job.priority}</span>
                      {job.target_date && ` · by ${formatDate(job.target_date)}`}
                    </div>
                  </td>
                  <td>{job.department_name || "—"}<div className="small text-muted">{job.location || ""}</div></td>
                  <td>{job.filled || 0} / {job.openings}</td>
                  <td>
                    <span className="fw-semibold">{job.counts.active}</span> active
                    <div className="small text-muted">{job.counts.hr_round || 0} in HR round · {job.counts.total} total</div>
                  </td>
                  <td className="small">{job.budget_min || job.budget_max ? `${formatCtc(job.budget_min)} – ${formatCtc(job.budget_max)}` : "—"}</td>
                  <td className="small">{job.hod?.name || "—"}</td>
                  <td><span className={`badge text-bg-${STATUS_TONES[job.status] || "secondary"}`}>{job.status_label}</span></td>
                  <td className="text-end" onClick={(event) => event.stopPropagation()}>
                    <div className="d-flex justify-content-end gap-1">
                      <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => openPipeline(job)}>Pipeline</button>
                      {canManage && <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setStatusJob(job)}>Status</button>}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!loading && jobs.length === 0 && (
            <EmptyState icon="briefcase">{canManage ? "No jobs match. Create a job opening to start adding candidates." : "No openings are assigned to you as HOD."}</EmptyState>
          )}
        </div>
      </div>
      {modals}
    </div>
  );
}
