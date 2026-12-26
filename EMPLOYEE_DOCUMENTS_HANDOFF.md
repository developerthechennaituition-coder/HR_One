# Employee Documents: handoff notes

Status as of 2026-12-23: **Phases 1 and 2 are built but not committed. Phase 3 has not started.**

## How to continue in a new session

Open this project folder and give Claude this message:

> Read EMPLOYEE_DOCUMENTS_HANDOFF.md in the project root. Then continue the Employee Documents work: [test Phase 2 / start Phase 3 / commit].

## What the module does

Employees store ID proofs, education certificates, experience letters and other records. HR Admin verifies each one.

These rules were agreed with the product owner on 2026-12-23. Keep them unless the owner changes them.

| Rule | Detail |
|---|---|
| Who can see documents | The employee sees their own, and HR Admin sees everyone's. Reporting Managers and HODs see nothing. |
| Verification | Every upload waits for an HR Admin to verify or reject it, including uploads HR makes for an employee. A rejection needs a reason. |
| Own documents | An HR Admin cannot verify their own documents; another HR Admin must do it. |
| Mandatory set | Photo, Aadhaar, PAN, at least one education certificate, and bank proof (the same as the pre-boarding required list). |
| Versions | A verified document is never deleted. A new version replaces it only after HR verifies the new one; the old one is then archived, and HR can still open it. |
| Deleting | An upload that is unverified or rejected can be deleted by the employee or by HR. |
| ID numbers | Only a masked form is stored (e.g. `XXXX XXXX 1234`). The full number is never saved. |
| Access log | Every view and delete is recorded, and HR can read the log. |
| Files | Files are kept in MongoDB GridFS (bucket `employee_document_files`), PDF/JPG/PNG only, at most 5 MB each. The file contents must match the extension. |

## Phases

### Phase 1: backend (done)

- **New:** `backend/app/employee_documents.py`, the whole module: catalog, rules, API routes and the pre-boarding import.
- **New:** `backend/app/uploads.py`, the shared file check, also used by pre-boarding now.
- **New:** `backend/tests/test_employee_documents.py`, with 11 tests that all pass.
- **Changed:** `backend/app/main.py`. It registers the router, creates the indexes at startup, and copies pre-boarding files into employee records once.
- **Changed:** `backend/app/recruitment/conversion.py`. When a candidate becomes an employee, their joining documents are copied in immediately.
- **Changed:** `backend/app/recruitment/preboarding.py`, which now uses the shared file check.

### Phase 2: screens and notifications (done; build-checked, not yet clicked through in a browser)

- **New:** `frontend/src/pages/MyDocuments.jsx`, the `/documents` page. Everyone gets "My Documents"; HR Admin also gets a "Review queue" tab.
- **New:** `frontend/src/components/documents/EmployeeDocumentsPanel.jsx`. This shared panel has the checklist, the category list, upload/replace/delete, verify/reject, and (for HR) the archive switch and access log.
- **New:** `frontend/src/services/employeeDocumentsApi.js`
- **Changed:** `MainLayout.jsx`, `Sidebar.jsx` and `Header.jsx`. These add the page, the sidebar item ("My Documents"; "Documents" for HR) and the page title.
- **Changed:** `EmployeeDetails.jsx` gets a Documents section, shown to HR Admin only.
- **Changed:** `NotificationManagement.jsx` gets an "Open Documents" button for document notifications.
- **Notifications:**
  - An employee's upload notifies their assigned HR Admin (`hr_admin_id`), or every HR Admin if none is assigned.
  - HR verifying, rejecting or uploading a document notifies the employee.
  - A failed notification never undoes the action.

### Phase 3: not started

1. A "documents pending" checklist on the HR dashboard (which employees are missing mandatory documents).
2. Expiry reminders for passports and driving licences, sent through the existing notifications.
3. Download all of an employee's documents as one ZIP file.

## What to do next

1. **Test Phase 2 in a browser** (not done yet):
   - Upload a document as an employee.
   - As HR, verify it from Documents → Review queue.
   - Reject one with a reason and check that the employee sees the reason and gets a notification.
   - Click View on a PDF. It should open in a new tab, or download if the browser blocks pop-ups.
   - As HR, open an employee's Employee Details page and check the Documents section, the archive switch and the access log.
2. **Commit** once it's tested. All of this work is uncommitted, alongside other uncommitted changes that were already in the folder. Commit only the files listed above.
3. **Phase 3**, when the owner asks for it.

## API summary (`/api/employee-documents`)

| Method | Path | Who | Purpose |
|---|---|---|---|
| GET | `/catalog` | anyone signed in | Categories, types, mandatory list, size limit |
| GET | `/me` | anyone signed in | Own documents and checklist |
| POST | `/me` | anyone signed in | Upload own document (multipart form) |
| GET | `/pending` | HR Admin | Review queue |
| GET | `/employees/{user_id}` | self or HR Admin | An employee's documents (`?include_archived=true` for HR) |
| POST | `/employees/{user_id}` | HR Admin | Upload on the employee's behalf |
| GET | `/employees/{user_id}/access-log` | HR Admin | Who viewed or deleted what |
| POST | `/{doc_id}/review` | HR Admin | `{"decision": "verify" or "reject", "remark": "..."}` |
| DELETE | `/{doc_id}` | owner or HR Admin | Delete an unverified upload |
| GET | `/{doc_id}/file` | owner or HR Admin | Open the file (recorded in the access log) |

The upload form fields are `file`, `category`, `doc_type`, and the optional `title`, `employer` (required for experience documents), `id_number`, `issue_date`, `expiry_date` and `replaces` (the id of the document to replace, for education/experience/other).

## How it stores data

- The collection `employee_documents` holds one record per uploaded file.
- **Lineage:** versions of the same document share a `lineage`.
  - For document types an employee has only one of (Aadhaar, PAN, photo and so on), the lineage is the type name.
  - For any other document, the lineage is the id of its first version.
- **Lanes:** within one lineage there is at most one active verified copy and one active copy that is waiting or rejected. A unique index (`one_document_per_lane`) enforces this.
- **Access log:** stored in the `employee_document_access_log` collection.

## Running the tests

The tests need MongoDB running locally. They create and delete their own `*_test` database.

```
cd backend
python -m pytest tests/test_employee_documents.py -q
python -m pytest tests -q
```

The full suite currently shows **56 failures that are not from this work**. They're in attendance requests, leave routing, companies, users, WFH and weekly off, and come from other uncommitted changes in the folder. Expect 56 failed and 503 passed.

To build the frontend: `cd frontend && npx vite build`

## Decisions the owner may revisit

- An HR Admin can't verify their own documents. With only one HR Admin, that person's documents stay waiting.
- Full ID numbers aren't stored. If HR needs them, they could be stored encrypted instead.
- The mobile app has no documents screen yet; this is web only.
