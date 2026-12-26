import { useCallback, useEffect, useState } from "react";
import { listCandidates, listJobs } from "../../services/recruitmentApi.js";
import { ContactLinks, EmptyState, StageBadge, StatusBadge } from "./shared.jsx";
import { formatCtc, formatDate, formatExperience } from "./format.js";
import CandidateFormModal from "./CandidateFormModal.jsx";
import ImportCandidatesModal from "./ImportCandidatesModal.jsx";
import SubmissionsReview from "./SubmissionsReview.jsx";
import Pagination from "../Pagination.jsx";

export default function CandidatesTab({ lookups, onOpenCandidate, refreshKey, onChanged }) {
  const [filters, setFilters] = useState({ q: "", source: "", job_id: "", stage: "", status: "" });
  const [page, setPage] = useState(1);
  const [data, setData] = useState({ items: [], total: 0, page_size: 25 });
  const [jobs, setJobs] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [adding, setAdding] = useState(false);
  const [importing, setImporting] = useState(false);

  useEffect(() => {
    listJobs({ status: "all" }).then((result) => setJobs(result.items || [])).catch(() => setJobs([]));
  }, [refreshKey]);

  const load = useCallback(async (signal) => {
    setLoading(true);
    try {
      setData(await listCandidates({ ...filters, q: filters.q.trim(), page, page_size: 25 }, { signal }));
      setError("");
    } catch (loadError) {
      if (loadError?.name !== "AbortError") setError(loadError.message);
    } finally {
      setLoading(false);
    }
  }, [filters, page]);

  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => void load(controller.signal), 250);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [load, refreshKey]);

  const setFilter = (field) => (event) => { setPage(1); setFilters((current) => ({ ...current, [field]: event.target.value })); };

  return (
    <div className="card border-0 shadow-sm">
      <div className="card-body p-3 p-md-4">
        <SubmissionsReview onOpenCandidate={onOpenCandidate} onChanged={onChanged} refreshKey={refreshKey} />
        <div className="d-flex flex-wrap justify-content-between gap-2 mb-3">
          <div className="d-flex flex-wrap gap-2">
            <input aria-label="Search candidates" className="form-control form-control-sm" style={{ minWidth: 220 }} placeholder="Name, mobile, email, company, skill"
              value={filters.q} onChange={setFilter("q")} />
            <select aria-label="Filter by job" className="form-select form-select-sm w-auto" value={filters.job_id} onChange={setFilter("job_id")}>
              <option value="">All jobs</option>
              {jobs.map((job) => <option key={job.id} value={job.id}>{job.job_code} · {job.title}</option>)}
            </select>
            <select aria-label="Filter by stage" className="form-select form-select-sm w-auto" value={filters.stage} onChange={setFilter("stage")}>
              <option value="">All stages</option>
              {lookups.stages.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
            </select>
            <select aria-label="Filter by status" className="form-select form-select-sm w-auto" value={filters.status} onChange={setFilter("status")}>
              <option value="">Any status</option>
              {lookups.application_statuses.map((item) => <option key={item.key} value={item.key}>{item.label}</option>)}
            </select>
            <select aria-label="Filter by source" className="form-select form-select-sm w-auto" value={filters.source} onChange={setFilter("source")}>
              <option value="">All sources</option>
              {lookups.sources.map((source) => <option key={source} value={source}>{source}</option>)}
            </select>
          </div>
          <div className="d-flex gap-2">
            <button type="button" className="btn btn-outline-primary btn-sm" onClick={() => setImporting(true)}><i className="bi bi-file-earmark-spreadsheet me-1" aria-hidden="true" />Import</button>
            <button type="button" className="btn btn-primary btn-sm" onClick={() => setAdding(true)}><i className="bi bi-person-plus me-1" aria-hidden="true" />Add candidate</button>
          </div>
        </div>
        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        <div className="small text-muted mb-2">{data.total} candidate{data.total === 1 ? "" : "s"}</div>
        <div className="table-responsive">
          <table className="table align-middle mb-0 recruitment-table">
            <thead>
              <tr>
                <th scope="col">Candidate</th>
                <th scope="col">Contact</th>
                <th scope="col">Experience</th>
                <th scope="col">CTC (cur. / exp.)</th>
                <th scope="col">Jobs</th>
                <th scope="col">Source</th>
                <th scope="col">Added</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((candidate) => (
                <tr key={candidate.id} className="recruitment-row" onClick={() => onOpenCandidate(candidate.id, candidate.applications[0]?.id)}>
                  <td>
                    <div className="fw-semibold">{candidate.name} {candidate.resume && <i className="bi bi-paperclip text-muted" title="Resume uploaded" aria-label="Resume uploaded" />}</div>
                    <div className="small text-muted">{[candidate.current_designation, candidate.current_company].filter(Boolean).join(" · ") || "—"}</div>
                  </td>
                  <td onClick={(event) => event.stopPropagation()}><ContactLinks mobile={candidate.mobile} email={candidate.email} /></td>
                  <td className="small">{formatExperience(candidate.total_experience)}<div className="text-muted">NP {candidate.notice_period_days ?? "—"} days</div></td>
                  <td className="small">{formatCtc(candidate.current_ctc)} / {formatCtc(candidate.expected_ctc)}</td>
                  <td className="small">
                    {candidate.applications.length === 0 ? <span className="text-muted">Talent pool</span> : candidate.applications.map((app) => (
                      <div key={app.id} className="text-nowrap">{app.job_code} <StageBadge stage={app.stage} label={app.stage_label} /> <StatusBadge status={app.status} label={app.status_label} /></div>
                    ))}
                  </td>
                  <td className="small">{candidate.source}{candidate.source_detail ? <div className="text-muted">{candidate.source_detail}</div> : null}</td>
                  <td className="small">{formatDate(candidate.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {!loading && data.items.length === 0 && <EmptyState icon="people">No candidates match these filters.</EmptyState>}
        </div>
        <Pagination page={page} totalItems={data.total || 0} pageSize={data.page_size || 25} onPageChange={setPage} />
      </div>
      {importing && <ImportCandidatesModal lookups={lookups} onClose={() => setImporting(false)} onImported={() => onChanged()} />}
      {adding && <CandidateFormModal lookups={lookups} onClose={() => setAdding(false)} onSaved={() => onChanged()} onOpenCandidate={onOpenCandidate} />}
    </div>
  );
}
