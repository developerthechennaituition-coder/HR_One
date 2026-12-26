import { useCallback, useEffect, useRef, useState } from "react";
import AttendanceRequestInbox from "./AttendanceRequestInbox";
import TimeAdjustmentInbox from "./TimeAdjustmentInbox";
import { listAttendanceRequestHistory, getAttendanceRequest, listAttendanceDepartments, formatRequestDateTime, REQUEST_STATUS_BADGES, REQUEST_STATUS_LABELS } from "../services/attendanceRequestApi";
import useLiveRefresh from "../services/useLiveRefresh.js";

const INITIAL_FILTERS = { status: "all", employee: "", department: "", period: "", attendance_date: "" };

function ApprovalHistory() {
  const [filters, setFilters] = useState(INITIAL_FILTERS);
  const [applied, setApplied] = useState(INITIAL_FILTERS);
  const [items, setItems] = useState([]);
  const [selected, setSelected] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [departments, setDepartments] = useState([]);
  useEffect(() => { listAttendanceDepartments().then(setDepartments).catch(() => setDepartments([])); }, []);
  const historyLoadRef = useRef(0);
  const load = useCallback(async ({ silent = false } = {}) => {
    const requestId = ++historyLoadRef.current;
    const current = () => requestId === historyLoadRef.current;
    if (!silent) setLoading(true);
    try { const result = await listAttendanceRequestHistory(applied); if (current()) { setItems(result); setError(""); } }
    catch (e) { if (!silent && current()) setError(e.message || "Unable to load approval history."); }
    finally { if (current()) setLoading(false); }
  }, [applied]);
  useEffect(() => { load(); }, [load]);
  useLiveRefresh(() => load({ silent: true }));
  const open = async (id) => {
    try { setSelected(await getAttendanceRequest(id)); setError(""); }
    catch (e) { setError(e.message || "Unable to open request history."); }
  };
  return <section className="card border-0 shadow-sm">
    <div className="card-header bg-white d-flex flex-wrap justify-content-between align-items-center gap-2">
      <div><h5 className="mb-0">Attendance Approval History</h5><small className="text-muted">Read-only records for requests in which you are or were an approver.</small></div>
      <button className="btn btn-sm btn-outline-secondary" onClick={load} disabled={loading}>Refresh</button>
    </div>
    <div className="card-body">
      <form className="row g-2 align-items-end mb-3" onSubmit={(e) => { e.preventDefault(); setApplied(filters); }}>
        <div className="col-6 col-md-2"><label className="form-label small">Status</label><select className="form-select form-select-sm" value={filters.status} onChange={e=>setFilters({...filters,status:e.target.value})}><option value="all">All statuses</option>{Object.entries(REQUEST_STATUS_LABELS).map(([v,l])=><option key={v} value={v}>{l}</option>)}</select></div>
        <div className="col-6 col-md-2"><label className="form-label small">Department</label><select className="form-select form-select-sm" value={filters.department} onChange={e=>setFilters({...filters,department:e.target.value})}><option value="">All Departments</option>{departments.map(d=><option key={d} value={d}>{d}</option>)}</select></div>
        <div className="col-12 col-md-3"><label className="form-label small">Employee / ID</label><input className="form-control form-control-sm" value={filters.employee} onChange={e=>setFilters({...filters,employee:e.target.value})} placeholder="Search employee" /></div>
        <div className="col-6 col-md-2"><label className="form-label small">Payroll period</label><input type="month" className="form-control form-control-sm" value={filters.period} onChange={e=>setFilters({...filters,period:e.target.value})}/></div>
        <div className="col-6 col-md-2"><label className="form-label small">Attendance date</label><input type="date" className="form-control form-control-sm" value={filters.attendance_date} onChange={e=>setFilters({...filters,attendance_date:e.target.value})}/></div>
        <div className="col-12 col-md-2 d-flex gap-1"><button className="btn btn-primary btn-sm" type="submit">Apply</button><button className="btn btn-light border btn-sm" type="button" onClick={()=>{setFilters(INITIAL_FILTERS);setApplied(INITIAL_FILTERS);}}>Reset</button></div>
      </form>
      {error && <div className="alert alert-danger py-2">{error}</div>}
      <div className="table-responsive" style={{maxHeight: "55vh", overflowY: "auto"}}>
        <table className="table table-hover table-sm align-middle mb-0"><thead className="table-light position-sticky top-0"><tr><th>Request ID</th><th>Employee</th><th>Submitted</th><th>Current status</th><th>Approval activity</th><th></th></tr></thead>
          <tbody>{loading ? <tr><td colSpan="6" className="text-center py-4">Loading approval history…</td></tr> : items.length===0 ? <tr><td colSpan="6" className="text-center text-muted py-4">No approval history found for your account.</td></tr> : items.map(x=><tr key={x.id}><td className="fw-semibold">{x.request_number}</td><td>{x.employee_name}<div className="small text-muted">{x.employee_id}</div></td><td className="small">{formatRequestDateTime(x.submitted_at)}</td><td><span className={`badge ${REQUEST_STATUS_BADGES[x.status]||"text-bg-secondary"}`}>{REQUEST_STATUS_LABELS[x.status]||x.status}</span></td><td className="small">{(x.approval_history||[]).length} response(s)</td><td><button className="btn btn-sm btn-outline-primary" onClick={()=>open(x.id)}>View</button></td></tr>)}</tbody>
        </table>
      </div>
    </div>
    {selected && <div className="modal d-block" role="dialog" aria-modal="true" style={{background:"rgba(0,0,0,.5)"}}><div className="modal-dialog modal-lg modal-dialog-centered modal-dialog-scrollable modal-fullscreen-md-down"><div className="modal-content">
      <div className="modal-header"><div><h5 className="modal-title mb-0">{selected.request_number} · Approval history</h5><small className="text-muted">{selected.employee_name} ({selected.employee_id})</small></div><button className="btn-close" onClick={()=>setSelected(null)} aria-label="Close"/></div>
      <div className="modal-body"><div className="row g-2 mb-3 small"><div className="col-6"><strong>Department:</strong> {selected.department || "—"}</div><div className="col-6"><strong>Employee ID:</strong> {selected.employee_id || "—"}</div><div className="col-6"><strong>Submitted:</strong> {formatRequestDateTime(selected.submitted_at)}</div><div className="col-6"><strong>Completed:</strong> {formatRequestDateTime(selected.completed_at || selected.final_decided_at || selected.updated_at)}</div><div className="col-12"><strong>Current status:</strong> {REQUEST_STATUS_LABELS[selected.status]||selected.status}</div></div>
        <h6>Requested attendance dates and times</h6><div className="table-responsive mb-3"><table className="table table-sm table-bordered"><thead><tr><th>Attendance date</th><th>Requested status</th><th>Check-In</th><th>Check-Out</th></tr></thead><tbody>{(selected.dates || []).map((day,i)=><tr key={`${day.attendance_date}-${i}`}><td>{day.attendance_date}</td><td>{day.requested_status || "—"}</td><td>{day.requested_check_in_time || "—"}</td><td>{day.requested_check_out_time || "—"}</td></tr>)}</tbody></table></div>
        <h6>Approval stages and responses</h6>
        <ol className="ps-3">{(selected.approval_history||[]).map((step,i)=><li className="mb-3" key={`${selected.id}-${i}`}><div className="fw-semibold">{step.label||step.stage} · {step.approver_name||"Approver"}</div><div className="small"><span className={`badge ${step.decision==="rejected"?"text-bg-danger":"text-bg-success"}`}>{String(step.decision||"").replaceAll("_"," ")}</span>{step.forwarded_to_hr_admin&&<span className="badge text-bg-warning ms-2">Forwarded to HR Admin</span>}</div><div className="mt-1">{step.comments||"No remarks provided."}</div><div className="small text-muted">{formatRequestDateTime(step.at || step.decided_at || step.approved_at || step.rejected_at)}</div></li>)}</ol>
        {selected.status === "approved" ? <div className="alert alert-success border mb-0">Approved – Request Completed.</div> : selected.status === "rejected" ? <div className="alert alert-danger border mb-0">Rejected – Request Completed.</div> : selected.current_approver_stage ? <div className="alert alert-light border mb-0">{selected.approval_history?.some(step => step.forwarded_to_hr_admin) ? "Awaiting the final HR Admin decision." : `Currently awaiting ${String(selected.current_approver_stage).replaceAll("_"," ")} approval.`}</div> : <div className="alert alert-light border mb-0">Request is {REQUEST_STATUS_LABELS[selected.status] || selected.status}.</div>}
      </div><div className="modal-footer"><button className="btn btn-secondary" onClick={()=>setSelected(null)}>Close</button></div>
    </div></div></div>}
  </section>;
}

export default function AttendanceRequestsPage() {
  // The Approval Inbox can ask for a specific tab when it sends the user here.
  const [tab, setTab] = useState(() => {
    const requested = sessionStorage.getItem("hrms_attendance_requests_tab");
    sessionStorage.removeItem("hrms_attendance_requests_tab");
    return ["attendance", "time", "history"].includes(requested) ? requested : "attendance";
  });
  const tabs = [{id:"attendance",label:"Attendance Requests"},{id:"time",label:"Check-In / Check-Out Time Adjustments"},{id:"history",label:"Approval History"}];
  return <div className="container-fluid px-0">
    <div className="mb-3"><h4 className="mb-1">Attendance Requests & Approvals</h4><p className="text-muted mb-0">Review attendance correction requests, time adjustments and previous approval responses.</p></div>
    <div className="d-flex flex-wrap gap-2 border-bottom pb-3 mb-3">{tabs.map(t=><button key={t.id} type="button" className={`btn btn-sm ${tab===t.id?"btn-primary":"btn-outline-primary"}`} onClick={()=>setTab(t.id)}>{t.label}</button>)}</div>
    {tab==="attendance" ? <AttendanceRequestInbox/> : tab==="time" ? <TimeAdjustmentInbox/> : <ApprovalHistory/>}
  </div>;
}
