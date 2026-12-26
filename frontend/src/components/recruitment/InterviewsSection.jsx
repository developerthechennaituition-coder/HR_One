import { useCallback, useEffect, useState } from "react";
import { getApplicationInterviews } from "../../services/recruitmentApi.js";
import { EmptyState } from "./shared.jsx";
import { formatSlot } from "./format.js";
import {
  FeedbackSummary, InterviewBadges, PanelList, ReasonModal, ResultModal, ScheduleInterviewModal, WhereLink,
} from "./InterviewParts.jsx";

export default function InterviewsSection({ lookups, application, candidateName, onChanged }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  const [dialog, setDialog] = useState(null); // {type, interview?}

  const load = useCallback(async (signal) => {
    try {
      setData(await getApplicationInterviews(application.id, { signal }));
      setError("");
    } catch (loadError) {
      if (loadError?.name !== "AbortError") setError(loadError.message);
    }
  }, [application.id]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load, application.stage, application.status]);

  const changed = async () => { await load(); onChanged?.(); };

  if (error) return <div className="alert alert-danger py-2" role="alert">{error}</div>;
  if (!data) return <div className="text-center py-4"><span className="spinner-border" role="status" aria-label="Loading interviews" /></div>;

  const byRound = (key) => data.interviews.filter((item) => item.round_key === key);
  const started = (item) => new Date(item.scheduled_start) <= new Date();
  const nextRoundName = data.rounds.find((item) => item.key === data.next_round_key)?.name;

  return (
    <div className="d-grid gap-3">
      {data.can_coordinate && (
        <div className="d-flex flex-wrap justify-content-between align-items-center gap-2">
          <div className="small text-muted">
            {data.can_schedule ? `Next: ${nextRoundName}` : application.status !== "active" ? "Application is not active."
              : !["shortlisted", "interview", "hr_round"].includes(application.stage) ? "Shortlist the candidate to schedule interviews."
                : data.next_round_key ? "" : "All rounds are scheduled or passed."}
          </div>
          {data.can_schedule && (
            <button type="button" className="btn btn-sm btn-primary" onClick={() => setDialog({ type: "schedule" })}>
              <i className="bi bi-calendar-plus me-1" aria-hidden="true" />Schedule {nextRoundName}
            </button>
          )}
        </div>
      )}
      <ol className="list-unstyled d-grid gap-3 mb-0">
        {data.rounds.map((round, index) => {
          const attempts = byRound(round.key);
          return (
            <li key={round.key} className="card">
              <div className="card-body p-2 p-md-3">
                <div className="d-flex justify-content-between align-items-center mb-2">
                  <h3 className="h6 mb-0"><span className="text-muted me-1">{index + 1}.</span>{round.name}</h3>
                  {!attempts.length && <span className="badge text-bg-light border">Not scheduled</span>}
                </div>
                {attempts.length === 0 && <div className="small text-muted">{round.duration_minutes} min · {(round.criteria || []).join(", ")}</div>}
                <div className="d-grid gap-2">
                  {attempts.map((item) => (
                    <div key={item.id} className={`border rounded p-2 ${item.status === "cancelled" || item.status === "no_show" ? "opacity-75" : ""}`}>
                      <div className="d-flex flex-wrap justify-content-between gap-2">
                        <div>
                          <div className="fw-semibold">{formatSlot(item.scheduled_start, item.scheduled_end)}</div>
                          <div className="d-flex flex-wrap gap-2 align-items-center"><WhereLink interview={item} /><InterviewBadges interview={item} /></div>
                          <div className="mt-1"><span className="small text-muted me-1">Panel:</span><PanelList panel={item.panel} /></div>
                          {item.status_reason && <div className="small text-muted">Reason: {item.status_reason}</div>}
                          {item.calendar_event?.error && item.status === "scheduled" && (
                            <div className="small text-warning"><i className="bi bi-calendar-x me-1" aria-hidden="true" />Calendar sync failed ({item.calendar_event.error}) — the panel was invited by email instead.</div>
                          )}
                          {item.calendar_event?.event_id && !item.calendar_event?.error && item.status === "scheduled" && (
                            <div className="small text-success"><i className="bi bi-calendar-check me-1" aria-hidden="true" />On the panel's calendar{item.meeting_link_auto ? " · meeting link created automatically" : ""}</div>
                          )}
                          {item.result_remark && <div className="small text-muted">Remark: {item.result_remark}</div>}
                          {item.result_by_user && <div className="small text-muted">Result by {item.result_by_user.name}</div>}
                        </div>
                        {data.can_coordinate && item.status === "scheduled" && (
                          <div className="d-flex flex-wrap gap-1 align-items-start">
                            {started(item) && <button type="button" className="btn btn-sm btn-success" onClick={() => setDialog({ type: "result", interview: item })}>Record result</button>}
                            {!item.panel.some((member) => member.feedback_status === "submitted") && (
                              <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => setDialog({ type: "reschedule", interview: item })}>Reschedule</button>
                            )}
                            {started(item) && !item.panel.some((member) => member.feedback_status === "submitted") && (
                              <button type="button" className="btn btn-sm btn-outline-warning" onClick={() => setDialog({ type: "no_show", interview: item })}>No-show</button>
                            )}
                            <button type="button" className="btn btn-sm btn-outline-danger" onClick={() => setDialog({ type: "cancel", interview: item })}>Cancel</button>
                          </div>
                        )}
                      </div>
                      {item.feedback === null ? (
                        item.status !== "cancelled" && item.status !== "no_show" && (
                          <div className="small text-muted mt-2"><i className="bi bi-eye-slash me-1" aria-hidden="true" />Feedback is hidden until you submit your own scorecard.</div>
                        )
                      ) : item.feedback.length > 0 && (
                        <details className="mt-2" open={item.status === "scheduled" && started(item)}>
                          <summary className="small">Feedback ({item.feedback.length}/{item.panel.length})</summary>
                          <div className="mt-2"><FeedbackSummary feedback={item.feedback} criteria={item.criteria} /></div>
                        </details>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            </li>
          );
        })}
      </ol>
      {!data.rounds.length && <EmptyState icon="calendar">No interview rounds are configured for this job.</EmptyState>}

      {dialog?.type === "schedule" && (
        <ScheduleInterviewModal lookups={lookups} application={application} rounds={data.rounds} defaultRoundKey={data.next_round_key}
          candidateName={candidateName} onClose={() => setDialog(null)} onSaved={changed} />
      )}
      {dialog?.type === "reschedule" && (
        <ScheduleInterviewModal lookups={lookups} application={application} rounds={data.rounds} interview={dialog.interview}
          candidateName={candidateName} onClose={() => setDialog(null)} onSaved={changed} />
      )}
      {(dialog?.type === "cancel" || dialog?.type === "no_show") && (
        <ReasonModal interview={dialog.interview} kind={dialog.type} onClose={() => setDialog(null)} onSaved={changed} />
      )}
      {dialog?.type === "result" && <ResultModal interview={dialog.interview} onClose={() => setDialog(null)} onSaved={changed} />}
    </div>
  );
}
