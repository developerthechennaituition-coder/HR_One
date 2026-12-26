# Recruitment (ATS): handoff notes

Status as of 2026-12-23: **Phases 1–4 are built and tested but not committed. Two code-review rounds found 18 bugs; all are fixed, each with a regression test. **Phase 5 is built**: the owner chose **AI resume parsing** and **calendar sync** only (no WhatsApp API or IVR). Both are switched off until keys are added in `backend/.env`. 73 recruitment tests pass. Nothing is committed.**

## How to continue in a new session

Open this project folder and give Claude this message:

> Read RECRUITMENT_HANDOFF.md in the project root. Then continue the Recruitment work: [test in a browser / commit / start Phase 5].

## What the module does

HR runs hiring end to end inside the HRMS:

1. A manpower request (optional) leads to a job opening.
2. Candidates come from manual entry, Excel import, employee referrals or the public careers page.
3. HR makes calls and schedules follow-ups.
4. Interview rounds are run by an internal panel (managers, HOD).
5. The HOD gives the final selection.
6. HR sends an offer letter; the candidate accepts in a portal and uploads joining documents.
7. HR clicks "Convert to Employee", which creates the HRMS user.

### Rules agreed with the product owner (keep unless the owner changes them)

| Rule | Detail |
|---|---|
| Final selection | **Only the job's assigned HOD** (role stored as `HR Manager`) can move a candidate to *Selected*. HR Admin cannot. |
| Manpower requests | **Optional.** HR can open jobs without one. |
| Request approval | Raised by a manager (an employee with direct reports): HOD, then HR Admin. Raised by an HOD: HR Admin only. Raised by HR: approved at once. |
| Over-budget offers | An offer above the job's `budget_max` needs the job HOD's approval before it can be sent. |
| Stages | Applied → Screening → Shortlisted → Interview → HR Round → Selected → Offer Released → Offer Accepted → Joined. The last three are reached **only** through the real workflow (offer sent, candidate accepts, conversion), never by dragging a card. |
| Reasons | Reject, hold and withdraw all need a reason. |
| Interviews | Rounds run in order: round N needs a *pass* in round N−1. Passing the last round moves the candidate to HR Round and notifies the HOD. *Fail* rejects the candidate automatically. |
| Blind feedback | A panelist who hasn't submitted a scorecard can't see anyone else's (this applies to HR and HOD when they're on the panel). Non-HR panelists never see salary. |
| Sensitive data | Bank account, PAN and document files are visible to HR Admin only. The HOD sees progress, not contents. |
| Referrers | See coarse progress only (Under review / Interviewing / Final stage / Hired / Closed), never feedback. |

## Where the code is

**Backend:** `backend/app/recruitment/` (one package; `__init__.py` combines the routers)

| File | Phase | Purpose |
|---|---|---|
| `common.py` | 1 | Collections, roles, constants, auth dependencies, indexes (`ensure_recruitment_indexes`) |
| `jobs.py` | 1–2 | Jobs, interview rounds per job, `/lookups` |
| `candidates.py` | 1 | Candidates, duplicate check (mobile/email), resume upload |
| `applications.py` | 1 | Pipeline, stage/status rules (`plan_move`), notes |
| `activity.py` | 1 | Call log, follow-ups, Today dashboard, follow-up reminder sweep |
| `interviews.py` | 2 | Scheduling, conflict check (leave/holiday/double-booking), feedback, results, reminder sweep |
| `mailer.py` | 2 | SMTP email with .ics invites and attachments (uses the existing `SMTP_*` env) |
| `offers.py` | 3 | Offers, HOD budget approval, send/withdraw, **public candidate-portal router** (`public_router`) |
| `offer_pdf.py` | 3 | Offer letter PDF (reportlab, payslip branding) |
| `preboarding.py` | 3 | Joining details and documents (portal + HR review) |
| `conversion.py` | 3 | Convert to Employee: 6 resumable steps that call `create_user`, `save_employee_details` and `upsert_salary_profile` |
| `requisitions.py` | 4 | Manpower requests |
| `intake.py` | 4 | Shared intake for referrals, the careers page and import |
| `referrals.py` | 4 | Employee referrals and the **public careers page** |
| `importer.py` | 4 | Excel/CSV import (preview, then commit) |
| `reports.py` | 4 | Reports and the Excel export |

**Wiring in `backend/app/main.py`:**
- It includes `recruitment_router` and `recruitment_public_router`.
- `ensure_recruitment_indexes()` runs at startup.
- The scheduler loop calls `process_due_followup_reminders`, `process_interview_reminders` and `process_offer_expiry`.

**Frontend:**

| Where | What |
|---|---|
| `frontend/src/pages/Recruitment.jsx` | Shell with tabs: Today, Jobs & Pipeline, Interviews, Candidates, Follow-ups, Manpower Requests, Reports |
| `frontend/src/components/recruitment/` | All recruitment screens and parts (`CandidateDrawer`, `JobPipeline`, `InterviewParts`, `JoiningSection`, `OfferFormModal`, `ReportsTab`, …). `format.js` holds helpers; `shared.jsx` holds components. |
| `frontend/src/pages/MyInterviews.jsx` | `/my-interviews`, for any employee on a panel |
| `frontend/src/pages/Referrals.jsx` | `/refer`, for all employees |
| `frontend/src/pages/ManpowerRequests.jsx` | `/manpower-requests`, for managers outside HR/HOD |
| `frontend/src/pages/CandidatePortal.jsx` | **Public** `/candidate-portal?token=…` |
| `frontend/src/pages/Careers.jsx` | **Public** `/careers` |
| `frontend/src/services/recruitmentApi.js`, `candidatePortalApi.js`, `careersApi.js` | API clients |
| Edited: `App.jsx` (public routes), `MainLayout.jsx`, `Sidebar.jsx`, `Header.jsx` | Routes, menu items, page titles |

**Tests:** `backend/tests/test_recruitment_phase1.py` … `phase4.py` (48 tests).

### Overlap with the Employee Documents work

A separate piece of work (see `EMPLOYEE_DOCUMENTS_HANDOFF.md`) has changed two recruitment files. **Keep those changes:**
- `conversion.py` calls `app.employee_documents.import_preboarding_documents` during conversion.
- `preboarding.py` uses `app.uploads.validate_document_upload`.

## Bugs found by code review (all fixed on 2026-12-23)

Each fix has a regression test named `test_fixN_...`: fixes 1–5 in `test_recruitment_phase3.py`, fixes 6–10 in `test_recruitment_phase4.py`.

1. **Retry after a failed conversion:** the first step now stores `conversion.work_email` and `conversion.role`. `ConversionPanel` pre-fills the locked fields from `data.conversion` after a reload.
2. **Wrong employee ID on retry:** once the login exists, `convert_to_employee` uses the stored `conversion.employee_id` for salary and finalize, and ignores the payload's.
3. **HOD-selection bypass:** moving back below *Selected* calls `offers.withdraw_live_offers`. This is the same helper the reject/withdraw path now uses. The portal link dies and a candidate who had received the offer is emailed.
4. **Administrator half-conversions:** conversion now requires the exact `hr admin` role, checked before any step runs. Administrators see the panel with a blocker message.
5. **Pre-boarding stuck:** "verified" no longer needs the candidate's Submit; HR verifying everything (with the details complete) is enough. "Reopen for changes" sets a `reopened` flag, which is cleared when the candidate submits or HR reviews a document.
6. **Referral erased on edit:** `update_candidate` keeps `referrer_user_id` unless the request explicitly sets it.
7. **Cancellations kept in Outlook:** `mailer.send_email` takes the MIME `method` from the ICS body (`ics_method`).
8. **Rate-limit bypass:** `_client_ip` uses the real peer address. `X-Forwarded-For` is trusted only from proxies listed in the new **`TRUSTED_PROXY_IPS`** env var (comma-separated).
9. **Anonymous changes to real profiles:** a careers application matching an existing candidate no longer touches that profile. It goes into a **review queue** (`recruitment_submissions`).
10. **Referral form revealing candidates:** a referral of a known person gets the same response as a new one and goes into the same queue. The referrer sees "Under review", then "Closed" if HR dismisses it, or the real progress if HR adds the person.

**The review queue:** the Candidates tab shows a banner, "N applications … need your review". Each entry shows what was submitted, the matched profile and the attached resume. HR picks "Same person — add to job" or "Dismiss". The API is `GET /submissions?status=pending|added|dismissed`, `POST /submissions/{id}/add`, `POST /submissions/{id}/dismiss` and `GET /submissions/{id}/resume`.

### Second review round (all fixed on 2026-12-23)

The regression tests are named `test_r2_fixN_...` and live in the phase 2, 3 and 4 test files.

1. **Reopened pre-boarding skipped HR review.** Reopen now snapshots the details (`details_at_reopen`). The candidate's resubmission stays "submitted" until HR uses the new **Confirm** action (`POST /preboarding/{id}/confirm`), and HR sees the changed fields. Document reviews and the candidate's submit no longer clear `reopened`.
2. **Revising a sent offer killed the candidate's link.** A sent offer stays valid while its revision is drafted or awaiting HOD approval, and is superseded only when the revision is sent. Accepting the held offer retires the pending revision. `list_offers` returns `held_offer_id`.
3. **Pre-boarding changes after conversion were lost.** HR uploads, reviews and reopens now return 409 once converted; HR can still view (`is_hr` vs `can_review`).
4. **Popup blockers stopped file opening.** All recruitment file openers use `openProtectedFile`, which opens the tab inside the click, as Employee Documents does. This is frontend only, with no automated test.
5. **The HOD saw personal details.** Non-HR callers get `details: {}`.
6. **The conflict check missed leave awaiting HR Admin.** It now uses the leave module's `PENDING_STATUSES`.
7. **Invalid approvers stopped conversion halfway.** The form offers only exact `HR Manager` / `HR Admin` accounts (`approver_options`), and approvers are checked before the login is created.
8. **Referrers saw other jobs.** Candidates store `referred_job_id`, and "My referrals" shows only that application.

## Phase 5: optional integrations (built 2026-12-23, off until configured)

Both are tested with the provider mocked (`backend/tests/test_recruitment_phase5.py`, 8 tests). Neither has been tried against a real account yet. HR sees an **Integrations** button in the Recruitment header that shows on/off, any missing settings, and a "Test calendar connection" check.

### AI resume parsing (`backend/app/recruitment/resume_parser.py`)

- **What HR sees:** Add candidate shows "Start from a resume". Clicking **Auto-fill** fills only the *empty* fields; HR reviews them, and nothing is saved until they click Add. The duplicate check runs on the extracted mobile and email.
- **The API call:**
  - It uses the official `anthropic` SDK, now in `requirements.txt` as `anthropic==2.25.0` and installed in `venv312`.
  - The model is `claude-opus-5-5`; `RECRUITMENT_AI_MODEL` overrides it.
  - It uses `effort: low`, structured JSON output (`output_config.format` with a strict schema), and the server-side refusal fallback (`fallbacks="default"` with beta `server-side-fallback-2026-07-01`).
  - A PDF is sent as a document block. For a DOCX, the text is extracted with the standard library and sent as a text document. Old `.doc` files are refused.
- **Safety and checks:** the system prompt treats the resume as data and ignores instructions inside it. Results are validated again with the HRMS's own phone, email and number checks. Refusal and `max_tokens` responses, and SDK errors, map to clear 4xx/5xx messages.
- **Switch:** it is on only when `ANTHROPIC_API_KEY` is set; `RECRUITMENT_AI_PARSING=off` forces it off.
- **Privacy:** resumes are sent to Anthropic when it is on. The owner should confirm this fits their data-protection policy and the careers-page consent text.
- **Endpoint:** `POST /api/recruitment/candidates/parse-resume` (HR only).

### Calendar sync (`backend/app/recruitment/calendar_sync.py`)

- **Providers:** `RECRUITMENT_CALENDAR_PROVIDER=google` (service account with domain-wide delegation, scope `calendar.events`, `GOOGLE_SERVICE_ACCOUNT_FILE`) or `microsoft` (Entra app with `Calendars.ReadWrite` application permission, `MS_TENANT_ID` / `MS_CLIENT_ID` / `MS_CLIENT_SECRET`). Both need `RECRUITMENT_CALENDAR_ORGANIZER`, the mailbox that owns the events.
- **What it does:** one event per interview lives on the organizer's calendar with the panelists as attendees. Schedule creates or updates it (`interviews._sync_calendar`), reschedule updates it (removed panelists drop off), and cancel cancels it. The event id and errors are stored in `interview.calendar_event`.
- **Meeting links:** with `RECRUITMENT_CALENDAR_AUTO_MEETING_LINK=true` (the default), a video interview may leave the link blank. A Meet or Teams link is then created and saved as `meeting_link` (`meeting_link_auto: true`).
- **Invites:** when sync succeeds, the provider invites the panel and the HRMS skips its own panel email. The candidate always gets the HRMS email with the .ics.
- **Failures:** a failure never blocks scheduling. The error is stored and shown on the interview card, and the panel is emailed as before. If an automatic link couldn't be created, HR must reschedule and type a link.
- **Implementation:** standard-library HTTP; Google login uses an RS256 JWT signed with the already-installed `cryptography`. Tokens are cached in memory.
- **Endpoints:** `GET /api/recruitment/integrations/status`, `POST /api/recruitment/integrations/calendar/test`.

All settings, empty and commented, are in `backend/.env.example`.

## Running and testing

MongoDB must be running locally. The tests create and drop their own `*_test` database. Use the Python 3.12 venv:

```
cd backend
MONGODB_DATABASE=hrms_recruitment_test venv312/Scripts/python -m pytest tests/test_recruitment_phase1.py tests/test_recruitment_phase2.py tests/test_recruitment_phase3.py tests/test_recruitment_phase4.py -q -p no:cacheprovider
MONGODB_DATABASE=hrms_full_suite_test venv312/Scripts/python -m pytest tests -q -p no:cacheprovider
```

(In PowerShell, set the variable first: `$env:MONGODB_DATABASE="hrms_recruitment_test"`.)

- **Recruitment tests:** 73 pass (add `tests/test_recruitment_phase5.py` to the command above).
- **Full suite:** has **56 failures that were already there before recruitment**, in attendance requests, leave routing, companies, users, WFH and weekly off. They come from other uncommitted changes. Recruitment adds no failures.
- **Existing test bug:** `test_step_nine_routes_are_registered` compares uppercase HTTP methods with FastAPI's lowercase ones, so it can never pass.

Build the frontend into a throwaway folder, so `dist/` isn't touched:

```
cd frontend
npx vite build --outDir ../../tmp-build --emptyOutDir
```

Restart the backend after pulling these changes so the new indexes are created (unique mobile/email on `candidates`, one feedback per panelist, and so on).

## Before going live

- Set `FRONTEND_URL` in `backend/.env` to the real site address. Candidate-portal links use it, like activation links.
- If the backend runs behind nginx/Cloudflare, set `TRUSTED_PROXY_IPS` to the proxy's address(es), or every applicant will share the proxy's rate-limit bucket. Also add a real rate limit at the proxy for `/api/public/recruitment/...`; the in-app limit is in memory only.
- Email (interview invites, offers, re-upload requests) needs `SMTP_*`. Without it, emails are skipped and logged, in-app notifications still work, and HR can copy or WhatsApp the portal link.
- The notification panel ignores `action_url`, so recruitment notifications don't open the related page when clicked.
- The offer letter notes that PF/ESI/tax apply, but the salary profile contains only the components HR entered in the offer.
- Reports use a cohort: applications **created** in the chosen period.
- Charts are light-mode only, because the HRMS has no dark theme. The bar colour `#257de0` passed the dataviz palette validator.

## What to do next

1. **Test in a browser**, end to end, logged in as HR Admin, as the HOD, and as an employee panelist:
   - Create a job.
   - Add or import candidates, log a call, then shortlist.
   - Schedule an interview, submit feedback as the panelist, then record the result.
   - Select as the HOD.
   - Prepare an over-budget offer, approve it as the HOD, then send it.
   - Open the portal link in a private window, accept, fill in the details and upload documents.
   - Verify the documents as HR, then Convert to Employee.
   - Check the user, Employee Master and the payroll salary profile.
   - Also try the careers page, a referral, a manpower request and the Reports export.
   - Also apply on the careers page using an existing candidate's email, then handle it from the review banner on the Candidates tab.
2. **Commit** only the recruitment files listed above. The folder also has unrelated uncommitted changes. Note that `main.py`, `App.jsx`, `MainLayout.jsx`, `Sidebar.jsx` and `Header.jsx` contain both recruitment and other changes.
3. **Turn on Phase 5** when the owner has the accounts: add the keys to `backend/.env`, restart, check the Integrations button, run "Test calendar connection", then schedule one test interview and auto-fill one resume. The WhatsApp Business API and IVR were not wanted; build them only if the owner asks.

## API summary

All routes are under `/api/recruitment` unless marked public. "HR" means HR Admin (Administrator too, except for Convert to Employee).

| Area | Main routes | Who |
|---|---|---|
| Lookups | `GET /lookups` | HR, HOD |
| Jobs | `GET/POST /jobs`, `GET/PUT /jobs/{id}`, `POST /jobs/{id}/status`, `GET /jobs/{id}/pipeline` | HR (HOD reads own jobs) |
| Candidates | `GET/POST /candidates`, `GET/PUT /candidates/{id}`, `GET /candidates/duplicates`, `POST/GET /candidates/{id}/resume` | HR (HOD reads) |
| Import | `GET /candidates/import/template`, `POST /candidates/import/preview`, `POST /candidates/import/commit` | HR |
| Applications | `POST /applications`, `GET/PATCH /applications/{id}`, `POST /applications/{id}/move`, `POST /applications/{id}/notes` | HR; job HOD may select, hold or reject |
| Calls & follow-ups | `POST/GET /applications/{id}/calls`, `POST /applications/{id}/followups`, `GET /followups`, `POST /followups/{id}/complete, cancel, reschedule` | HR |
| Dashboard | `GET /dashboard?scope=mine\|all` | HR, HOD |
| Interviews | `POST /interviews/conflicts`, `GET/POST /applications/{id}/interviews`, `POST /interviews/{id}/reschedule, cancel, no-show, result, feedback`, `GET /interviews`, `GET /interviews/mine`, `GET /interviews/mine/summary`, `GET /interviews/{id}`, `GET /interviews/{id}/resume` | HR / job HOD coordinate; panelists see and score their own |
| Offers | `GET/POST /applications/{id}/offers`, `POST /offers/{id}/approval, send, resend-link, withdraw`, `GET /offers/{id}/pdf` | HR; the job HOD approves |
| Pre-boarding | `GET /applications/{id}/preboarding`, `POST /preboarding/{id}/documents/{key}/review`, `POST/GET /preboarding/{id}/documents/{key}`, `POST /preboarding/{id}/reopen` | HR (HOD reads progress) |
| Conversion | `GET /applications/{id}/conversion`, `POST /applications/{id}/convert` | HR |
| Requests | `GET /requisitions/eligibility, lookups`, `GET/POST /requisitions`, `GET /requisitions/{id}`, `POST /requisitions/{id}/decision, cancel, convert` | Managers, HOD, HR |
| Referrals | `GET /referrals/jobs`, `POST /referrals`, `GET /referrals/mine` | Any employee |
| Review queue | `GET /submissions`, `POST /submissions/{id}/add, dismiss`, `GET /submissions/{id}/resume` | HR |
| Reports | `GET /reports`, `GET /reports/export.xlsx` | HR, HOD (own jobs) |
| **Public** (`/api/public/recruitment`) | `GET /portal/{token}`, `GET /portal/{token}/offer.pdf`, `POST /portal/{token}/respond, submit`, `PUT /portal/{token}/details`, `POST /portal/{token}/documents/{key}`, `GET /careers/jobs`, `GET /careers/jobs/{code}`, `POST /careers/jobs/{code}/apply` | No login |

## How it stores data (MongoDB collections)

| Collections | Contents |
|---|---|
| `recruitment_jobs` | Jobs. `rounds` have stable `key`s; `publish_on_careers`; `requisition_id`. |
| `candidates`, `candidate_files` | Profiles; resumes and joining documents stored as Binary. |
| `candidate_applications` | One per candidate per job: `stage`, `status`, `timeline[]`, `selected_at`/`selected_by`, `conversion{steps, user_id, employee_id, completed_at, lock_at}`. |
| `candidate_calls`, `candidate_followups` | Call log and follow-up tasks. |
| `interviews`, `interview_feedback` | Interview rounds and scorecards. A unique index allows one feedback per panelist per interview. |
| `offers` | Offer versions. `portal_token_hash` holds the SHA-256 of the portal link token, never the raw token. |
| `preboarding` | One per application: `details`, `documents{key: state}`, `status`. |
| `recruitment_submissions` | Careers applications and referrals that matched an existing candidate, waiting for HR review. |
| `recruitment_requisitions`, `recruitment_counters` | Requests, and the sequences for `JOB-0001` / `MRF-0001`. |
