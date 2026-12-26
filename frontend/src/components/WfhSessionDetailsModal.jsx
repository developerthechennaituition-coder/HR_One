import React, { useEffect, useMemo, useState } from "react";
import { HRONE_API_BASE } from "../config/api.js";

function formatIst(value, timeZone = "Asia/Kolkata") {
  if (!value) return "Not recorded";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  // Display the organization's local date/time without repeating the timezone
  // name in every table cell; the organization timezone is already applied.
  return new Intl.DateTimeFormat("en-IN", {
    timeZone, day: "2-digit", month: "short", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: true,
  }).format(date);
}
function durationMs(start, end) {
  const a = new Date(start).getTime(), b = new Date(end).getTime();
  return Number.isFinite(a) && Number.isFinite(b) ? Math.max(0, b - a) : 0;
}
function durationLabel(ms) {
  const minutes = Math.floor(Math.max(0, ms) / 60000);
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}
function statusLabel(value) {
  const status = String(value || "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (["within_radius", "inside", "inside_location", "inside_approved_area", "inside_approved_location", "within_approved_area"].includes(status)) return "Inside Approved Location";
  if (["outside", "outside_radius", "outside_location", "outside_approved_area", "outside_approved_location"].includes(status)) return "Outside Approved Location";
  if (["waiting_for_gps", "waiting", "connecting"].includes(status)) return "Pending";
  if (["gps_unavailable", "unavailable", "gps_inaccurate", "location_unavailable"].includes(status)) return "GPS Unavailable";
  return "GPS Unavailable";
}
function sourceLabel(value) {
  const source = String(value || "").toLowerCase();
  if (source.includes("android")) return "Android app";
  if (source.includes("ios")) return "iOS app";
  if (source.includes("web")) return "Web browser";
  return "Device";
}
function organizationDateForTimestamp(value, timeZone = "Asia/Kolkata") {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return new Intl.DateTimeFormat("en-CA", {
    timeZone, year: "numeric", month: "2-digit", day: "2-digit",
  }).format(date);
}
function endOfOrganizationDay(dateValue, timeZone = "Asia/Kolkata") {
  const [year, month, day] = String(dateValue || "").split("-").map(Number);
  if (!year || !month || !day) return NaN;
  const nextUtcMidnight = Date.UTC(year, month - 1, day + 1);
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).formatToParts(new Date(nextUtcMidnight));
  const values = Object.fromEntries(parts.map((part) => [part.type, Number(part.value)]));
  const representedUtc = Date.UTC(values.year, values.month - 1, values.day, values.hour, values.minute, values.second);
  const offsetMs = representedUtc - nextUtcMidnight;
  return nextUtcMidnight - offsetMs - 1;
}

const GPS_CONFIRMATION_MS = 120 * 1000;

function buildIntervals(day, points, isCurrentDay, organizationTimezone) {
  const rows = [];
  const now = Date.now();
  const sessions = Array.isArray(day?.sessions) ? day.sessions : [];
  const push = (session, status, from, to) => {
    if (!Number.isFinite(from) || !Number.isFinite(to) || to < from) return;
    const previous = rows[rows.length - 1];
    if (previous && previous.session === session && previous.status === status && previous.to === from) {
      previous.to = to;
    } else rows.push({ session, status, from, to });
  };

  for (const [sessionIndex, session] of sessions.entries()) {
    const start = session.check_in_at || session.check_in_time;
    if (!start) continue;
    const startMs = new Date(start).getTime();
    if (!Number.isFinite(startMs)) continue;
    const sessionId = String(session.session_id || "");
    const storedEnd = session.check_out_at || session.check_out_time || session.tracking_stopped_at;
    let endMs = storedEnd ? new Date(storedEnd).getTime() : NaN;
    if (!Number.isFinite(endMs) || endMs <= startMs) {
      endMs = isCurrentDay ? now : endOfOrganizationDay(day.date, organizationTimezone);
    }
    if (!Number.isFinite(endMs) || endMs <= startMs) continue;

    const label = session.session_name || session.session_label || session.name
      || `Session ${Number(session.session_number) || sessionIndex + 1}`;
    const samples = [...new Map((points || [])
      .filter((point) => String(point.session_id || "") === sessionId)
      .filter((point) => organizationDateForTimestamp(point.captured_at, organizationTimezone) === day.date)
      .map((point) => ({ ...point, at: new Date(point.captured_at).getTime() }))
      .filter((point) => Number.isFinite(point.at) && point.at >= startMs && point.at <= endMs)
      .sort((a, b) => a.at - b.at)
      .map((point) => [point.at, point])).values()];

    if (!samples.length) {
      // The history endpoint intentionally returns only verified GPS points.
      // A valid current tracking status may therefore exist even when there
      // are no history points in this response (e.g. history retention/filtering
      // or a point is not yet replicated). Use it only for a fresh open session.
      const liveStatus = statusLabel(session.tracking_status);
      const lastVerifiedAt = new Date(session.last_update_at || session.last_location_update_at || 0).getTime();
      const liveIsFresh = isCurrentDay && !storedEnd &&
        Number.isFinite(lastVerifiedAt) && lastVerifiedAt <= now &&
        (liveStatus === "GPS Unavailable" || now - lastVerifiedAt < GPS_CONFIRMATION_MS) &&
        ["Inside Approved Location", "Outside Approved Location", "GPS Unavailable"].includes(liveStatus);
      if (liveIsFresh) {
        // Prefer the persisted state-entry timestamp. Never derive From from
        // last_update_at: that value is refreshed for every GPS heartbeat.
        const statusSince = new Date(
          session.tracking_status_since ||
          (liveStatus === "Inside Approved Location" ? session.inside_since : session.outside_since) ||
          session.last_update_at
        ).getTime();
        const statusStart = Number.isFinite(statusSince) ? Math.max(startMs, Math.min(statusSince, lastVerifiedAt)) : lastVerifiedAt;
        if (statusStart > startMs) {
          const waitingEnd = Math.min(statusStart, startMs + GPS_CONFIRMATION_MS);
          push(label, "Pending", startMs, waitingEnd);
          if (statusStart > waitingEnd) push(label, "GPS Unavailable", waitingEnd, statusStart);
        }
        // To is the last verified reading for this status, not the current
        // wall-clock time or a subsequently refreshed heartbeat.
        push(label, liveStatus, statusStart,
          liveStatus === "GPS Unavailable" ? endMs : Math.min(endMs, lastVerifiedAt));
      } else {
        const unavailableAt = startMs + GPS_CONFIRMATION_MS;
        push(label, "Pending", startMs, Math.min(endMs, unavailableAt));
        if (endMs > unavailableAt) push(label, "GPS Unavailable", unavailableAt, endMs);
      }
      continue;
    }

    let cursor = startMs;
    let current = "GPS Unavailable";
    let lastPointAt = null;

    for (const sample of samples) {
      const at = sample.at;
      const observed = statusLabel(sample.status || sample.tracking_status);
      if (lastPointAt === null) {
        const unavailableAt = startMs + GPS_CONFIRMATION_MS;
        push(label, "Pending", startMs, Math.min(at, unavailableAt));
        if (at > unavailableAt) push(label, "GPS Unavailable", unavailableAt, at);
        current = observed;
        cursor = at;
        lastPointAt = at;
        continue;
      }

      // A missing heartbeat becomes an outage only after two full minutes.
      const gapBoundary = lastPointAt + GPS_CONFIRMATION_MS;
      if (at - lastPointAt > GPS_CONFIRMATION_MS) {
        if (gapBoundary > cursor) push(label, current, cursor, gapBoundary);
        cursor = Math.max(cursor, gapBoundary);
        current = "GPS Unavailable";
        if (at > cursor) push(label, current, cursor, at);
        cursor = at;
      }

      // A persisted, verified GPS point is the authoritative state at its
      // capture time. Do not debounce a real geofence transition: doing so
      // incorrectly keeps the previous Inside/Outside status alive and can
      // later relabel that period as GPS Unavailable.
      if (observed !== current) {
        if (at > cursor) push(label, current, cursor, at);
        cursor = at;
        current = observed;
      }
      lastPointAt = at;
    }

    const staleBoundary = lastPointAt + GPS_CONFIRMATION_MS;
    if (endMs - lastPointAt >= GPS_CONFIRMATION_MS) {
      if (staleBoundary > cursor) push(label, current, cursor, staleBoundary);
      cursor = Math.max(cursor, staleBoundary);
      current = "GPS Unavailable";
      if (cursor < endMs) push(label, current, cursor, endMs);
    } else if (cursor <= lastPointAt) {
      // Close the active status interval at its final verified GPS sample.
      // Do not extend it to the popup-open time; that made To drift and
      // obscured the actual last time the employee was inside/outside.
      push(label, current, cursor, lastPointAt);
    }
  }
  return rows.sort((a, b) => a.from - b.from);
}

export default function WfhSessionDetailsModal({
  employeeName = "Employee", employeeId, attendanceDate, organizationTimezone = "Asia/Kolkata", sessions = [], onClose,
}) {
  const [days, setDays] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const storedSession = (() => { try { return JSON.parse(sessionStorage.getItem("hrms_session") || "null"); } catch { return null; } })();
  const token = storedSession?.token || "";
  // Never fall back to the signed-in user's id: that showed the viewer's own
  // GPS records under another employee's name.
  const resolvedEmployeeId = employeeId ? String(employeeId) : "";
  const dates = useMemo(() => attendanceDate ? [attendanceDate] : [], [attendanceDate]);

  useEffect(() => {
    if (!resolvedEmployeeId || !token || !dates.length) {
      setDays([]);
      setError(!resolvedEmployeeId ? "Employee is not selected, so GPS records cannot be loaded." : "Sign in again to view GPS records.");
      return;
    }
    let cancelled = false;
    setLoading(true); setError(""); setDays([]);
    Promise.all(dates.map(async (date) => {
      const response = await fetch(`${HRONE_API_BASE}/api/attendance/wfh/tracking/history/${encodeURIComponent(resolvedEmployeeId)}?attendance_date=${encodeURIComponent(date)}`, {
        cache: "no-store", headers: { Authorization: `Bearer ${token}` },
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const detail = data?.detail;
        throw new Error(typeof detail === "string" ? detail : detail?.message || `Unable to load GPS history for ${date}.`);
      }
      // Keep only this employee's points for this date's sessions.
      const sessionIds = new Set((data.sessions || []).map((item) => String(item.session_id || "")));
      const points = (data.items || []).filter((point) =>
        (!point.user_id || String(point.user_id) === resolvedEmployeeId) &&
        (!point.attendance_date || point.attendance_date === date) &&
        (sessionIds.has("legacy") || sessionIds.has(String(point.session_id || ""))));
      return { date, sessions: data.sessions || [], points };
    })).then((result) => { if (!cancelled) setDays(result); })
      .catch((err) => { if (!cancelled) setError(err?.message || "Unable to load GPS session details."); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [attendanceDate, resolvedEmployeeId, token, dates.join("|")]);

  const allRows = useMemo(() => days.flatMap((day) => buildIntervals(day, day.points, day.date === organizationDateForTimestamp(Date.now(), organizationTimezone), organizationTimezone)
    .map((row) => ({ ...row, date: day.date }))), [days, attendanceDate, organizationTimezone]);
  // Individual GPS readings, newest first, limited to each session's own
  // check-in..check-out window so stray points never appear.
  const records = useMemo(() => days.flatMap((day) => {
    const windows = new Map((day.sessions || []).map((session, index) => {
      const start = new Date(session.check_in_at || session.check_in_time || 0).getTime();
      const end = new Date(session.check_out_at || session.check_out_time || session.tracking_stopped_at || 0).getTime();
      return [String(session.session_id || ""), {
        label: `Session ${Number(session.session_number) || index + 1}`,
        start: Number.isFinite(start) && start > 0 ? start : -Infinity,
        end: Number.isFinite(end) && end > 0 ? end : Infinity,
      }];
    }));
    return (day.points || []).map((point) => {
      const span = windows.get(String(point.session_id || "")) || (windows.has("legacy") ? windows.get("legacy") : null);
      const at = new Date(point.captured_at).getTime();
      if (!span || !Number.isFinite(at) || at < span.start || at > span.end) return null;
      return { ...point, at, session: span.label };
    }).filter(Boolean);
  }).sort((a, b) => b.at - a.at), [days]);
  const [showRecords, setShowRecords] = useState(false);
  const [recordLimit, setRecordLimit] = useState(100);
  const totals = useMemo(() => allRows.reduce((sum, row) => {
    const key = row.status === "Inside Approved Location" ? "inside" : row.status === "Outside Approved Location" ? "outside" : row.status === "GPS Unavailable" ? "unavailable" : null;
    if (key) sum[key] += Math.max(0, row.to-row.from);
    return sum;
  }, { inside: 0, outside: 0, unavailable: 0 }), [allRows]);

  return (
    <div className="wfh-session-modal-backdrop" role="presentation" onMouseDown={(event) => {
      if (event.target === event.currentTarget) onClose?.();
    }}>
      <section className="wfh-session-modal" role="dialog" aria-modal="true" aria-labelledby="wfh-session-modal-title">
        <header className="d-flex justify-content-between align-items-start gap-3">
          <div className="min-w-0">
            <h3 id="wfh-session-modal-title" className="h5 mb-1">Daily WFH Session Details</h3>
            <div className="small text-muted">{employeeName} · {attendanceDate}</div>
          </div>
          <button type="button" className="btn-close flex-shrink-0" aria-label="Close session details" onClick={onClose} />
        </header>
        <div className="wfh-session-modal-content">
          {loading && <div className="text-center py-3"><span className="spinner-border spinner-border-sm me-2" />Loading GPS intervals…</div>}
          {error && <div className="alert alert-warning py-2">{error}</div>}
          {!loading && !error && <>
            <div className="table-responsive wfh-session-table-wrap">
              <table className="table table-sm table-hover align-middle mb-0">
                <thead><tr><th>Date</th><th>Session</th><th>Status</th><th>From</th><th>To</th><th>Duration</th></tr></thead>
                <tbody>
                  {allRows.map((row,index) => <tr key={`${row.date}-${row.session}-${row.from}-${index}`}>
                    <td className="text-nowrap">{row.date}</td><td>{row.session || "—"}</td>
                    <td><span className={`badge ${row.status === "Inside Approved Location" ? "text-bg-success" : row.status === "Outside Approved Location" ? "text-bg-danger" : "text-bg-warning"}`}>{row.status}</span></td>
                    <td className="text-nowrap">{formatIst(row.from, organizationTimezone)}</td><td className="text-nowrap">{formatIst(row.to, organizationTimezone)}</td><td className="text-nowrap">{durationLabel(row.to-row.from)}</td>
                  </tr>)}
                  {!allRows.length && <tr><td colSpan="6" className="text-center text-muted py-4">No WFH GPS intervals have been recorded for these dates.</td></tr>}
                </tbody>
              </table>
            </div>
            <div className="wfh-session-totals">
              <div><span>Inside Approved Location</span><strong>{durationLabel(totals.inside)}</strong></div>
              <div><span>Outside Approved Location</span><strong>{durationLabel(totals.outside)}</strong></div>
              <div><span>GPS Unavailable</span><strong>{durationLabel(totals.unavailable)}</strong></div>
            </div>
            <div className="d-flex flex-wrap align-items-center justify-content-between gap-2 mt-3">
              <span className="small text-muted">{records.length} GPS location record{records.length === 1 ? "" : "s"} received for this date.</span>
              {records.length > 0 && (
                <button type="button" className="btn btn-sm btn-outline-secondary" aria-expanded={showRecords}
                  onClick={() => setShowRecords((value) => !value)}>
                  <i className={`bi ${showRecords ? "bi-chevron-up" : "bi-list-ul"} me-1`} aria-hidden="true" />
                  {showRecords ? "Hide location records" : "Show location records"}
                </button>
              )}
            </div>
            {showRecords && records.length > 0 && (
              <div className="table-responsive wfh-session-table-wrap mt-2">
                <table className="table table-sm table-striped align-middle mb-0">
                  <thead><tr><th>Captured</th><th>Session</th><th>Geofence</th><th>Distance</th><th>Accuracy</th><th>Source</th></tr></thead>
                  <tbody>
                    {records.slice(0, recordLimit).map((record, index) => {
                      const status = statusLabel(record.status);
                      return <tr key={`${record.session_id}-${record.at}-${index}`}>
                        <td className="text-nowrap">{formatIst(record.at, organizationTimezone)}</td>
                        <td className="text-nowrap">{record.session}</td>
                        <td><span className={`badge ${status === "Inside Approved Location" ? "text-bg-success" : status === "Outside Approved Location" ? "text-bg-danger" : "text-bg-warning"}`}>{status}</span></td>
                        <td className="text-nowrap">{Number.isFinite(Number(record.distance_m)) ? `${Math.round(Number(record.distance_m))} m` : "—"}</td>
                        <td className="text-nowrap">{Number.isFinite(Number(record.accuracy_m)) ? `±${Math.round(Number(record.accuracy_m))} m` : "—"}</td>
                        <td className="text-nowrap small">{sourceLabel(record.device_source)}{record.offline_sync ? " · synced later" : ""}</td>
                      </tr>;
                    })}
                  </tbody>
                </table>
                {records.length > recordLimit && (
                  <div className="text-center py-2">
                    <button type="button" className="btn btn-sm btn-link" onClick={() => setRecordLimit((value) => value + 100)}>
                      Show more ({records.length - recordLimit} older)
                    </button>
                  </div>
                )}
              </div>
            )}
          </>}
        </div>
        <footer className="d-flex justify-content-end mt-3"><button type="button" className="btn btn-primary" onClick={onClose}>Close</button></footer>
      </section>
    </div>
  );
}
