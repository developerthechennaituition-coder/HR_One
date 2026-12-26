import { HRONE_API_BASE } from "../config/api.js";
const BASE = `${HRONE_API_BASE}/api/time-adjustments`;
export const APPROVED_FULL_DAY_LEAVE_DETAIL = "An approved full-day leave exists for the selected date; a time adjustment cannot be requested.";
export class TimeAdjustmentApiError extends Error {
  constructor(message, { status = 0, detail = null } = {}) {
    super(message);
    this.name = "TimeAdjustmentApiError";
    this.status = status;
    this.detail = detail;
  }
}
function token() { try { const s=JSON.parse(sessionStorage.getItem("hrms_session")||"null"); return s?.token||s?.access_token||""; } catch { return ""; } }
async function call(path, options={}) {
 const t=token();
 if(!t) throw new TimeAdjustmentApiError("Your session has expired. Please login again.");
 let r;
 try {
  r=await fetch(`${BASE}${path}`,{...options,headers:{Authorization:`Bearer ${t}`,"Content-Type":"application/json",...options.headers}});
 } catch (error) {
  if(error?.name==="AbortError") throw error;
  throw new TimeAdjustmentApiError(error?.message||"Network error. Please check your connection.");
 }
 const d=await r.json().catch(()=>({}));
 if(!r.ok) {
  const detail=typeof d.detail==="string"?d.detail:null;
  throw new TimeAdjustmentApiError(detail||"Unable to complete time adjustment request.",{status:r.status,detail});
 }
 return d;
}
export const getAdjustmentSchedule=(date, options={})=>call(`/schedule?attendance_date=${encodeURIComponent(date)}`,{signal:options.signal});
export const createTimeAdjustment=(payload)=>call("",{method:"POST",body:JSON.stringify(payload)});
export const getMyTimeAdjustments=()=>call("/my");
export const getMyCompensatoryTransactions=()=>call("/transactions");
export const getManagerTimeAdjustments=(filters={})=>{const q=new URLSearchParams(Object.entries(filters).filter(([,v])=>v));return call(`/inbox${q.toString()?`?${q}`:""}`);};
export const decideTimeAdjustment=(id,payload)=>call(`/${encodeURIComponent(id)}/decision`,{method:"POST",body:JSON.stringify(payload)});

export const settleCompensatoryTime=(attendance_date)=>call("/settle",{method:"POST",body:JSON.stringify({attendance_date})});
export const getCompensatorySettlements=()=>call("/settlements");

export const requestTimeAdjustmentCancellation=(id,payload={})=>call(`/${encodeURIComponent(id)}/cancellation`,{method:"POST",body:JSON.stringify(payload)});
export const getManagerTimeAdjustmentCancellations=(filters={})=>{const q=new URLSearchParams(Object.entries(filters).filter(([,v])=>v));return call(`/cancellations/inbox${q.toString()?`?${q}`:""}`);};
export const decideTimeAdjustmentCancellation=(id,payload)=>call(`/${encodeURIComponent(id)}/cancellation-decision`,{method:"POST",body:JSON.stringify(payload)});
