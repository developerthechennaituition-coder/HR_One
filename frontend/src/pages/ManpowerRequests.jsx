import RequisitionsPanel from "../components/recruitment/RequisitionsPanel.jsx";
import "../components/recruitment/recruitment.css";

// Managers outside HR/HOD raise and track manpower requests here.
export default function ManpowerRequests() {
  return (
    <section className="container-fluid py-3 px-2 px-md-4 recruitment-page">
      <header className="mb-3">
        <h1 className="h3 mb-1">Manpower Requests</h1>
        <p className="text-muted mb-0">Ask for new or replacement headcount. Requests go to your HOD, then HR.</p>
      </header>
      <RequisitionsPanel />
    </section>
  );
}
