import { useCallback, useEffect, useMemo, useState } from "react";
import { listInterviews, listJobs } from "../../services/recruitmentApi.js";
import { EmptyState } from "./shared.jsx";
import { formatSlot, orgDateKey, orgLocalInput } from "./format.js";
import { InterviewBadges, PanelList, WhereLink } from "./InterviewParts.jsx";

function addDays(dateKey, days) {
  const [year, month, day] = dateKey.split("-").map(Number);
  const value = new Date(Date.UTC(year, month - 1, day + days));
  return value.toISOString().slice(0, 10);
}

function mondayOf(dateKey) {
  const [year, month, day] = dateKey.split("-").map(Number);
  const weekday = new Date(Date.UTC(year, month - 1, day)).getUTCDay();
  return addDays(dateKey, -((weekday + 6) % 7));
}

function dayHeading(dateKey) {
  const [year, month, day] = dateKey.split("-").map(Number);
  return new Intl.DateTimeFormat("en-IN", { timeZone: "UTC", weekday: "long", day: "2-digit", month: "short" }).format(new Date(Date.UTC(year, month - 1, day)));
}

export default function InterviewsTab({ lookups, onOpenCandidate, refreshKey }) {
  const today = orgLocalInput().slice(0, 10);
  const [weekStart, setWeekStart] = useState(() => mondayOf(today));
  const [panelistId, setPanelistId] = useState("");
  const [jobId, setJobId] = useState("");
  const [includeClosed, setIncludeClosed] = useState(false);
  const [jobs, setJobs] = useState([]);
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const weekEnd = addDays(weekStart, 6);

  useEffect(() => {
    listJobs({ status: "all" }).then((result) => setJobs(result.items || [])).catch(() => setJobs([]));
  }, []);

  const load = useCallback(async (signal) => {
    setLoading(true);
    try {
      const result = await listInterviews({ start: weekStart, end: weekEnd, panelist_id: panelistId, job_id: jobId, include_closed: includeClosed || undefined }, { signal });
      setItems(result.items || []);
      setError("");
    } catch (loadError) {
      if (loadError?.name !== "AbortError") setError(loadError.message);
    } finally {
      setLoading(false);
    }
  }, [weekStart, weekEnd, panelistId, jobId, includeClosed]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load, refreshKey]);

  const days = useMemo(() => {
    const grouped = {};
    items.forEach((item) => { (grouped[orgDateKey(item.scheduled_start)] ||= []).push(item); });
    return Array.from({ length: 7 }, (_, index) => addDays(weekStart, index)).map((key) => ({ key, items: grouped[key] || [] }));
  }, [items, weekStart]);

  // Panelists who actually appear on panels are the useful filter options.
  const panelOptions = useMemo(() => {
    const ids = new Set(jobs.flatMap((job) => (job.rounds || []).flatMap((round) => round.default_panel_ids || [])));
    items.forEach((item) => item.panel.forEach((member) => ids.add(member.user_id)));
    return lookups.panelists.filter((person) => ids.has(person.id) || person.id === panelistId);
  }, [jobs, items, lookups.panelists, panelistId]);

  return (
    <div className="card border-0 shadow-sm">
      <div className="card-body p-3 p-md-4">
        <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3">
          <div className="d-flex align-items-center gap-2">
            <button type="button" className="btn btn-sm btn-outline-secondary" aria-label="Previous week" onClick={() => setWeekStart(addDays(weekStart, -7))}><i className="bi bi-chevron-left" aria-hidden="true" /></button>
            <span className="fw-semibold">{dayHeading(weekStart).replace(/^\w+, /, "")} – {dayHeading(weekEnd).replace(/^\w+, /, "")}</span>
            <button type="button" className="btn btn-sm btn-outline-secondary" aria-label="Next week" onClick={() => setWeekStart(addDays(weekStart, 7))}><i className="bi bi-chevron-right" aria-hidden="true" /></button>
            <button type="button" className="btn btn-sm btn-link" onClick={() => setWeekStart(mondayOf(today))}>This week</button>
          </div>
          <div className="d-flex flex-wrap gap-2 align-items-center">
            <select aria-label="Filter by job" className="form-select form-select-sm w-auto" value={jobId} onChange={(event) => setJobId(event.target.value)}>
              <option value="">All jobs</option>
              {jobs.map((job) => <option key={job.id} value={job.id}>{job.job_code} · {job.title}</option>)}
            </select>
            <select aria-label="Filter by panelist" className="form-select form-select-sm w-auto" value={panelistId} onChange={(event) => setPanelistId(event.target.value)}>
              <option value="">All panelists</option>
              {panelOptions.map((person) => <option key={person.id} value={person.id}>{person.name}</option>)}
            </select>
            <div className="form-check form-switch mb-0">
              <input id="interviews-closed" className="form-check-input" type="checkbox" checked={includeClosed} onChange={(event) => setIncludeClosed(event.target.checked)} />
              <label className="form-check-label small" htmlFor="interviews-closed">Show cancelled</label>
            </div>
          </div>
        </div>
        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        {loading && !items.length ? (
          <div className="text-center py-4"><span className="spinner-border" role="status" aria-label="Loading interviews" /></div>
        ) : (
          <div className="d-grid gap-3">
            {days.map((day) => (
              <section key={day.key} aria-label={dayHeading(day.key)}>
                <h2 className={`h6 mb-2 ${day.key === today ? "text-primary" : ""}`}>{dayHeading(day.key)}{day.key === today && <span className="badge text-bg-primary ms-2">Today</span>}</h2>
                {day.items.length === 0 ? <div className="small text-muted ps-1">No interviews.</div> : (
                  <ul className="list-group">
                    {day.items.map((item) => (
                      <li key={item.id} className="list-group-item">
                        <div className="d-flex flex-wrap justify-content-between gap-2">
                          <div className="min-w-0">
                            <span className="fw-semibold me-2">{formatSlot(item.scheduled_start, item.scheduled_end).split(" · ")[1]}</span>
                            <button type="button" className="btn btn-link p-0 fw-semibold" onClick={() => onOpenCandidate(item.candidate?.id, item.application?.id, "interviews")}>{item.candidate?.name}</button>
                            <span className="small text-muted ms-2">{item.round_name} · {item.job?.job_code} {item.job?.title}</span>
                            <div className="mt-1"><span className="small text-muted me-1">Panel:</span><PanelList panel={item.panel} /></div>
                          </div>
                          <div className="d-flex flex-column align-items-end gap-1">
                            <InterviewBadges interview={item} />
                            <WhereLink interview={item} />
                          </div>
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </section>
            ))}
            {!items.length && <EmptyState icon="calendar">No interviews this week.</EmptyState>}
          </div>
        )}
      </div>
    </div>
  );
}
