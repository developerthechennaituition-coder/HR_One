import { useMemo, useState } from "react";

// Status colours are defined once in WfhAttendance.css (--wfh-*) so the legend,
// the timeline bar and the segment list always match.
export const WFH_STATUS_META = {
  present: { label: "Present", className: "is-present" },
  absent: { label: "Absent", className: "is-absent" },
  permission: { label: "Permission", className: "is-permission" },
  weekly_off: { label: "Weekly Off", className: "is-weekly-off" },
  leave: { label: "Leave", className: "is-leave" },
  early_checkin: { label: "Early Check-in", className: "is-early" },
  late_logout: { label: "Late Logout", className: "is-late" },
  break: { label: "Break", className: "is-break" },
  holiday: { label: "Holiday", className: "is-holiday" },
};
const LEGEND_ORDER = ["present", "absent", "permission", "weekly_off", "leave", "early_checkin", "late_logout", "break"];

export const formatClock = (value) => {
  if (!value) return "—";
  const [hourText, minute] = String(value).split(":");
  const hour = Number(hourText);
  if (!Number.isFinite(hour) || minute === undefined) return "—";
  return `${hour % 12 || 12}:${minute.slice(0, 2)} ${hour >= 12 && hour < 24 ? "PM" : "AM"}`;
};

export const formatDuration = (minutes) => {
  const total = Math.max(0, Math.round(Number(minutes) || 0));
  const hours = Math.floor(total / 60);
  const rest = total % 60;
  if (hours && rest) return `${hours}h ${String(rest).padStart(2, "0")}m`;
  if (hours) return `${hours}h`;
  return `${rest}m`;
};

const DAY_PART_LABEL = { first_half: "First half", second_half: "Second half", full_day: "Full day" };

function WfhTimeline({ timeline }) {
  const [selected, setSelected] = useState(null);
  const segments = useMemo(() => timeline?.segments || [], [timeline]);
  const points = useMemo(() => timeline?.points || [], [timeline]);
  const summary = timeline?.summary || {};
  const windowInfo = timeline?.window || {};

  if (!timeline) {
    return <div className="wfh-empty">The attendance timeline is not available right now. Select Refresh to try again.</div>;
  }

  const activityMinutes = [
    ...points.map((point) => Number(point.minutes)).filter(Number.isFinite),
    ...segments.flatMap((segment) => [Number(segment.start_minutes), Number(segment.end_minutes)]).filter(Number.isFinite),
  ];
  const firstActivity = activityMinutes.length ? Math.min(...activityMinutes) : (timeline.axis_start_minutes ?? 480);
  const lastActivity = activityMinutes.length ? Math.max(...activityMinutes) : (timeline.axis_end_minutes ?? 1200);
  const axisStart = Math.max(0, firstActivity - 60);
  const axisEnd = Math.max(lastActivity + 60, axisStart + 60);
  const span = Math.max(60, axisEnd - axisStart);
  const pct = (minutes) => `${Math.min(100, Math.max(0, ((minutes - axisStart) / span) * 100))}%`;
  const hours = span / 60;
  const step = hours <= 8 ? 1 : hours <= 14 ? 2 : 3;
  const ticks = [];
  for (let m = Math.ceil(axisStart / 60) * 60; m <= axisEnd; m += step * 60) ticks.push(m);

  const rows = [
    ...points.map((point) => ({ type: "point", key: `point-${point.kind}`, minutes: point.minutes, point })),
    ...segments.map((segment) => ({ type: "segment", key: segment.id, minutes: segment.start_minutes, segment })),
  ].sort((a, b) => a.minutes - b.minutes || (a.type === "point" ? -1 : 1));

  const selectedRow = rows.find((row) => row.key === selected) || null;
  const toggle = (key) => setSelected((current) => (current === key ? null : key));
  const hasContent = rows.length > 0;
  const nowMinutes = timeline.now_minutes;

  const stats = [
    { label: "Total working duration", value: summary.total_duration_text, icon: "bi-stopwatch" },
    { label: "Net working time", value: summary.net_working_text, icon: "bi-check2-circle" },
    { label: "Breaks", value: String(summary.break_count ?? 0), icon: "bi-cup-hot" },
    { label: "Total break duration", value: summary.break_total_text, icon: "bi-hourglass-split" },
  ];
  const extraStats = [
    summary.early_checkin_minutes > 0 && { label: "Early check-in", value: summary.early_checkin_text, className: "is-early" },
    summary.late_logout_minutes > 0 && { label: "Late logout", value: summary.late_logout_text, className: "is-late" },
    summary.permission_minutes > 0 && { label: "Permission", value: summary.permission_text, className: "is-permission" },
  ].filter(Boolean);

  const renderDetail = () => {
    if (!selectedRow) {
      return <div className="wfh-detail wfh-detail-hint">Select a timeline segment, or the check-in / check-out point, to see its start, end and duration.</div>;
    }
    if (selectedRow.type === "point") {
      const point = selectedRow.point;
      const isIn = point.kind === "check_in";
      return (
        <div className="wfh-detail" role="status" aria-live="polite">
          <div className="wfh-detail-title">
            <span className={`wfh-dot ${isIn ? "is-present" : "is-late"}`} />
            {isIn ? "Check-in" : "Check-out"} · {formatClock(point.time)}
          </div>
          <dl className="wfh-detail-grid">
            <div><dt>Time</dt><dd>{formatClock(point.time)}</dd></div>
            <div><dt>Date</dt><dd>{timeline.date}</dd></div>
            <div><dt>Result</dt><dd>{point.note}</dd></div>
            <div><dt>{isIn ? "Applicable start" : "Applicable end"}</dt><dd>{formatClock(isIn ? windowInfo.applicable_start : windowInfo.applicable_end)}</dd></div>
            <div><dt>{isIn ? "Check-in opened" : "Check-out opened"}</dt><dd>{formatClock(isIn ? windowInfo.check_in_opens : windowInfo.check_out_opens)}</dd></div>
            {point.source && <div><dt>Source</dt><dd>{point.source}</dd></div>}
            {point.location && <div><dt>Location</dt><dd>{point.location}{point.distance_meters != null ? ` · ${Math.round(point.distance_meters)} m from approved point` : ""}</dd></div>}
            {!isIn && <div><dt>Net working time</dt><dd>{summary.net_working_text}</dd></div>}
          </dl>
        </div>
      );
    }
    const segment = selectedRow.segment;
    const meta = WFH_STATUS_META[segment.kind] || { label: segment.label, className: "" };
    return (
      <div className="wfh-detail" role="status" aria-live="polite">
        <div className="wfh-detail-title">
          <span className={`wfh-dot ${meta.className}`} />
          {meta.label}{segment.break_number ? ` ${segment.break_number}` : ""}
          {segment.ongoing ? <span className="wfh-live-badge">In progress</span> : null}
        </div>
        <dl className="wfh-detail-grid">
          <div><dt>Starts</dt><dd>{formatClock(segment.start_time)}</dd></div>
          <div><dt>{segment.ongoing ? "Until now" : "Ends"}</dt><dd>{formatClock(segment.end_time)}</dd></div>
          <div><dt>Duration</dt><dd>{formatDuration(segment.duration_minutes)}</dd></div>
          {segment.leave_type && <div><dt>Leave</dt><dd>{segment.leave_type} · {DAY_PART_LABEL[segment.day_part] || "Full day"}</dd></div>}
          {segment.reason && <div className="wfh-detail-wide"><dt>Reason</dt><dd>{segment.reason}</dd></div>}
          {segment.note && <div className="wfh-detail-wide"><dt>Note</dt><dd>{segment.note}</dd></div>}
        </dl>
      </div>
    );
  };

  return (
    <div className="wfh-timeline">
      <div className="wfh-stats">
        {stats.map((item) => (
          <div className="wfh-stat" key={item.label}>
            <i className={`bi ${item.icon}`} aria-hidden="true" />
            <div><div className="wfh-stat-value">{item.value || "0m"}</div><div className="wfh-stat-label">{item.label}</div></div>
          </div>
        ))}
      </div>
      {extraStats.length > 0 && (
        <div className="wfh-extra-stats">
          {extraStats.map((item) => (
            <span className="wfh-chip" key={item.label}><span className={`wfh-dot ${item.className}`} />{item.label}: <strong>{item.value}</strong></span>
          ))}
        </div>
      )}

      <div className="wfh-legend" aria-label="Timeline colour legend">
        {LEGEND_ORDER.map((kind) => (
          <span className="wfh-chip" key={kind}><span className={`wfh-dot ${WFH_STATUS_META[kind].className}`} />{WFH_STATUS_META[kind].label}</span>
        ))}
      </div>

      {hasContent ? (
        <>
          <div className="wfh-track-wrap">
            <div className="wfh-track" role="group" aria-label="Daily attendance timeline">
              {segments.map((segment) => {
                const meta = WFH_STATUS_META[segment.kind] || { label: segment.label, className: "" };
                return (
                  <button
                    type="button"
                    key={segment.id}
                    className={`wfh-seg ${meta.className}${selected === segment.id ? " is-selected" : ""}${segment.ongoing ? " is-live" : ""}`}
                    style={{ left: pct(segment.start_minutes), width: `calc(${pct(segment.end_minutes)} - ${pct(segment.start_minutes)})` }}
                    onClick={() => toggle(segment.id)}
                    aria-pressed={selected === segment.id}
                    aria-label={`${meta.label}, ${formatClock(segment.start_time)} to ${formatClock(segment.end_time)}, ${formatDuration(segment.duration_minutes)}`}
                    title={`${meta.label} · ${formatClock(segment.start_time)} – ${formatClock(segment.end_time)}`}
                  />
                );
              })}
              {Number.isFinite(nowMinutes) && nowMinutes >= axisStart && nowMinutes <= axisEnd && (
                <div className="wfh-now" style={{ left: pct(nowMinutes) }} aria-hidden="true"><span>Now</span></div>
              )}
              {points.map((point) => (
                <button
                  type="button"
                  key={point.kind}
                  className={`wfh-point ${point.kind === "check_in" ? "is-in" : "is-out"}${selected === `point-${point.kind}` ? " is-selected" : ""}`}
                  style={{ left: pct(point.minutes) }}
                  onClick={() => toggle(`point-${point.kind}`)}
                  aria-pressed={selected === `point-${point.kind}`}
                  aria-label={`${point.label} at ${formatClock(point.time)}`}
                  title={`${point.label} · ${formatClock(point.time)}`}
                >
                  <i className={`bi ${point.kind === "check_in" ? "bi-box-arrow-in-right" : "bi-box-arrow-right"}`} aria-hidden="true" />
                </button>
              ))}
            </div>
            <div className="wfh-ticks" aria-hidden="true">
              {ticks.map((minute) => (
                <span key={minute} style={{ left: pct(minute) }}>{formatClock(`${String(Math.floor(minute / 60) % 24).padStart(2, "0")}:00`).replace(":00 ", " ")}</span>
              ))}
            </div>
          </div>

          <div className="wfh-timeline-detail-scroll" style={{ maxHeight: 260, overflowY: "auto", overscrollBehavior: "contain" }}>
            {renderDetail()}
          </div>

          <ul className="wfh-seg-list wfh-seg-list-scroll" style={{ maxHeight: 320, overflowY: "auto", overscrollBehavior: "contain", paddingRight: 6 }}>
            {rows.map((row) => {
              const isPoint = row.type === "point";
              const meta = isPoint ? null : WFH_STATUS_META[row.segment.kind] || { label: row.segment.label, className: "" };
              return (
                <li key={row.key}>
                  <button type="button" className={`wfh-seg-row${selected === row.key ? " is-selected" : ""}`} onClick={() => toggle(row.key)} aria-pressed={selected === row.key}>
                    <span className={`wfh-dot ${isPoint ? (row.point.kind === "check_in" ? "is-present" : "is-late") : meta.className}`} />
                    <span className="wfh-seg-name">{isPoint ? row.point.label : `${meta.label}${row.segment.break_number ? ` ${row.segment.break_number}` : ""}`}</span>
                    <span className="wfh-seg-time">{isPoint ? formatClock(row.point.time) : `${formatClock(row.segment.start_time)} – ${formatClock(row.segment.end_time)}`}</span>
                    <span className="wfh-seg-dur">{isPoint ? "" : formatDuration(row.segment.duration_minutes)}</span>
                  </button>
                </li>
              );
            })}
          </ul>
        </>
      ) : (
        <div className="wfh-empty">No attendance activity yet today. Your timeline appears here after you check in.</div>
      )}
    </div>
  );
}

export default WfhTimeline;
