import { useCallback, useEffect, useState } from "react";
import { downloadReport, getReport, listJobs } from "../../services/recruitmentApi.js";
import { EmptyState } from "./shared.jsx";
import { formatCtc, orgLocalInput } from "./format.js";

function isoDaysAgo(days) {
  const today = orgLocalInput().slice(0, 10);
  const [year, month, day] = today.split("-").map(Number);
  return new Date(Date.UTC(year, month - 1, day - days)).toISOString().slice(0, 10);
}

const RANGES = [["30", "Last 30 days"], ["90", "Last 90 days"], ["180", "Last 6 months"], ["365", "Last 12 months"], ["custom", "Custom"]];
const pct = (value) => (value === null || value === undefined ? "—" : `${value}%`);
const num = (value, suffix = "") => (value === null || value === undefined ? "—" : `${value}${suffix}`);

/**
 * Single-series horizontal bar chart. One hue (validated slot 1), bars <= 24px
 * with a 4px rounded data end, value at the tip in text ink, a tooltip on
 * hover/focus, and a table view toggle so the numbers are never chart-only.
 */
function BarChart({ title, rows, valueLabel, tableColumns, empty = "No data for this period." }) {
  const [asTable, setAsTable] = useState(false);
  const [hover, setHover] = useState(null);
  const max = Math.max(0, ...rows.map((row) => row.value || 0));
  return (
    <section className="card border-0 shadow-sm h-100 viz-root">
      <div className="card-body p-3">
        <div className="d-flex justify-content-between align-items-center mb-2">
          <h2 className="h6 mb-0">{title}</h2>
          {rows.length > 0 && (
            <button type="button" className="btn btn-sm btn-link p-0" onClick={() => setAsTable((value) => !value)} aria-pressed={asTable}>
              {asTable ? "Show chart" : "Show table"}
            </button>
          )}
        </div>
        {!rows.length ? <div className="small text-muted py-3">{empty}</div> : asTable ? (
          <div className="table-responsive">
            <table className="table table-sm mb-0">
              <thead><tr>{tableColumns.map((column) => <th key={column.key} scope="col" className={column.numeric ? "text-end" : ""}>{column.label}</th>)}</tr></thead>
              <tbody>{rows.map((row) => <tr key={row.key}>{tableColumns.map((column) => <td key={column.key} className={column.numeric ? "text-end" : ""}>{column.render(row)}</td>)}</tr>)}</tbody>
            </table>
          </div>
        ) : (
          <div className="viz-bars" role="list" aria-label={`${title} (${valueLabel})`} onMouseLeave={() => setHover(null)}>
            {rows.map((row, index) => {
              const width = max > 0 ? Math.max((row.value / max) * 100, row.value > 0 ? 1.5 : 0) : 0;
              return (
                <div key={row.key} className="viz-bar-row" role="listitem" tabIndex={0} aria-label={`${row.label}: ${row.display}${row.tooltip ? `. ${row.tooltip}` : ""}`}
                  onMouseEnter={() => setHover(row.key)} onFocus={() => setHover(row.key)} onBlur={() => setHover(null)}>
                  <span className="viz-bar-label text-truncate" title={row.label}>{row.label}</span>
                  <span className="viz-bar-track">
                    <span className="viz-bar-area">
                      <span className={`viz-bar ${hover && hover !== row.key ? "is-dimmed" : ""}`} style={{ width: `${width}%` }} />
                      <span className="viz-bar-value" style={{ left: `${width}%` }}>{row.display}</span>
                      {hover === row.key && row.tooltip && (
                        <span className={`viz-tooltip ${index < 2 ? "is-below" : ""}`} role="tooltip" style={{ left: `${Math.min(width, 60)}%` }}>
                          <strong>{row.label}</strong><br />{row.tooltip}
                        </span>
                      )}
                    </span>
                  </span>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </section>
  );
}

function Tile({ label, value, hint }) {
  return (
    <div className="col-6 col-md-4 col-xl-2">
      <div className="card border-0 shadow-sm h-100"><div className="card-body p-3">
        <div className="small text-muted">{label}</div>
        <div className="fs-3 fw-semibold">{value}</div>
        {hint && <div className="small text-muted">{hint}</div>}
      </div></div>
    </div>
  );
}

function Table({ title, columns, rows, empty }) {
  return (
    <section className="card border-0 shadow-sm">
      <div className="card-body p-3">
        <h2 className="h6">{title}</h2>
        {!rows.length ? <div className="small text-muted">{empty || "No data for this period."}</div> : (
          <div className="table-responsive">
            <table className="table table-sm align-middle mb-0">
              <thead><tr>{columns.map((column) => <th key={column.key} scope="col" className={column.numeric ? "text-end" : ""}>{column.label}</th>)}</tr></thead>
              <tbody>{rows.map((row, index) => <tr key={row.key || index}>{columns.map((column) => <td key={column.key} className={column.numeric ? "text-end" : ""}>{column.render(row)}</td>)}</tr>)}</tbody>
            </table>
          </div>
        )}
      </div>
    </section>
  );
}

export default function ReportsTab() {
  const [range, setRange] = useState("90");
  const [start, setStart] = useState(isoDaysAgo(89));
  const [end, setEnd] = useState(isoDaysAgo(0));
  const [jobId, setJobId] = useState("");
  const [department, setDepartment] = useState("");
  const [jobs, setJobs] = useState([]);
  const [report, setReport] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [exporting, setExporting] = useState(false);

  useEffect(() => { listJobs({ status: "all" }).then((data) => setJobs(data.items || [])).catch(() => setJobs([])); }, []);
  const params = { start, end, job_id: jobId, department };
  const load = useCallback(async (signal) => {
    setLoading(true);
    try { setReport(await getReport({ start, end, job_id: jobId, department }, { signal })); setError(""); }
    catch (loadError) { if (loadError?.name !== "AbortError") setError(loadError.message); }
    finally { setLoading(false); }
  }, [start, end, jobId, department]);
  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const pickRange = (value) => {
    setRange(value);
    if (value !== "custom") { setStart(isoDaysAgo(Number(value) - 1)); setEnd(isoDaysAgo(0)); }
  };

  const headline = report?.headline;
  return (
    <div className="d-grid gap-3">
      <div className="d-flex flex-wrap gap-2 align-items-end">
        <div>
          <label className="form-label small mb-1" htmlFor="report-range">Period</label>
          <select id="report-range" className="form-select form-select-sm" value={range} onChange={(event) => pickRange(event.target.value)}>
            {RANGES.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
          </select>
        </div>
        {range === "custom" && <>
          <div><label className="form-label small mb-1" htmlFor="report-start">From</label><input id="report-start" type="date" className="form-control form-control-sm" value={start} max={end} onChange={(event) => setStart(event.target.value)} /></div>
          <div><label className="form-label small mb-1" htmlFor="report-end">To</label><input id="report-end" type="date" className="form-control form-control-sm" value={end} min={start} onChange={(event) => setEnd(event.target.value)} /></div>
        </>}
        <div>
          <label className="form-label small mb-1" htmlFor="report-job">Job</label>
          <select id="report-job" className="form-select form-select-sm" value={jobId} onChange={(event) => setJobId(event.target.value)}>
            <option value="">All jobs</option>
            {jobs.map((job) => <option key={job.id} value={job.id}>{job.job_code} · {job.title}</option>)}
          </select>
        </div>
        <div>
          <label className="form-label small mb-1" htmlFor="report-department">Department</label>
          <select id="report-department" className="form-select form-select-sm" value={department} onChange={(event) => setDepartment(event.target.value)}>
            <option value="">All departments</option>
            {(report?.departments || []).map((name) => <option key={name} value={name}>{name}</option>)}
          </select>
        </div>
        <button type="button" className="btn btn-sm btn-outline-primary ms-auto" disabled={exporting}
          onClick={async () => { setExporting(true); try { await downloadReport(params); } catch (exportError) { setError(exportError.message); } finally { setExporting(false); } }}>
          <i className="bi bi-file-earmark-excel me-1" aria-hidden="true" />{exporting ? "Exporting..." : "Export to Excel"}
        </button>
      </div>
      <p className="small text-muted mb-0">Covers applications created in the period. Calls and interviews are counted when they happened in the period.</p>
      {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
      {loading && !report && <div className="text-center py-5"><span className="spinner-border" role="status" aria-label="Loading report" /></div>}
      {report && (
        <div className={`d-grid gap-3 ${loading ? "opacity-50" : ""}`} aria-busy={loading}>
          <div className="row g-3">
            <Tile label="Applications" value={headline.applications} />
            <Tile label="Hires" value={headline.hires} hint={headline.hire_rate !== null ? `${headline.hire_rate}% of applications` : null} />
            <Tile label="Median time to hire" value={num(headline.median_time_to_hire_days, " d")} hint={report.time_to_hire.average !== null ? `Average ${report.time_to_hire.average} d` : null} />
            <Tile label="Offer acceptance" value={pct(headline.offer_acceptance_rate)} hint={`${report.offers.accepted} of ${report.offers.accepted + report.offers.declined + report.offers.expired} answered`} />
            <Tile label="Interviews held" value={headline.interviews} />
            <Tile label="Open jobs" value={headline.open_jobs} />
          </div>
          {headline.applications === 0 && <EmptyState icon="bar-chart">No applications were created in this period.</EmptyState>}
          <div className="row g-3">
            <div className="col-12 col-xl-6">
              <BarChart title="Hiring funnel" valueLabel="candidates reaching each stage"
                rows={report.funnel.map((row) => ({
                  key: row.key, label: row.label, value: row.reached,
                  display: row.key === "applied" ? `${row.reached}` : `${row.reached} · ${pct(row.of_applied)}`,
                  tooltip: `${row.reached} reached this stage · ${pct(row.of_applied)} of applied · ${pct(row.from_previous)} from the previous stage`,
                }))}
                tableColumns={[
                  { key: "stage", label: "Stage", render: (row) => row.label },
                  { key: "reached", label: "Reached", numeric: true, render: (row) => row.value },
                  { key: "pct", label: "% of applied", numeric: true, render: (row) => pct(report.funnel.find((item) => item.key === row.key).of_applied) },
                  { key: "prev", label: "% from previous", numeric: true, render: (row) => pct(report.funnel.find((item) => item.key === row.key).from_previous) },
                ]} />
            </div>
            <div className="col-12 col-xl-6">
              <BarChart title="Average days in each stage" valueLabel="average days before moving on" empty="No stage changes in this period yet."
                rows={report.stage_durations.map((row) => ({
                  key: row.key, label: row.label, value: row.average, display: `${row.average} d`,
                  tooltip: `Average ${row.average} d · median ${row.median} d · fastest ${row.fastest} d · slowest ${row.slowest} d · ${row.count} candidates`,
                }))}
                tableColumns={[
                  { key: "stage", label: "Stage", render: (row) => row.label },
                  { key: "avg", label: "Average days", numeric: true, render: (row) => row.value },
                  { key: "n", label: "Candidates", numeric: true, render: (row) => report.stage_durations.find((item) => item.key === row.key).count },
                ]} />
            </div>
            <div className="col-12 col-xl-6">
              <BarChart title="Applications by source" valueLabel="applications"
                rows={report.sources.map((row) => ({
                  key: row.source, label: row.source, value: row.applications, display: `${row.applications}`,
                  tooltip: `${row.applications} applications · ${row.shortlisted} shortlisted (${pct(row.shortlist_rate)}) · ${row.joined} hired (${pct(row.hire_rate)})`,
                }))}
                tableColumns={[
                  { key: "source", label: "Source", render: (row) => row.label },
                  { key: "apps", label: "Applications", numeric: true, render: (row) => row.value },
                  { key: "short", label: "Shortlist rate", numeric: true, render: (row) => pct(report.sources.find((item) => item.source === row.key).shortlist_rate) },
                  { key: "hire", label: "Hire rate", numeric: true, render: (row) => pct(report.sources.find((item) => item.source === row.key).hire_rate) },
                ]} />
            </div>
            <div className="col-12 col-xl-6">
              <section className="card border-0 shadow-sm h-100"><div className="card-body p-3">
                <h2 className="h6">Offers</h2>
                <dl className="row small mb-2">
                  {[["Offers made", report.offers.made], ["Accepted", report.offers.accepted], ["Declined", report.offers.declined], ["Expired", report.offers.expired],
                    ["Awaiting candidate", report.offers.awaiting_response], ["Awaiting HOD approval", report.offers.awaiting_approval],
                    ["Joined after accepting", report.offers.joined_after_acceptance], ["Dropped after accepting", report.offers.dropped_after_acceptance],
                    ["Above budget", report.offers.over_budget], ["Average accepted CTC", formatCtc(report.offers.average_accepted_ctc)]].map(([label, value]) => (
                    <div key={label} className="col-6 d-flex justify-content-between border-bottom py-1"><dt className="fw-normal text-muted">{label}</dt><dd className="mb-0 fw-semibold">{value ?? "—"}</dd></div>
                  ))}
                </dl>
                {report.offers.decline_reasons.length > 0 && (
                  <div className="small"><span className="text-muted">Why candidates declined:</span> {report.offers.decline_reasons.map((item) => `${item.reason} (${item.count})`).join(", ")}</div>
                )}
              </div></section>
            </div>
          </div>
          <Table title="Recruiter activity" rows={report.recruiters.map((row, index) => ({ ...row, key: row.user?.id || index }))} columns={[
            { key: "name", label: "Recruiter", render: (row) => row.user?.name || "—" },
            { key: "candidates", label: "Candidates owned", numeric: true, render: (row) => row.candidates },
            { key: "calls", label: "Calls", numeric: true, render: (row) => row.calls },
            { key: "connect", label: "Connect rate", numeric: true, render: (row) => pct(row.connect_rate) },
            { key: "short", label: "Shortlisted", numeric: true, render: (row) => row.shortlisted },
            { key: "joined", label: "Hired", numeric: true, render: (row) => row.joined },
          ]} />
          <Table title="Interview panel" empty="No interviews in this period." rows={report.interviewers.map((row) => ({ ...row, key: row.user?.id }))} columns={[
            { key: "name", label: "Panelist", render: (row) => row.user?.name || "—" },
            { key: "interviews", label: "Interviews", numeric: true, render: (row) => row.interviews },
            { key: "submitted", label: "Feedback given", numeric: true, render: (row) => row.feedback_submitted },
            { key: "pending", label: "Feedback pending", numeric: true, render: (row) => row.feedback_pending ? <span className="text-danger fw-semibold">{row.feedback_pending}</span> : 0 },
            { key: "turnaround", label: "Avg feedback time", numeric: true, render: (row) => num(row.avg_turnaround_hours, " h") },
            { key: "score", label: "Avg score given", numeric: true, render: (row) => num(row.avg_score_given) },
            { key: "hire", label: "Recommends hire", numeric: true, render: (row) => pct(row.hire_recommendation_rate) },
          ]} />
          <div className="row g-3">
            <div className="col-12 col-xl-5">
              <Table title="Why candidates left the pipeline" empty="No rejections or withdrawals in this period." rows={report.closure_reasons} columns={[
                { key: "status", label: "Outcome", render: (row) => row.status },
                { key: "reason", label: "Reason", render: (row) => row.reason },
                { key: "count", label: "Candidates", numeric: true, render: (row) => row.count },
              ]} />
            </div>
            <div className="col-12 col-xl-7">
              <Table title="Jobs" rows={report.jobs.map((row) => ({ ...row, key: row.id }))} columns={[
                { key: "title", label: "Job", render: (row) => <><span className="fw-semibold">{row.title}</span> <span className="small text-muted">{row.job_code}</span></> },
                { key: "status", label: "Status", render: (row) => row.status },
                { key: "filled", label: "Filled", numeric: true, render: (row) => `${row.filled}/${row.openings}` },
                { key: "apps", label: "Applications", numeric: true, render: (row) => row.applications_in_range },
                { key: "open", label: "Days open", numeric: true, render: (row) => num(row.days_open) },
                { key: "fill", label: "Time to fill", numeric: true, render: (row) => num(row.time_to_fill_days, " d") },
              ]} />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
