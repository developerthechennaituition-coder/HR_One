import { useEffect, useMemo, useState } from "react";
import {
  cancelInterview, checkInterviewConflicts, markNoShow, recordInterviewResult, rescheduleInterview,
  scheduleInterview, submitInterviewFeedback,
} from "../../services/recruitmentApi.js";
import { Modal } from "./shared.jsx";
import {
  INTERVIEW_STATUS_TONES, RECOMMENDATIONS, RECOMMENDATION_TONES, RESULT_TONES, SCORE_LABELS,
  formatDateTime, formatSlot, orgLocalInputFromIso,
} from "./format.js";

const MODES = [
  { key: "video", label: "Video call", icon: "camera-video" },
  { key: "in_person", label: "In person", icon: "building" },
  { key: "phone", label: "Phone", icon: "telephone" },
];

export function PanelPicker({ panelists, value, onChange, idPrefix = "panel" }) {
  const [query, setQuery] = useState("");
  const selected = value.map((userId) => panelists.find((person) => person.id === userId) || { id: userId, name: "Unknown" });
  const term = query.trim().toLowerCase();
  const matches = term
    ? panelists.filter((person) => !value.includes(person.id) && [person.name, person.employee_id, person.designation, person.department]
      .some((field) => String(field || "").toLowerCase().includes(term))).slice(0, 8)
    : [];
  return (
    <div>
      <div className="d-flex flex-wrap gap-1 mb-2">
        {selected.map((person) => (
          <span key={person.id} className="badge text-bg-light border d-inline-flex align-items-center gap-1 py-2">
            {person.name}{person.designation ? <span className="text-muted fw-normal">· {person.designation}</span> : null}
            <button type="button" className="btn-close btn-close-sm" style={{ fontSize: "0.6rem" }} aria-label={`Remove ${person.name}`}
              onClick={() => onChange(value.filter((userId) => userId !== person.id))} />
          </span>
        ))}
        {!selected.length && <span className="small text-muted">No panel members yet.</span>}
      </div>
      <div className="position-relative">
        <input id={`${idPrefix}-search`} className="form-control form-control-sm" placeholder="Add panel member — type a name, ID or designation"
          value={query} onChange={(event) => setQuery(event.target.value)} autoComplete="off" aria-label="Search panel members" />
        {matches.length > 0 && (
          <ul className="list-group position-absolute w-100 shadow-sm recruitment-suggest" role="listbox">
            {matches.map((person) => (
              <li key={person.id} className="list-group-item list-group-item-action py-1" role="option" aria-selected="false"
                onMouseDown={(event) => { event.preventDefault(); onChange([...value, person.id]); setQuery(""); }}>
                <span className="fw-semibold">{person.name}</span>
                <span className="small text-muted ms-2">{[person.employee_id, person.designation, person.department].filter(Boolean).join(" · ")}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  );
}

/** Schedule a new round, or reschedule an existing interview. */
export function ScheduleInterviewModal({ lookups, application, rounds, defaultRoundKey, interview = null, candidateName, onClose, onSaved }) {
  const editing = Boolean(interview);
  const initialRound = rounds.find((item) => item.key === (interview?.round_key || defaultRoundKey)) || rounds[0];
  const [roundKey, setRoundKey] = useState(initialRound?.key || "");
  const round = rounds.find((item) => item.key === roundKey) || initialRound;
  const [form, setForm] = useState(() => ({
    scheduled_at: interview ? orgLocalInputFromIso(interview.scheduled_start) : "",
    duration_minutes: interview?.duration_minutes || round?.duration_minutes || 60,
    mode: interview?.mode || round?.mode || "video",
    location: interview?.location || "",
    meeting_link: interview?.meeting_link || "",
    notes: interview?.notes || "",
    panel_ids: interview ? interview.panel.map((member) => member.user_id) : (round?.default_panel_ids || []),
    reason: "",
    notify_candidate: true,
  }));
  const calendar = lookups.integrations?.calendar;
  const autoLink = Boolean(calendar?.auto_meeting_link);
  const calendarLabel = calendar?.provider === "microsoft" ? "Teams" : "Google Meet";
  const [conflicts, setConflicts] = useState([]);
  const [checking, setChecking] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const set = (field, value) => setForm((current) => ({ ...current, [field]: value }));

  const changeRound = (key) => {
    const next = rounds.find((item) => item.key === key);
    setRoundKey(key);
    if (next && !editing) {
      setForm((current) => ({ ...current, duration_minutes: next.duration_minutes, mode: next.mode, panel_ids: next.default_panel_ids || [] }));
    }
  };

  // Live conflict check (leave, holidays, double booking) as HR picks a slot.
  useEffect(() => {
    if (!form.scheduled_at) { setConflicts([]); return undefined; }
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      setChecking(true);
      try {
        const result = await checkInterviewConflicts({
          application_id: application.id, scheduled_at: form.scheduled_at, duration_minutes: Number(form.duration_minutes) || 60,
          panel_ids: form.panel_ids, exclude_interview_id: interview?.id || null,
        }, { signal: controller.signal });
        setConflicts(result.conflicts || []);
        setAcknowledged(false);
      } catch (checkError) {
        if (checkError?.name !== "AbortError") setConflicts([]);
      } finally {
        setChecking(false);
      }
    }, 400);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [application.id, form.scheduled_at, form.duration_minutes, form.panel_ids, interview?.id]);

  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    const payload = {
      scheduled_at: form.scheduled_at,
      duration_minutes: Number(form.duration_minutes),
      mode: form.mode,
      location: form.location.trim() || null,
      meeting_link: form.meeting_link.trim() || null,
      notes: form.notes.trim() || null,
      panel_ids: form.panel_ids,
      notify_candidate: form.notify_candidate,
      ignore_conflicts: acknowledged,
    };
    try {
      const saved = editing
        ? await rescheduleInterview(interview.id, { ...payload, reason: form.reason.trim() })
        : await scheduleInterview(application.id, { ...payload, round_key: roundKey });
      onSaved?.(saved);
      onClose();
    } catch (saveError) {
      if (saveError.status === 409 && Array.isArray(saveError.detail?.conflicts)) setConflicts(saveError.detail.conflicts);
      setError(saveError.message);
    } finally {
      setBusy(false);
    }
  };

  const blocked = conflicts.length > 0 && !acknowledged;
  return (
    <Modal title={editing ? `Reschedule ${interview.round_name}` : "Schedule interview"} subtitle={candidateName} onClose={onClose} size="lg" labelId="schedule-title"
      footer={<>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="schedule-form" className="btn btn-primary"
          disabled={busy || !form.scheduled_at || !form.panel_ids.length || blocked || (editing && form.reason.trim().length < 2)}>
          {busy ? "Saving..." : editing ? "Reschedule" : "Schedule & send invites"}
        </button>
      </>}>
      <form id="schedule-form" onSubmit={submit} className="d-grid gap-3">
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        <div className="row g-3">
          <div className="col-12 col-md-6">
            <label className="form-label" htmlFor="schedule-round">Round</label>
            <select id="schedule-round" className="form-select" value={roundKey} disabled={editing} onChange={(event) => changeRound(event.target.value)}>
              {rounds.map((item, index) => <option key={item.key} value={item.key}>{index + 1}. {item.name}</option>)}
            </select>
          </div>
          <div className="col-7 col-md-4">
            <label className="form-label" htmlFor="schedule-at">Date &amp; time <span className="text-danger">*</span></label>
            <input id="schedule-at" type="datetime-local" className="form-control" required value={form.scheduled_at} onChange={(event) => set("scheduled_at", event.target.value)} />
          </div>
          <div className="col-5 col-md-2">
            <label className="form-label" htmlFor="schedule-duration">Minutes</label>
            <input id="schedule-duration" type="number" min="15" max="480" step="15" className="form-control" value={form.duration_minutes}
              onChange={(event) => set("duration_minutes", event.target.value)} />
          </div>
          <div className="col-12">
            <span className="form-label d-block">Mode</span>
            <div className="btn-group" role="group" aria-label="Interview mode">
              {MODES.map((mode) => (
                <button key={mode.key} type="button" className={`btn btn-sm ${form.mode === mode.key ? "btn-primary" : "btn-outline-primary"}`}
                  aria-pressed={form.mode === mode.key} onClick={() => set("mode", mode.key)}>
                  <i className={`bi bi-${mode.icon} me-1`} aria-hidden="true" />{mode.label}
                </button>
              ))}
            </div>
          </div>
          {form.mode === "video" && (
            <div className="col-12">
              <label className="form-label" htmlFor="schedule-link">Meeting link {!autoLink && <span className="text-danger">*</span>}</label>
              <input id="schedule-link" type="url" className="form-control" value={form.meeting_link}
                placeholder={autoLink ? `Leave blank to create a ${calendarLabel} link automatically` : "https://meet.google.com/..."}
                onChange={(event) => set("meeting_link", event.target.value)} required={!autoLink} pattern="https://.*" />
              {calendar?.enabled && <div className="form-text"><i className="bi bi-calendar-check me-1" aria-hidden="true" />The panel gets the invite in {calendar.provider_label}.</div>}
            </div>
          )}
          {form.mode === "in_person" && (
            <div className="col-12">
              <label className="form-label" htmlFor="schedule-location">Venue <span className="text-danger">*</span></label>
              <input id="schedule-location" className="form-control" maxLength={300} value={form.location} onChange={(event) => set("location", event.target.value)} required />
            </div>
          )}
          <div className="col-12">
            <span className="form-label d-block">Interview panel <span className="text-danger">*</span></span>
            <PanelPicker panelists={lookups.panelists} value={form.panel_ids} onChange={(value) => set("panel_ids", value)} idPrefix="schedule-panel" />
          </div>
          <div className="col-12">
            <label className="form-label" htmlFor="schedule-notes">Instructions for the candidate</label>
            <textarea id="schedule-notes" className="form-control" rows={2} maxLength={2000} placeholder="e.g. Bring a photo ID and updated resume"
              value={form.notes} onChange={(event) => set("notes", event.target.value)} />
          </div>
          {editing && (
            <div className="col-12">
              <label className="form-label" htmlFor="schedule-reason">Reason for rescheduling <span className="text-danger">*</span></label>
              <input id="schedule-reason" className="form-control" maxLength={500} value={form.reason} onChange={(event) => set("reason", event.target.value)} required />
            </div>
          )}
          <div className="col-12">
            <div className="form-check">
              <input id="schedule-notify" type="checkbox" className="form-check-input" checked={form.notify_candidate} onChange={(event) => set("notify_candidate", event.target.checked)} />
              <label className="form-check-label" htmlFor="schedule-notify">Email the candidate a calendar invite</label>
            </div>
          </div>
        </div>
        {checking && <div className="small text-muted" role="status"><span className="spinner-border spinner-border-sm me-1" aria-hidden="true" />Checking availability…</div>}
        {conflicts.length > 0 && (
          <div className="alert alert-warning py-2 mb-0" role="alert">
            <div className="fw-semibold mb-1"><i className="bi bi-exclamation-triangle me-1" aria-hidden="true" />Availability conflicts</div>
            <ul className="mb-2 ps-3 small">{conflicts.map((item) => <li key={item.message}>{item.message}</li>)}</ul>
            <div className="form-check">
              <input id="schedule-ack" type="checkbox" className="form-check-input" checked={acknowledged} onChange={(event) => setAcknowledged(event.target.checked)} />
              <label className="form-check-label small" htmlFor="schedule-ack">Schedule anyway</label>
            </div>
          </div>
        )}
        {!checking && form.scheduled_at && form.panel_ids.length > 0 && conflicts.length === 0 && (
          <div className="small text-success"><i className="bi bi-check-circle me-1" aria-hidden="true" />No conflicts found for the panel or candidate.</div>
        )}
      </form>
    </Modal>
  );
}

export function ReasonModal({ interview, kind, onClose, onSaved }) {
  const [reason, setReason] = useState("");
  const [notifyCandidate, setNotifyCandidate] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const isCancel = kind === "cancel";
  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const payload = { reason: reason.trim(), notify_candidate: notifyCandidate };
      onSaved?.(isCancel ? await cancelInterview(interview.id, payload) : await markNoShow(interview.id, payload));
      onClose();
    } catch (saveError) {
      setError(saveError.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal title={isCancel ? `Cancel ${interview.round_name}` : `Mark no-show · ${interview.round_name}`} onClose={onClose} size="" labelId="reason-title"
      footer={<>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Back</button>
        <button type="submit" form="reason-form" className="btn btn-danger" disabled={busy || reason.trim().length < 2}>{isCancel ? "Cancel interview" : "Mark no-show"}</button>
      </>}>
      <form id="reason-form" onSubmit={submit} className="d-grid gap-3">
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        <div>
          <label className="form-label" htmlFor="reason-text">Reason <span className="text-danger">*</span></label>
          <textarea id="reason-text" className="form-control" rows={3} maxLength={500} value={reason} onChange={(event) => setReason(event.target.value)} required />
        </div>
        {isCancel && (
          <div className="form-check">
            <input id="reason-notify" type="checkbox" className="form-check-input" checked={notifyCandidate} onChange={(event) => setNotifyCandidate(event.target.checked)} />
            <label className="form-check-label" htmlFor="reason-notify">Email the candidate about the cancellation</label>
          </div>
        )}
        <div className="small text-muted">The panel is notified and the calendar invite is withdrawn.</div>
      </form>
    </Modal>
  );
}

export function FeedbackSummary({ feedback = [], criteria = [] }) {
  if (!feedback.length) return <div className="small text-muted">No feedback submitted yet.</div>;
  return (
    <div className="d-grid gap-2">
      {feedback.map((item) => (
        <div key={item.id} className="border rounded p-2">
          <div className="d-flex flex-wrap justify-content-between gap-2">
            <span className="fw-semibold">{item.panelist?.name || "Panelist"}</span>
            <span>
              <span className={`badge text-bg-${RECOMMENDATION_TONES[item.recommendation] || "secondary"} me-1`}>{item.recommendation_label}</span>
              <span className="badge text-bg-light border">{item.average_score}/5</span>
            </span>
          </div>
          <div className="d-flex flex-wrap gap-2 small mt-1">
            {(criteria.length ? criteria : Object.keys(item.scores || {})).map((name) => (
              <span key={name} className="text-muted">{name}: <strong className="text-body">{item.scores?.[name] ?? "—"}</strong></span>
            ))}
          </div>
          {item.strengths && <div className="small mt-1"><span className="text-success fw-semibold">Strengths:</span> <span className="recruitment-prewrap">{item.strengths}</span></div>}
          {item.concerns && <div className="small"><span className="text-danger fw-semibold">Concerns:</span> <span className="recruitment-prewrap">{item.concerns}</span></div>}
          {item.comments && <div className="small text-muted recruitment-prewrap">{item.comments}</div>}
          <div className="small text-muted">{formatDateTime(item.submitted_at)}</div>
        </div>
      ))}
    </div>
  );
}

export function ResultModal({ interview, onClose, onSaved }) {
  const [result, setResult] = useState("");
  const [remark, setRemark] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = interview.feedback_pending_count || 0;
  const recommendationCounts = useMemo(() => {
    const counts = {};
    (interview.feedback || []).forEach((item) => { counts[item.recommendation] = (counts[item.recommendation] || 0) + 1; });
    return counts;
  }, [interview.feedback]);
  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      onSaved?.(await recordInterviewResult(interview.id, { result, remark: remark.trim() || null }));
      onClose();
    } catch (saveError) {
      setError(saveError.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal title={`Result · ${interview.round_name}`} subtitle={formatSlot(interview.scheduled_start, interview.scheduled_end)} onClose={onClose} size="lg" labelId="result-title"
      footer={<>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="result-form" className="btn btn-primary" disabled={busy || !result || (pending > 0 && !remark.trim())}>Save result</button>
      </>}>
      <form id="result-form" onSubmit={submit} className="d-grid gap-3">
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        <div className="d-flex flex-wrap gap-2">
          {RECOMMENDATIONS.map((item) => recommendationCounts[item.key] ? (
            <span key={item.key} className={`badge text-bg-${item.tone}`}>{recommendationCounts[item.key]} × {item.label}</span>
          ) : null)}
          {pending > 0 && <span className="badge text-bg-warning">{pending} feedback pending</span>}
        </div>
        <FeedbackSummary feedback={interview.feedback || []} criteria={interview.criteria} />
        <div>
          <span className="form-label d-block">Round result <span className="text-danger">*</span></span>
          <div className="btn-group" role="radiogroup" aria-label="Round result">
            {[["pass", "Pass", "success"], ["hold", "Hold", "warning"], ["fail", "Not selected", "danger"]].map(([key, label, tone]) => (
              <button key={key} type="button" role="radio" aria-checked={result === key}
                className={`btn ${result === key ? `btn-${tone}` : `btn-outline-${tone}`}`} onClick={() => setResult(key)}>{label}</button>
            ))}
          </div>
          {result === "fail" && <div className="form-text text-danger">The application will be rejected (reason: Failed interview) and pending follow-ups cancelled.</div>}
          {result === "pass" && <div className="form-text">Passing the last round moves the candidate to HR Round and asks the HOD for the final decision.</div>}
        </div>
        <div>
          <label className="form-label" htmlFor="result-remark">Remark {pending > 0 && <span className="text-danger">* (feedback still pending)</span>}</label>
          <textarea id="result-remark" className="form-control" rows={2} maxLength={2000} value={remark} onChange={(event) => setRemark(event.target.value)} />
        </div>
      </form>
    </Modal>
  );
}

export function FeedbackFormModal({ interview, onClose, onSubmitted }) {
  const criteria = interview.criteria || [];
  const [scores, setScores] = useState({});
  const [recommendation, setRecommendation] = useState("");
  const [strengths, setStrengths] = useState("");
  const [concerns, setConcerns] = useState("");
  const [comments, setComments] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const complete = criteria.every((name) => scores[name]) && recommendation;
  const average = criteria.length && criteria.every((name) => scores[name])
    ? (criteria.reduce((sum, name) => sum + scores[name], 0) / criteria.length).toFixed(1) : null;
  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await submitInterviewFeedback(interview.id, {
        scores, recommendation, strengths: strengths.trim() || null, concerns: concerns.trim() || null, comments: comments.trim() || null,
      });
      onSubmitted?.();
      onClose();
    } catch (saveError) {
      setError(saveError.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Modal title={`Scorecard · ${interview.candidate?.name || "Candidate"}`} subtitle={`${interview.round_name} — ${interview.job?.title}`} onClose={onClose} size="lg" labelId="feedback-title"
      footer={<>
        <span className="me-auto small text-muted">Your feedback is final once submitted and is hidden from other panelists until they submit theirs.</span>
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="feedback-form" className="btn btn-primary" disabled={busy || !complete}>{busy ? "Submitting..." : "Submit feedback"}</button>
      </>}>
      <form id="feedback-form" onSubmit={submit} className="d-grid gap-3">
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        <div className="table-responsive">
          <table className="table table-sm align-middle mb-0">
            <thead><tr><th scope="col">Criterion</th>{[1, 2, 3, 4, 5].map((score) => <th key={score} scope="col" className="text-center small" title={SCORE_LABELS[score]}>{score}</th>)}</tr></thead>
            <tbody>
              {criteria.map((name) => (
                <tr key={name}>
                  <th scope="row" className="fw-normal">{name}</th>
                  {[1, 2, 3, 4, 5].map((score) => (
                    <td key={score} className="text-center">
                      <input type="radio" className="form-check-input" name={`score-${name}`} aria-label={`${name}: ${score} — ${SCORE_LABELS[score]}`}
                        checked={scores[name] === score} onChange={() => setScores((current) => ({ ...current, [name]: score }))} />
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
          <div className="small text-muted">1 = Poor · 3 = Average · 5 = Excellent{average ? ` · Average ${average}/5` : ""}</div>
        </div>
        <div>
          <span className="form-label d-block">Recommendation <span className="text-danger">*</span></span>
          <div className="d-flex flex-wrap gap-2" role="radiogroup" aria-label="Recommendation">
            {RECOMMENDATIONS.map((item) => (
              <button key={item.key} type="button" role="radio" aria-checked={recommendation === item.key}
                className={`btn btn-sm ${recommendation === item.key ? `btn-${item.tone}` : `btn-outline-${item.tone}`}`}
                onClick={() => setRecommendation(item.key)}>{item.label}</button>
            ))}
          </div>
        </div>
        <div className="row g-2">
          <div className="col-12 col-md-6">
            <label className="form-label" htmlFor="fb-strengths">Strengths</label>
            <textarea id="fb-strengths" className="form-control" rows={3} maxLength={3000} value={strengths} onChange={(event) => setStrengths(event.target.value)} />
          </div>
          <div className="col-12 col-md-6">
            <label className="form-label" htmlFor="fb-concerns">Concerns</label>
            <textarea id="fb-concerns" className="form-control" rows={3} maxLength={3000} value={concerns} onChange={(event) => setConcerns(event.target.value)} />
          </div>
          <div className="col-12">
            <label className="form-label" htmlFor="fb-comments">Other comments</label>
            <textarea id="fb-comments" className="form-control" rows={2} maxLength={3000} value={comments} onChange={(event) => setComments(event.target.value)} />
          </div>
        </div>
      </form>
    </Modal>
  );
}

export function InterviewBadges({ interview }) {
  return (
    <span className="d-inline-flex flex-wrap gap-1">
      <span className={`badge text-bg-${INTERVIEW_STATUS_TONES[interview.status] || "secondary"}`}>{interview.status_label}</span>
      {interview.result && <span className={`badge text-bg-${RESULT_TONES[interview.result] || "secondary"}`}>{interview.result_label}</span>}
      {interview.status === "scheduled" && interview.feedback_pending_count > 0 && new Date(interview.scheduled_start) < new Date() && (
        <span className="badge text-bg-warning">{interview.feedback_pending_count} feedback pending</span>
      )}
    </span>
  );
}

export function PanelList({ panel = [] }) {
  return (
    <span className="small">
      {panel.map((member, index) => (
        <span key={member.user_id} className="text-nowrap">
          {index > 0 && ", "}
          <i className={`bi ${member.feedback_status === "submitted" ? "bi-check-circle-fill text-success" : "bi-circle text-muted"} me-1`}
            aria-label={member.feedback_status === "submitted" ? "Feedback submitted" : "Feedback pending"} />
          {member.name}
        </span>
      ))}
    </span>
  );
}

export function WhereLink({ interview }) {
  if (interview.mode === "video" && interview.meeting_link) {
    return <a href={interview.meeting_link} target="_blank" rel="noopener noreferrer" className="small"><i className="bi bi-camera-video me-1" aria-hidden="true" />Join meeting</a>;
  }
  if (interview.mode === "in_person") return <span className="small"><i className="bi bi-geo-alt me-1" aria-hidden="true" />{interview.location}</span>;
  return <span className="small"><i className="bi bi-telephone me-1" aria-hidden="true" />{interview.mode_label}</span>;
}
