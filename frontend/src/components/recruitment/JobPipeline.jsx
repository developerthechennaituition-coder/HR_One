import { useCallback, useEffect, useState } from "react";
import { getPipeline, moveApplication } from "../../services/recruitmentApi.js";
import { ContactLinks, StatusBadge } from "./shared.jsx";
import { STAGE_ORDER, formatCtc, formatDateTime, formatExperience } from "./format.js";
import { MoveModal } from "./WorkflowForms.jsx";
import CandidateFormModal from "./CandidateFormModal.jsx";

function PipelineCard({ app, draggable, onOpen, onDragStart, children }) {
  const overdue = app.next_followup_at && new Date(app.next_followup_at) < new Date();
  return (
    <article className={`recruitment-card ${app.status === "on_hold" ? "is-on-hold" : ""}`} draggable={draggable}
      onDragStart={(event) => { event.dataTransfer.setData("text/plain", app.id); event.dataTransfer.effectAllowed = "move"; onDragStart?.(app); }}
      aria-label={`${app.candidate?.name}, ${app.stage_label}`}>
      <button type="button" className="recruitment-card-open" onClick={() => onOpen(app)}>
        <div className="d-flex justify-content-between gap-1">
          <span className="fw-semibold text-truncate">{app.candidate?.name}</span>
          {app.rating ? <span className="small text-warning text-nowrap">{"★".repeat(app.rating)}</span> : null}
        </div>
        <div className="small text-muted text-truncate">{app.candidate?.current_company || "—"} · {formatExperience(app.candidate?.total_experience)}</div>
        <div className="small text-muted">Exp. {formatCtc(app.candidate?.expected_ctc)} · NP {app.candidate?.notice_period_days ?? "—"}d</div>
        <div className="d-flex flex-wrap gap-1 mt-1">
          <StatusBadge status={app.status} label={app.status_label} />
          {app.needs_attention && <span className="badge text-bg-danger" title="Consecutive unanswered calls">{app.unanswered_calls}× no answer</span>}
          {app.last_call_outcome && !app.needs_attention && <span className="badge text-bg-light border">{app.call_count} call{app.call_count === 1 ? "" : "s"}</span>}
          {app.selected_at && <span className="badge text-bg-success"><i className="bi bi-patch-check" aria-hidden="true" /> HOD</span>}
        </div>
        {app.next_interview && (
          <div className="small mt-1 text-success fw-semibold">
            <i className="bi bi-people me-1" aria-hidden="true" />{app.next_interview.round_name} · {formatDateTime(app.next_interview.start)}
          </div>
        )}
        {app.next_followup_at && (
          <div className={`small mt-1 ${overdue ? "text-danger fw-semibold" : "text-primary"}`}>
            <i className="bi bi-alarm me-1" aria-hidden="true" />{formatDateTime(app.next_followup_at)}
          </div>
        )}
      </button>
      <div className="d-flex justify-content-between align-items-center mt-1 gap-1">
        <ContactLinks mobile={app.candidate?.mobile} compact />
        {children}
      </div>
    </article>
  );
}

export default function JobPipeline({ job, lookups, onBack, onOpenCandidate, refreshKey, onChanged, onEdit }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [includeClosed, setIncludeClosed] = useState(false);
  const [dragOver, setDragOver] = useState("");
  const [moving, setMoving] = useState(null);
  const [adding, setAdding] = useState(false);
  const [filter, setFilter] = useState("");

  const load = useCallback(async (signal) => {
    try {
      setData(await getPipeline(job.id, includeClosed, { signal }));
      setError("");
    } catch (loadError) {
      if (loadError?.name !== "AbortError") setError(loadError.message);
    }
  }, [job.id, includeClosed]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load, refreshKey]);

  const canManage = Boolean(data?.can_manage);
  const isJobHod = Boolean(data?.is_job_hod);
  const allApps = data?.columns.flatMap((column) => column.items) || [];

  const dropOn = async (stage, applicationId) => {
    setDragOver("");
    const app = allApps.find((item) => item.id === applicationId);
    if (!app || app.stage === stage) return;
    // Moves that need a reason/remark or an HOD decision go through the dialog.
    const needsDialog = app.status !== "active" || (app.selected_at && STAGE_ORDER.indexOf(stage) < STAGE_ORDER.indexOf("selected")) || stage === "selected";
    if (needsDialog) { setMoving({ app, preset: { stage } }); return; }
    try {
      await moveApplication(app.id, { stage });
      setError("");
      onChanged?.();
    } catch (moveError) {
      setError(moveError.message);
    }
  };

  const matches = (app) => {
    const term = filter.trim().toLowerCase();
    if (!term) return true;
    return [app.candidate?.name, app.candidate?.mobile, app.candidate?.current_company].some((value) => String(value || "").toLowerCase().includes(term));
  };

  return (
    <div>
      <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-3">
        <div className="d-flex align-items-center gap-2">
          <button type="button" className="btn btn-sm btn-outline-secondary" onClick={onBack} aria-label="Back to jobs"><i className="bi bi-arrow-left" aria-hidden="true" /></button>
          <div>
            <h2 className="h5 mb-0">{job.title} <span className="text-muted small">{job.job_code}</span></h2>
            <div className="small text-muted">
              {job.department_name || "—"} · {job.openings} opening{job.openings === 1 ? "" : "s"} · {job.filled || 0} joined · HOD: {job.hod?.name || "—"}
              {job.requisition_code && <> · from {job.requisition_code}</>}
              {job.publish_on_careers && job.status === "open" && <> · <a href={`/careers?job=${encodeURIComponent(job.job_code)}`} target="_blank" rel="noopener noreferrer">Careers page <i className="bi bi-box-arrow-up-right" aria-hidden="true" /></a></>}
            </div>
          </div>
        </div>
        <div className="d-flex flex-wrap gap-2 align-items-center">
          <input aria-label="Filter candidates" className="form-control form-control-sm w-auto" placeholder="Filter by name / mobile" value={filter} onChange={(event) => setFilter(event.target.value)} />
          <div className="form-check form-switch mb-0">
            <input id="pipeline-closed" className="form-check-input" type="checkbox" checked={includeClosed} onChange={(event) => setIncludeClosed(event.target.checked)} />
            <label className="form-check-label small" htmlFor="pipeline-closed">Show rejected / withdrawn</label>
          </div>
          {canManage && <button type="button" className="btn btn-sm btn-outline-secondary" onClick={onEdit}><i className="bi bi-pencil me-1" aria-hidden="true" />Edit job</button>}
          {canManage && job.status === "open" && <button type="button" className="btn btn-sm btn-primary" onClick={() => setAdding(true)}><i className="bi bi-person-plus me-1" aria-hidden="true" />Add candidate</button>}
        </div>
      </div>
      {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
      {canManage && <p className="small text-muted mb-2">Drag a card to another column to move it. Only the HOD can move a candidate to Selected.</p>}
      {!data && !error && <div className="text-center py-5"><span className="spinner-border" role="status" aria-label="Loading pipeline" /></div>}
      {data && (
        <div className="recruitment-board">
          {data.columns.map((column) => {
            const items = column.items.filter(matches);
            return (
              <section key={column.key} className={`recruitment-column ${dragOver === column.key ? "is-drag-over" : ""}`} aria-label={`${column.label} column`}
                onDragOver={canManage ? (event) => { event.preventDefault(); setDragOver(column.key); } : undefined}
                onDragLeave={() => setDragOver((current) => current === column.key ? "" : current)}
                onDrop={canManage ? (event) => { event.preventDefault(); void dropOn(column.key, event.dataTransfer.getData("text/plain")); } : undefined}>
                <header className="recruitment-column-header">
                  <span>{column.label}</span>
                  <span className="badge text-bg-light border">{items.length}</span>
                </header>
                <div className="recruitment-column-body">
                  {items.map((app) => (
                    <PipelineCard key={app.id} app={app} draggable={canManage} onOpen={(item) => onOpenCandidate(item.candidate.id, item.id, item.stage === "interview" || item.stage === "hr_round" ? "interviews" : ["selected", "offered", "offer_accepted", "joined"].includes(item.stage) ? "joining" : null)}>
                      {isJobHod && app.stage === "hr_round" && app.status === "active" && (
                        <span className="d-flex gap-1">
                          <button type="button" className="btn btn-sm btn-success py-0" onClick={() => setMoving({ app, preset: { stage: "selected" } })}>Select</button>
                          <button type="button" className="btn btn-sm btn-outline-danger py-0" onClick={() => setMoving({ app, preset: { status: "rejected" } })}>Reject</button>
                        </span>
                      )}
                      {canManage && (
                        <button type="button" className="btn btn-sm btn-link py-0" aria-label={`Update ${app.candidate?.name}`} onClick={() => setMoving({ app, preset: {} })}>
                          <i className="bi bi-three-dots" aria-hidden="true" />
                        </button>
                      )}
                    </PipelineCard>
                  ))}
                  {items.length === 0 && <div className="small text-muted text-center py-3">—</div>}
                </div>
              </section>
            );
          })}
        </div>
      )}
      {moving && (
        <MoveModal application={moving.app} lookups={lookups} preset={moving.preset} isJobHod={isJobHod}
          onClose={() => setMoving(null)} onMoved={() => onChanged?.()} />
      )}
      {adding && (
        <CandidateFormModal lookups={lookups} jobId={job.id} onClose={() => setAdding(false)} onSaved={() => onChanged?.()} onOpenCandidate={onOpenCandidate} />
      )}
    </div>
  );
}
