import { getOrganizationTimezone } from "../services/organizationTime.js";
import { HRONE_API_BASE } from "../config/api.js";
import { useCallback, useEffect, useState } from "react";
import { formatAttendanceClock as formatClock } from "../services/attendanceHistoryFormat.js";
import { attendanceSourceLabel } from "../services/attendanceCalendarStatus.js";
import WfhManualBadge from "./WfhManualBadge";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || HRONE_API_BASE;

function indiaToday() {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: getOrganizationTimezone(), year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts(new Date());
  const values = Object.fromEntries(parts.map(({ type, value }) => [type, value]));
  return `${values.year}-${values.month}-${values.day}`;
}

function getToken() {
  try {
    const session = JSON.parse(sessionStorage.getItem("hrms_session") || "null");
    return session?.token || session?.access_token || "";
  } catch {
    return "";
  }
}

function AttendanceDayBreakdown({ userId = "me", title = "Daily attendance", date, minDate, onDateChange, showStatus = false, calendarDay = null, refreshKey = 0 }) {
  // Optionally controlled by a parent (e.g. the My Attendance calendar).
  const [internalDate, setInternalDate] = useState(indiaToday);
  const selectedDate = date || internalDate;
  const setSelectedDate = onDateChange || setInternalDate;
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [adjustmentDetailsOpen, setAdjustmentDetailsOpen] = useState(false);

  const load = useCallback(async () => {
    const token = getToken();
    if (!token || !userId) {
      setData(null);
      setError("Your login session or employee selection is missing.");
      return;
    }
    setLoading(true);
    setError("");
    try {
      const response = await fetch(
        `${API_BASE_URL}/api/attendance/day/${encodeURIComponent(userId)}?attendance_date=${encodeURIComponent(selectedDate)}`,
        { headers: { Authorization: `Bearer ${token}` } },
      );
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body?.detail || "Unable to load daily attendance.");
      setData(body);
    } catch (err) {
      setError(err?.message || "Unable to load daily attendance.");
      setData(null);
    } finally {
      setLoading(false);
    }
  }, [selectedDate, userId]);

  useEffect(() => { load(); }, [load, refreshKey]);

  const duration = (minutes) => `${Math.floor((minutes || 0) / 60)}h ${String((minutes || 0) % 60).padStart(2, "0")}m`;

  return (
    <section className="card border-0 shadow-sm my-3">
      <div className="card-body">
        <div className="d-flex flex-wrap align-items-center justify-content-between gap-3 mb-3">
          <div>
            <h5 className="mb-1">{title}</h5>
            <div className="small text-muted">Working intervals and break details · India time</div>
          </div>
          <div className="d-flex align-items-end gap-2">
            <div>
              <label className="form-label small mb-1" htmlFor={`attendance-date-${userId}`}>Attendance date</label>
              <input
                id={`attendance-date-${userId}`}
                type="date"
                className="form-control form-control-sm"
                value={selectedDate}
                min={minDate}
                max={indiaToday()}
                onChange={(event) => setSelectedDate(event.target.value)}
              />
            </div>
            <button type="button" className="btn btn-outline-secondary btn-sm" onClick={load} disabled={loading}>
              {loading ? "Loading…" : "Refresh"}
            </button>
          </div>
        </div>

        {error && <div className="alert alert-danger py-2" role="alert">{error}</div>}
        {loading && !data && <div className="text-muted small py-2">Calculating attendance…</div>}

        {data && (
          <>
            {showStatus && (
              <div className="d-flex flex-wrap gap-4 mb-3 small">
                <div><span className="text-muted">Status</span><div className="fw-semibold fs-6">{(calendarDay?.attendance_date === selectedDate && (calendarDay.status_label || calendarDay.status)) || data.status || "Not Marked"}{calendarDay?.attendance_date === selectedDate && calendarDay.holiday_name ? ` · ${calendarDay.holiday_name}` : ""}</div></div>
                <div><span className="text-muted">Check-in / Check-out</span><div className="fw-semibold fs-6">{calendarDay?.attendance_date === selectedDate && calendarDay.has_record ? `${formatClock(data.first_check_in || data.check_in_time || calendarDay.check_in_time) === "—" ? "Not recorded" : formatClock(data.first_check_in || data.check_in_time || calendarDay.check_in_time)} / ${formatClock(data.last_check_out || data.check_out_time || calendarDay.check_out_time) === "—" ? "Not recorded" : formatClock(data.last_check_out || data.check_out_time || calendarDay.check_out_time)}` : "—"}</div></div>
                <div><span className="text-muted">Attendance category</span><div className="fw-semibold fs-6">{data.attendance_type === "WFH" || data.attendance_source === "WFH_FACE_GPS" ? "Work From Home" : data.attendance_type === "OFFICE" || ["ESSL", "MANUAL"].includes(data.attendance_source) ? "Office" : (calendarDay?.attendance_date === selectedDate && calendarDay.attendance_category) || "—"}</div></div>
                <div><span className="text-muted">Source</span><div className="fw-semibold fs-6">{data.attendance_source === "ATTENDANCE_REQUEST" && !(data.first_check_in || data.check_in_time || data.last_check_out || data.check_out_time) ? "Attendance Request (no punch recorded)" : attendanceSourceLabel(data.attendance_source)}</div>{data.wfh_manual && <WfhManualBadge summary={data.wfh_manual} detailed className="d-block mt-1" />}</div>
                <div><span className="text-muted">Scheduled time</span><div className="fw-semibold fs-6">{data.scheduled_work_start_time || "—"} – {data.scheduled_work_end_time || "—"}</div></div>
                {data.time_adjustment?.status === "approved" && <div className="col-12"><button type="button" className="btn btn-sm btn-outline-success" onClick={() => setAdjustmentDetailsOpen((value) => !value)}>Schedule Adjusted – Approved by Reporting Manager {adjustmentDetailsOpen ? "▲" : "▼"}</button>{adjustmentDetailsOpen && <div className="border rounded p-3 mt-2 small"><div><strong>Original schedule:</strong> {data.time_adjustment.original_check_in || "—"} – {data.time_adjustment.original_check_out || "—"}</div><div><strong>Approved schedule:</strong> {data.time_adjustment.approved_check_in} – {data.time_adjustment.approved_check_out}</div><div><strong>Approved by:</strong> {data.time_adjustment.approved_by || "Reporting Manager"}</div><div><strong>Compensatory Time deducted:</strong> {duration(data.time_adjustment.compensatory_time_deducted_minutes || 0)}</div><div><strong>Compensatory Time earned:</strong> {duration(data.time_adjustment.compensatory_time_earned_minutes || 0)}</div>{data.time_adjustment.overtime_request_status && <div><strong>OT request:</strong> {data.time_adjustment.overtime_request_status}</div>}</div>}</div>}
                <div><span className="text-muted">Working type</span><div className="fw-semibold fs-6">{data.working_type || "—"}</div></div>
                <div><span className="text-muted">Early Going By</span><div className="fw-semibold fs-6">{data.early_going_by || "—"}</div></div>
                <div><span className="text-muted">Late Going By</span><div className="fw-semibold fs-6">{data.late_going_by || "—"}</div></div>
                {data.has_attendance_issue && <div className="col-12"><div className="alert alert-warning py-2 mb-0"><strong>⚠ Attendance issue:</strong> {(data.attendance_issue_details || []).join(", ")}. Correct the missing or invalid punch to clear this issue.</div></div>}
                {calendarDay?.attendance_date === selectedDate && calendarDay.permissions?.length > 0 && (
                  <div><span className="text-muted">Permission</span><div className="fw-semibold fs-6">{calendarDay.permissions.map((item) => `${item.permission_type === "late_permission" ? "Late Permission " : ""}${item.start_time}–${item.end_time} (${item.status === "approved" ? "Approved" : "Pending"})`).join(", ")}</div></div>
                )}
                {calendarDay?.attendance_date === selectedDate && calendarDay.request && (
                  <div><span className="text-muted">Attendance request</span><div className="fw-semibold fs-6">{calendarDay.request.request_number} · {calendarDay.request.status} ({calendarDay.request.requested_status})</div></div>
                )}
              </div>
            )}
            <div className="row g-3 mb-3">
              <div className="col-6 col-xl-3">
                <div className="rounded border p-3 h-100">
                  <div className="small text-muted">Total Duration</div>
                  <div className="fs-5 fw-semibold">{data.total_duration || duration(data.total_duration_minutes ?? data.elapsed_minutes)}</div>
                </div>
              </div>
              <div className="col-6 col-xl-3">
                <div className="rounded border p-3 h-100">
                  <div className="small text-muted">Net Working Time</div>
                  <div className="fs-5 fw-semibold text-success">{data.working_duration}</div>
                  {data.attendance_state === "In Progress" && <div className="small text-success">Live estimate</div>}
                </div>
              </div>
              <div className="col-6 col-xl-3">
                <div className="rounded border p-3 h-100">
                  <div className="small text-muted">Break Time</div>
                  <div className="fs-5 fw-semibold">{data.break_duration || "0h 00m"}</div>
                </div>
              </div>
              <div className="col-6 col-xl-3">
                <div className="rounded border p-3 h-100">
                  <div className="small text-muted">Half-Day Present</div>
                  <div className="fs-6 fw-semibold">{data.half_day_present || "No"}</div>
                </div>
              </div>
              <div className="col-6 col-xl-3">
                <div className="rounded border p-3 h-100">
                  <div className="small text-muted">First Half Status</div>
                  <div className="fs-6 fw-semibold">{data.first_half_status || data.status || "Not Marked"}</div>
                </div>
              </div>
              <div className="col-6 col-xl-3">
                <div className="rounded border p-3 h-100">
                  <div className="small text-muted">Second Half Status</div>
                  <div className="fs-6 fw-semibold">{data.second_half_status || data.status || "Not Marked"}</div>
                </div>
              </div>
              <div className="col-6 col-xl-3">
                <div className="rounded border p-3 h-100">
                  <div className="small text-muted">Half Day Time</div>
                  <div className="fs-5 fw-semibold">{data.half_day_working_duration_text || "—"}</div>
                  <div className="small text-muted">Half-day comparison time (Total Duration): {duration(data.total_duration_minutes ?? data.elapsed_minutes ?? 0)}</div>
                </div>
              </div>
              {data.half_day_review_required && (
                <div className="col-12"><div className="alert alert-warning py-2 mb-0 small">{data.first_half_status === "Not Finalized"
                  ? "Today's attendance is still in progress and will be finalized automatically after check-out."
                  : "Half-day attendance cannot be finalized because a check-in or check-out punch is missing. HR Admin review is required."}</div></div>
              )}
            </div>

            <div className="row g-3">
              <div className="col-lg-7">
                <h6 className="mb-2">Working intervals</h6>
                <div className="table-responsive border rounded">
                  <table className="table table-sm align-middle mb-0">
                    <thead className="table-light"><tr><th>From</th><th>To</th><th>Duration</th><th>Status</th></tr></thead>
                    <tbody>
                      {data.working_intervals?.map((item, index) => (
                        <tr key={`${item.from_time}-${index}`}>
                          <td>{formatClock(item.from_time)}</td><td>{formatClock(item.to_time)}</td>
                          <td>{duration(item.duration_minutes)}</td><td>{item.status}</td>
                        </tr>
                      ))}
                      {!data.working_intervals?.length && <tr><td colSpan="4" className="text-center text-muted py-3">No working interval recorded.</td></tr>}
                    </tbody>
                  </table>
                </div>
              </div>
              <div className="col-lg-5">
                <div className="d-flex align-items-center justify-content-between mb-2">
                  <h6 className="mb-0">Break Details</h6>
                  <span className="badge text-bg-warning">{data.break_duration}</span>
                </div>
                <div className="table-responsive border rounded">
                  <table className="table table-sm align-middle mb-0">
                    <thead className="table-light"><tr><th>From</th><th>To</th><th>Duration</th></tr></thead>
                    <tbody>
                      {data.break_intervals?.map((item, index) => (
                        <tr key={`${item.from_time}-${index}`}>
                          <td>{item.name || `Break ${index + 1}`} · {formatClock(item.from_time)}</td><td>{formatClock(item.to_time)}</td><td>{duration(item.duration_minutes)}</td>
                        </tr>
                      ))}
                      {!data.break_intervals?.length && <tr><td colSpan="3" className="text-center text-muted py-3">No break intervals recorded.</td></tr>}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          </>
        )}
      </div>
    </section>
  );
}

export default AttendanceDayBreakdown;
