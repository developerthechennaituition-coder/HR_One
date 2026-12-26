import { useState } from "react";
import { testCalendarConnection } from "../../services/recruitmentApi.js";

/** HR-only indicator for the optional integrations (configured in backend/.env). */
export default function IntegrationsStatus({ integrations }) {
  const [open, setOpen] = useState(false);
  const [testing, setTesting] = useState(false);
  const [result, setResult] = useState(null);
  if (!integrations) return null;
  const ai = integrations.resume_parsing || {};
  const calendar = integrations.calendar || {};
  const test = async () => {
    setTesting(true);
    setResult(null);
    try {
      await testCalendarConnection();
      setResult({ ok: true, text: `Connected to ${calendar.provider_label} as ${calendar.organizer}.` });
    } catch (error) {
      setResult({ ok: false, text: error.message });
    } finally {
      setTesting(false);
    }
  };
  return (
    <div className="position-relative">
      <button type="button" className="btn btn-sm btn-outline-secondary" aria-expanded={open} onClick={() => setOpen((value) => !value)}>
        <i className="bi bi-plug me-1" aria-hidden="true" />Integrations
        <span className={`badge ms-2 ${ai.enabled ? "text-bg-success" : "text-bg-light border"}`}>AI {ai.enabled ? "on" : "off"}</span>
        <span className={`badge ms-1 ${calendar.enabled ? "text-bg-success" : "text-bg-light border"}`}>Calendar {calendar.enabled ? "on" : "off"}</span>
      </button>
      {open && (
        <div className="card shadow position-absolute end-0 mt-1" style={{ zIndex: 20, width: 360 }}>
          <div className="card-body p-3 small d-grid gap-2">
            <div>
              <div className="fw-semibold">AI resume parsing — {ai.enabled ? "on" : "off"}</div>
              <div className="text-muted">{ai.enabled ? `Auto-fill in Add candidate uses ${ai.model}.` : "Add ANTHROPIC_API_KEY to backend/.env and restart to turn it on."}</div>
            </div>
            <div>
              <div className="fw-semibold">Calendar sync — {calendar.enabled ? `on (${calendar.provider_label})` : "off"}</div>
              {calendar.enabled ? (
                <div className="text-muted">Interviews go on panelists' calendars from {calendar.organizer}{calendar.auto_meeting_link ? "; video links are created automatically" : ""}.</div>
              ) : (
                <div className="text-muted">
                  {calendar.missing?.length ? <>Missing in backend/.env: {calendar.missing.join(", ")}.</> : "Set RECRUITMENT_CALENDAR_PROVIDER (google or microsoft) in backend/.env to turn it on."}
                  {" "}Invites are sent by email meanwhile.
                </div>
              )}
              {calendar.enabled && (
                <button type="button" className="btn btn-sm btn-outline-primary mt-2" disabled={testing} onClick={test}>{testing ? "Testing…" : "Test calendar connection"}</button>
              )}
              {result && <div className={`mt-2 ${result.ok ? "text-success" : "text-danger"}`} role="status">{result.text}</div>}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
