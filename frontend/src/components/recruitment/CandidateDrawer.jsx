import { useCallback, useEffect, useState } from "react";
import {
  addNote, addToJob, cancelFollowup, completeFollowup, getCandidate, listJobs, openResume,
  rescheduleFollowup, updateApplication, uploadResume,
} from "../../services/recruitmentApi.js";
import { ContactLinks, EmptyState, Rating, StageBadge, StatusBadge } from "./shared.jsx";
import { formatCtc, formatDateTime, formatExperience, orgLocalInputFromIso } from "./format.js";
import { CallLogForm, FollowupForm, MoveModal } from "./WorkflowForms.jsx";
import CandidateFormModal from "./CandidateFormModal.jsx";
import InterviewsSection from "./InterviewsSection.jsx";
import JoiningSection from "./JoiningSection.jsx";

const SECTIONS = [
  { key: "activity", label: "Calls", icon: "telephone" },
  { key: "followups", label: "Follow-ups", icon: "alarm" },
  { key: "interviews", label: "Interviews", icon: "people" },
  { key: "joining", label: "Offer & Joining", icon: "file-earmark-check" },
  { key: "timeline", label: "Timeline", icon: "clock-history" },
  { key: "profile", label: "Profile", icon: "person-vcard" },
];

function FollowupItem({ item, canManage, onChanged }) {
  const [mode, setMode] = useState("");
  const [due, setDue] = useState(orgLocalInputFromIso(item.due_at));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const act = async (fn) => {
    setBusy(true);
    setError("");
    try { await fn(); setMode(""); onChanged(); } catch (actError) { setError(actError.message); } finally { setBusy(false); }
  };
  return (
    <li className={`list-group-item ${item.is_overdue ? "recruitment-overdue" : ""}`}>
      <div className="d-flex flex-wrap justify-content-between gap-2">
        <div>
          <div className="fw-semibold">
            <i className={`bi ${item.status === "done" ? "bi-check-circle text-success" : item.status === "cancelled" ? "bi-x-circle text-muted" : "bi-alarm"} me-1`} aria-hidden="true" />
            {item.type_label} · {formatDateTime(item.due_at)}
            {item.is_overdue && <span className="badge text-bg-danger ms-2">Overdue</span>}
          </div>
          <div className="small text-muted">
            {item.assigned_to_user?.name ? `Assigned to ${item.assigned_to_user.name}` : ""}
            {item.status !== "pending" && ` · ${item.status === "done" ? "Done" : "Cancelled"} ${formatDateTime(item.closed_at)}`}
          </div>
          {item.note && <div className="small">{item.note}</div>}
          {item.close_note && <div className="small text-muted fst-italic">{item.close_note}</div>}
        </div>
        {canManage && item.status === "pending" && (
          <div className="d-flex flex-wrap gap-1 align-items-start">
            <button type="button" className="btn btn-sm btn-outline-success" disabled={busy} onClick={() => act(() => completeFollowup(item.id))}>Done</button>
            <button type="button" className="btn btn-sm btn-outline-primary" disabled={busy} onClick={() => setMode(mode === "reschedule" ? "" : "reschedule")}>Reschedule</button>
            <button type="button" className="btn btn-sm btn-outline-secondary" disabled={busy} onClick={() => act(() => cancelFollowup(item.id))}>Cancel</button>
          </div>
        )}
      </div>
      {mode === "reschedule" && (
        <div className="d-flex gap-2 mt-2">
          <input aria-label="New follow-up date and time" type="datetime-local" className="form-control form-control-sm" value={due} onChange={(event) => setDue(event.target.value)} />
          <button type="button" className="btn btn-sm btn-primary" disabled={busy || !due} onClick={() => act(() => rescheduleFollowup(item.id, due))}>Save</button>
        </div>
      )}
      {error && <div className="small text-danger mt-1" role="alert">{error}</div>}
    </li>
  );
}

function timelineText(entry, lookups) {
  const stageLabel = (key) => lookups.stages.find((stage) => stage.key === key)?.label || key;
  const statusLabel = (key) => lookups.application_statuses.find((status) => status.key === key)?.label || key;
  if (entry.type === "created") return "Added to pipeline";
  if (entry.type === "note") return "Note";
  if (entry.type === "move") {
    const parts = [];
    if (entry.from_stage !== entry.to_stage) parts.push(`${stageLabel(entry.from_stage)} → ${stageLabel(entry.to_stage)}`);
    if (entry.from_status !== entry.to_status) parts.push(`${statusLabel(entry.from_status)} → ${statusLabel(entry.to_status)}`);
    return parts.join(" · ") || "Updated";
  }
  return entry.type;
}

export default function CandidateDrawer({ lookups, candidateId, initialApplicationId, initialSection, onClose, onChanged }) {
  const canManage = lookups.current_user.can_manage;
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [applicationId, setApplicationId] = useState(initialApplicationId);
  const [section, setSection] = useState(initialSection || (canManage ? "activity" : "interviews"));
  const [moving, setMoving] = useState(null);
  const [editing, setEditing] = useState(false);
  const [note, setNote] = useState("");
  const [addJobId, setAddJobId] = useState("");
  const [openJobs, setOpenJobs] = useState([]);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const result = await getCandidate(candidateId);
      setData(result);
      setApplicationId((current) => current && result.applications.some((app) => app.id === current) ? current : result.applications[0]?.id || null);
    } catch (loadError) {
      setError(loadError.message);
    }
  }, [candidateId]);

  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    const onKey = (event) => { if (event.key === "Escape" && !moving && !editing) onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose, moving, editing]);
  useEffect(() => {
    if (!canManage) return;
    listJobs({ status: "open" }).then((result) => setOpenJobs(result.items || [])).catch(() => setOpenJobs([]));
  }, [canManage]);

  const refresh = async (message = "") => {
    await load();
    onChanged?.();
    setNotice(message);
  };

  const application = data?.applications.find((app) => app.id === applicationId) || null;
  const isJobHod = Boolean(application && application.job?.hod_id === lookups.current_user.id);
  const calls = data?.calls.filter((call) => !application || call.application_id === application.id) || [];
  const followups = data?.followups.filter((item) => !application || item.application_id === application.id) || [];
  const pendingFollowups = followups.filter((item) => item.status === "pending").sort((a, b) => a.due_at.localeCompare(b.due_at));
  const closedFollowups = followups.filter((item) => item.status !== "pending");
  const availableJobs = openJobs.filter((job) => !data?.applications.some((app) => app.job_id === job.id));

  const run = async (fn, message) => {
    setBusy(true);
    setError("");
    try { await fn(); await refresh(message); } catch (runError) { setError(runError.message); } finally { setBusy(false); }
  };

  return (
    <div className="recruitment-drawer-backdrop" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <aside className="recruitment-drawer" role="dialog" aria-modal="true" aria-labelledby="candidate-drawer-title">
        <header className="recruitment-drawer-header">
          <div className="d-flex justify-content-between align-items-start gap-2">
            <div className="min-w-0">
              <h2 id="candidate-drawer-title" className="h5 mb-1 text-truncate">{data?.name || "Candidate"}</h2>
              {data && (
                <div className="small text-muted">
                  {[data.current_designation, data.current_company].filter(Boolean).join(" at ") || "—"}
                  {" · "}{formatExperience(data.total_experience)}
                </div>
              )}
            </div>
            <button type="button" className="btn-close" aria-label="Close candidate" onClick={onClose} />
          </div>
          {data && (
            <div className="d-flex flex-wrap gap-2 mt-2 align-items-center">
              <ContactLinks mobile={data.mobile} email={data.email} />
              {data.resume ? (
                <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => openResume(data.id).catch((resumeError) => setError(resumeError.message))}>
                  <i className="bi bi-file-earmark-person me-1" aria-hidden="true" />Resume
                </button>
              ) : canManage && (
                <label className="btn btn-sm btn-outline-secondary mb-0">
                  <i className="bi bi-upload me-1" aria-hidden="true" />Upload resume
                  <input type="file" hidden accept=".pdf,.doc,.docx" onChange={(event) => {
                    const file = event.target.files?.[0];
                    if (file) void run(() => uploadResume(data.id, file), "Resume uploaded.");
                  }} />
                </label>
              )}
              {canManage && <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setEditing(true)}><i className="bi bi-pencil me-1" aria-hidden="true" />Edit</button>}
            </div>
          )}
        </header>

        <div className="recruitment-drawer-body">
          {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
          {notice && <div className="alert alert-success py-2" role="status">{notice}</div>}
          {!data && !error && <div className="text-center py-5"><span className="spinner-border" role="status" aria-label="Loading candidate" /></div>}

          {data && (
            <>
              <div className="card border-0 bg-light mb-3">
                <div className="card-body p-2 p-md-3">
                  {data.applications.length === 0 ? (
                    <div className="small text-muted">In the talent pool — not added to any job yet.</div>
                  ) : (
                    <>
                      {data.applications.length > 1 && (
                        <select aria-label="Select job application" className="form-select form-select-sm mb-2" value={applicationId || ""} onChange={(event) => setApplicationId(event.target.value)}>
                          {data.applications.map((app) => <option key={app.id} value={app.id}>{app.job?.job_code} · {app.job?.title} ({app.stage_label})</option>)}
                        </select>
                      )}
                      {application && (
                        <div className="d-flex flex-wrap justify-content-between gap-2 align-items-center">
                          <div>
                            <div className="fw-semibold">{application.job?.title} <span className="text-muted small">{application.job?.job_code}</span></div>
                            <div className="d-flex flex-wrap gap-1 align-items-center mt-1">
                              <StageBadge stage={application.stage} label={application.stage_label} />
                              <StatusBadge status={application.status} label={application.status_label} />
                              {application.status_reason && <span className="small text-muted">({application.status_reason})</span>}
                              {application.needs_attention && <span className="badge text-bg-danger">{application.unanswered_calls} unanswered calls</span>}
                              {application.selected_by_user && <span className="small text-success"><i className="bi bi-patch-check me-1" aria-hidden="true" />Selected by {application.selected_by_user.name}</span>}
                            </div>
                          </div>
                          <div className="d-flex flex-wrap gap-2 align-items-center">
                            <Rating value={application.rating || 0} disabled={!canManage || busy}
                              onChange={canManage ? (rating) => run(() => updateApplication(application.id, { rating }), "") : undefined} />
                            {(canManage || isJobHod) && (
                              <button type="button" className="btn btn-sm btn-primary" onClick={() => setMoving({})}>
                                <i className="bi bi-arrow-left-right me-1" aria-hidden="true" />Move / Update
                              </button>
                            )}
                            {isJobHod && application.stage === "hr_round" && application.status === "active" && (
                              <button type="button" className="btn btn-sm btn-success" onClick={() => setMoving({ stage: "selected" })}>Select</button>
                            )}
                          </div>
                        </div>
                      )}
                      {application && canManage && (
                        <div className="d-flex align-items-center gap-2 mt-2 small">
                          <label htmlFor="app-owner" className="text-muted mb-0">Owner</label>
                          <select id="app-owner" className="form-select form-select-sm w-auto" value={application.owner_id || ""} disabled={busy}
                            onChange={(event) => run(() => updateApplication(application.id, { owner_id: event.target.value }), "Owner updated.")}>
                            {lookups.recruiters.map((user) => <option key={user.id} value={user.id}>{user.name}</option>)}
                          </select>
                        </div>
                      )}
                    </>
                  )}
                  {canManage && availableJobs.length > 0 && (
                    <div className="d-flex gap-2 mt-2">
                      <select aria-label="Add to another job" className="form-select form-select-sm" value={addJobId} onChange={(event) => setAddJobId(event.target.value)}>
                        <option value="">Add to {data.applications.length ? "another" : "a"} job…</option>
                        {availableJobs.map((job) => <option key={job.id} value={job.id}>{job.job_code} · {job.title}</option>)}
                      </select>
                      <button type="button" className="btn btn-sm btn-outline-primary text-nowrap" disabled={!addJobId || busy}
                        onClick={() => run(async () => { const created = await addToJob(data.id, addJobId); setApplicationId(created.id); setAddJobId(""); }, "Added to job.")}>Add</button>
                    </div>
                  )}
                </div>
              </div>

              <ul className="nav nav-tabs mb-3" role="tablist">
                {SECTIONS.filter((item) => canManage || item.key !== "activity").map((item) => (
                  <li className="nav-item" key={item.key} role="presentation">
                    <button type="button" role="tab" aria-selected={section === item.key} className={`nav-link ${section === item.key ? "active" : ""}`} onClick={() => setSection(item.key)}>
                      <i className={`bi bi-${item.icon} me-1`} aria-hidden="true" />{item.label}
                      {item.key === "followups" && pendingFollowups.length > 0 && <span className="badge text-bg-primary ms-1">{pendingFollowups.length}</span>}
                    </button>
                  </li>
                ))}
              </ul>

              {section === "activity" && (
                <div className="d-grid gap-3">
                  {canManage && application && !["rejected", "withdrawn"].includes(application.status) && (
                    <div className="card"><div className="card-body p-2 p-md-3">
                      <h3 className="h6">Log a call</h3>
                      <CallLogForm application={application} lookups={lookups} onLogged={() => refresh("Call logged.")} />
                    </div></div>
                  )}
                  {calls.length === 0 ? <EmptyState icon="telephone">No calls logged yet.</EmptyState> : (
                    <ul className="list-group">
                      {calls.map((call) => (
                        <li key={call.id} className="list-group-item">
                          <div className="d-flex justify-content-between flex-wrap gap-2">
                            <span className={`fw-semibold ${call.connected ? "text-success" : "text-secondary"}`}>
                              <i className={`bi ${call.connected ? "bi-telephone-inbound" : "bi-telephone-x"} me-1`} aria-hidden="true" />{call.outcome_label}
                            </span>
                            <span className="small text-muted">{formatDateTime(call.called_at)} · {call.called_by_user?.name || "—"}{call.duration_minutes ? ` · ${call.duration_minutes} min` : ""}</span>
                          </div>
                          {call.notes && <div className="small mt-1 recruitment-prewrap">{call.notes}</div>}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}

              {section === "followups" && (
                <div className="d-grid gap-3">
                  {canManage && application && !["rejected", "withdrawn"].includes(application.status) && (
                    <div className="card"><div className="card-body p-2 p-md-3">
                      <h3 className="h6">Schedule a follow-up</h3>
                      <FollowupForm application={application} lookups={lookups} onCreated={() => refresh("Follow-up scheduled.")} />
                    </div></div>
                  )}
                  {pendingFollowups.length === 0 && closedFollowups.length === 0 && <EmptyState icon="alarm">No follow-ups.</EmptyState>}
                  {pendingFollowups.length > 0 && (
                    <ul className="list-group">{pendingFollowups.map((item) => <FollowupItem key={item.id} item={item} canManage={canManage} onChanged={() => refresh()} />)}</ul>
                  )}
                  {closedFollowups.length > 0 && (
                    <details>
                      <summary className="small text-muted">Completed &amp; cancelled ({closedFollowups.length})</summary>
                      <ul className="list-group mt-2">{closedFollowups.map((item) => <FollowupItem key={item.id} item={item} canManage={false} onChanged={() => refresh()} />)}</ul>
                    </details>
                  )}
                </div>
              )}

              {section === "timeline" && (
                <div className="d-grid gap-3">
                  {application && (
                    <form className="d-flex gap-2" onSubmit={(event) => {
                      event.preventDefault();
                      if (note.trim()) void run(async () => { await addNote(application.id, note.trim()); setNote(""); }, "Note added.");
                    }}>
                      <input aria-label="Add a note" className="form-control form-control-sm" placeholder="Add a note…" maxLength={5000} value={note} onChange={(event) => setNote(event.target.value)} />
                      <button type="submit" className="btn btn-sm btn-primary" disabled={busy || !note.trim()}>Add</button>
                    </form>
                  )}
                  {!application?.timeline?.length ? <EmptyState icon="clock-history">No activity yet.</EmptyState> : (
                    <ol className="recruitment-timeline list-unstyled mb-0">
                      {application.timeline.map((entry, index) => (
                        <li key={`${entry.at}-${index}`}>
                          <div className="fw-semibold small">{timelineText(entry, lookups)}</div>
                          <div className="small text-muted">{formatDateTime(entry.at)} · {entry.by_user?.name || "—"}</div>
                          {entry.reason && <div className="small">Reason: {entry.reason}</div>}
                          {entry.remark && <div className="small recruitment-prewrap">{entry.remark}</div>}
                        </li>
                      ))}
                    </ol>
                  )}
                </div>
              )}

              {section === "interviews" && (
                application
                  ? <InterviewsSection lookups={lookups} application={application} candidateName={data.name} onChanged={() => refresh()} />
                  : <EmptyState icon="people">Add the candidate to a job to schedule interviews.</EmptyState>
              )}

              {section === "joining" && (
                application
                  ? <JoiningSection lookups={lookups} application={application} candidate={data} onChanged={() => refresh()} />
                  : <EmptyState icon="file-earmark-text">Add the candidate to a job first.</EmptyState>
              )}

              {section === "profile" && (
                <dl className="row small recruitment-profile mb-0">
                  {[
                    ["Mobile", data.mobile], ["Alternate mobile", data.alternate_mobile], ["Email", data.email],
                    ["Current company", data.current_company], ["Designation", data.current_designation],
                    ["Total experience", formatExperience(data.total_experience)], ["Relevant experience", formatExperience(data.relevant_experience)],
                    ["Current CTC", formatCtc(data.current_ctc)], ["Expected CTC", formatCtc(data.expected_ctc)],
                    ["Notice period", data.notice_period_days != null ? `${data.notice_period_days} days` : null],
                    ["Current location", data.current_location], ["Preferred location", data.preferred_location],
                    ["Source", [data.source, data.source_detail].filter(Boolean).join(" · ")],
                    ["Skills", (data.skills || []).join(", ")], ["Notes", data.notes],
                    ["Consent", data.consent_at ? `Given ${formatDateTime(data.consent_at)}` : "Not recorded"],
                    ["Added", `${formatDateTime(data.created_at)}${data.created_by_user ? ` by ${data.created_by_user.name}` : ""}`],
                  ].map(([label, value]) => (
                    <div className="col-12 col-sm-6 mb-2" key={label}>
                      <dt className="text-muted fw-normal">{label}</dt>
                      <dd className="mb-0 recruitment-prewrap">{value || "—"}</dd>
                    </div>
                  ))}
                </dl>
              )}
            </>
          )}
        </div>
      </aside>
      {moving && application && (
        <MoveModal application={{ ...application, candidate: { name: data.name } }} lookups={lookups} preset={moving} isJobHod={isJobHod}
          onClose={() => setMoving(null)} onMoved={() => refresh("Application updated.")} />
      )}
      {editing && data && (
        <CandidateFormModal lookups={lookups} candidate={data} onClose={() => setEditing(false)} onSaved={() => refresh("Candidate updated.")} />
      )}
    </div>
  );
}
