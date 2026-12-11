import { useState } from "react";
import { formatIST } from "../services/attendanceHistoryFormat";
import { formatClock, formatDuration } from "./WfhTimeline.jsx";

const WEEKDAYS = [
  ["monday", "Mon"], ["tuesday", "Tue"], ["wednesday", "Wed"], ["thursday", "Thu"],
  ["friday", "Fri"], ["saturday", "Sat"], ["sunday", "Sun"],
];

const clockMinutes = (value) => {
  const [h, m] = String(value || "").split(":");
  const hour = Number(h);
  const minute = Number(m);
  return Number.isFinite(hour) && Number.isFinite(minute) ? hour * 60 + minute : null;
};

const STATUS_CLASS = {
  Active: "is-ok", Expired: "is-bad", "Not started": "is-wait",
  approved: "is-ok", pending: "is-wait", rejected: "is-bad", cancelled: "is-muted",
};
const STATUS_TEXT = { approved: "Approved", pending: "Pending", rejected: "Rejected", cancelled: "Cancelled" };

export function StatusPill({ tone, children }) {
  return <span className={`wfh-pill ${tone || "is-muted"}`}>{children}</span>;
}

export function SectionCard({ number, icon, title, subtitle, aside, children }) {
  return (
    <section className="wfh-card" aria-labelledby={`wfh-section-${number}`}>
      <header className="wfh-card-head">
        <span className="wfh-card-icon" aria-hidden="true"><i className={`bi ${icon}`} /></span>
        <div className="wfh-card-title">
          <h2 id={`wfh-section-${number}`}><span className="wfh-card-num">{number}</span>{title}</h2>
          {subtitle && <p>{subtitle}</p>}
        </div>
        {aside && <div className="wfh-card-aside">{aside}</div>}
      </header>
      <div className="wfh-card-body">{children}</div>
    </section>
  );
}

function Fact({ label, children, wide }) {
  return (
    <div className={`wfh-fact${wide ? " is-wide" : ""}`}>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

/** 1. WFH Permission: today's permission, leave and the permitted check-in/out times. */
export function WfhPermissionSection({ settings, day, companyDate }) {
  const permission = day?.wfh_permission;
  const [showTodayDetails, setShowTodayDetails] = useState(false);
  const todaySummary = day?.status ? day : settings?.wfh_day;
  const scheduleMinutes = (() => {
    const start = clockMinutes(settings?.wfh_permitted_start_time);
    const end = clockMinutes(settings?.wfh_permitted_end_time);
    return start !== null && end !== null && end > start ? end - start : null;
  })();
  const permissions = day?.permissions_today || [];
  const leaves = day?.leaves_today || [];
  const weekdayAliases = {
    mon: "monday", tue: "tuesday", tues: "tuesday", wed: "wednesday",
    thu: "thursday", thur: "thursday", thurs: "thursday", fri: "friday",
    sat: "saturday", sun: "sunday",
  };
  const configuredDays = permission?.weekdays ?? settings?.wfh_permitted_weekdays ?? [];
  const activeDays = new Set(
    (Array.isArray(configuredDays) ? configuredDays : [])
      .map((value) => String(value).trim().toLowerCase())
      .map((value) => weekdayAliases[value] || value)
      .filter((value) => WEEKDAYS.some(([key]) => key === value)),
  );
  const todayKey = (() => {
    if (day?.weekday) {
      const value = String(day.weekday).trim().toLowerCase();
      return weekdayAliases[value] || value;
    }
    const parsed = /^\d{4}-\d{2}-\d{2}$/.test(companyDate || "") ? new Date(`${companyDate}T12:00:00`) : null;
    return parsed && !Number.isNaN(parsed.getTime())
      ? ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"][parsed.getDay()]
      : null;
  })();
  const adjusted = permission && (permission.applicable_start !== settings?.wfh_permitted_start_time || permission.applicable_end !== settings?.wfh_permitted_end_time);

  return (
    <SectionCard
      number="1"
      icon="bi-calendar2-check"
      title="WFH Permission"
      subtitle={`Permission and leave for ${companyDate}`}
      aside={permission?.status ? <StatusPill tone={STATUS_CLASS[permission.status]}>{permission.status}</StatusPill> : null}
    >
      <dl className="wfh-facts">
        <Fact label="Permission date">{companyDate}</Fact>
        <Fact label="Permitted period">
          {settings?.wfh_permitted_from && settings?.wfh_permitted_to ? `${settings.wfh_permitted_from} to ${settings.wfh_permitted_to}` : "Not configured"}
        </Fact>
        <Fact label="Scheduled start time">{formatClock(settings?.wfh_permitted_start_time)}</Fact>
        <Fact label="Scheduled end time">{formatClock(settings?.wfh_permitted_end_time)}</Fact>
        <Fact label="Daily duration">{scheduleMinutes ? formatDuration(scheduleMinutes) : "—"}</Fact>
        <Fact label="Today">
          <button type="button" className="wfh-today-status" onClick={() => setShowTodayDetails(true)}
            aria-haspopup="dialog" aria-label={`View details for ${todaySummary?.status || (permission?.working_day_today === false ? "Non-working day" : "Working day")}`}>
            <StatusPill tone={
              ["Working Day"].includes(todaySummary?.status) ? "is-ok" :
              ["Holiday", "Leave", "Weekly Off", "WFH Not Allowed"].includes(todaySummary?.status) ? "is-warn" :
              permission?.working_day_today === false ? "is-bad" : "is-ok"
            }>{todaySummary?.status || (permission?.working_day_today === false ? "Non-working day" : "Working day")}</StatusPill>
            <span className="wfh-today-hint">View details <i className="bi bi-box-arrow-up-right" aria-hidden="true" /></span>
          </button>
        </Fact>
        <Fact label="Applicable working days" wide>
          <span className="wfh-days">
            {WEEKDAYS.map(([key, label]) => (
              <span key={key} className={`wfh-day${activeDays.has(key) ? " is-on" : ""}${todayKey === key ? " is-today" : ""}`}>{label}</span>
            ))}
          </span>
        </Fact>
      </dl>

      {showTodayDetails && (
        <div className="wfh-modal-backdrop" role="presentation" onMouseDown={(event) => {
          if (event.target === event.currentTarget) setShowTodayDetails(false);
        }}>
          <section className="wfh-today-modal" role="dialog" aria-modal="true" aria-labelledby="wfh-today-modal-title">
            <header>
              <div><h3 id="wfh-today-modal-title">Today&apos;s status details</h3><p>{companyDate}</p></div>
              <button type="button" className="wfh-modal-close" onClick={() => setShowTodayDetails(false)} aria-label="Close details"><i className="bi bi-x-lg" /></button>
            </header>
            <dl className="wfh-facts is-compact">
              <Fact label="Date">{todaySummary?.date || companyDate}</Fact>
              <Fact label="Day">{todaySummary?.weekday || todayKey || "—"}</Fact>
              <Fact label="Status"><StatusPill tone={todaySummary?.status === "Working Day" ? "is-ok" : "is-warn"}>{todaySummary?.status || "Working Day"}</StatusPill></Fact>
              <Fact label="Details" wide>{todaySummary?.reason || "WFH permission is configured for this date."}</Fact>
              {todaySummary?.wfh_permission && <>
                <Fact label="WFH availability">{todaySummary.wfh_permission.check_in_allowed_today ? "Available" : "Not available"}</Fact>
                {todaySummary.wfh_permission.blocked_reason && <Fact label="WFH restriction" wide>{todaySummary.wfh_permission.blocked_reason}</Fact>}
              </>}
              {todaySummary?.holiday && <>
                <Fact label="Holiday name">{todaySummary.holiday.name || "—"}</Fact>
                <Fact label="Holiday type">{todaySummary.holiday.type || "—"}</Fact>
                <Fact label="Holiday date">{todaySummary.holiday.date || companyDate}</Fact>
              </>}
              {(todaySummary?.leaves_today || []).length > 0 ? (
                <Fact label="Leave details" wide>
                  <ul className="mb-0 ps-3">
                    {todaySummary.leaves_today.map((item, index) => (
                      <li key={`${item.leave_type}-${item.day_part}-${index}`}>
                        <strong>{item.leave_type || "Leave"}</strong> · {item.day_part_label || String(item.day_part || "full_day").replaceAll("_", " ")} · {item.status || "approved"}
                        {(item.from_date || item.to_date) && <span> · {item.from_date || companyDate} to {item.to_date || companyDate}</span>}
                        {item.reason && <div>{item.reason}</div>}
                      </li>
                    ))}
                  </ul>
                </Fact>
              ) : todaySummary?.leave ? <>
                <Fact label="Leave type">{todaySummary.leave.leave_type || "Leave"}</Fact>
                <Fact label="Leave duration">{String(todaySummary.leave.day_part || "full_day").replaceAll("_", " ")}</Fact>
                <Fact label="Leave status">Approved</Fact>
              </> : null}
              {(todaySummary?.permissions_today || []).length > 0 && (
                <Fact label="Permission details" wide>
                  <ul className="mb-0 ps-3">
                    {todaySummary.permissions_today.map((item, index) => (
                      <li key={item.id || index}>
                        <strong>{formatClock(item.start_time)} – {formatClock(item.end_time)}</strong> · {item.status || "pending"}
                        {item.duration_text && <span> · {item.duration_text}</span>}
                        {item.reason && <div>{item.reason}</div>}
                      </li>
                    ))}
                  </ul>
                </Fact>
              )}
              {todaySummary?.wfh_permission && (
                <Fact label="Adjusted WFH hours" wide>
                  {formatClock(todaySummary.wfh_permission.applicable_start)} – {formatClock(todaySummary.wfh_permission.applicable_end)}
                  {todaySummary.wfh_permission.adjustments?.length > 0 && (
                    <ul className="mb-0 ps-3">
                      {todaySummary.wfh_permission.adjustments.map((item, index) => (
                        <li key={`${item.type}-${item.direction}-${index}`}>
                          {item.type === "leave" ? `${item.leave_type || "Leave"} (${item.day_part || ""})` : `Permission ${formatClock(item.start_time)} – ${formatClock(item.end_time)}`} · adjusts {item.direction === "check_in" ? "check-in" : "check-out"}
                        </li>
                      ))}
                    </ul>
                  )}
                </Fact>
              )}
              {todaySummary?.weekly_off && <Fact label="Weekly off details" wide>{todaySummary.weekly_off.details || "Weekly off"}</Fact>}
            </dl>
            <footer><button type="button" className="btn btn-primary" onClick={() => setShowTodayDetails(false)}>Close</button></footer>
          </section>
        </div>
      )}
      {permission && (
        <div className="wfh-window" aria-label="Permitted WFH check-in and check-out times">
          <div className="wfh-window-item">
            <i className="bi bi-box-arrow-in-right" aria-hidden="true" />
            <div><div className="wfh-window-label">Check-in allowed from</div><div className="wfh-window-value">{formatClock(permission.check_in_opens)}</div></div>
          </div>
          <div className="wfh-window-item">
            <i className="bi bi-briefcase" aria-hidden="true" />
            <div><div className="wfh-window-label">Today&apos;s adjusted work window</div><div className="wfh-window-value">{formatClock(permission.applicable_start)} – {formatClock(permission.applicable_end)}</div></div>
          </div>
          <div className="wfh-window-item">
            <i className="bi bi-box-arrow-right" aria-hidden="true" />
            <div><div className="wfh-window-label">Check-out allowed from</div><div className="wfh-window-value">{formatClock(permission.check_out_opens)}</div></div>
          </div>
        </div>
      )}
      {adjusted && (
        <p className="wfh-note"><i className="bi bi-info-circle" aria-hidden="true" /> Your approved permission or leave adjusts today&apos;s schedule, so check-in and check-out times above are calculated from it.</p>
      )}
      {permission?.blocked_reason && (
        <div className="wfh-alert is-warn" role="status"><i className="bi bi-exclamation-triangle" aria-hidden="true" /> {permission.blocked_reason}</div>
      )}

      <div className="wfh-subgrid">
        <div>
          <h3 className="wfh-sub-title">Permission today</h3>
          {permissions.length === 0 ? (
            <p className="wfh-muted">No permission requested for today.</p>
          ) : (
            <ul className="wfh-items">
              {permissions.map((item) => (
                <li key={item.id}>
                  <div className="wfh-item-main">
                    <strong>{formatClock(item.start_time)} – {formatClock(item.end_time)}</strong>
                    <span className="wfh-muted">{item.duration_text}</span>
                    <StatusPill tone={STATUS_CLASS[item.status]}>{STATUS_TEXT[item.status] || item.status}</StatusPill>
                  </div>
                  {item.reason && <div className="wfh-item-sub">{item.reason}</div>}
                  {item.status !== "approved" && <div className="wfh-item-sub">Not applied to your schedule until approved.</div>}
                </li>
              ))}
            </ul>
          )}
        </div>
        <div>
          <h3 className="wfh-sub-title">Leave today</h3>
          {leaves.length === 0 ? (
            <p className="wfh-muted">No approved leave for today.</p>
          ) : (
            <ul className="wfh-items">
              {leaves.map((item, index) => (
                <li key={`${item.leave_type}-${item.day_part}-${index}`}>
                  <div className="wfh-item-main">
                    <strong>{item.day_part_label}</strong>
                    <span className="wfh-muted">{item.leave_type}</span>
                    <StatusPill tone="is-ok">Approved</StatusPill>
                  </div>
                  {item.start_time && <div className="wfh-item-sub">{formatClock(item.start_time)} – {formatClock(item.end_time)}{item.duration_minutes ? ` · ${formatDuration(item.duration_minutes)}` : ""}</div>}
                  {item.day_part === "first_half" && <div className="wfh-item-sub">WFH check-in opens after the first half ends.</div>}
                  {item.day_part === "second_half" && <div className="wfh-item-sub">Your working day ends when the second half begins.</div>}
                  {item.day_part === "full_day" && <div className="wfh-item-sub">WFH check-in is not available today.</div>}
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    </SectionCard>
  );
}

/** 2. Face and location registration (existing handlers are passed in unchanged). */
export function WfhRegistrationSection({
  settings, working, fallbackPurpose, onRegisterFace, onRegisterLocation, onVerifyLocation, locationCheck, locationRegisterFailed,
}) {
  const faceRegistered = Boolean(settings?.face_registered);
  const locationRegistered = Boolean(
    settings?.home_location_registered || (settings?.home_location_configured && !settings?.location_registration_required),
  );
  const faceDetails = settings?.face_registration_details || {};
  const canRegisterFace = !faceRegistered && (!fallbackPurpose || fallbackPurpose === "register");
  const canRegisterLocation = (!locationRegistered) && (!fallbackPurpose || fallbackPurpose === "register");

  return (
    <SectionCard
      number="2"
      icon="bi-shield-check"
      title="WFH Employee Face and Location Registration"
      subtitle="Register once. Your face and location are checked again on every check-in and check-out."
    >
      <div className="wfh-reg-grid">
        <article className="wfh-reg" aria-label="Face registration">
          <div className="wfh-reg-head">
            <span className="wfh-reg-icon"><i className="bi bi-person-bounding-box" aria-hidden="true" /></span>
            <div className="wfh-reg-name">Face registration</div>
            <StatusPill tone={faceRegistered ? "is-ok" : "is-wait"}>{faceRegistered ? "Registered" : "Not registered"}</StatusPill>
          </div>
          <dl className="wfh-facts is-compact">
            <Fact label="Status">{faceRegistered ? "Face verification is active" : "Register your face before marking WFH attendance"}</Fact>
            <Fact label="Registered on">{faceDetails.registered_at ? formatIST(faceDetails.registered_at) : "—"}</Fact>
            <Fact label="Stored photograph">{faceRegistered ? (faceDetails.photograph_available ? "Available" : "Not retained") : "—"}</Fact>
            <Fact label="Verification">{faceRegistered ? "Live blink / head-turn check at check-in and check-out" : "—"}</Fact>
          </dl>
          <div className="wfh-actions">
            <button type="button" className="btn btn-primary" onClick={onRegisterFace} disabled={working || !canRegisterFace}>
              <i className="bi bi-person-plus me-1" aria-hidden="true" />{faceRegistered ? "Registered" : "Register face"}
            </button>
            <button
              type="button"
              className="btn btn-outline-primary"
              onClick={onVerifyLocation}
              disabled={working || !faceRegistered || !locationRegistered}
              title="Check your registered face and approved WFH location before starting check-in. Live face verification still runs during check-in."
            >
              <i className="bi bi-shield-check me-1" aria-hidden="true" />Verify check-in readiness
            </button>
          </div>
          {faceRegistered && <p className="wfh-hint">Contact HR Admin if your face registration needs to be reset.</p>}
        </article>

        <article className="wfh-reg" aria-label="Location registration">
          <div className="wfh-reg-head">
            <span className="wfh-reg-icon"><i className="bi bi-geo-alt" aria-hidden="true" /></span>
            <div className="wfh-reg-name">Location registration</div>
            <StatusPill tone={locationRegistered ? "is-ok" : "is-wait"}>{locationRegistered ? "Registered" : settings?.location_registration_required && settings?.home_location_configured ? "Re-register" : "Not registered"}</StatusPill>
          </div>
          <dl className="wfh-facts is-compact">
            <Fact label="Status">
              {locationRegistered
                ? "Approved WFH location is active"
                : settings?.location_registration_required && settings?.home_location_configured
                  ? "HR Admin reset your location. Register it again"
                  : "Register your approved place to work from home"}
            </Fact>
            <Fact label="Allowed radius">{Number(settings?.allowed_radius || 100)} metres</Fact>
            <Fact label="GPS accuracy">{settings?.home_location_accuracy_meters != null ? `±${Math.round(settings.home_location_accuracy_meters)} m` : "—"}</Fact>
            <Fact label="Registered on">{settings?.home_location_updated_at ? formatIST(settings.home_location_updated_at) : "—"}</Fact>
            {(settings?.approved_locations || []).length > 0 && (
              <Fact label="Other approved places" wide>{settings.approved_locations.map((l) => `${l.name} (${l.allowed_radius} m)`).join(", ")}</Fact>
            )}
          </dl>
          {locationCheck && (
            <div className="wfh-alert is-ok" role="status">
              <i className="bi bi-check-circle-fill" aria-hidden="true" /> Check-in readiness confirmed: your face is registered and your current location matches {locationCheck.approved_location_name || "an approved WFH location"} ({locationCheck.distance_meters} m away; allowed {locationCheck.allowed_radius} m). Live face verification will still run when you check in.
            </div>
          )}
          <div className="wfh-actions">
            <button type="button" className="btn btn-primary" onClick={onRegisterLocation} disabled={working || !canRegisterLocation}>
              <i className="bi bi-geo-alt me-1" aria-hidden="true" />{locationRegistered ? "Registered" : locationRegisterFailed ? "Retry registration" : "Register location"}
            </button>
            <button type="button" className="btn btn-outline-primary" onClick={onVerifyLocation} disabled={working || !locationRegistered}>
              <i className="bi bi-crosshair me-1" aria-hidden="true" />Verify location
            </button>
          </div>
          {!locationRegistered && <p className="wfh-hint">Allow precise location in your browser. Phones with GPS give the most reliable reading.</p>}
        </article>
      </div>
    </SectionCard>
  );
}
