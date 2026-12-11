import { HRONE_API_BASE } from "../config/api.js";
const BASE = `${HRONE_API_BASE}/api/time-adjustments`;
function token() { try { const s=JSON.parse(sessionStorage.getItem("hrms_session")||"null"); return s?.token||s?.access_token||""; } catch { return ""; } }
async function call(path, options={}) { const t=token(); if(!t) throw new Error("Your session has expired. Please login again."); const r=await fetch(`${BASE}${path}`,{...options,headers:{Authorization:`Bearer ${t}`,"Content-Type":"application/json",...options.headers}}); const d=await r.json().catch(()=>({})); if(!r.ok) throw new Error(typeof d.detail==="string"?d.detail:"Unable to complete time adjustment request."); return d; }
export const getAdjustmentSchedule=(date)=>call(`/schedule?attendance_date=${encodeURIComponent(date)}`);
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
