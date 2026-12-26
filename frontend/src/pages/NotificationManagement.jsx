import { getOrganizationTimezone } from "../services/organizationTime.js";
import { useEffect, useMemo, useState } from "react";
import { parseInstant } from "../services/attendanceHistoryFormat.js";
import NotificationTargetSelect from "../components/NotificationTargetSelect";

import {
  acknowledgeNotification,
  createNotification,
  deleteLeaveNotification,
  deleteNotification,
  getNotificationLookups,
  getNotifications,
  getLeaveNotifications,
  holdNotification,
  markLeaveNotificationRead,
  resumeNotification,
  starLeaveNotification,
  starNotification,
  unstarLeaveNotification,
  unstarNotification,
  updateNotification,
} from "../services/notificationApi";



function displayNotificationMessage(value) {
  if (value == null) return "";
  return String(value).replace(/\\r\\n/g, "\n").replace(/\\n/g, "\n");
}

const emptyForm = {
  title: "",
  message: "",
  audienceType: "roles",
  roleIds: [],
  teamIds: [],
  departmentIds: [],
  userIds: [],
  validityValue: "1",
  validityUnit: "days",
  status: "ACTIVE",
};

const isLeaveNotificationRecord = (notification) =>
  notification.notification_kind === "leave" &&
  Boolean(notification.leave_notification_id);


function NotificationManagement({ user = {}, onNavigate }) {
  const [notifications, setNotifications] = useState([]);
  const [lookups, setLookups] = useState({ roles: [], departments: [], employees: [], reporting_managers: [] });
  const [form, setForm] = useState(emptyForm);
  const [editingId, setEditingId] = useState("");
  const [showCreateModal, setShowCreateModal] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [success, setSuccess] = useState("");
  const [dateFilter, setDateFilter] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [starFilter, setStarFilter] = useState("all");
  const [readFilter, setReadFilter] = useState("all");
  const [notificationCategory, setNotificationCategory] = useState("normal");
  const [normalUnreadCount, setNormalUnreadCount] = useState(0);
  const [leaveUnreadCount, setLeaveUnreadCount] = useState(0);

  const canManage = ["hr admin", "hr manager", "hod"].includes(
    String(user?.role || "").trim().toLowerCase(),
  );

  const refresh = async () => {
    const [data, leaveData] = await Promise.all([getNotifications(), getLeaveNotifications()]);
    const normal = (Array.isArray(data) ? data : data?.notifications || []).map((item) => ({
      ...item,
      notification_kind: item.notification_kind === "leave" ? "leave" : "normal",
    }));
    const leaves = leaveData.map(item => ({ ...item, id: item.leave_notification_id, notification_id: item.leave_notification_id, notification_kind: "leave", is_recipient: true, is_read: Boolean(item.is_read), can_edit: false, created_by_name: item.employee_name || item.created_by_name || "Leave Management" }));
    setNotifications([...normal, ...leaves].sort((a,b) => new Date(b.created_at || 0) - new Date(a.created_at || 0)));
    const combined = [...normal, ...leaves];
    setNormalUnreadCount(combined.filter(item => item.notification_kind !== "leave" && !item.is_read && !item.is_acknowledged).length);
    setLeaveUnreadCount(combined.filter(item => item.notification_kind === "leave" && !item.is_read).length);
  };

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      setLoading(true);
      setError("");
      try {
        const [data, leaveData] = await Promise.all([getNotifications(), getLeaveNotifications()]);
        if (cancelled) return;
        const normal = (Array.isArray(data) ? data : data?.notifications || []).map((item) => ({
          ...item,
          notification_kind: item.notification_kind === "leave" ? "leave" : "normal",
        }));
        const leaves = leaveData.map(item => ({ ...item, id: item.leave_notification_id, notification_id: item.leave_notification_id, notification_kind: "leave", is_recipient: true, is_read: Boolean(item.is_read), can_edit: false, created_by_name: item.employee_name || item.created_by_name || "Leave Management" }));
        setNotifications([...normal, ...leaves].sort((a,b) => new Date(b.created_at || 0) - new Date(a.created_at || 0)));
        const combined = [...normal, ...leaves];
        setNormalUnreadCount(combined.filter(item => item.notification_kind !== "leave" && !item.is_read && !item.is_acknowledged).length);
        setLeaveUnreadCount(combined.filter(item => item.notification_kind === "leave" && !item.is_read).length);
        if (canManage) {
          setLookups(await getNotificationLookups());
        }
      } catch (requestError) {
        if (!cancelled) {
          console.error("Unable to load notifications:", requestError);
          setError(requestError.message || "Unable to load notifications.");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    load();
    return () => {
      cancelled = true;
    };
  }, [canManage]);

  const filteredNotifications = notifications.filter((item) => {
    const created = item.created_at ? parseInstant(item.created_at) : null;
    const dateMatches = !dateFilter || (created && !Number.isNaN(created.getTime()) &&
      new Intl.DateTimeFormat("en-CA", { timeZone: getOrganizationTimezone() }).format(created) === dateFilter);
    const pinnedMatches = starFilter === "all" ||
      (starFilter === "pinned" ? Boolean(item.is_starred) : !item.is_starred);
    const readMatches = readFilter === "all" || (readFilter === "read" ? Boolean(item.is_read) : !item.is_read);
    const categoryMatches = notificationCategory === "all" || (notificationCategory === "leave" ? item.notification_kind === "leave" : item.notification_kind !== "leave");
    const query = searchQuery.trim().toLocaleLowerCase();
    const searchable = [
      item.title, item.message, item.body, item.employee_name, item.employee_id,
      item.created_by_name, item.created_by_employee_id, item.sender_name,
      item.notification_type, item.notification_kind, item.category,
      item.recipient_name, item.recipient_employee_id, item.birthday_employee_id,
    ].filter(value => value != null).join(" ").toLocaleLowerCase();
    const searchMatches = !query || searchable.includes(query);
    return dateMatches && pinnedMatches && readMatches && categoryMatches && searchMatches;
  });

  const updateForm = (event) => {
    const { name, value } = event.target;
    setForm((current) => ({ ...current, [name]: value }));
  };

  const setSelection = (name) => (values) => setForm((current) => ({ ...current, [name]: values }));

  // Options for the four target selectors, all built from the backend lookups.
  const roleOptions = useMemo(() => (lookups.roles || []).map((role) => ({ id: role.id, label: role.name })), [lookups.roles]);
  const departmentOptions = useMemo(() => (lookups.departments || []).map((department) => ({ id: department.id, label: department.name })), [lookups.departments]);
  const employeeOptions = useMemo(() => (lookups.employees || []).map((employee) => ({
    id: employee.id,
    label: employee.name || "Unnamed employee",
    meta: employee.employee_id || "No employee ID",
  })), [lookups.employees]);
  const managerOptions = useMemo(() => (lookups.reporting_managers || []).map((manager) => ({
    id: manager.id,
    label: manager.name || "Unnamed manager",
    meta: `${manager.employee_id || "No employee ID"}${manager.team_size ? ` · ${manager.team_size} member${manager.team_size === 1 ? "" : "s"}` : ""}`,
  })), [lookups.reporting_managers]);

  const resetForm = () => {
    setForm(emptyForm);
    setEditingId("");
    setShowCreateModal(false);
    setError("");
    setSuccess("");
  };

  const buildPayload = () => ({
    title: form.title.trim(),
    message: form.message.trim(),
    audience: {
      type: form.audienceType,
      role_ids: form.audienceType === "roles" ? form.roleIds : [],
      team_ids: form.audienceType === "teams" ? form.teamIds : [],
      department_ids: form.audienceType === "departments" ? form.departmentIds : [],
      user_ids: form.audienceType === "users" ? form.userIds : [],
    },
    validity_value: Number(form.validityValue),
    validity_unit: form.validityUnit,
    status: form.status,
  });

  const validateForm = () => {
    if (!form.title.trim() || !form.message.trim()) {
      return "Enter both a notification title and message.";
    }
    if (!Number.isInteger(Number(form.validityValue)) || Number(form.validityValue) <= 0) {
      return "Validity must be a whole number greater than zero.";
    }
    if (form.audienceType === "roles" && form.roleIds.length === 0) {
      return "Select at least one role.";
    }
    if (form.audienceType === "teams" && form.teamIds.length === 0) {
      return "Select at least one reporting manager.";
    }
    if (form.audienceType === "departments" && form.departmentIds.length === 0) {
      return "Select at least one department.";
    }
    if (form.audienceType === "users" && form.userIds.length === 0) {
      return "Select at least one employee.";
    }
    return "";
  };

  const saveNotification = async () => {
    const validationMessage = validateForm();
    if (validationMessage) {
      setError(validationMessage);
      return;
    }
    setSaving(true);
    setError("");
    setSuccess("");
    try {
      const payload = buildPayload();
      if (editingId) {
        await updateNotification(editingId, payload);
        setSuccess("Notification updated successfully.");
      } else {
        await createNotification(payload);
        setSuccess("Notification created successfully.");
      }
      resetForm();
      await refresh();
      window.dispatchEvent(new Event("hrms-notifications-updated"));
    } catch (requestError) {
      console.error("Unable to save notification:", requestError);
      setError(requestError.message || "Unable to save notification.");
    } finally {
      setSaving(false);
    }
  };

  const editNotification = (item) => {
    const audience = item.audience || {};
    setEditingId(item.id);
    setForm({
      title: item.title || "",
      message: item.message || "",
      audienceType: audience.type || "all",
      roleIds: audience.role_ids || [],
      teamIds: audience.team_ids || [],
      departmentIds: audience.department_ids || [],
      userIds: audience.user_ids || [],
      validityValue: String(item.validity_value || 1),
      validityUnit: item.validity_unit || "days",
      status: item.status || "ACTIVE",
    });
    setError("");
    setSuccess("");
    setShowCreateModal(true);
  };

  const mutateNotification = async (operation, item) => {
    setError("");
    try {
      await operation(item);
      await refresh();
      window.dispatchEvent(new Event("hrms-notifications-updated"));
    } catch (requestError) {
      console.error("Unable to update notification state:", requestError);
      setError(requestError.message || "Unable to update notification.");
    }
  };

  const toggleStar = (item) => mutateNotification(async (notification) => {
    if (isLeaveNotificationRecord(notification)) {
      return notification.is_starred
        ? unstarLeaveNotification(notification.leave_notification_id)
        : starLeaveNotification(notification.leave_notification_id);
    }
    return notification.is_starred
      ? unstarNotification(notification.id)
      : starNotification(notification.id);
  }, item);

  const markRead = async (item) => {
    const wasRead = Boolean(item.is_read);
    const wasAcknowledged = Boolean(item.is_acknowledged);
    setNotifications((current) => current.map((notification) =>
      notification.id === item.id
        ? { ...notification, is_read: true, is_acknowledged: true }
        : notification
    ));
    setError("");
    try {
      if (isLeaveNotificationRecord(item)) {
        await markLeaveNotificationRead(item.leave_notification_id);
      } else {
        await acknowledgeNotification(item.id);
      }
    } catch (requestError) {
      setNotifications((current) => current.map((notification) =>
        notification.id === item.id
          ? { ...notification, is_read: wasRead, is_acknowledged: wasAcknowledged }
          : notification
      ));
      setError(requestError.message || "Unable to mark the notification as read.");
      return;
    }
    try {
      await refresh();
      window.dispatchEvent(new Event("hrms-notifications-updated"));
    } catch (requestError) {
      setError(requestError.message || "The notification was marked read, but the list could not be refreshed.");
    }
  };

  const removeNotification = (item) => {
    const confirmation = item.can_edit
      ? "Delete this notification for all recipients?"
      : "Delete this notification from your inbox?";
    if (!window.confirm(confirmation)) return;
    mutateNotification(async (notification) => {
      if (isLeaveNotificationRecord(notification)) {
        return deleteLeaveNotification(notification.leave_notification_id);
      }
      return deleteNotification(notification.id);
    }, item);
  };

  const toggleHold = (item) => mutateNotification(async (notification) => (
    notification.status === "HOLD"
      ? resumeNotification(notification.id)
      : holdNotification(notification.id)
  ), item);

  const formatDate = (value) => {
    if (!value) return "";
    const parsed = parseInstant(value);
    return !parsed ? "" : `${parsed.toLocaleString("en-IN", {
      timeZone: "Asia/Kolkata",
      day: "2-digit",
      month: "short",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: true,
    }).replace(/\b(am|pm)\b/g, (part) => part.toUpperCase())} IST`;
  };

  return (
    <div className="container-fluid py-4">
      <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-4">
        <div>
          <h2 className="mb-1">Notifications</h2>
          <p className="text-muted mb-0">Company updates and leave activity for your account.</p>
        </div>
        <div className="d-flex flex-wrap gap-2">
          {canManage && <button type="button" className="btn btn-primary" onClick={() => { resetForm(); setShowCreateModal(true); }}>
            <i className="bi bi-plus-lg me-1" /> Create Notification
          </button>}
          <button type="button" className="btn btn-outline-secondary" onClick={() => onNavigate?.("dashboard")}>
            <i className="bi bi-arrow-left me-1" /> Back
          </button>
        </div>
      </div>

      {error && <div className="alert alert-danger" role="alert">{error}</div>}
      {success && <div className="alert alert-success" role="status">{success}</div>}

      {canManage && showCreateModal && (
        <div className="modal d-block" role="dialog" aria-modal="true" aria-labelledby="notification-editor-title" style={{ backgroundColor: "rgba(0,0,0,.5)" }}>
          <div className="modal-dialog modal-lg modal-dialog-centered modal-dialog-scrollable modal-fullscreen-sm-down">
            <div className="modal-content">
              <div className="modal-header">
                <h5 className="modal-title" id="notification-editor-title">{editingId ? "Edit Notification" : "Create Notification"}</h5>
                <button type="button" className="btn-close" aria-label="Close" onClick={resetForm} disabled={saving} />
              </div>
              <div className="modal-body">
            <div className="row g-3">
              <div className="col-lg-6">
                <label className="form-label" htmlFor="notification-title">Title</label>
                <input id="notification-title" className="form-control" maxLength={200} name="title" value={form.title} onChange={updateForm} disabled={saving} />
              </div>
              <div className="col-lg-6">
                <label className="form-label" htmlFor="notification-target">Target type</label>
                <select id="notification-target" className="form-select" name="audienceType" value={form.audienceType} onChange={updateForm} disabled={saving}>
                  
                  <option value="roles">Specific Role</option>
                  <option value="departments">Specific Department</option>
                  <option value="users">Specific Employees</option>
                  <option value="teams">Specific Teams</option>
                </select>
              </div>
              {form.audienceType === "roles" && (
                <div className="col-lg-6">
                  <NotificationTargetSelect id="notification-roles" label="Roles" noun="role" options={roleOptions} value={form.roleIds} onChange={setSelection("roleIds")} placeholder="Select one or more roles" searchPlaceholder="Search roles" emptyText="No roles available" disabled={saving} />
                </div>
              )}
              {form.audienceType === "departments" && (
                <div className="col-lg-6">
                  <NotificationTargetSelect id="notification-departments" label="Departments" noun="department" options={departmentOptions} value={form.departmentIds} onChange={setSelection("departmentIds")} placeholder="Select one or more departments" searchPlaceholder="Search departments" emptyText="No departments available" disabled={saving} />
                </div>
              )}
              {form.audienceType === "users" && (
                <div className="col-lg-6">
                  <NotificationTargetSelect id="notification-employees" label="Employees" noun="employee" options={employeeOptions} value={form.userIds} onChange={setSelection("userIds")} placeholder="Select one or more employees" searchPlaceholder="Search employee name or ID" emptyText="No employees available" disabled={saving} />
                </div>
              )}
              {form.audienceType === "teams" && (
                <div className="col-lg-6">
                  <NotificationTargetSelect id="notification-teams" label="Reporting Managers" noun="manager" options={managerOptions} value={form.teamIds} onChange={setSelection("teamIds")} placeholder="Select one or more reporting managers" searchPlaceholder="Search manager name or ID" emptyText="No reporting managers found" disabled={saving} />
                  <div className="form-text">The selected managers and everyone reporting to them will be notified.</div>
                </div>
              )}
              <div className="col-12">
                <label className="form-label" htmlFor="notification-message">Message</label>
                <textarea id="notification-message" className="form-control" rows={4} maxLength={5000} name="message" value={form.message} onChange={updateForm} disabled={saving} />
              </div>
              <div className="col-md-4">
                <label className="form-label" htmlFor="notification-validity">Validity</label>
                <div className="input-group">
                  <input id="notification-validity" type="number" min="1" step="1" className="form-control" name="validityValue" value={form.validityValue} onChange={updateForm} disabled={saving} />
                  <select className="form-select" aria-label="Validity unit" name="validityUnit" value={form.validityUnit} onChange={updateForm} disabled={saving}>
                    <option value="minutes">Minutes</option>
                    <option value="hours">Hours</option>
                    <option value="days">Days</option>
                    <option value="weeks">Weeks</option>
                  </select>
                </div>
              </div>
              <div className="col-md-4">
                <label className="form-label" htmlFor="notification-status">Delivery status</label>
                <select id="notification-status" className="form-select" name="status" value={form.status} onChange={updateForm} disabled={saving}>
                  <option value="ACTIVE">Active</option>
                  <option value="HOLD">Hold (do not deliver)</option>
                </select>
              </div>
              <div className="col-12 d-flex gap-2">
                <button type="button" className="btn btn-primary" onClick={saveNotification} disabled={saving}>
                  {saving ? "Saving..." : editingId ? "Update Notification" : "Post Notification"}
                </button>
                {editingId && <button type="button" className="btn btn-outline-secondary" onClick={resetForm} disabled={saving}>Cancel</button>}
              </div>
              </div>
            </div>
          </div>
        </div>
        </div>
      )}

      <div className="card border-0 shadow-sm">
        <div className="card-header bg-white d-flex justify-content-between align-items-center">
          <h5 className="mb-0">{canManage ? "Notifications" : "Your Notifications"}</h5>
          <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => refresh().catch((loadError) => setError(loadError.message))} disabled={loading}>
            <i className="bi bi-arrow-clockwise me-1" /> Refresh
          </button>
        </div>
        <div className="card-body border-bottom">
          <div className="d-flex justify-content-end gap-2 mb-3" aria-label="Notification categories">
            <button type="button" className={`btn btn-sm ${notificationCategory === "normal" ? "btn-primary" : "btn-outline-primary"}`} onClick={() => setNotificationCategory("normal")} title="Company and HR updates"><i className="bi bi-bell me-1" />Company &amp; HR Updates <span className="badge bg-light text-dark ms-1">{normalUnreadCount}</span></button>
            <button type="button" className={`btn btn-sm ${notificationCategory === "leave" ? "btn-primary" : "btn-outline-primary"}`} onClick={() => setNotificationCategory("leave")} title="Leave and absence updates"><i className="bi bi-calendar-check me-1" />Leave &amp; Absence Updates <span className="badge bg-light text-dark ms-1">{leaveUnreadCount}</span></button>
          </div>
          <div className="row g-2 align-items-end mb-2">
            <div className="col-12 col-lg-6">
              <label className="form-label" htmlFor="notification-search">Search notifications</label>
              <div className="input-group">
                <input id="notification-search" type="search" className="form-control" placeholder="Search title, message, employee name or ID, category…" value={searchQuery} onChange={(event) => setSearchQuery(event.target.value)} aria-label="Search notifications" />
                {searchQuery && <button type="button" className="btn btn-outline-secondary" onClick={() => setSearchQuery("")} aria-label="Clear notification search">Clear</button>}
              </div>
            </div>
          </div>
          <div className="row g-2 align-items-end">
            <div className="col-sm-6 col-lg-3">
              <label className="form-label" htmlFor="notification-date-filter">Notification date</label>
              <input id="notification-date-filter" type="date" className="form-control" value={dateFilter} onChange={(event) => setDateFilter(event.target.value)} />
            </div>
            <div className="col-sm-6 col-lg-3">
              <label className="form-label" htmlFor="notification-star-filter">Pinned Status</label>
              <select id="notification-star-filter" className="form-select" value={starFilter} onChange={(event) => setStarFilter(event.target.value)}>
                <option value="all">All notifications</option>
                <option value="pinned">Pinned</option>
                <option value="unpinned">Unpinned</option>
              </select>
            </div>
            <div className="col-sm-6 col-lg-3">
              <label className="form-label" htmlFor="notification-read-filter">Read status</label>
              <select id="notification-read-filter" className="form-select" value={readFilter} onChange={(event) => setReadFilter(event.target.value)}>
                <option value="all">All notifications</option>
                <option value="unread">Unread</option>
                <option value="read">Read</option>
              </select>
            </div>
          </div>
        </div>
        <div className="list-group list-group-flush" style={{ maxHeight: "min(65vh, 680px)", overflowY: "auto", overscrollBehavior: "contain" }}>
          {loading ? (
            <div className="text-center py-5"><span className="spinner-border spinner-border-sm me-2" />Loading notifications...</div>
          ) : filteredNotifications.length === 0 ? (
            <div className="text-center text-muted py-5">
              <i className="bi bi-bell-slash fs-2 d-block mb-2" />
              {searchQuery.trim() ? "No matching notifications." : "No active notifications match the selected filters."}
            </div>
          ) : filteredNotifications.map((item) => {
            const isHeld = item.status === "HOLD";
            const canActOnInbox = item.is_recipient && !isHeld;
            return (
              <div className="list-group-item py-3" key={`${item.notification_kind || "common"}-${item.id}`}>
                <div className="d-flex align-items-start gap-3">
                  {canActOnInbox ? (
                    <button type="button" className="btn btn-link p-0 text-warning flex-shrink-0" aria-label={item.is_starred ? "Unpin notification" : "Pin notification"} title={item.is_starred ? "Unpin" : "Pin"} onClick={() => toggleStar(item)}>
                      <i className={`bi ${item.is_starred ? "bi-pin-angle-fill" : "bi-pin-angle"} fs-5`} />
                    </button>
                  ) : (
                    <span className="text-muted flex-shrink-0" title={item.is_starred ? "Pinned notification" : "Notification"} aria-hidden="true">
                      <i className={`bi ${item.is_starred ? "bi-pin-angle-fill" : "bi-pin-angle"} fs-5`} />
                    </span>
                  )}
                  <div className="flex-grow-1">
                    <div className="d-flex flex-wrap justify-content-between gap-2">
                      <div>
                        <span className={`fw-semibold ${item.is_read ? "text-muted" : ""}`}>{item.title}</span>
                        {item.notification_id && <span className="badge bg-light text-dark border ms-2">{item.notification_id}</span>}
                        {!item.is_read && item.is_recipient && <span className="badge bg-primary ms-2">Unread</span>}
                        {isHeld && <span className="badge bg-secondary ms-2">On hold</span>}
                      </div>
                      <small className="text-muted">{formatDate(item.created_at)}</small>
                    </div>
                    <p className="mb-0 mt-2 notification-message-text">{displayNotificationMessage(item.message)}</p>
                    <div className="d-flex flex-wrap justify-content-end gap-2 mt-3">
                      {item.action_url === "/approvals" && (
                        <button type="button" className="btn btn-sm btn-primary me-auto" onClick={() => { if (canActOnInbox && !item.is_read) markRead(item); onNavigate?.("approval-inbox"); }}>
                          <i className="bi bi-inbox me-1" /> Open Approval Inbox
                        </button>
                      )}
                      {item.action_url === "/documents" && (
                        <button type="button" className="btn btn-sm btn-primary me-auto" onClick={() => { if (canActOnInbox && !item.is_read) markRead(item); onNavigate?.("documents"); }}>
                          <i className="bi bi-folder2-open me-1" /> Open Documents
                        </button>
                      )}
                      {item.action_url === "/attendance/wfh-attendance" && (
                        <button type="button" className="btn btn-sm btn-primary me-auto" onClick={() => { if (canActOnInbox && !item.is_read) markRead(item); onNavigate?.("wfh-attendance"); }}>
                          <i className="bi bi-geo-alt me-1" /> Open WFH Attendance
                        </button>
                      )}
                      {canActOnInbox && !item.is_read && (
                        <button type="button" className="btn btn-sm btn-outline-success" title="Mark as read" aria-label="Mark as read" onClick={() => markRead(item)}>
                          <i className="bi bi-check-lg me-1" /> Mark read
                        </button>
                      )}
                      {canActOnInbox && !item.can_edit && (
                        <button type="button" className="btn btn-sm btn-outline-danger" title="Delete from my inbox" onClick={() => removeNotification(item)}>
                          <i className="bi bi-trash me-1" /> Delete
                        </button>
                      )}
                      {item.can_edit && (
                        <>
                          <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => editNotification(item)}>
                            <i className="bi bi-pencil me-1" /> Edit
                          </button>
                          <button type="button" className="btn btn-sm btn-outline-secondary" onClick={() => toggleHold(item)}>
                            <i className={`bi ${isHeld ? "bi-play-fill" : "bi-pause-fill"} me-1`} />
                            {isHeld ? "Resume" : "Hold"}
                          </button>
                          <button type="button" className="btn btn-sm btn-outline-danger" onClick={() => removeNotification(item)}>
                            <i className="bi bi-trash me-1" /> Delete
                          </button>
                        </>
                      )}
                    </div>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
}

export default NotificationManagement;
