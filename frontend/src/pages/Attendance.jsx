import { getOrganizationTimezone } from "../services/organizationTime.js";
import { HRONE_API_BASE } from "../config/api.js";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Pagination from "../components/Pagination";
import HistoricalAttendanceModal from "../components/HistoricalAttendanceModal";
import WfhManualBadge from "../components/WfhManualBadge";
import { roleLabel, ROLE_OPTIONS } from "../services/roleLabels";
import { formatAttendanceClock } from "../services/attendanceHistoryFormat.js";

const USERS_API_URL = HRONE_API_BASE + "/api/users";
const ATTENDANCE_API_URL = HRONE_API_BASE + "/api/attendance";

const getCompanyDateString = (date = new Date()) => {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: getOrganizationTimezone(),
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(date);
  const values = Object.fromEntries(
    parts.map(({ type, value }) => [type, value]),
  );
  return `${values.year}-${values.month}-${values.day}`;
};

const getTodayDate = () => getCompanyDateString();

const getYesterdayDate = () => {
  const [year, month, day] = getTodayDate().split("-").map(Number);
  return new Date(Date.UTC(year, month - 1, day - 1))
    .toISOString()
    .slice(0, 10);
};

const getCurrentTime = () => {
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: getOrganizationTimezone(),
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(new Date());
};

const EMPTY = {
  status: "Not Marked",
  check_in_time: "",
  check_out_time: "",
  wfh_manual: null,
  attendance_source: null,
  attendance_type: null,
  leave_request_id: null,
  leave_day_part: null,
  leave_type_code: null,
  working_duration: "0h 00m",
  outside_duration: "0h 00m",
  break_duration: "0h 00m",
  working_intervals: [],
  break_intervals: [],
  attendance_state: null,
  scheduled_work_start_time: "",
  scheduled_work_end_time: "",
  half_day_working_duration_text: "",
  half_day_threshold_met: false,
  elapsed_minutes: 0,
  total_duration: "0h 00m",
  total_duration_minutes: 0,
  half_day_present: "No",
  calculated_attendance_status: "",
  first_half_status: "Not Marked",
  second_half_status: "Not Marked",
  half_day_review_required: false,
  has_attendance_issue: false,
  attendance_issue_details: [],
  early_going_by: "—",
  late_going_by: "—",
  permission_start_time: "",
  permission_end_time: "",
  permission_reason: "",
  modification_reason: "",
};

const PART_LABEL = {
  full_day: "Full Day",
  first_half: "First Half",
  second_half: "Second Half",
};

const toState = (record) => ({
  status: record?.status || "Not Marked",
  check_in_time: record?.check_in_time || record?.first_check_in || "",
  check_out_time: record?.check_out_time || record?.last_check_out || "",
  attendance_source: record?.attendance_source || null,
  attendance_type: record?.attendance_type || null,
  wfh_manual: record?.wfh_manual || null,
  leave_request_id: record?.leave_request_id || null,
  leave_day_part: record?.leave_request_id
    ? record.leave_day_part || "full_day"
    : null,
  leave_type_code: record?.leave_request_id
    ? record.leave_type_code || null
    : null,
  working_duration: record?.working_duration || "0h 00m",
  outside_duration: record?.outside_duration || "0h 00m",
  break_duration: record?.break_duration || "0h 00m",
  working_intervals: record?.working_intervals || [],
  break_intervals: record?.break_intervals || [],
  attendance_state: record?.attendance_state || null,
  scheduled_work_start_time: record?.scheduled_work_start_time || "",
  scheduled_work_end_time: record?.scheduled_work_end_time || "",
  half_day_working_duration_text: record?.half_day_working_duration_text || "",
  half_day_threshold_met: Boolean(record?.half_day_threshold_met),
  elapsed_minutes: Number(record?.elapsed_minutes || 0),
  total_duration: record?.total_duration || "0h 00m",
  total_duration_minutes: Number(record?.total_duration_minutes ?? record?.elapsed_minutes ?? 0),
  half_day_present: record?.half_day_present || "No",
  calculated_attendance_status: record?.calculated_attendance_status || "",
  first_half_status: record?.first_half_status || record?.status || "Not Marked",
  second_half_status: record?.second_half_status || record?.status || "Not Marked",
  half_day_review_required: Boolean(record?.half_day_review_required),
  has_attendance_issue: Boolean(record?.has_attendance_issue),
  attendance_issue_details: record?.attendance_issue_details || [],
  early_going_by: record?.early_going_by || "—",
  late_going_by: record?.late_going_by || "—",
  permission_start_time: record?.approved_permission?.start_time || record?.permission_start_time || "",
  permission_end_time: record?.approved_permission?.end_time || record?.permission_end_time || "",
  permission_reason: record?.approved_permission?.reason || "",
  modification_reason: "",
  has_permission: Boolean(record?.approved_permission),
  remove_permission: false,
});

const getAttendanceSourceLabel = (source) => {
  if (source === "WFH_FACE_GPS") return "WFH · Face + Location";
  if (source === "DEVICE" || source === "BIOMETRIC") {
    return "Biometric · Device";
  }
  if (source === "MANUAL" || source === "ADMIN") return "Manual · Admin";
  return source || "";
};

/*
 * Approved full-day leave is locked.
 * HR must cancel/reject the leave through the Leave module
 * before changing the attendance.
 */
const isLeaveLocked = (row) =>
  row?.status === "Leave" &&
  row?.leave_request_id &&
  row?.leave_day_part === "full_day";

function Attendance({ session }) {
  const [users, setUsers] = useState([]);
  const [departmentOptions, setDepartmentOptions] = useState([]);
  const [showHistoricalAttendance, setShowHistoricalAttendance] = useState(false);
  const [attendanceReloadToken, setAttendanceReloadToken] = useState(0);
  const [selectedDate, setSelectedDate] = useState(getTodayDate());

  const [searchTerm, setSearchTerm] = useState("");
  const [page, setPage] = useState(1);
  const [statusFilter, setStatusFilter] = useState("all");
  const [attendanceFilter, setAttendanceFilter] = useState("all");
  const [sourceFilter, setSourceFilter] = useState("all");
  const [departmentFilter, setDepartmentFilter] = useState("all");
  const [roleFilter, setRoleFilter] = useState("all");
  const [selectedEmployeeFilter, setSelectedEmployeeFilter] = useState("all");
  // Employees of the selected department, resolved by the server (null while loading).
  const [departmentEmployeeIds, setDepartmentEmployeeIds] = useState(null);
  const [departmentLoading, setDepartmentLoading] = useState(false);
  const [departmentError, setDepartmentError] = useState("");
  const departmentRequest = useRef(0);

  const [attendanceState, setAttendanceState] = useState({});

  const [isLoading, setIsLoading] = useState(true);
  const [isSaving, setIsSaving] = useState({});

  const [error, setError] = useState("");
  const [successMessage, setSuccessMessage] = useState("");

  const isToday = selectedDate === getTodayDate();
  // HR Admin can correct any past/current attendance date unless payroll is finalized.
  const isEditableDate = isToday;

  // joining_date comes from /api/users (authoritative employee joining date).
  const isBeforeJoining = (user) =>
    Boolean(user?.joining_date && selectedDate < String(user.joining_date).slice(0, 10));

  const getHeaders = useCallback(() => {
    const stored = sessionStorage.getItem("hrms_session");

    if (!stored) {
      throw new Error("Login session not found. Please login again.");
    }

    const session = JSON.parse(stored);

    if (!session?.token) {
      throw new Error("Authentication token not found.");
    }

    return {
      Authorization: `Bearer ${session.token}`,
      "Content-Type": "application/json",
    };
  }, []);

  const request = async (url, fallback) => {
    const response = await fetch(url, {
      method: "GET",
      headers: getHeaders(),
    });

    if (!response.ok) {
      if (response.status === 401) {
        throw new Error(
          "Your session has expired. Please login again."
        );
      }

      if (response.status === 403) {
        throw new Error(
          "Only HR Admin or Administrator can manage attendance."
        );
      }

      let message = fallback;

      try {
        const data = await response.json();
        message = data?.detail || fallback;
      } catch {
        // Keep fallback message.
      }

      throw new Error(message);
    }

    return response.json();
  };

  /*
   * Load employees + attendance for selected date.
   *
   * Approved leave records returned by the backend are converted
   * into Attendance state automatically.
   */
  useEffect(() => {
    const loadData = async () => {
      try {
        setIsLoading(true);
        setError("");

        const [userData, attendanceData, employeeData, payrollData, departmentData] = await Promise.all([
          request(
            `${USERS_API_URL}?status=active`,
            "Unable to load users."
          ),
          request(
            `${ATTENDANCE_API_URL}?attendance_date=${selectedDate}`,
            "Unable to load attendance."
          ),
          request(`${ATTENDANCE_API_URL}/department-employees?department_id=all`, "Unable to load employee departments."),
          request(`${ATTENDANCE_API_URL}/payroll-locks?month=${Number(selectedDate.slice(5, 7))}&year=${Number(selectedDate.slice(0, 4))}`, "Unable to load payroll lock status."),
          request(`${ATTENDANCE_API_URL}/departments`, "Unable to load departments."),
        ]);
        setDepartmentOptions(Array.isArray(departmentData) ? departmentData : []);

        // The server resolves each employee's department against the department
        // master, so filtering is by department id rather than by name text.
        const departmentByUserId = new Map(
          (Array.isArray(employeeData) ? employeeData : []).map((employee) => [String(employee.id), employee]),
        );
        const payrollByEmployee = new Map((payrollData || []).map((row) => [String(row.employee_id), row.status]));
        const usersWithDepartments = userData.map((user) => {
          const resolved = departmentByUserId.get(String(user.id));
          return {
            ...user,
            payroll_status: payrollByEmployee.get(String(user.employee_id)) || null,
            department: resolved?.department_name || "",
            department_id: resolved?.department_id || "",
          };
        });
        setUsers(usersWithDepartments);

        const initial = {};

        usersWithDepartments.forEach((user) => {
          const attendanceRecord = attendanceData.find(
            (attendance) =>
              String(attendance.user_id) === String(user.id)
          );

          initial[user.id] = attendanceRecord
            ? toState(attendanceRecord)
            : { ...EMPTY };
        });

        setAttendanceState(initial);
      } catch (requestError) {
        console.error(requestError);

        setError(
          requestError.message ||
            "Unable to load attendance."
        );
      } finally {
        setIsLoading(false);
      }
    };

    loadData();

    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedDate, attendanceReloadToken]);

  /*
   * Change attendance status.
   *
   * Leave is normally supplied by the approved Leave module.
   * The HR Admin can still see it as the selected value.
   */
  const handleStatusChange = (userId, newStatus) => {
    const current = attendanceState[userId] || EMPTY;

    /*
     * Do not allow HR to manually overwrite an approved
     * full-day leave.
     */
    if (isLeaveLocked(current)) {
      return;
    }

    setAttendanceState((prev) => ({
      ...prev,
      [userId]: {
        ...prev[userId],
        status: newStatus,

        check_in_time:
          newStatus !== "Present"
            ? ""
            : prev[userId]?.check_in_time || "",

        check_out_time:
          newStatus !== "Present"
            ? ""
            : prev[userId]?.check_out_time || "",

        /*
         * If HR manually changes away from Leave,
         * clear leave metadata from local state.
         */
        leave_request_id:
          newStatus === "Leave"
            ? prev[userId]?.leave_request_id || null
            : null,

        leave_day_part:
          newStatus === "Leave"
            ? prev[userId]?.leave_day_part || null
            : null,

        leave_type_code:
          newStatus === "Leave"
            ? prev[userId]?.leave_type_code || null
            : null,
      },
    }));

    setError("");
  };

  const handleCheckInChange = (userId, time) => {
    const current = attendanceState[userId] || EMPTY;

    if (isLeaveLocked(current)) {
      return;
    }

    if (
      isToday &&
      time > getCurrentTime()
    ) {
      setError(
        "Check-in time cannot be in the future."
      );

      return;
    }

    setError("");

    setAttendanceState((prev) => ({
      ...prev,

      [userId]: {
        ...prev[userId],

        check_in_time: time,

        check_out_time:
          prev[userId]?.check_out_time &&
          prev[userId].check_out_time < time
            ? ""
            : prev[userId]?.check_out_time || "",
      },
    }));
  };

  const handleCheckOutChange = (userId, time) => {
    const current = attendanceState[userId] || EMPTY;

    if (isLeaveLocked(current)) {
      return;
    }

    if (
      current?.check_in_time &&
      time < current.check_in_time
    ) {
      setError(
        "Check-out time cannot be earlier than check-in time."
      );

      return;
    }

    if (
      isToday &&
      time > getCurrentTime()
    ) {
      setError(
        "Check-out time cannot be in the future."
      );

      return;
    }

    setError("");

    setAttendanceState((prev) => ({
      ...prev,

      [userId]: {
        ...prev[userId],
        check_out_time: time,
      },
    }));
  };

  /*
   * Save attendance.
   *
   * Important:
   * Leave is now a valid attendance status.
   * For an approved leave, the backend validates the approved
   * leave before storing it.
   */
  const handleSaveAttendance = async (user) => {
    const current = attendanceState[user.id];

    if (!current) {
      return;
    }

    if (isBeforeJoining(user)) {
      setError(
        `Attendance cannot be recorded for ${user.name} on ${selectedDate} because it is before their joining date (${user.joining_date}).`
      );

      return;
    }

    if (isLeaveLocked(current)) {
      /*
       * Full-day approved leave is already controlled by
       * the Leave module. We do not overwrite it.
       */
      setError(
        `${user.name} is on approved full-day leave. Cancel the leave to change attendance.`
      );

      return;
    }

    if (
      !current.status ||
      current.status === "Not Marked"
    ) {
      setError(
        `Please select Present, Absent, Holiday or Leave for ${user.name}.`
      );

      return;
    }

    /*
     * Leave validation.
     */
    if (current.status === "Leave") {
      if (!current.leave_request_id) {
        setError(
          `An approved leave request is required before marking Leave for ${user.name}.`
        );

        return;
      }
    }

    /*
     * Present validation.
     */
    if (
      current.status === "Present" &&
      !current.check_in_time
    ) {
      setError(
        `Please select check-in time for ${user.name}.`
      );

      return;
    }

    if (
      isToday &&
      current.status === "Present" &&
      current.check_in_time > getCurrentTime()
    ) {
      setError(
        `Check-in time cannot be in the future for ${user.name}.`
      );

      return;
    }

    if (
      current.check_out_time &&
      current.check_in_time &&
      current.check_out_time < current.check_in_time
    ) {
      setError(
        `Check-out time cannot be earlier than check-in time for ${user.name}.`
      );

      return;
    }

    if (
      isToday &&
      current.check_out_time &&
      current.check_out_time > getCurrentTime()
    ) {
      setError(
        `Check-out time cannot be in the future for ${user.name}.`
      );

      return;
    }

    try {
      setIsSaving((prev) => ({
        ...prev,
        [user.id]: true,
      }));

      setError("");
      setSuccessMessage("");

      const payload = {
        user_id: user.id,
        attendance_date: selectedDate,
        status: current.status,

        check_in_time:
          current.status === "Present"
            ? current.check_in_time
            : null,

        check_out_time:
          current.status === "Present" &&
          current.check_out_time
            ? current.check_out_time
            : null,

        /*
         * Leave metadata.
         */
        leave_request_id:
          current.status === "Leave"
            ? current.leave_request_id
            : null,

        leave_day_part:
          current.status === "Leave"
            ? current.leave_day_part
            : null,

        leave_type_code:
          current.status === "Leave"
            ? current.leave_type_code
            : null,
        permission_start_time: current.permission_start_time || null,
        permission_end_time: current.permission_end_time || null,
        permission_reason: current.permission_reason || null,
        modification_reason: current.modification_reason || null,
        remove_permission: Boolean(current.remove_permission),
      };

      const response = await fetch(
        ATTENDANCE_API_URL,
        {
          method: "POST",
          headers: getHeaders(),
          body: JSON.stringify(payload),
        }
      );

      let data = null;

      try {
        data = await response.json();
      } catch {
        data = null;
      }

      if (!response.ok) {
        throw new Error(
          data?.detail ||
            "Unable to save attendance."
        );
      }

      /*
       * Always use the backend response as the source
       * of truth after saving.
       */
      setAttendanceState((prev) => ({
        ...prev,

        [user.id]: toState(data),
      }));

      setSuccessMessage(
        `${user.name}'s ${current.status.toLowerCase()} attendance saved successfully.`
      );

      setTimeout(() => {
        setSuccessMessage("");
      }, 3000);
    } catch (requestError) {
      console.error(requestError);

      setError(
        requestError.message ||
          "Unable to save attendance."
      );
    } finally {
      setIsSaving((prev) => ({
        ...prev,
        [user.id]: false,
      }));
    }
  };

  const filteredUsers = useMemo(() => {
    const query = searchTerm
      .trim()
      .toLowerCase();

    return users.filter((user) => {
      const matchesSearch =
        !query ||
        user.name
          ?.toLowerCase()
          .includes(query) ||
        user.work_email
          ?.toLowerCase()
          .includes(query) ||
        user.employee_id
          ?.toLowerCase()
          .includes(query);

      const matchesStatus =
        statusFilter === "all" ||
        (statusFilter === "active"
          ? user.is_active
          : !user.is_active);

      const currentStatus =
        attendanceState[user.id]?.status ||
        "Not Marked";

      const matchesAttendance =
        attendanceFilter === "all" ||
        currentStatus === attendanceFilter;
      const currentSource =
        attendanceState[user.id]?.attendance_source || "";
      const matchesSource =
        sourceFilter === "all" || currentSource === sourceFilter;
      const matchesDepartment =
        departmentFilter === "all" ||
        Boolean(departmentEmployeeIds && departmentEmployeeIds.has(String(user.id)));
      const matchesEmployee =
        selectedEmployeeFilter === "all" ||
        String(user.id) === String(selectedEmployeeFilter);
      const matchesRole =
        roleFilter === "all" || roleLabel(user.role) === roleFilter;

      return (
        matchesSearch &&
        matchesStatus &&
        matchesAttendance &&
        matchesSource &&
        matchesDepartment &&
        matchesRole &&
        matchesEmployee
      );
    });
  }, [
    users,
    searchTerm,
    statusFilter,
    attendanceFilter,
    attendanceState,
    sourceFilter,
    departmentFilter,
    departmentEmployeeIds,
    roleFilter,
    selectedEmployeeFilter,
  ]);
  const pageSize = 10;
  const pageUsers = filteredUsers.slice((page - 1) * pageSize, page * pageSize);
  useEffect(() => { setPage(1); }, [searchTerm, statusFilter, attendanceFilter, sourceFilter, departmentFilter, roleFilter, selectedEmployeeFilter]);

  const departments = useMemo(() => {
    const byId = new Map();
    departmentOptions.forEach((item) => {
      const id = String(item.id || item._id || "").trim();
      const name = String(item.department_name || item.name || "").trim();
      if (id && name && !byId.has(id)) byId.set(id, name);
    });
    return [...byId].map(([id, name]) => ({ id, name })).sort((x, y) => x.name.localeCompare(y.name));
  }, [departmentOptions]);

  // Reload the department's employees from the server whenever the department changes.
  useEffect(() => {
    const requestId = ++departmentRequest.current;
    setSelectedEmployeeFilter("all");
    setDepartmentError("");
    if (departmentFilter === "all") {
      setDepartmentEmployeeIds(null);
      setDepartmentLoading(false);
      return undefined;
    }
    const controller = new AbortController();
    setDepartmentEmployeeIds(null);
    setDepartmentLoading(true);
    (async () => {
      try {
        const response = await fetch(
          `${ATTENDANCE_API_URL}/department-employees?department_id=${encodeURIComponent(departmentFilter)}`,
          { headers: getHeaders(), signal: controller.signal },
        );
        const data = await response.json().catch(() => ([]));
        if (!response.ok) throw new Error(data?.detail || "Unable to load department employees.");
        if (requestId !== departmentRequest.current) return;
        setDepartmentEmployeeIds(new Set((Array.isArray(data) ? data : []).map((item) => String(item.id))));
      } catch (requestError) {
        if (requestError.name === "AbortError" || requestId !== departmentRequest.current) return;
        setDepartmentEmployeeIds(new Set());
        setDepartmentError(requestError.message || "Unable to load department employees.");
      } finally {
        if (requestId === departmentRequest.current) setDepartmentLoading(false);
      }
    })();
    return () => controller.abort();
  }, [departmentFilter, getHeaders]);

  const count = (status) =>
    users.filter(
      (user) =>
        (
          attendanceState[user.id]?.status ||
          "Not Marked"
        ) === status
    ).length;

  const summaryCards = [
    {
      label: "Total Employees",
      value: users.length,
      className: "",
    },
    {
      label: "Present",
      value: count("Present"),
      className: "text-success",
    },
    {
      label: "Absent",
      value: count("Absent"),
      className: "text-danger",
    },
    {
      label: "Leave",
      value: count("Leave"),
      className: "text-primary",
    },
    {
      label: "Holiday",
      value: count("Holiday"),
      style: { color: "#0b7285" },
    },
    {
      label: "Not Marked",
      value: count("Not Marked"),
      style: { color: "#7a5a2f" },
    },
  ];

  const borderFor = (status) =>
    status === "Present"
      ? "border-success"
      : status === "Absent"
      ? "border-danger"
      : status === "Leave"
      ? "border-primary"
      : status === "Holiday"
      ? "border-info"
      : "border-secondary";

  if (isLoading) {
    return (
      <div className="container-fluid">
        <div className="d-flex justify-content-center py-5">
          <div className="text-center">
            <div
              className="spinner-border text-primary mb-3"
              role="status"
            ></div>

            <p className="text-muted mb-0">
              Loading attendance...
            </p>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="container-fluid">
      <div className="d-flex justify-content-between align-items-center mb-4">
        <div>
          <h2 className="mb-1">
            Attendance
          </h2>

          <p className="text-muted mb-0">
            Manage employee daily attendance
          </p>
        </div>
        <button type="button" className="btn btn-outline-primary" onClick={() => setShowHistoricalAttendance(true)}>
          <i className="bi bi-pencil-square me-2" />Modify Previous Attendance
        </button>
      </div>

      {error && (
        <div
          className="alert alert-danger alert-dismissible fade show"
          role="alert"
        >
          {error}

          <button
            type="button"
            className="btn-close"
            onClick={() => setError("")}
          ></button>
        </div>
      )}

      {successMessage && (
        <div
          className="alert alert-success"
          role="alert"
        >
          {successMessage}
        </div>
      )}

      <div className="row g-3 mb-4">
        {summaryCards.map((card) => (
          <div
            className="col-6 col-md"
            key={card.label}
          >
            <div className="card border-0 shadow-sm h-100">
              <div className="card-body">
                <small className="text-muted">
                  {card.label}
                </small>

                <h3
                  className={`mb-0 mt-1 ${
                    card.className || ""
                  }`}
                  style={card.style}
                >
                  {card.value}
                </h3>
              </div>
            </div>
          </div>
        ))}
      </div>

      <div className="card border-0 shadow-sm mb-4">
        <div className="card-body">
          <div className="row g-3 align-items-start">
            <div className="col-12 col-md-6 col-xl-3">
              <label className="form-label">
                Attendance Date
              </label>

              <input
                type="date"
                className="form-control"
                value={selectedDate}
                max={getTodayDate()}
                disabled
              />

             {/*  <small className="text-muted">
Daily Attendance manages today's records. Historical Attendance Modification supports previous dates in the current month and previous three completed months, subject to payroll locks.
              </small> */}
            </div>

              <div className="col-6 col-md-4 col-xl-2">
              <label className="form-label">Department</label>
              <select
                className="form-select"
                value={departmentFilter}
                onChange={(e) => { setDepartmentFilter(e.target.value); setSelectedEmployeeFilter("all"); }}
              >
                <option value="all">All departments</option>
                {departments.map((department) => (
                  <option key={department.id} value={department.id}>
                    {department.name}
                  </option>
                ))}
              </select>
              {!isLoading && departments.length === 0 && <div className="small text-muted mt-1">No departments found.</div>}
              {departmentLoading && <div className="small text-muted mt-1">Loading employees…</div>}
              {departmentError && <div className="small text-danger mt-1">{departmentError}</div>}
            </div>

            <div className="col-6 col-md-4 col-xl-2">
              <label className="form-label">Role</label>
              <select
                className="form-select"
                value={roleFilter}
                onChange={(e) => setRoleFilter(e.target.value)}
              >
                <option value="all">All Roles</option>
                {ROLE_OPTIONS.map((role) => (
                  <option key={role} value={role}>{role}</option>
                ))}
              </select>
            </div>

            <div className="col-12 col-md-6 col-xl-3">
              <label className="form-label">
                Search Employee
              </label>

              <input
                type="text"
                className="form-control"
                placeholder="Name, email or employee ID"
                value={searchTerm}
                onChange={(e) =>
                  setSearchTerm(e.target.value)
                }
              />
            </div>

            <div className="col-6 col-md-4 col-xl-2">
              <label className="form-label">Employee</label>
              <select
                className="form-select"
                value={selectedEmployeeFilter}
                onChange={(e) => setSelectedEmployeeFilter(e.target.value)}
              >
                <option value="all">All employees</option>
                {users.filter((user) => departmentFilter === "all" || Boolean(departmentEmployeeIds && departmentEmployeeIds.has(String(user.id))))
                  .map((user) => <option key={user.id} value={user.id}>{user.name} ({user.employee_id || "No ID"})</option>)}
              </select>
            </div>

            <div className="col-6 col-md-4 col-xl-2">
              <label className="form-label">
                User Status
              </label>

              <select
                className="form-select"
                value={statusFilter}
                onChange={(e) =>
                  setStatusFilter(e.target.value)
                }
              >
                <option value="all">
                  All
                </option>

                <option value="active">
                  Active
                </option>

                <option value="inactive">
                  Inactive
                </option>
              </select>
            </div>

            <div className="col-6 col-md-4 col-xl-2">
              <label className="form-label">
                Attendance
              </label>

              <select
                className="form-select"
                value={attendanceFilter}
                onChange={(e) =>
                  setAttendanceFilter(e.target.value)
                }
              >
                <option value="all">
                  All
                </option>

                <option value="Present">
                  Present
                </option>

                <option value="Absent">
                  Absent
                </option>

                <option value="Leave">
                  Leave
                </option>

                <option value="Holiday">
                  Holiday
                </option>

                <option value="Not Marked">
                  Not Marked
                </option>
              </select>
            </div>

            <div className="col-6 col-md-4 col-xl-2">
              <label className="form-label">Source</label>
              <select
                className="form-select"
                value={sourceFilter}
                onChange={(e) => setSourceFilter(e.target.value)}
              >
                <option value="all">All sources</option>
                <option value="ESSL">ESSL</option>
                <option value="MANUAL">Manual</option>
                <option value="WFH_FACE_GPS">WFH</option>
              </select>
            </div>

            <div className="col-6 col-md-4 col-xl-2 attendance-filter-reset">
              <button
                type="button"
                className="btn btn-outline-secondary w-100"
                onClick={() => {
                  setSearchTerm("");
                  setStatusFilter("all");
                  setAttendanceFilter("all");
                  setSourceFilter("all");
                  setDepartmentFilter("all");
                  setRoleFilter("all");
                  setSelectedEmployeeFilter("all");
                }}
              >
                <i className="bi bi-arrow-counterclockwise me-1"></i>
                Reset
              </button>
            </div>
          </div>
        </div>
      </div>

      <div className="card border-0 shadow-sm">
        <div className="card-body p-0">
          <div className="table-responsive" style={{ maxHeight: "68vh", overflowY: "auto", overflowX: "auto" }}>
            <table className="table table-hover align-middle mb-0">
              <thead className="table-light" style={{ position: "sticky", top: 0, zIndex: 2 }}>
                <tr>
                  <th>Employee</th>
                  <th>Employee ID</th>
                  <th>Email</th>
                  <th>Date</th>
                  <th>Type</th>
                  <th className="text-center">
                    Attendance
                  </th>
                  <th>Check-in</th>
                  <th>Check-out</th>
                  <th>Early Going By</th>
                  <th>Late Going By</th>
                  <th>Working / Break</th>
                  <th>Permission</th>
                  <th>Source</th>
                  <th className="text-center">
                    Action
                  </th>
                </tr>
              </thead>

              <tbody>
                {filteredUsers.length === 0 ? (
                  <tr>
                    <td
                      colSpan="14"
                      className="text-center py-5 text-muted"
                    >
                      No employees found.
                    </td>
                  </tr>
                ) : (
                  pageUsers.map((user) => {
                    const current =
                      attendanceState[user.id] ||
                      EMPTY;

                    const saving =
                      isSaving[user.id];

                    const locked =
                      isLeaveLocked(current) || ["Approved", "Processed", "Paid"].includes(user.payroll_status);

                    const onLeave =
                      current.status === "Leave";

                    // Attendance cannot be recorded before the employee joined.
                    const beforeJoining = isBeforeJoining(user);

                    return (
                      <tr key={user.id}>
                        <td>
                          <div className="d-flex align-items-center">
                            <div
                              className="bg-primary text-white rounded-circle d-flex justify-content-center align-items-center me-2"
                              style={{
                                width: "38px",
                                height: "38px",
                                fontWeight: "600",
                              }}
                            >
                              {user.name
                                ?.charAt(0)
                                .toUpperCase() ||
                                "U"}
                            </div>

                            <div>
                              <div className="fw-semibold">
                                {user.name}
                              </div>

                              <small className="text-muted">
                                {roleLabel(user.role) ||
                                  "Unassigned"}
                              </small>
                              {beforeJoining && (
                                <small className="text-danger d-block">
                                  Joins on {user.joining_date}
                                </small>
                              )}
                              {current.attendance_source && (
                                <span
                                  className={`badge d-block mt-1 ${
                                    current.attendance_source === "WFH_FACE_GPS"
                                      ? "text-bg-info"
                                      : "text-bg-secondary"
                                  }`}
                                >
                                  {getAttendanceSourceLabel(
                                    current.attendance_source,
                                  )}
                                </span>
                              )}
                              <WfhManualBadge summary={current.wfh_manual} className="d-block mt-1" />
                            </div>
                          </div>
                        </td>

                        <td>
                          {user.employee_id ||
                            "-"}
                        </td>

                        <td>
                          {user.work_email ||
                            "-"}
                        </td>

                        <td>{selectedDate}{current.has_attendance_issue && <span className="ms-2 text-warning fw-bold" title={(current.attendance_issue_details || []).join(", ")}>⚠</span>}</td>

                        <td>
                          {current.attendance_type === "OFFICE" ||
                          current.attendance_source === "ESSL" ||
                          current.attendance_source === "MANUAL"
                            ? "Office"
                            : current.attendance_type || "—"}
                        </td>

                        <td className="text-center">
                          <select
                            className={`form-select form-select-sm ${borderFor(
                              current.status
                            )}`}
                            value={
                              current.status ||
                              "Not Marked"
                            }
                            disabled={locked || !isEditableDate || beforeJoining}
                            onChange={(e) =>
                              handleStatusChange(
                                user.id,
                                e.target.value
                              )
                            }
                          >
                            <option value="Not Marked">
                              Not Marked
                            </option>

                            <option value="Present">
                              Present
                            </option>
                            {current.calculated_attendance_status === "Half-Day Present" && <option value="Half-Day Present" disabled>Half-Day Present (Calculated)</option>}

                            <option value="Absent">
                              Absent
                            </option>

                            <option value="Holiday">
                              Holiday
                            </option>

                            {onLeave && (
                              <option
                                value="Leave"
                                disabled={locked}
                              >
                                Leave
                              </option>
                            )}
                          </select>

                          {onLeave && (
                            <small className="text-primary d-block mt-1">
                              <i className="bi bi-calendar-check me-1"></i>

                              {current.leave_type_code ||
                                "Leave"}

                              {current.leave_day_part &&
                                PART_LABEL[
                                  current
                                    .leave_day_part
                                ] && (
                                  <>
                                    {" · "}
                                    {
                                      PART_LABEL[
                                        current
                                          .leave_day_part
                                      ]
                                    }
                                  </>
                                )}
                            </small>
                          )}
                        </td>

                        <td>
                          <input
                            type="time"
                            className="form-control form-control-sm"
                            value={
                              current.check_in_time
                            }
                            disabled={
                              current.status !== "Present" ||
                              !isEditableDate
                            }
                            max={
                              isToday
                                ? getCurrentTime()
                                : undefined
                            }
                            onChange={(e) =>
                              handleCheckInChange(
                                user.id,
                                e.target.value
                              )
                            }
                          />
                        </td>

                        <td>
                          <input
                            type="time"
                            className="form-control form-control-sm"
                            value={
                              current.check_out_time
                            }
                            disabled={
                              current.status !== "Present" ||
                              !isEditableDate
                            }
                            min={
                              current.check_in_time ||
                              undefined
                            }
                            max={
                              isToday
                                ? getCurrentTime()
                                : undefined
                            }
                            onChange={(e) =>
                              handleCheckOutChange(
                                user.id,
                                e.target.value
                              )
                            }
                          />
                        </td>

                        <td className="text-nowrap">{current.early_going_by || "—"}</td>
                        <td className="text-nowrap">{current.late_going_by || "—"}</td>
                        <td>
                          <div className="small">
                            <div><span className="text-muted">Scheduled:</span> <strong>{current.scheduled_work_start_time || "—"} – {current.scheduled_work_end_time || "—"}</strong></div>
                            <div><span className="text-muted">Total Duration:</span> <strong>{current.total_duration || `${Math.floor(current.elapsed_minutes / 60)}h ${String(current.elapsed_minutes % 60).padStart(2, "0")}m`}</strong></div>
                            <div><span className="text-muted">Net Working Time:</span> <strong className="text-success">{current.working_duration}</strong></div>
                            <div><span className="text-muted">Break Time:</span> <strong>{current.break_duration}</strong></div>
                            {current.half_day_present !== "No" && <div><span className="text-muted">Half-Day Present:</span> <strong>{current.half_day_present}</strong></div>}
                            {current.calculated_attendance_status && <div><span className="text-muted">Calculated Status:</span> <strong>{current.calculated_attendance_status}</strong></div>}
                            <div><span className="text-muted">First Half:</span> <strong>{current.first_half_status}</strong> · <span className="text-muted">Second Half:</span> <strong>{current.second_half_status}</strong></div>
                            {current.half_day_review_required && <div className="text-warning">Half-day attendance requires HR Admin review.</div>}
                            <div><span className="text-muted">Early Going By:</span> <strong>{current.early_going_by || "—"}</strong> · <span className="text-muted">Late Going By:</span> <strong>{current.late_going_by || "—"}</strong></div>
                            {current.has_attendance_issue && <div className="alert alert-warning py-1 px-2 mt-1 mb-0 small">⚠ {(current.attendance_issue_details || []).join(", ")}</div>}
                            {current.half_day_working_duration_text && <div><span className="text-muted">Half-day threshold:</span> <strong>{current.half_day_working_duration_text}{current.half_day_threshold_met ? " · Reached" : ""}</strong></div>}
                          </div>
                          {(current.working_intervals?.length > 0 || current.break_intervals?.length > 0) && (
                            <details className="small mt-1">
                              <summary className="text-primary" style={{ cursor: "pointer" }}>View intervals</summary>
                              {current.working_intervals?.map((interval, index) => (
                                <div key={`work-${index}`} className="text-success mt-1">
                                  Work: {formatAttendanceClock(interval.from_time)} – {formatAttendanceClock(interval.to_time)} ({interval.duration})
                                </div>
                              ))}
                              {current.break_intervals?.map((interval, index) => (
                                <div key={`break-${index}`} className="text-warning-emphasis mt-1">
                                  Break: {formatAttendanceClock(interval.from_time)} – {formatAttendanceClock(interval.to_time)} ({interval.duration})
                                </div>
                              ))}
                            </details>
                          )}
                          {current.attendance_state === "In Progress" && <span className="badge text-bg-success mt-1">In Progress</span>}
                        </td>

                        <td style={{ minWidth: 190 }}>
                          <div className="d-flex gap-1 align-items-center">
                            <input aria-label={`Permission start for ${user.name}`} type="time" className="form-control form-control-sm" value={current.permission_start_time || ""} disabled={locked || beforeJoining} onChange={(e) => setAttendanceState((prev) => ({ ...prev, [user.id]: { ...prev[user.id], permission_start_time: e.target.value, has_permission: true } }))} />
                            <input aria-label={`Permission end for ${user.name}`} type="time" className="form-control form-control-sm" value={current.permission_end_time || ""} disabled={locked || beforeJoining} onChange={(e) => setAttendanceState((prev) => ({ ...prev, [user.id]: { ...prev[user.id], permission_end_time: e.target.value, has_permission: true } }))} />
                          </div>
                          <input aria-label={`Permission reason for ${user.name}`} type="text" className="form-control form-control-sm mt-1" placeholder="Permission reason" value={current.permission_reason || ""} disabled={locked || beforeJoining} onChange={(e) => setAttendanceState((prev) => ({ ...prev, [user.id]: { ...prev[user.id], permission_reason: e.target.value, has_permission: true } }))} />
                          <input aria-label={`Attendance modification reason for ${user.name}`} type="text" className="form-control form-control-sm mt-1" placeholder="Attendance edit reason" value={current.modification_reason || ""} disabled={locked || beforeJoining} onChange={(e) => setAttendanceState((prev) => ({ ...prev, [user.id]: { ...prev[user.id], modification_reason: e.target.value } }))} />
                          {(current.permission_start_time || current.permission_end_time) && <button type="button" className="btn btn-link btn-sm text-danger p-0 mt-1" disabled={locked || beforeJoining} onClick={() => setAttendanceState((prev) => ({ ...prev, [user.id]: { ...prev[user.id], permission_start_time: "", permission_end_time: "", permission_reason: "", remove_permission: true, has_permission: false } }))}>Remove Permission</button>}
                        </td>

                        <td>
                          {getAttendanceSourceLabel(
                            current.attendance_source,
                          ) || "—"}
                        </td>

                        <td className="text-center">
                          <button
                            type="button"
                            className="btn btn-sm btn-primary"
                            disabled={
                              saving || locked || !isEditableDate || beforeJoining
                            }
                            title={
                              locked
                                ? "Approved full-day leave - cancel the leave to change attendance"
                                : ["Approved", "Processed", "Paid"].includes(user.payroll_status)
                                ? `Payroll is ${user.payroll_status}; attendance is locked for this month.`
                                : beforeJoining
                                ? `This date is before the employee's joining date (${user.joining_date})`
                                : !isEditableDate
                                ? "Future attendance cannot be modified"
                                : undefined
                            }
                            onClick={() =>
                              handleSaveAttendance(
                                user
                              )
                            }
                          >
                            {saving ? (
                              <>
                                <span
                                  className="spinner-border spinner-border-sm me-1"
                                  role="status"
                                ></span>

                                Saving
                              </>
                            ) : (
                              <>
                                <i className="bi bi-check-lg me-1"></i>

                                Save
                              </>
                            )}
                          </button>
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
            <Pagination page={page} totalItems={filteredUsers.length} pageSize={pageSize} onPageChange={setPage} />
          </div>
        </div>
      </div>

      {showHistoricalAttendance && (
        <HistoricalAttendanceModal
          getHeaders={getHeaders}
          onClose={() => setShowHistoricalAttendance(false)}
          onWeeklyOffGenerated={() => setAttendanceReloadToken((value) => value + 1)}
        />
      )}
    </div>
  );
}

export default Attendance;