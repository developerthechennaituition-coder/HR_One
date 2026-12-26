import { useCallback, useEffect, useState } from "react";
import { getLookups } from "../services/recruitmentApi.js";
import RecruitmentDashboard from "../components/recruitment/RecruitmentDashboard.jsx";
import JobsTab from "../components/recruitment/JobsTab.jsx";
import CandidatesTab from "../components/recruitment/CandidatesTab.jsx";
import FollowUpsTab from "../components/recruitment/FollowUpsTab.jsx";
import InterviewsTab from "../components/recruitment/InterviewsTab.jsx";
import RequisitionsPanel from "../components/recruitment/RequisitionsPanel.jsx";
import ReportsTab from "../components/recruitment/ReportsTab.jsx";
import IntegrationsStatus from "../components/recruitment/IntegrationsStatus.jsx";
import CandidateDrawer from "../components/recruitment/CandidateDrawer.jsx";
import "../components/recruitment/recruitment.css";

const RECRUITMENT_TABS = [
  { key: "dashboard", page: "recruitment-dashboard", label: "Today", icon: "speedometer2" },
  { key: "jobs", page: "recruitment-jobs", label: "Jobs & Pipeline", icon: "briefcase" },
  { key: "interviews", page: "recruitment-interviews", label: "Interviews", icon: "calendar-week" },
  { key: "candidates", page: "recruitment-candidates", label: "Candidates", icon: "people", managersOnly: true },
  { key: "follow-ups", page: "recruitment-followups", label: "Follow-ups", icon: "alarm", managersOnly: true },
  { key: "requests", page: "recruitment-requisitions", label: "Manpower Requests", icon: "person-plus" },
  { key: "reports", page: "recruitment-reports", label: "Reports", icon: "bar-chart" },
];

export default function Recruitment({ tab = "dashboard", onNavigate }) {
  const [lookups, setLookups] = useState(null);
  const [error, setError] = useState("");
  // { candidateId, applicationId?, section? } — the drawer is shared by every tab.
  const [drawer, setDrawer] = useState(null);
  const [refreshKey, setRefreshKey] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    getLookups({ signal: controller.signal })
      .then(setLookups)
      .catch((loadError) => { if (loadError?.name !== "AbortError") setError(loadError.message); });
    return () => controller.abort();
  }, []);

  const openCandidate = useCallback((candidateId, applicationId = null, section = null) => {
    setDrawer({ candidateId, applicationId, section });
  }, []);
  const changed = useCallback(() => setRefreshKey((value) => value + 1), []);

  const canManage = Boolean(lookups?.current_user?.can_manage);
  const tabs = RECRUITMENT_TABS.filter((item) => canManage || !item.managersOnly);
  const activeTab = tabs.some((item) => item.key === tab) ? tab : "dashboard";

  return (
    <section className="container-fluid py-3 px-2 px-md-4 recruitment-page">
      <header className="d-flex flex-wrap align-items-center justify-content-between gap-2 mb-3">
        <div>
          <h1 className="h3 mb-1">Recruitment</h1>
          <p className="text-muted mb-0">
            {canManage ? "Track openings, candidates, calls and follow-ups in one place." : "Review candidates for your openings and give the final selection decision."}
          </p>
        </div>
        {canManage && <IntegrationsStatus integrations={lookups?.integrations} />}
      </header>
      <nav className="nav nav-pills recruitment-tabs mb-3" aria-label="Recruitment sections">
        {tabs.map((item) => (
          <a key={item.key} href={`/recruitment/${item.key}`} className={`nav-link ${activeTab === item.key ? "active" : ""}`}
            aria-current={activeTab === item.key ? "page" : undefined}
            onClick={(event) => { event.preventDefault(); onNavigate?.(item.page); }}>
            <i className={`bi bi-${item.icon} me-1`} aria-hidden="true" />{item.label}
          </a>
        ))}
      </nav>
      {error && <div className="alert alert-danger" role="alert">{error}</div>}
      {!lookups && !error && (
        <div className="d-flex justify-content-center py-5" role="status"><span className="spinner-border" aria-hidden="true" /><span className="visually-hidden">Loading recruitment...</span></div>
      )}
      {lookups && (
        <>
          {activeTab === "dashboard" && <RecruitmentDashboard lookups={lookups} onOpenCandidate={openCandidate} refreshKey={refreshKey} onChanged={changed} onNavigate={onNavigate} />}
          {activeTab === "jobs" && <JobsTab lookups={lookups} onOpenCandidate={openCandidate} refreshKey={refreshKey} onChanged={changed} />}
          {activeTab === "interviews" && <InterviewsTab lookups={lookups} onOpenCandidate={openCandidate} refreshKey={refreshKey} />}
          {activeTab === "requests" && <RequisitionsPanel recruitmentLookups={lookups} onChanged={changed} />}
          {activeTab === "reports" && <ReportsTab />}
          {activeTab === "candidates" && <CandidatesTab lookups={lookups} onOpenCandidate={openCandidate} refreshKey={refreshKey} onChanged={changed} />}
          {activeTab === "follow-ups" && <FollowUpsTab lookups={lookups} onOpenCandidate={openCandidate} refreshKey={refreshKey} onChanged={changed} />}
        </>
      )}
      {drawer && lookups && (
        <CandidateDrawer
          key={drawer.candidateId}
          lookups={lookups}
          candidateId={drawer.candidateId}
          initialApplicationId={drawer.applicationId}
          initialSection={drawer.section}
          onClose={() => setDrawer(null)}
          onChanged={changed}
        />
      )}
    </section>
  );
}
