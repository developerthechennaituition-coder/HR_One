import { useCallback, useEffect, useState } from "react";
import { getDashboard } from "../../services/recruitmentApi.js";
import { ContactLinks, EmptyState, StageBadge } from "./shared.jsx";
import { formatCtc, formatDateTime, formatExperience } from "./format.js";
import { FollowupRow } from "./FollowUpsTab.jsx";
import { MoveModal } from "./WorkflowForms.jsx";
import { InterviewBadges, PanelList, WhereLink } from "./InterviewParts.jsx";
import { formatSlot } from "./format.js";

function StatTile({ label, value, tone = "", icon, onClick }) {
  const content = (
    <>
      <div className="d-flex justify-content-between align-items-start">
        <span className="small text-muted">{label}</span>
        {icon && <i className={`bi bi-${icon} text-muted`} aria-hidden="true" />}
      </div>
      <div className={`fs-3 fw-semibold ${tone}`}>{value ?? 0}</div>
    </>
  );
  return (
    <div className="col-6 col-md-4 col-xl-2">
      {onClick ? (
        <button type="button" className="card border-0 shadow-sm h-100 w-100 text-start recruitment-stat" onClick={onClick}><div className="card-body p-3">{content}</div></button>
      ) : (
        <div className="card border-0 shadow-sm h-100 recruitment-stat"><div className="card-body p-3">{content}</div></div>
      )}
    </div>
  );
}

function ApplicationList({ items, onOpenCandidate, renderActions, empty }) {
  if (!items.length) return <EmptyState icon="check2-all">{empty}</EmptyState>;
  return (
    <ul className="list-group list-group-flush">
      {items.map((app) => (
        <li key={app.id} className="list-group-item px-0">
          <div className="d-flex flex-wrap justify-content-between gap-2 align-items-center">
            <div className="min-w-0">
              <button type="button" className="btn btn-link p-0 fw-semibold" onClick={() => onOpenCandidate(app.candidate?.id, app.id)}>{app.candidate?.name}</button>
              <div className="small text-muted">
                {app.job?.job_code} · {app.job?.title} · {formatExperience(app.candidate?.total_experience)} · Exp. {formatCtc(app.candidate?.expected_ctc)}
              </div>
              <div className="small"><StageBadge stage={app.stage} label={app.stage_label} />{app.last_call_at && <span className="text-muted ms-2">Last call {formatDateTime(app.last_call_at)}</span>}</div>
            </div>
            <div className="d-flex gap-1 align-items-center">
              <ContactLinks mobile={app.candidate?.mobile} compact />
              {renderActions?.(app)}
            </div>
          </div>
        </li>
      ))}
    </ul>
  );
}

export default function RecruitmentDashboard({ lookups, onOpenCandidate, refreshKey, onChanged, onNavigate }) {
  const canManage = lookups.current_user.can_manage;
  const [scope, setScope] = useState("mine");
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [moving, setMoving] = useState(null);

  const load = useCallback(async (signal) => {
    try {
      setData(await getDashboard(scope, { signal }));
      setError("");
    } catch (loadError) {
      if (loadError?.name !== "AbortError") setError(loadError.message);
    }
  }, [scope]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    const timer = window.setInterval(() => void load(), 60000);
    return () => { controller.abort(); window.clearInterval(timer); };
  }, [load, refreshKey]);

  if (error) return <div className="alert alert-danger" role="alert">{error}</div>;
  if (!data) return <div className="text-center py-5"><span className="spinner-border" role="status" aria-label="Loading dashboard" /></div>;

  const { stats } = data;
  const maxFunnel = Math.max(1, ...data.funnel.map((item) => item.count));

  return (
    <div className="d-grid gap-3">
      {canManage && (
        <div className="d-flex justify-content-end">
          <div className="btn-group" role="group" aria-label="Dashboard scope">
            {[["mine", "My work"], ["all", "Whole team"]].map(([key, label]) => (
              <button key={key} type="button" className={`btn btn-sm ${scope === key ? "btn-secondary" : "btn-outline-secondary"}`} aria-pressed={scope === key} onClick={() => setScope(key)}>{label}</button>
            ))}
          </div>
        </div>
      )}
      <div className="row g-3">
        {canManage ? (
          <>
            <StatTile label="Overdue follow-ups" value={stats.overdue_followups} tone={stats.overdue_followups ? "text-danger" : ""} icon="exclamation-circle" onClick={() => onNavigate?.("recruitment-followups")} />
            <StatTile label="Due today" value={stats.today_followups} icon="calendar-day" onClick={() => onNavigate?.("recruitment-followups")} />
            <StatTile label="Interviews today" value={stats.interviews_today} icon="people" onClick={() => onNavigate?.("recruitment-interviews")} />
            <StatTile label="Feedback pending" value={stats.feedback_pending} tone={stats.feedback_pending ? "text-warning" : ""} icon="pencil-square" />
            <StatTile label="Calls today" value={stats.calls_today} icon="telephone" />
            <StatTile label="Open positions" value={stats.open_positions} icon="briefcase" onClick={() => onNavigate?.("recruitment-jobs")} />
          </>
        ) : (
          <>
            <StatTile label="Awaiting your decision" value={stats.awaiting_hod_decision} tone={stats.awaiting_hod_decision ? "text-warning" : ""} icon="hourglass-split" />
            <StatTile label="Open jobs" value={stats.open_jobs} icon="briefcase" onClick={() => onNavigate?.("recruitment-jobs")} />
            <StatTile label="Offers to approve" value={stats.offers_pending_approval} tone={stats.offers_pending_approval ? "text-warning" : ""} icon="file-earmark-check" />
            <StatTile label="Active candidates" value={stats.active_applications} icon="people" />
            <StatTile label="Interviews today" value={stats.interviews_today} icon="people" onClick={() => onNavigate?.("recruitment-interviews")} />
            <StatTile label="Joined this month" value={stats.joined_this_month} tone="text-success" icon="person-check" />
          </>
        )}
      </div>

      <div className="row g-3">
        <div className="col-12 col-xl-8 d-grid gap-3">
          {canManage && (
            <>
              <div className="card border-0 shadow-sm">
                <div className="card-body p-3">
                  <h2 className="h6 text-danger mb-2"><i className="bi bi-exclamation-circle me-1" aria-hidden="true" />Overdue follow-ups ({stats.overdue_followups})</h2>
                  {data.overdue_followups.length ? (
                    <ul className="list-group">{data.overdue_followups.map((item) => <FollowupRow key={item.id} item={item} onOpenCandidate={onOpenCandidate} onChanged={onChanged} />)}</ul>
                  ) : <EmptyState icon="check2-all">Nothing overdue.</EmptyState>}
                </div>
              </div>
              <div className="card border-0 shadow-sm">
                <div className="card-body p-3">
                  <h2 className="h6 mb-2"><i className="bi bi-calendar-day me-1" aria-hidden="true" />Due later today ({stats.today_followups})</h2>
                  {data.today_followups.length ? (
                    <ul className="list-group">{data.today_followups.map((item) => <FollowupRow key={item.id} item={item} onOpenCandidate={onOpenCandidate} onChanged={onChanged} />)}</ul>
                  ) : <EmptyState icon="calendar-check">No more follow-ups today. {stats.upcoming_followups ? `${stats.upcoming_followups} upcoming.` : ""}</EmptyState>}
                </div>
              </div>
            </>
          )}
          <div className="card border-0 shadow-sm">
            <div className="card-body p-3">
              <h2 className="h6 mb-2"><i className="bi bi-people me-1" aria-hidden="true" />Interviews today ({stats.interviews_today})</h2>
              {data.interviews_today.length ? (
                <ul className="list-group list-group-flush">
                  {data.interviews_today.map((item) => (
                    <li key={item.id} className="list-group-item px-0">
                      <div className="d-flex flex-wrap justify-content-between gap-2">
                        <div className="min-w-0">
                          <span className="fw-semibold me-2">{formatSlot(item.scheduled_start, item.scheduled_end).split(" · ")[1]}</span>
                          <button type="button" className="btn btn-link p-0 fw-semibold" onClick={() => onOpenCandidate(item.candidate?.id, item.application?.id, "interviews")}>{item.candidate?.name}</button>
                          <span className="small text-muted ms-2">{item.round_name} · {item.job?.title}</span>
                          <div><span className="small text-muted me-1">Panel:</span><PanelList panel={item.panel} /></div>
                        </div>
                        <div className="d-flex flex-column align-items-end gap-1"><InterviewBadges interview={item} /><WhereLink interview={item} /></div>
                      </div>
                    </li>
                  ))}
                </ul>
              ) : <EmptyState icon="calendar-check">No interviews today.</EmptyState>}
            </div>
          </div>
          <div className="card border-0 shadow-sm">
            <div className="card-body p-3">
              <h2 className="h6 mb-2"><i className="bi bi-hourglass-split me-1" aria-hidden="true" />Awaiting HOD final decision ({stats.awaiting_hod_decision})</h2>
              <ApplicationList items={data.awaiting_hod_decision} onOpenCandidate={onOpenCandidate}
                empty={canManage ? "No candidates are waiting on an HOD." : "No candidates are waiting for your decision."}
                renderActions={(app) => app.job?.hod_id === lookups.current_user.id && (
                  <>
                    <button type="button" className="btn btn-sm btn-success" onClick={() => setMoving({ app, preset: { stage: "selected" } })}>Select</button>
                    <button type="button" className="btn btn-sm btn-outline-danger" onClick={() => setMoving({ app, preset: { status: "rejected" } })}>Reject</button>
                  </>
                )} />
            </div>
          </div>
        </div>
        <div className="col-12 col-xl-4 d-grid gap-3 align-content-start">
          <div className="card border-0 shadow-sm">
            <div className="card-body p-3">
              <h2 className="h6 mb-3">Active pipeline</h2>
              <ul className="list-unstyled mb-0 d-grid gap-2">
                {data.funnel.map((item) => (
                  <li key={item.key}>
                    <div className="d-flex justify-content-between small"><span>{item.label}</span><span className="fw-semibold">{item.count}</span></div>
                    <div className="progress recruitment-funnel-bar" role="presentation">
                      <div className="progress-bar" style={{ width: `${(item.count / maxFunnel) * 100}%` }} />
                    </div>
                  </li>
                ))}
              </ul>
            </div>
          </div>
          <div className="card border-0 shadow-sm">
            <div className="card-body p-3">
              <h2 className="h6 mb-2"><i className="bi bi-file-earmark-check me-1" aria-hidden="true" />Offers &amp; joining</h2>
              <ul className="list-unstyled small mb-2 d-grid gap-1">
                <li className="d-flex justify-content-between"><span>Offers awaiting HOD approval</span><strong className={stats.offers_pending_approval ? "text-warning" : ""}>{stats.offers_pending_approval || 0}</strong></li>
                <li className="d-flex justify-content-between"><span>Offers waiting for candidate</span><strong>{stats.offers_out || 0}</strong></li>
                <li className="d-flex justify-content-between"><span>Joining documents to verify</span><strong className={stats.documents_to_verify ? "text-primary" : ""}>{stats.documents_to_verify || 0}</strong></li>
              </ul>
              {(data.offers_pending_approval || []).length > 0 && (
                <ul className="list-group list-group-flush">
                  {data.offers_pending_approval.map((item) => (
                    <li key={item.id} className="list-group-item px-0 d-flex justify-content-between align-items-center gap-2">
                      <div className="min-w-0">
                        <div className="fw-semibold text-truncate">{item.candidate_name}</div>
                        <div className="small text-muted">{item.job_title} · {formatCtc(item.annual_ctc)} vs budget {formatCtc(item.budget_max)}</div>
                      </div>
                      <button type="button" className={`btn btn-sm ${item.is_my_approval ? "btn-warning" : "btn-outline-secondary"}`}
                        onClick={() => onOpenCandidate(item.candidate_id, item.application_id, "joining")}>{item.is_my_approval ? "Review" : "Open"}</button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          </div>
          {canManage && (
            <div className="card border-0 shadow-sm">
              <div className="card-body p-3">
                <h2 className="h6 mb-2"><i className="bi bi-telephone-x me-1" aria-hidden="true" />Not reachable ({stats.needs_attention})</h2>
                <p className="small text-muted mb-2">3 or more unanswered calls in a row. Try WhatsApp, or put on hold.</p>
                <ApplicationList items={data.needs_attention} onOpenCandidate={onOpenCandidate} empty="Everyone is reachable."
                  renderActions={(app) => (
                    <button type="button" className="btn btn-sm btn-outline-warning" onClick={() => setMoving({ app, preset: { status: "on_hold" } })}>Hold</button>
                  )} />
              </div>
            </div>
          )}
        </div>
      </div>
      {moving && (
        <MoveModal application={moving.app} lookups={lookups} preset={moving.preset}
          isJobHod={moving.app.job?.hod_id === lookups.current_user.id}
          onClose={() => setMoving(null)} onMoved={() => onChanged()} />
      )}
    </div>
  );
}
