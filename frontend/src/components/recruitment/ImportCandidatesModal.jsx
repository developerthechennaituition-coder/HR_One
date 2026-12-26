import { useEffect, useState } from "react";
import { commitImport, downloadImportTemplate, listJobs, previewImport } from "../../services/recruitmentApi.js";
import { Modal } from "./shared.jsx";
import { formatCtc } from "./format.js";

const STATUS = {
  new: { label: "New", tone: "success" },
  existing: { label: "Already exists", tone: "warning" },
  error: { label: "Problem", tone: "danger" },
};

export default function ImportCandidatesModal({ lookups, onClose, onImported }) {
  const [file, setFile] = useState(null);
  const [source, setSource] = useState("Naukri");
  const [jobs, setJobs] = useState([]);
  const [jobId, setJobId] = useState("");
  const [addExisting, setAddExisting] = useState(true);
  const [preview, setPreview] = useState(null);
  const [filter, setFilter] = useState("all");
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => { listJobs({ status: "open" }).then((data) => setJobs(data.items || [])).catch(() => setJobs([])); }, []);

  const runPreview = async (event) => {
    event.preventDefault();
    if (!file) return;
    setBusy(true);
    setError("");
    setResult(null);
    try { setPreview(await previewImport(file, source)); } catch (previewError) { setError(previewError.message); setPreview(null); } finally { setBusy(false); }
  };
  const runImport = async () => {
    setBusy(true);
    setError("");
    try {
      const outcome = await commitImport({ rows: preview.rows.map((row) => row.fields), job_id: jobId || null, default_source: source, add_existing_to_job: addExisting });
      setResult(outcome);
      onImported?.();
    } catch (importError) { setError(importError.message); } finally { setBusy(false); }
  };

  const rows = (preview?.rows || []).filter((row) => filter === "all" || row.status === filter);
  const importable = preview ? preview.summary.new + (jobId && addExisting ? preview.summary.existing : 0) : 0;
  return (
    <Modal title="Import candidates" subtitle="From an Excel (.xlsx) or CSV file — Naukri / Indeed exports work too" onClose={onClose} size="xl" labelId="import-title"
      footer={result ? <button type="button" className="btn btn-primary" onClick={onClose}>Done</button> : <>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        {preview && <button type="button" className="btn btn-primary" disabled={busy || importable === 0} onClick={runImport}>{busy ? "Importing..." : `Import ${importable} candidate${importable === 1 ? "" : "s"}`}</button>}
      </>}>
      <div className="d-grid gap-3">
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        {result ? (
          <div className="alert alert-success mb-0" role="status">
            <div className="fw-semibold">Import finished</div>
            <ul className="mb-0">
              <li>{result.created} new candidate{result.created === 1 ? "" : "s"} created</li>
              {jobId && <li>{result.added_to_job} added to the selected job</li>}
              {result.skipped > 0 && <li>{result.skipped} skipped (already existed)</li>}
              {result.errors.length > 0 && <li>{result.errors.length} row{result.errors.length === 1 ? "" : "s"} had problems and were not imported</li>}
            </ul>
          </div>
        ) : (
          <form onSubmit={runPreview} className="row g-2 align-items-end">
            <div className="col-12 col-md-5">
              <label className="form-label small mb-1" htmlFor="import-file">File</label>
              <input id="import-file" type="file" className="form-control form-control-sm" accept=".xlsx,.csv" onChange={(event) => { setFile(event.target.files?.[0] || null); setPreview(null); }} />
            </div>
            <div className="col-6 col-md-3">
              <label className="form-label small mb-1" htmlFor="import-source">Source (when not in the file)</label>
              <select id="import-source" className="form-select form-select-sm" value={source} onChange={(event) => { setSource(event.target.value); setPreview(null); }}>
                {lookups.sources.map((item) => <option key={item} value={item}>{item}</option>)}
              </select>
            </div>
            <div className="col-6 col-md-4 d-flex gap-2">
              <button type="submit" className="btn btn-sm btn-primary" disabled={!file || busy}>{busy && !preview ? "Reading..." : "Preview"}</button>
              <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => downloadImportTemplate().catch((downloadError) => setError(downloadError.message))}>
                <i className="bi bi-download me-1" aria-hidden="true" />Template
              </button>
            </div>
          </form>
        )}
        {preview && !result && (
          <>
            <div className="d-flex flex-wrap gap-2 align-items-center">
              {[["all", `All ${preview.rows.length}`], ["new", `New ${preview.summary.new}`], ["existing", `Already exist ${preview.summary.existing}`], ["error", `Problems ${preview.summary.error}`]].map(([key, label]) => (
                <button key={key} type="button" className={`btn btn-sm ${filter === key ? "btn-secondary" : "btn-outline-secondary"}`} aria-pressed={filter === key} onClick={() => setFilter(key)}>{label}</button>
              ))}
              <span className="small text-muted ms-auto">Columns used: {preview.recognised_columns.join(", ")}{preview.ignored_columns.length ? ` · ignored: ${preview.ignored_columns.join(", ")}` : ""}</span>
            </div>
            <div className="row g-2">
              <div className="col-12 col-md-6">
                <label className="form-label small mb-1" htmlFor="import-job">Add to job (optional)</label>
                <select id="import-job" className="form-select form-select-sm" value={jobId} onChange={(event) => setJobId(event.target.value)}>
                  <option value="">Talent pool only</option>
                  {jobs.map((job) => <option key={job.id} value={job.id}>{job.job_code} · {job.title}</option>)}
                </select>
              </div>
              {jobId && (
                <div className="col-12 col-md-6 d-flex align-items-end">
                  <div className="form-check">
                    <input id="import-existing" type="checkbox" className="form-check-input" checked={addExisting} onChange={(event) => setAddExisting(event.target.checked)} />
                    <label className="form-check-label small" htmlFor="import-existing">Also add candidates who already exist to this job</label>
                  </div>
                </div>
              )}
            </div>
            <div className="table-responsive" style={{ maxHeight: 360 }}>
              <table className="table table-sm align-middle mb-0">
                <thead className="sticky-top bg-body"><tr><th scope="col">Row</th><th scope="col">Status</th><th scope="col">Name</th><th scope="col">Mobile</th><th scope="col">Email</th><th scope="col">Exp.</th><th scope="col">CTC (cur/exp)</th><th scope="col">Notice</th></tr></thead>
                <tbody>
                  {rows.map((row) => (
                    <tr key={row.row} className={row.status === "error" ? "table-danger" : ""}>
                      <td>{row.row}</td>
                      <td>
                        <span className={`badge text-bg-${STATUS[row.status].tone}`}>{STATUS[row.status].label}</span>
                        {row.duplicate_of && <div className="small text-muted">{row.duplicate_of.name}</div>}
                        {row.errors.map((message) => <div key={message} className="small text-danger">{message}</div>)}
                      </td>
                      <td>{row.fields.name || "—"}</td>
                      <td>{row.fields.mobile || "—"}</td>
                      <td className="small">{row.fields.email || "—"}</td>
                      <td>{row.fields.total_experience ?? "—"}</td>
                      <td className="small">{formatCtc(row.fields.current_ctc)} / {formatCtc(row.fields.expected_ctc)}</td>
                      <td>{row.fields.notice_period_days != null ? `${row.fields.notice_period_days}d` : "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}
      </div>
    </Modal>
  );
}
