import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { MAP_MODULES, MAP_PAGE_TITLES, MAP_WORKFLOWS } from "../services/hrmsMapData.js";

// The HRMS Map: every module of the project, the pages inside it, and how the
// modules hand work to each other. Page availability comes from the signed-in
// user's navigation (see ProjectGuidance.getPageOptions), so each role sees
// its own map; "Show the whole HRMS" adds the other pages greyed out.

const currentPageKey = (routeToPage) => {
  const route = window.location.pathname.replace(/\/+$/, "") || "/";
  return routeToPage[route] || null;
};

export default function HrmsMap({ roleLabel, pageOptions, routeToPage, loading, onNavigate, onClose }) {
  const [search, setSearch] = useState("");
  const [showAll, setShowAll] = useState(false);
  const closeRef = useRef(null);
  const available = useMemo(() => new Map(pageOptions.map((item) => [item.page, item])), [pageOptions]);
  const here = currentPageKey(routeToPage);
  const query = search.trim().toLowerCase();

  useEffect(() => { closeRef.current?.focus(); }, []);

  const go = (page) => {
    onNavigate?.(page);
    onClose();
  };

  const modules = MAP_MODULES.map((module) => {
    const pages = module.pages
      .filter((page) => {
        // Manpower Requests has two entries (inside Recruitment, or on its own); show only one.
        if (page === "manpower-requests") return available.has(page);
        if (page === "recruitment-requisitions") return available.has(page) || (showAll && !available.has("manpower-requests"));
        return showAll || available.has(page);
      })
      .map((page) => ({ page, title: available.get(page)?.title || MAP_PAGE_TITLES[page] || page, open: available.has(page) }));
    const matches = !query || `${module.title} ${module.summary}`.toLowerCase().includes(query);
    return { ...module, pages: matches ? pages : pages.filter((item) => item.title.toLowerCase().includes(query)) };
  }).filter((module) => module.pages.length);

  const flows = MAP_WORKFLOWS.filter((flow) =>
    flow.steps.some((step) => (step.pages || []).some((page) => available.has(page))) &&
    (!query || `${flow.title} ${flow.steps.map((step) => `${step.label} ${step.detail}`).join(" ")}`.toLowerCase().includes(query)),
  );
  const openCount = pageOptions.length;

  return createPortal(
    <div className="hrms-map-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose(); }}>
      <section className="hrms-map" role="dialog" aria-modal="true" aria-label="HRMS Map">
        <header className="hrms-map-head">
          <div className="min-w-0">
            <h2 className="h5 mb-0"><i className="bi bi-map me-2" aria-hidden="true" />HRMS Map</h2>
            <small className="text-muted">Every module, its pages and how work flows between them{roleLabel ? ` · ${roleLabel}` : ""}</small>
          </div>
          <button type="button" ref={closeRef} className="btn btn-sm btn-outline-secondary" onClick={onClose}>Close</button>
        </header>
        <div className="hrms-map-toolbar">
          <input className="form-control form-control-sm" value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Search a module, page or workflow…" aria-label="Search the HRMS Map" />
          <div className="form-check form-switch mb-0 text-nowrap">
            <input className="form-check-input" type="checkbox" id="hrms-map-show-all" checked={showAll} onChange={(event) => setShowAll(event.target.checked)} />
            <label className="form-check-label small" htmlFor="hrms-map-show-all">Show the whole HRMS</label>
          </div>
        </div>
        <div className="hrms-map-body">
          <div className="hrms-map-legend small text-muted">
            <span><span className="hrms-map-dot is-open" aria-hidden="true" />Open the page ({openCount} available to you)</span>
            {showAll && <span><span className="hrms-map-dot" aria-hidden="true" />Not in your navigation</span>}
            {here && <span><span className="hrms-map-dot is-here" aria-hidden="true" />You are here</span>}
          </div>
          {loading && !pageOptions.length && <p className="text-muted small">Reading your navigation…</p>}

          <h3 className="hrms-map-heading">Modules</h3>
          <div className="hrms-map-grid">
            {modules.map((module) => (
              <article key={module.key} className="hrms-map-module" style={{ "--map-tone": module.tone }}>
                <div className="hrms-map-module-head">
                  <span className="hrms-map-module-icon"><i className={`bi bi-${module.icon}`} aria-hidden="true" /></span>
                  <div className="min-w-0">
                    <h4>{module.title}</h4>
                    <p>{module.summary}</p>
                  </div>
                </div>
                <ul className="hrms-map-pages">
                  {module.pages.map((item) => (
                    <li key={item.page}>
                      {item.open ? (
                        <button type="button" className={`hrms-map-page is-open${item.page === here ? " is-here" : ""}`} onClick={() => go(item.page)} aria-current={item.page === here ? "page" : undefined}>
                          <span>{item.title}</span><i className="bi bi-arrow-right-short" aria-hidden="true" />
                        </button>
                      ) : (
                        <span className="hrms-map-page" title="Not in your navigation">{item.title}</span>
                      )}
                    </li>
                  ))}
                </ul>
              </article>
            ))}
          </div>
          {!modules.length && !loading && pageOptions.length > 0 && <p className="text-muted small">No modules match your search.</p>}

          {flows.length > 0 && <>
            <h3 className="hrms-map-heading">How the modules connect</h3>
            <div className="hrms-map-flows">
              {flows.map((flow) => (
                <section key={flow.title} className="hrms-map-flow" aria-label={flow.title}>
                  <h4><i className={`bi bi-${flow.icon} me-1`} aria-hidden="true" />{flow.title}</h4>
                  <ol className="hrms-map-steps">
                    {flow.steps.map((step, index) => {
                      const target = (step.pages || []).find((page) => available.has(page));
                      const content = <><span className="hrms-map-step-no">{index + 1}</span><span className="hrms-map-step-text"><strong>{step.label}</strong><small>{step.detail}</small></span></>;
                      return (
                        <li key={step.label}>
                          {target
                            ? <button type="button" className="hrms-map-step is-open" onClick={() => go(target)} title={`Open ${available.get(target).title}`}>{content}</button>
                            : <span className="hrms-map-step">{content}</span>}
                        </li>
                      );
                    })}
                  </ol>
                </section>
              ))}
            </div>
          </>}
          <p className="small text-muted mt-3 mb-0">The map follows your current role and navigation. Approval steps appear in your queues only when a request reaches your stage; the server checks every action.</p>
        </div>
      </section>
    </div>,
    document.body,
  );
}
