import { HRONE_API_BASE } from "../config/api.js";
import { useEffect, useState } from "react";
import { authenticatedFetch as fetch } from "../services/authenticatedFetch";

// Company is the parent master referenced by organization and holiday features.
const API_URL = HRONE_API_BASE + "/api/companies";

// Printed at the top and bottom of formal PDFs (PIP, offer letter).
const emptyLetterhead = {
  brand_name: "",
  tagline: "",
  established: "",
  accreditation: "",
  regions: "",
  phones: "",
  email: "",
  website: "",
};

const letterheadFields = [
  ["brand_name", "Brand name", "THE CHENNAI TUITION", 80],
  ["tagline", "Tagline", "A MENTOR FOR STUDENT", 80],
  ["established", "Established", "EST.1987", 30],
  ["regions", "Regions", "India • UAE • UK • USA", 120],
  ["phones", "Phone numbers", "+91 9042171782 | +971 58 6971729", 120],
  ["email", "Email", "info@example.com", 120],
  ["website", "Website", "www.example.com", 120],
];

const emptyCompany = {
  company: "",
  legalEntity: "",
  branch: "",
  location: "",
  branch_code: "",
  employee_ids: [],
  letterhead: emptyLetterhead,
};

const companyFields = [
  ["company", "Company"],
  ["legalEntity", "Legal Entity"],
  ["branch", "Branch"],
  ["location", "Location"],
  ["branch_code", "Branch Code"],
];

function CompanySetup({ currentUser }) {
  const [companies, setCompanies] = useState([]);
  const [employees, setEmployees] = useState([]);
  const [employeeDropdownOpen, setEmployeeDropdownOpen] = useState(false);
  const [employeeSearchTerm, setEmployeeSearchTerm] = useState("");
  const [employeeDepartmentFilter, setEmployeeDepartmentFilter] = useState("all");
  const [employeeSelectionFilter, setEmployeeSelectionFilter] = useState("all");
  const [originalFormValues, setOriginalFormValues] = useState(emptyCompany);
  const [searchTerm, setSearchTerm] = useState("");
  const [formValues, setFormValues] = useState(emptyCompany);
  const [isFormOpen, setIsFormOpen] = useState(false);
  const [editingId, setEditingId] = useState(null);
  const [isLoading, setIsLoading] = useState(true);
  const [isSaving, setIsSaving] = useState(false);
  const [feedback, setFeedback] = useState({ type: "", message: "" });
  const canManage = ["hr admin", "administrator"].includes(
    String(currentUser?.role || "").trim().toLowerCase(),
  );

  const setError = (message) => setFeedback({ type: "danger", message });

  const readError = async (response) => {
    try {
      const error = await response.json();
      return error.detail || "The request could not be completed.";
    } catch {
      return "The request could not be completed.";
    }
  };

  const toFormCompany = (company) => ({
    company: company.company,
    legalEntity: company.legal_entity,
    branch: company.branch,
    location: company.location,
    branch_code: company.branch_code || "",
    employee_ids: company.employee_ids || [],
    letterhead: { ...emptyLetterhead, ...(company.letterhead || {}) },
  });

  // Refresh employee records whenever the assignment form is opened. Employee
  // profiles are edited in User Management, so a page-level snapshot can become
  // stale while Company Setup remains mounted.
  const refreshEmployees = async () => {
    const [employeeResponse, usersResponse, resolvedResponse] = await Promise.all([
      fetch(HRONE_API_BASE + "/api/employees"),
      fetch(HRONE_API_BASE + "/api/users"),
      fetch(HRONE_API_BASE + "/api/attendance/department-employees"),
    ]);
    const employeeData = employeeResponse.ok ? await employeeResponse.json() : [];
    const userData = usersResponse.ok ? await usersResponse.json() : [];
    const resolvedDepartments = resolvedResponse.ok ? await resolvedResponse.json() : [];
    const departmentByUserId = new Map((Array.isArray(resolvedDepartments) ? resolvedDepartments : []).map((row) => [String(row.user_id || row.id), row.department_name || row.department || ""]));
    const employeeRecords = [
      ...(Array.isArray(employeeData) ? employeeData : []),
      ...(Array.isArray(userData)
        ? userData.filter((user) =>
            user?.is_active !== false &&
            (user?.employee_id || String(user?.role || "").trim().toLowerCase() === "employee")
          ).map((user) => ({
            ...user,
            employee_name: user.employee_name || user.name,
            email: user.email || user.work_email,
          }))
        : []),
    ];
    const uniqueEmployees = new Map();
    employeeRecords.forEach((employee) => {
      if (employee?.is_active === false) return;
      const id = String(employee.id || employee._id || "").trim();
      if (!id) return;
      const existing = uniqueEmployees.get(id);
      uniqueEmployees.set(id, {
        ...existing,
        ...employee,
        id,
        employee_name: employee.employee_name || employee.name || existing?.employee_name || "Unnamed employee",
        department_name: employee.department_name || existing?.department_name || departmentByUserId.get(id) || "",
        department: employee.department || existing?.department || departmentByUserId.get(id) || "",
      });
    });
    setEmployees([...uniqueEmployees.values()]);
  };

  // Fetch active companies when this feature is opened.
  useEffect(() => {
    const loadCompanies = async () => {
      try {
        const [response] = await Promise.all([fetch(API_URL), refreshEmployees()]);
        if (!response.ok) {
          throw new Error(await readError(response));
        }
        const data = await response.json();
        setCompanies(
          (Array.isArray(data) ? data : []).map((company) => ({
            ...company,
            ...toFormCompany(company),
            employee_ids: Array.isArray(company.employee_ids) ? company.employee_ids.map(String) : [],
          })),
        );
      } catch (error) {
        setError(error.message || "Unable to load companies.");
      } finally {
        setIsLoading(false);
      }
    };

    loadCompanies();
  }, []);

  useEffect(() => {
    if (!feedback.message) {
      return undefined;
    }

    const feedbackTimer = window.setTimeout(() => {
      setFeedback({ type: "", message: "" });
    }, 3000);

    return () => window.clearTimeout(feedbackTimer);
  }, [feedback.message]);

  const filteredCompanies = companies.filter((company) =>
    String(company.company || "").toLowerCase().includes(searchTerm.toLowerCase()),
  );

  // Employees assigned to any other active branch are unavailable here.
  // Employees already assigned to the branch currently being edited remain selectable.
  const assignedToOtherBranches = new Set(
    companies
      .filter((company) => company.id !== editingId && company.is_active !== false)
      .flatMap((company) => (company.employee_ids || []).map(String)),
  );
  const selectedEmployeeIds = (formValues.employee_ids || []).map(String);
  const availableEmployees = employees.filter((employee) => {
    const employeeId = String(employee.id || employee._id || "").trim();
    return employeeId && (
      selectedEmployeeIds.includes(employeeId) ||
      !assignedToOtherBranches.has(employeeId)
    );
  });
  const employeeDepartments = [...new Set(availableEmployees.map((employee) =>
    String(employee.department_name || employee.department || "Unassigned").trim() || "Unassigned"
  ))].sort((a, b) => a.localeCompare(b));
  const visibleEmployees = availableEmployees.filter((employee) => {
    const term = employeeSearchTerm.trim().toLowerCase();
    const name = employee.employee_name || employee.name || employee.employee_id || "Unnamed employee";
    const matchesSearch = !term || `${name} ${employee.employee_id || ""}`.toLowerCase().includes(term);
    const department = String(employee.department_name || employee.department || "Unassigned").trim() || "Unassigned";
    const matchesDepartment = employeeDepartmentFilter === "all" || department === employeeDepartmentFilter;
    const selected = selectedEmployeeIds.includes(String(employee.id || employee._id || ""));
    const matchesSelection = employeeSelectionFilter === "all" || (employeeSelectionFilter === "selected" ? selected : !selected);
    return matchesSearch && matchesDepartment && matchesSelection;
  });
  const companyFormDirty = JSON.stringify({ ...formValues, employee_ids: [...(formValues.employee_ids || [])].map(String).sort() }) !== JSON.stringify({ ...originalFormValues, employee_ids: [...(originalFormValues.employee_ids || [])].map(String).sort() });

  // Add and edit share one form; editingId selects POST versus PUT on submit.
  const openAddForm = () => {
    setEditingId(null);
    setFormValues(emptyCompany);
    setOriginalFormValues(emptyCompany);
    setEmployeeDepartmentFilter("all");
    setEmployeeSelectionFilter("all");
    setEmployeeSearchTerm("");
    setEmployeeDropdownOpen(false);
    setFeedback({ type: "", message: "" });
    setIsFormOpen(true);
    refreshEmployees().catch((error) => setError(error.message || "Unable to refresh employees."));
  };

  const openEditForm = (company) => {
    setEditingId(company.id);
    setFormValues(toFormCompany(company));
    setOriginalFormValues(toFormCompany(company));
    setEmployeeDepartmentFilter("all");
    setEmployeeSelectionFilter("all");
    setEmployeeSearchTerm("");
    setEmployeeDropdownOpen(false);
    setFeedback({ type: "", message: "" });
    setIsFormOpen(true);
    refreshEmployees().catch((error) => setError(error.message || "Unable to refresh employees."));
  };

  const closeForm = () => {
    setEditingId(null);
    setFormValues(emptyCompany);
    setOriginalFormValues(emptyCompany);
    setEmployeeDepartmentFilter("all");
    setEmployeeSelectionFilter("all");
    setEmployeeSearchTerm("");
    setEmployeeDropdownOpen(false);
    setFeedback({ type: "", message: "" });
    setIsFormOpen(false);
  };

  const handleChange = (event) => {
    const { name, value } = event.target;
    setFormValues((currentValues) => ({ ...currentValues, [name]: value }));
    setFeedback({ type: "", message: "" });
  };

  const handleLetterheadChange = (event) => {
    const { name, value } = event.target;
    setFormValues((currentValues) => ({ ...currentValues, letterhead: { ...currentValues.letterhead, [name]: value } }));
    setFeedback({ type: "", message: "" });
  };

  const handleSubmit = async (event) => {
    event.preventDefault();

    const hasEmptyField = ["company", "legalEntity", "branch", "location"].some(
      (name) => !String(formValues[name] || "").trim(),
    );
    if (hasEmptyField) {
      setFeedback({
        type: "danger",
        message: "Please enter all company details.",
      });
      return;
    }

    setIsSaving(true);
    const payload = {
      company: formValues.company.trim(),
      legal_entity: formValues.legalEntity.trim(),
      branch: formValues.branch.trim(),
      location: formValues.location.trim(),
      branch_code: formValues.branch_code.trim(),
      employee_ids: formValues.employee_ids || [],
      letterhead: Object.fromEntries(
        Object.keys(emptyLetterhead).map((key) => [key, String(formValues.letterhead?.[key] || "").trim()]),
      ),
    };

    try {
      const response = await fetch(
        editingId ? `${API_URL}/${editingId}` : API_URL,
        {
          method: editingId ? "PUT" : "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
      );
      if (!response.ok) {
        throw new Error(await readError(response));
      }

      const savedCompany = await response.json();
      const companyForState = {
        ...savedCompany,
        ...toFormCompany(savedCompany),
      };
      setCompanies((currentCompanies) =>
        editingId
          ? currentCompanies.map((company) =>
              company.id === editingId ? companyForState : company,
            )
          : [...currentCompanies, companyForState],
      );
      setFeedback({
        type: "success",
        message: `${payload.company} company entity ${editingId ? "updated" : "saved"} successfully.`,
      });
      setEditingId(null);
      setFormValues(emptyCompany);
      setIsFormOpen(false);
    } catch (error) {
      setError(error.message || "Unable to save company.");
    } finally {
      setIsSaving(false);
    }
  };

  const handleDeactivate = async (companyToDeactivate) => {
    const shouldDeactivate = window.confirm(
      `Are you sure you want to deactivate ${companyToDeactivate.company}? It will be hidden from active companies, not permanently deleted.`,
    );

    if (!shouldDeactivate) {
      return;
    }

    try {
      const response = await fetch(`${API_URL}/${companyToDeactivate.id}`, {
        method: "DELETE",
      });
      if (!response.ok) {
        throw new Error(await readError(response));
      }

      setCompanies((currentCompanies) =>
        currentCompanies.filter(
          (company) => company.id !== companyToDeactivate.id,
        ),
      );
      setEditingId(null);
      setFormValues(emptyCompany);
      setIsFormOpen(false);
      setFeedback({
        type: "success",
        message: `${companyToDeactivate.company} company entity deactivated successfully.`,
      });
    } catch (error) {
      setError(error.message || "Unable to deactivate company.");
    }
  };

  return (
    <section className="company-setup-page">
      <div className="company-setup-toolbar d-flex flex-wrap justify-content-between align-items-center gap-3 mb-4">
        <h2 className="mb-0">Company / Legal Entity Setup</h2>
        {canManage && <button
          type="button"
          className="btn btn-primary company-add-button"
          onClick={openAddForm}
        >
          + Add Branch / Legal Entity
        </button>}
      </div>

      {feedback.message && (
        <div
          className={`alert alert-${feedback.type}`}
          role="alert"
          aria-live="polite"
        >
          {feedback.message}
        </div>
      )}

      {isFormOpen && (
        <div className="modal d-block company-setup-modal" tabIndex="-1" role="dialog"
          aria-modal="true" aria-labelledby="company-setup-modal-title"
          style={{ backgroundColor: "rgba(0, 0, 0, 0.5)", zIndex: 1060 }}>
          <div className="modal-dialog modal-lg modal-dialog-centered modal-dialog-scrollable">
            <div className="modal-content">
              <div className="modal-header">
                <h5 className="modal-title" id="company-setup-modal-title">
                  {editingId === null ? "Add Branch / Legal Entity" : "Edit Branch / Legal Entity"}
                </h5>
                <button type="button" className="btn-close" onClick={closeForm} aria-label="Close" disabled={isSaving} />
              </div>
              <form onSubmit={handleSubmit}>
                <div className="modal-body">
              <div className="row g-3">
                {companyFields.map(([name, label]) => (
                  <div className="col-md-6" key={name}>
                    <label htmlFor={name} className="form-label">
                      {label}
                    </label>
                    <input
                      id={name}
                      name={name}
                      type="text"
                      className="form-control"
                      value={formValues[name]}
                      onChange={handleChange}
                    />
                  </div>
                ))}
              </div>
              <div className="mt-3">
                <label className="form-label" id="branch-employees-label">Employees assigned to this branch</label>
                <div className="position-relative" style={{ maxWidth: "100%" }}>
                  <button
                    id="branch-employees"
                    type="button"
                    className="form-select text-start d-flex align-items-center justify-content-between"
                    aria-labelledby="branch-employees-label"
                    aria-haspopup="listbox"
                    aria-expanded={employeeDropdownOpen}
                    onClick={() => setEmployeeDropdownOpen((open) => !open)}
                    style={{ minHeight: 44, backgroundImage: "none" }}
                  >
                    <span className="text-truncate">
                      {(formValues.employee_ids || []).length === 0
                        ? "Select one or more employees"
                        : `${formValues.employee_ids.length} employee${formValues.employee_ids.length === 1 ? "" : "s"} selected`}
                    </span>
                    <i className={`bi ${employeeDropdownOpen ? "bi-chevron-up" : "bi-chevron-down"} ms-2`} aria-hidden="true" />
                  </button>
                  {employeeDropdownOpen && (
                    <div className="dropdown-menu show w-100 p-2 shadow" style={{ maxHeight: 320, overflowY: "auto", zIndex: 1050 }}>
                      <div className="p-1 mb-2">
                        <input
                          type="search"
                          className="form-control form-control-sm"
                          value={employeeSearchTerm}
                          onChange={(event) => setEmployeeSearchTerm(event.target.value)}
                          placeholder="Search by employee name or ID..."
                          aria-label="Search employees"
                          autoFocus
                        />
                      </div>
                      <div className="row g-2 px-1 mb-2">
                        <div className="col-sm-6">
                          <select className="form-select form-select-sm" aria-label="Filter employees by department" value={employeeDepartmentFilter} onChange={(event) => setEmployeeDepartmentFilter(event.target.value)}>
                            <option value="all">All departments</option>
                            {employeeDepartments.map((department) => <option key={department} value={department}>{department}</option>)}
                          </select>
                        </div>
                        <div className="col-sm-6">
                          <select className="form-select form-select-sm" aria-label="Filter selected employees" value={employeeSelectionFilter} onChange={(event) => setEmployeeSelectionFilter(event.target.value)}>
                            <option value="all">Selected and unselected</option>
                            <option value="selected">Selected employees</option>
                            <option value="unselected">Unselected employees</option>
                          </select>
                        </div>
                      </div>
                      <div className="d-flex justify-content-between align-items-center px-2 pb-2 border-bottom mb-1">
                        <small className="text-muted">{visibleEmployees.length} matching employees</small>
                        <div className="d-flex gap-2">
                          <button type="button" className="btn btn-link btn-sm p-0 text-decoration-none" onClick={() => setFormValues((current) => ({ ...current, employee_ids: [...new Set([...(current.employee_ids || []).map(String), ...visibleEmployees.map((employee) => String(employee.id || employee._id))])] }))}>Select all</button>
                          <button type="button" className="btn btn-link btn-sm p-0 text-decoration-none" onClick={() => { const visibleIds = new Set(visibleEmployees.map((employee) => String(employee.id || employee._id))); setFormValues((current) => ({ ...current, employee_ids: (current.employee_ids || []).filter((id) => !visibleIds.has(String(id))) })); }}>Unselect all</button>
                        </div>
                      </div>
                      {(formValues.employee_ids || []).length > 0 && (
                        <div className="d-flex justify-content-between align-items-center px-2 pb-2 mb-1 border-bottom">
                          <small className="text-muted">{formValues.employee_ids.length} selected</small>
                          <button
                            type="button"
                            className="btn btn-link btn-sm p-0 text-decoration-none"
                            onClick={() => setFormValues((current) => ({ ...current, employee_ids: [] }))}
                          >Clear all</button>
                        </div>
                      )}
                      {visibleEmployees
                        .map((employee) => {
                          const employeeId = String(employee.id || employee._id || "").trim();
                          const selected = (formValues.employee_ids || []).map(String).includes(employeeId);
                          const employeeName = employee.employee_name || employee.name || "Unnamed employee";
                          return (
                            <label key={employeeId} className="dropdown-item rounded d-flex align-items-start gap-2 py-2" style={{ whiteSpace: "normal", cursor: "pointer" }}>
                              <input
                                className="form-check-input mt-1 flex-shrink-0"
                                type="checkbox"
                                checked={selected}
                                onChange={() => setFormValues((current) => {
                                  const selectedIds = current.employee_ids || [];
                                  return {
                                    ...current,
                                    employee_ids: selected
                                      ? selectedIds.filter((id) => id !== employeeId)
                                      : [...selectedIds, employeeId],
                                  };
                                })}
                              />
                              <span className="d-flex flex-column">
                                <span>{employeeName}</span>
                                <small className="text-muted">{employee.employee_id || "No employee ID"}</small>
                              </span>
                            </label>
                          );
                        })}
                      {visibleEmployees.length === 0 && (
                        <div className="text-muted small text-center py-3">
                           {employees.length === 0
                             ? "No active employees were returned by Employee Master. Check that employee accounts are active and reload this page."
                             : "No available employees match your search. Employees assigned to another branch are excluded."}
                         </div>
                      )}
                    </div>
                  )}
                </div>
                {(formValues.employee_ids || []).length > 0 && (
                  <div className="d-flex flex-wrap gap-2 mt-2">
                    {formValues.employee_ids.map((employeeId) => {
                      const employee = employees.find((item) => String(item.id || item._id || "") === String(employeeId));
                      const name = employee?.employee_name || employee?.name || employee?.employee_id || `Employee (${String(employeeId).slice(-6)})`;
                      return (
                        <span key={employeeId} className="badge rounded-pill text-bg-light border d-inline-flex align-items-center gap-2 py-2 px-3">
                          {name}
                          <button type="button" className="btn-close" style={{ fontSize: "0.55rem" }} aria-label={`Remove ${name}`} onClick={() => setFormValues((current) => ({ ...current, employee_ids: (current.employee_ids || []).filter((id) => id !== employeeId) }))} />
                        </span>
                      );
                    })}
                  </div>
                )}
                <div className="form-text">Open the dropdown and check one or more employees. You can select multiple employees without holding Ctrl.</div>
              </div>
              <fieldset className="mt-4 border-top pt-3">
                <legend className="fs-6 fw-semibold mb-1">PDF letterhead</legend>
                <div className="form-text mt-0 mb-2">
                  Printed on the header and footer of Performance Improvement Plan and offer letter PDFs. Leave a field empty to omit it; the brand name falls back to the legal entity.
                </div>
                <div className="row g-3">
                  {letterheadFields.map(([name, label, placeholder, maxLength]) => (
                    <div className="col-md-6" key={name}>
                      <label htmlFor={`letterhead-${name}`} className="form-label">{label}</label>
                      <input
                        id={`letterhead-${name}`}
                        name={name}
                        type={name === "email" ? "email" : "text"}
                        className="form-control"
                        value={formValues.letterhead?.[name] || ""}
                        onChange={handleLetterheadChange}
                        placeholder={placeholder}
                        maxLength={maxLength}
                      />
                    </div>
                  ))}
                  <div className="col-12">
                    <label htmlFor="letterhead-accreditation" className="form-label">Accreditation line</label>
                    <textarea
                      id="letterhead-accreditation"
                      name="accreditation"
                      className="form-control"
                      rows={2}
                      maxLength={600}
                      value={formValues.letterhead?.accreditation || ""}
                      onChange={handleLetterheadChange}
                      placeholder="(Approved by ... License No: ... | IEC Number: ... | An ISO 9001 2008 certified institution)"
                    />
                  </div>
                </div>
              </fieldset>

                </div>
                <div className="modal-footer company-form-actions">
                  <button type="button" className="btn btn-outline-secondary" onClick={closeForm} disabled={isSaving}>Cancel</button>
                  <button type="submit" className="btn btn-primary" disabled={isSaving || !companyFormDirty}>{isSaving ? "Saving..." : "Save"}</button>
                </div>
              </form>
            </div>
          </div>
        </div>
      )}

      <div className="card border-0 shadow-sm">
        <div className="card-body">
          <div className="mb-4">
            <label htmlFor="company-search" className="visually-hidden">
              Search company
            </label>
            <input
              id="company-search"
              type="search"
              className="form-control"
              placeholder="Search company..."
              value={searchTerm}
              onChange={(event) => setSearchTerm(event.target.value)}
            />
          </div>

          <div className="company-table-wrapper table-responsive">
            <table className="company-table table table-hover align-middle mb-0">
              <thead>
                <tr>
                  <th scope="col">Company</th>
                  <th scope="col">Legal Entity</th>
                  <th scope="col">Branch</th>
                  <th scope="col">Location</th>
                  <th scope="col">Branch Code</th>
                  <th scope="col">Employees</th>
                  <th scope="col">Action</th>
                </tr>
              </thead>
              <tbody>
                {isLoading ? (
                  <tr>
                    <td colSpan="7" className="text-center text-muted py-4">
                      Loading companies...
                    </td>
                  </tr>
                ) : filteredCompanies.length === 0 ? (
                  <tr>
                    <td colSpan="7" className="text-center text-muted py-4">
                      No companies available
                    </td>
                  </tr>
                ) : (
                  filteredCompanies.map((company) => {
                    return (
                      <tr key={company.id}>
                        <td>{company.company}</td>
                        <td>{company.legalEntity}</td>
                        <td>{company.branch}</td>
                        <td>{company.location}</td>
                        <td>{company.branch_code || "—"}</td>
                        <td>{(company.employee_ids || []).length}</td>
                        <td className="text-nowrap">
                          {canManage && <button
                            type="button"
                            className="btn btn-sm btn-primary rounded-pill px-3 me-2"
                            onClick={() => openEditForm(company)}
                          >
                            Edit
                          </button>}
                          {canManage && <button
                            type="button"
                            className="btn btn-sm btn-outline-danger rounded-pill px-3"
                            onClick={() => handleDeactivate(company)}
                          >
                            Deactivate
                          </button>}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </section>
  );
}

export default CompanySetup;
