import { useCallback, useEffect, useState } from "react";
import { getInterview, getMyInterviewSummary, listMyInterviews, openInterviewResume } from "../services/recruitmentApi.js";
import { EmptyState, Modal } from "../components/recruitment/shared.jsx";
import { formatCtc, formatExperience, formatSlot } from "../components/recruitment/format.js";
import { FeedbackFormModal, FeedbackSummary, InterviewBadges, PanelList, WhereLink } from "../components/recruitment/InterviewParts.jsx";
import "../components/recruitment/recruitment.css";

const BUCKETS = [
  { key: "upcoming", label: "Upcoming", icon: "calendar-event" },
  { key: "feedback_due", label: "Feedback due", icon: "pencil-square" },
  { key: "past", label: "Past", icon: "clock-history" },
];

function InterviewDetailModal({ interviewId, onClose, onGiveFeedback }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    getInterview(interviewId, { signal: controller.signal }).then(setData)
      .catch((loadError) => { if (loadError?.name !== "AbortError") setError(loadError.message); });
    return () => controller.abort();
  }, [interviewId]);
  const candidate = data?.candidate || {};
  return (
    <Modal title={candidate.name || "Interview"} subtitle={data ? `${data.round_name} — ${data.job?.title}` : ""} onClose={onClose} size="lg" labelId="interview-detail-title"
      footer={data?.can_submit_feedback ? <button type="button" className="btn btn-primary" onClick={() => onGiveFeedback(data)}>Give feedback</button> : null}>
      {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
      {!data && !error && <div className="text-center py-4"><span className="spinner-border" role="status" aria-label="Loading interview" /></div>}
      {data && (
        <div className="d-grid gap-3">
          <div className="d-flex flex-wrap justify-content-between gap-2">
            <div>
              <div className="fw-semibold">{formatSlot(data.scheduled_start, data.scheduled_end)}</div>
              <div className="d-flex flex-wrap gap-2 align-items-center"><WhereLink interview={data} /><InterviewBadges interview={data} /></div>
              <div className="mt-1"><span className="small text-muted me-1">Panel:</span><PanelList panel={data.panel} /></div>
            </div>
            {candidate.has_resume && (
              <button type="button" className="btn btn-sm btn-outline-primary align-self-start" onClick={() => openInterviewResume(data.id).catch((resumeError) => setError(resumeError.message))}>
                <i className="bi bi-file-earmark-person me-1" aria-hidden="true" />Open resume
              </button>
            )}
          </div>
          <dl className="row small mb-0">
            {[
              ["Current role", [candidate.current_designation, candidate.current_company].filter(Boolean).join(" at ")],
              ["Experience", `${formatExperience(candidate.total_experience)}${candidate.relevant_experience != null ? ` (${formatExperience(candidate.relevant_experience)} relevant)` : ""}`],
              ["Notice period", candidate.notice_period_days != null ? `${candidate.notice_period_days} days` : null],
              ["Location", candidate.current_location],
              ["Skills", (candidate.skills || []).join(", ")],
              ...(candidate.expected_ctc !== undefined ? [["Expected CTC", formatCtc(candidate.expected_ctc)]] : []),
            ].map(([label, value]) => (
              <div className="col-12 col-sm-6 mb-2" key={label}><dt className="text-muted fw-normal">{label}</dt><dd className="mb-0">{value || "—"}</dd></div>
            ))}
          </dl>
          {data.notes && <div className="small"><span className="text-muted">Notes:</span> {data.notes}</div>}
          <div>
            <h3 className="h6">Scorecard criteria</h3>
            <div className="d-flex flex-wrap gap-1">{(data.criteria || []).map((name) => <span key={name} className="badge text-bg-light border">{name}</span>)}</div>
          </div>
          {data.feedback_hidden ? (
            <div className="alert alert-info py-2 mb-0 small"><i className="bi bi-eye-slash me-1" aria-hidden="true" />Other panelists' feedback is hidden until you submit yours. This keeps every scorecard independent.</div>
          ) : (
            <>
              <div><h3 className="h6">Feedback for this round</h3><FeedbackSummary feedback={data.feedback || []} criteria={data.criteria} /></div>
              {data.other_rounds.filter((item) => item.feedback?.length).map((item) => (
                <div key={item.id}><h3 className="h6">{item.round_name} <span className="small text-muted fw-normal">{item.result_label || item.status_label}</span></h3><FeedbackSummary feedback={item.feedback} criteria={item.criteria} /></div>
              ))}
            </>
          )}
        </div>
      )}
    </Modal>
  );
}

export default function MyInterviews() {
  const [bucket, setBucket] = useState("upcoming");
  const [items, setItems] = useState([]);
  const [summary, setSummary] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [detailId, setDetailId] = useState(null);
  const [feedbackFor, setFeedbackFor] = useState(null);

  const load = useCallback(async (signal) => {
    setLoading(true);
    try {
      const [list, counts] = await Promise.all([listMyInterviews(bucket, { signal }), getMyInterviewSummary({ signal })]);
      setItems(list.items || []);
      setSummary(counts);
      setError("");
    } catch (loadError) {
      if (loadError?.name !== "AbortError") setError(loadError.message);
    } finally {
      setLoading(false);
    }
  }, [bucket]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  return (
    <section className="container-fluid py-3 px-2 px-md-4 recruitment-page">
      <header className="mb-3">
        <h1 className="h3 mb-1">My Interviews</h1>
        <p className="text-muted mb-0">Interviews where you are on the panel. Open one for the resume, then submit your scorecard after the interview.</p>
      </header>
      <div className="btn-group mb-3" role="group" aria-label="Interview list">
        {BUCKETS.map((item) => (
          <button key={item.key} type="button" className={`btn btn-sm ${bucket === item.key ? "btn-primary" : "btn-outline-primary"}`} aria-pressed={bucket === item.key} onClick={() => setBucket(item.key)}>
            <i className={`bi bi-${item.icon} me-1`} aria-hidden="true" />{item.label}
            {summary && item.key !== "past" && summary[item.key] > 0 && <span className={`badge ms-1 ${item.key === "feedback_due" ? "text-bg-danger" : "text-bg-light"}`}>{summary[item.key]}</span>}
          </button>
        ))}
      </div>
      {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
      {notice && <div className="alert alert-success py-2" role="status">{notice}</div>}
      {loading && !items.length ? (
        <div className="text-center py-5"><span className="spinner-border" role="status" aria-label="Loading interviews" /></div>
      ) : !items.length ? (
        <EmptyState icon="calendar-check">{bucket === "feedback_due" ? "No feedback pending. Thank you!" : bucket === "upcoming" ? "No upcoming interviews." : "No past interviews."}</EmptyState>
      ) : (
        <div className="row g-3">
          {items.map((item) => (
            <div key={item.id} className="col-12 col-lg-6">
              <div className="card border-0 shadow-sm h-100">
                <div className="card-body p-3">
                  <div className="d-flex justify-content-between gap-2">
                    <div className="min-w-0">
                      <h2 className="h6 mb-0 text-truncate">{item.candidate?.name}</h2>
                      <div className="small text-muted">{item.round_name} · {item.job?.title}</div>
                    </div>
                    <InterviewBadges interview={item} />
                  </div>
                  <div className="mt-2 fw-semibold">{formatSlot(item.scheduled_start, item.scheduled_end)}</div>
                  <div className="d-flex flex-wrap gap-3 align-items-center mt-1">
                    <WhereLink interview={item} />
                    {item.my_feedback_status === "submitted" && <span className="small text-success"><i className="bi bi-check-circle me-1" aria-hidden="true" />Feedback submitted</span>}
                  </div>
                  <div className="small text-muted mt-1">{formatExperience(item.candidate?.total_experience)} · {item.candidate?.current_company || "—"}</div>
                  <div className="d-flex flex-wrap gap-2 mt-3">
                    <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => setDetailId(item.id)}>Details</button>
                    {item.candidate?.has_resume && <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => openInterviewResume(item.id).catch((resumeError) => setError(resumeError.message))}>Resume</button>}
                    {item.can_submit_feedback && <button type="button" className="btn btn-sm btn-primary" onClick={() => setFeedbackFor(item)}>Give feedback</button>}
                  </div>
                </div>
              </div>
            </div>
          ))}
        </div>
      )}
      {detailId && <InterviewDetailModal interviewId={detailId} onClose={() => setDetailId(null)} onGiveFeedback={(interview) => { setDetailId(null); setFeedbackFor(interview); }} />}
      {feedbackFor && (
        <FeedbackFormModal interview={feedbackFor} onClose={() => setFeedbackFor(null)}
          onSubmitted={() => { setNotice("Feedback submitted. You can now see the rest of the panel's feedback in Details."); void load(); }} />
      )}
    </section>
  );
}
