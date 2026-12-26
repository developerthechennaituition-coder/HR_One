import { useMemo, useState } from "react";
import { createOffer } from "../../services/recruitmentApi.js";
import { Modal } from "./shared.jsx";
import { formatCtc, orgLocalInput } from "./format.js";

const round2 = (value) => Math.round(value * 100) / 100;

/** Basic 50% · HRA 20% · Special allowance balances to the exact monthly gross. */
function suggestedComponents(annual) {
  const monthly = round2((Number(annual) || 0) / 12);
  const basic = round2(monthly * 0.5);
  const hra = round2(monthly * 0.2);
  return [
    { name: "Basic", monthly_amount: basic, category: "earning" },
    { name: "HRA", monthly_amount: hra, category: "earning" },
    { name: "Special Allowance", monthly_amount: round2(monthly - basic - hra), category: "earning" },
  ];
}

function addDays(days) {
  const today = orgLocalInput().slice(0, 10);
  const [year, month, day] = today.split("-").map(Number);
  return new Date(Date.UTC(year, month - 1, day + days)).toISOString().slice(0, 10);
}

export default function OfferFormModal({ lookups, application, defaults, budget, previous, onClose, onSaved }) {
  const seed = previous || {};
  const startingCtc = seed.annual_ctc || defaults.expected_ctc || "";
  const [form, setForm] = useState(() => ({
    designation_name: seed.designation_name || defaults.designation_name || "",
    department_name: seed.department_name || defaults.department_name || "",
    annual_ctc: startingCtc,
    joining_date: seed.joining_date || addDays(30),
    expires_on: addDays(7),
    work_location: seed.work_location || defaults.work_location || "",
    work_mode: seed.work_mode || defaults.work_mode || "Work From Office",
    employment_type: seed.employment_type || defaults.employment_type || "Full Time",
    probation_months: seed.probation_months ?? 6,
    reporting_manager_id: seed.reporting_manager_id || "",
    additional_terms: seed.additional_terms || "",
    signatory_name: seed.signatory_name || lookups.current_user.name || "",
    signatory_title: seed.signatory_title || "Human Resources",
  }));
  const [components, setComponents] = useState(() => seed.components?.length ? seed.components.map((item) => ({ ...item })) : suggestedComponents(startingCtc));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const set = (field) => (event) => setForm((current) => ({ ...current, [field]: event.target.value }));

  const annual = Number(form.annual_ctc) || 0;
  const earnings = useMemo(() => components.filter((item) => item.category === "earning").reduce((sum, item) => sum + (Number(item.monthly_amount) || 0), 0), [components]);
  const deductions = useMemo(() => components.filter((item) => item.category === "deduction").reduce((sum, item) => sum + (Number(item.monthly_amount) || 0), 0), [components]);
  const mismatch = annual > 0 && Math.abs(round2(earnings * 12) - annual) > 12;
  const overBudget = budget?.max && annual > Number(budget.max);

  const updateComponent = (index, field, value) => setComponents((rows) => rows.map((row, position) => position === index ? { ...row, [field]: value } : row));
  const balance = () => {
    // Put any difference into Special Allowance so earnings × 12 equals the CTC exactly.
    const target = round2(annual / 12);
    const index = components.findIndex((item) => item.category === "earning" && /special/i.test(item.name));
    const fallback = components.findIndex((item) => item.category === "earning");
    const position = index >= 0 ? index : fallback;
    if (position < 0) return;
    const others = components.reduce((sum, item, i) => (i !== position && item.category === "earning" ? sum + (Number(item.monthly_amount) || 0) : sum), 0);
    updateComponent(position, "monthly_amount", round2(target - others));
  };

  const submit = async (event) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const saved = await createOffer(application.id, {
        ...form,
        annual_ctc: annual,
        probation_months: Number(form.probation_months) || 0,
        reporting_manager_id: form.reporting_manager_id || null,
        department_name: form.department_name.trim() || null,
        work_location: form.work_location.trim() || null,
        additional_terms: form.additional_terms.trim() || null,
        components: components.map((item) => ({ name: item.name.trim(), monthly_amount: Number(item.monthly_amount) || 0, category: item.category })),
      });
      onSaved?.(saved);
      onClose();
    } catch (saveError) {
      setError(saveError.message);
    } finally {
      setBusy(false);
    }
  };

  const input = (name, label, props = {}) => (
    <div className={props.col || "col-6 col-md-3"}>
      <label className="form-label" htmlFor={`offer-${name}`}>{label}{props.required && <span className="text-danger"> *</span>}</label>
      <input id={`offer-${name}`} className="form-control" value={form[name]} onChange={set(name)}
        {...Object.fromEntries(Object.entries(props).filter(([key]) => key !== "col"))} />
    </div>
  );

  return (
    <Modal title={previous ? `Revise offer (v${previous.version + 1})` : "Prepare offer"} subtitle={application.job?.title} onClose={onClose} size="xl" labelId="offer-form-title"
      footer={<>
        {overBudget && <span className="me-auto small text-warning"><i className="bi bi-exclamation-triangle me-1" aria-hidden="true" />Above budget — the HOD must approve before it can be sent.</span>}
        <button type="button" className="btn btn-outline-secondary" onClick={onClose}>Cancel</button>
        <button type="submit" form="offer-form" className="btn btn-primary" disabled={busy || mismatch || !annual}>{busy ? "Saving..." : overBudget ? "Save & request HOD approval" : "Save offer"}</button>
      </>}>
      <form id="offer-form" onSubmit={submit} className="d-grid gap-3">
        {error && <div className="alert alert-danger py-2 mb-0" role="alert">{error}</div>}
        <div className="row g-3">
          {input("designation_name", "Designation", { required: true, maxLength: 150, col: "col-12 col-md-6" })}
          {input("department_name", "Department", { maxLength: 150, col: "col-12 col-md-6" })}
          <div className="col-12 col-md-4">
            <label className="form-label" htmlFor="offer-annual_ctc">Annual CTC (₹) <span className="text-danger">*</span></label>
            <input id="offer-annual_ctc" type="number" min="1" step="1000" className="form-control" value={form.annual_ctc} required
              onChange={(event) => { set("annual_ctc")(event); }} />
            <div className="form-text">
              {budget?.max ? <>Budget {formatCtc(budget.min)} – {formatCtc(budget.max)}. </> : "No budget set. "}
              {defaults.expected_ctc ? <>Candidate expects {formatCtc(defaults.expected_ctc)}.</> : null}
            </div>
          </div>
          {input("joining_date", "Date of joining", { type: "date", required: true, col: "col-6 col-md-4" })}
          {input("expires_on", "Offer valid until", { type: "date", required: true, col: "col-6 col-md-4" })}
        </div>

        <div className="border rounded p-2 p-md-3">
          <div className="d-flex flex-wrap justify-content-between align-items-center gap-2 mb-2">
            <h3 className="h6 mb-0">Salary breakup (monthly)</h3>
            <div className="d-flex gap-2">
              <button type="button" className="btn btn-sm btn-outline-secondary" disabled={!annual} onClick={() => setComponents(suggestedComponents(annual))}>Auto-split CTC</button>
              <button type="button" className="btn btn-sm btn-outline-secondary" disabled={!annual} onClick={balance}>Balance to CTC</button>
            </div>
          </div>
          <div className="table-responsive">
            <table className="table table-sm align-middle mb-2">
              <thead><tr><th scope="col">Component</th><th scope="col">Type</th><th scope="col" className="text-end">Monthly (₹)</th><th scope="col" className="text-end">Annual (₹)</th><th scope="col"><span className="visually-hidden">Remove</span></th></tr></thead>
              <tbody>
                {components.map((item, index) => (
                  <tr key={index}>
                    <td><input aria-label="Component name" className="form-control form-control-sm" value={item.name} maxLength={80} required onChange={(event) => updateComponent(index, "name", event.target.value)} /></td>
                    <td>
                      <select aria-label="Component type" className="form-select form-select-sm" value={item.category} onChange={(event) => updateComponent(index, "category", event.target.value)}>
                        <option value="earning">Earning</option><option value="deduction">Deduction</option>
                      </select>
                    </td>
                    <td><input aria-label="Monthly amount" type="number" min="0" step="0.01" className="form-control form-control-sm text-end" value={item.monthly_amount}
                      onChange={(event) => updateComponent(index, "monthly_amount", event.target.value)} /></td>
                    <td className="text-end small">{(Number(item.monthly_amount || 0) * 12).toLocaleString("en-IN", { maximumFractionDigits: 2 })}</td>
                    <td className="text-end"><button type="button" className="btn btn-sm btn-link text-danger" aria-label="Remove component" disabled={components.length === 1}
                      onClick={() => setComponents((rows) => rows.filter((_, position) => position !== index))}><i className="bi bi-x-lg" aria-hidden="true" /></button></td>
                  </tr>
                ))}
              </tbody>
              <tfoot>
                <tr className="fw-semibold"><td colSpan={2}>Gross earnings</td><td className="text-end">{earnings.toLocaleString("en-IN", { maximumFractionDigits: 2 })}</td><td className="text-end">{(earnings * 12).toLocaleString("en-IN", { maximumFractionDigits: 2 })}</td><td /></tr>
                {deductions > 0 && <tr className="small text-muted"><td colSpan={2}>Estimated take-home</td><td className="text-end">{(earnings - deductions).toLocaleString("en-IN", { maximumFractionDigits: 2 })}</td><td /><td /></tr>}
              </tfoot>
            </table>
          </div>
          <div className="d-flex flex-wrap gap-2 align-items-center">
            <button type="button" className="btn btn-sm btn-outline-primary" onClick={() => setComponents((rows) => [...rows, { name: "", monthly_amount: 0, category: "earning" }])}>
              <i className="bi bi-plus-lg me-1" aria-hidden="true" />Add component
            </button>
            {mismatch
              ? <span className="small text-danger" role="alert">Earnings × 12 = ₹{(earnings * 12).toLocaleString("en-IN")} — must equal the annual CTC. Use "Balance to CTC".</span>
              : annual > 0 && <span className="small text-success"><i className="bi bi-check-circle me-1" aria-hidden="true" />Breakup matches the CTC.</span>}
          </div>
        </div>

        <div className="row g-3">
          {input("work_location", "Work location", { maxLength: 200 })}
          <div className="col-6 col-md-3">
            <label className="form-label" htmlFor="offer-work_mode">Work mode</label>
            <select id="offer-work_mode" className="form-select" value={form.work_mode} onChange={set("work_mode")}>
              {lookups.work_modes.map((mode) => <option key={mode} value={mode}>{mode}</option>)}
            </select>
          </div>
          <div className="col-6 col-md-3">
            <label className="form-label" htmlFor="offer-employment_type">Employment type</label>
            <select id="offer-employment_type" className="form-select" value={form.employment_type} onChange={set("employment_type")}>
              {lookups.employment_types.map((type) => <option key={type} value={type}>{type}</option>)}
            </select>
          </div>
          {input("probation_months", "Probation (months)", { type: "number", min: 0, max: 24 })}
          <div className="col-12 col-md-6">
            <label className="form-label" htmlFor="offer-manager">Reporting manager</label>
            <select id="offer-manager" className="form-select" value={form.reporting_manager_id} onChange={set("reporting_manager_id")}>
              <option value="">Select reporting manager</option>
              {lookups.panelists.map((person) => <option key={person.id} value={person.id}>{person.name}{person.designation ? ` · ${person.designation}` : ""}</option>)}
            </select>
          </div>
          {input("signatory_name", "Signed by", { maxLength: 120 })}
          {input("signatory_title", "Signatory title", { maxLength: 120 })}
          <div className="col-12">
            <label className="form-label" htmlFor="offer-terms">Additional terms</label>
            <textarea id="offer-terms" className="form-control" rows={2} maxLength={4000} value={form.additional_terms} onChange={set("additional_terms")}
              placeholder="e.g. Joining bonus of ₹50,000 payable after 6 months" />
          </div>
        </div>
      </form>
    </Modal>
  );
}
