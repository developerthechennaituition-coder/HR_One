"""Integration tests for Recruitment Phase 4: requisitions, referrals, careers page, bulk import, reports."""

import asyncio
import io
import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_recruitment_test")

from bson import ObjectId  # noqa: E402
from fastapi import HTTPException, UploadFile  # noqa: E402
from openpyxl import Workbook, load_workbook  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app.db.mongodb import client, db  # noqa: E402
from app.recruitment import activity, applications, candidates, common, importer, jobs, referrals, reports, requisitions  # noqa: E402
from app.recruitment.applications import ApplicationMovePayload  # noqa: E402
from app.recruitment.candidates import CandidateCreatePayload  # noqa: E402
from app.recruitment.importer import ImportCommitPayload  # noqa: E402
from app.recruitment.jobs import JobPayload  # noqa: E402
from app.recruitment.requisitions import CancelPayload, DecisionPayload, RequisitionPayload  # noqa: E402

PDF = b"%PDF-1.4 resume"


def upload(content=PDF, name="cv.pdf"):
    return UploadFile(file=io.BytesIO(content), filename=name)


def fake_request(ip="10.0.0.1"):
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "client": (ip, 1234), "query_string": b""})


class RecruitmentPhase4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not db.name.endswith("_test"):
            raise unittest.SkipTest(f"Refusing to run against database {db.name!r}; use a *_test database.")
        try:
            client.admin.command("ping")
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"MongoDB is not reachable: {exc}")
        client.drop_database(db.name)
        common.ensure_recruitment_indexes()

    @classmethod
    def tearDownClass(cls):
        if db.name.endswith("_test"):
            client.drop_database(db.name)

    def setUp(self):
        for name in db.list_collection_names():
            db[name].delete_many({})
        self.notify = patch("app.notifications.create_system_notification").start()
        self.addCleanup(patch.stopall)
        referrals._rate_hits.clear()

        def user(name, role, **extra):
            record = {"_id": ObjectId(), "name": name, "role": role, "is_active": True, **extra}
            db["users"].insert_one(dict(record))
            return record

        self.hr = user("Priya", "HR Admin")
        self.hod = user("Kumar", "HR Manager")
        self.other_hod = user("Other", "HR Manager")
        self.manager = user("Ravi", "Employee", hod_id=None)
        self.manager["hod_id"] = str(self.hod["_id"])
        db["users"].update_one({"_id": self.manager["_id"]}, {"$set": {"hod_id": str(self.hod["_id"])}})
        self.report = user("Sita", "Employee", reporting_manager_id=str(self.manager["_id"]))
        self.employee = user("Bala", "Employee")
        self.job = jobs.create_job(JobPayload(title="Backend Developer", hod_id=str(self.hod["_id"]), budget_max=1200000,
                                              description="Build APIs", publish_on_careers=True), self.hr)

    def _err(self, fn, *args, **kwargs):
        with self.assertRaises(HTTPException) as ctx:
            result = fn(*args, **kwargs)
            if asyncio.iscoroutine(result):
                asyncio.run(result)
        return ctx.exception

    def _requisition(self, user, **overrides):
        values = dict(title="QA Engineer", headcount=2, justification="Release testing backlog is growing.", budget_max=800000)
        values.update(overrides)
        return requisitions.create_requisition(RequisitionPayload(**values), user)

    # ------------------------------------------------------------------ requisitions
    def test_requisition_chain_manager_hod_hr_then_job(self):
        self.assertEqual(self._err(requisitions.create_requisition, RequisitionPayload(title="QA", justification="Need more testers"), self.employee).status_code, 403)
        self.assertTrue(requisitions.requisition_eligibility(self.manager)["can_raise"])
        self.assertFalse(requisitions.requisition_eligibility(self.employee)["can_raise"])
        with self.assertRaises(ValueError):
            RequisitionPayload(title="QA", justification="Someone resigned last week", reason="replacement")
        record = self._requisition(self.manager)
        self.assertEqual((record["status"], record["hod_id"], record["code"]), ("pending_hod", str(self.hod["_id"]), "MRF-0001"))
        self.assertEqual(self.notify.call_args.kwargs["user_ids"], [str(self.hod["_id"])])
        rid = record["id"]
        self.assertEqual(self._err(requisitions.decide_requisition, rid, DecisionPayload(decision="approve"), self.other_hod).status_code, 404)
        self.assertEqual(self._err(requisitions.decide_requisition, rid, DecisionPayload(decision="approve"), self.hr).status_code, 403)
        self.assertEqual(self._err(requisitions.decide_requisition, rid, DecisionPayload(decision="reject"), self.hod).status_code, 422)
        self.assertEqual(requisitions.list_requisitions("approvals", None, self.hod)["items"][0]["id"], rid)
        after_hod = requisitions.decide_requisition(rid, DecisionPayload(decision="approve"), self.hod)
        self.assertEqual(after_hod["status"], "pending_hr")
        self.assertEqual(requisitions.list_requisitions("approvals", None, self.hr)["items"][0]["id"], rid)
        approved = requisitions.decide_requisition(rid, DecisionPayload(decision="approve", remark="Budgeted"), self.hr)
        self.assertEqual(approved["status"], "approved")
        self.assertTrue(approved["can_convert"])
        self.assertEqual(self._err(requisitions.convert_requisition, rid, JobPayload(title="QA Engineer", hod_id=str(self.hod["_id"])), self.manager).status_code, 403)
        job = requisitions.convert_requisition(rid, JobPayload(title="QA Engineer", openings=2, hod_id=str(self.hod["_id"]), budget_max=800000), self.hr)
        self.assertEqual(job["requisition_code"], "MRF-0001")
        stored = db["recruitment_requisitions"].find_one({"_id": ObjectId(rid)})
        self.assertEqual((stored["status"], str(stored["job_id"])), ("converted", job["id"]))
        self.assertEqual(db["recruitment_jobs"].find_one({"_id": ObjectId(job["id"])})["requisition_code"], "MRF-0001")
        self.assertEqual(self._err(requisitions.convert_requisition, rid, JobPayload(title="QA", hod_id=str(self.hod["_id"])), self.hr).status_code, 409)
        self.assertEqual(len(requisitions.list_requisitions("mine", None, self.manager)["items"]), 1)
        self.assertEqual(self._err(requisitions.list_requisitions, "all", None, self.manager).status_code, 403)

    def test_hod_and_hr_requests_skip_their_own_step_and_cancel(self):
        by_hod = self._requisition(self.hod)
        self.assertEqual(by_hod["status"], "pending_hr")
        by_hr = self._requisition(self.hr, hod_id=str(self.hod["_id"]))
        self.assertEqual(by_hr["status"], "approved")
        cancelled = requisitions.cancel_requisition(by_hod["id"], CancelPayload(reason="Budget freeze"), self.hod)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self._err(requisitions.decide_requisition, by_hod["id"], DecisionPayload(decision="approve"), self.hr).status_code, 409)

    # ------------------------------------------------------------------ referrals
    def test_employee_referral_and_progress(self):
        self.assertEqual(len(referrals.referral_jobs(self.employee)["items"]), 1)
        created = asyncio.run(referrals.refer_candidate(self.job["id"], "Meena K", "+91 99887 76655", "meena@example.com", "Ex-colleague",
                                                        "Strong in Python", upload(), self.employee))
        candidate = db["candidates"].find_one({"_id": ObjectId(created["id"])})
        self.assertEqual((candidate["source"], candidate["referrer_user_id"], candidate["mobile"]), ("Referral", str(self.employee["_id"]), "9988776655"))
        self.assertTrue(candidate["resume"])
        app = db["candidate_applications"].find_one({"candidate_id": candidate["_id"]})
        self.assertEqual(app["owner_id"], str(self.hr["_id"]))
        self.assertIn("New referral", self.notify.call_args.kwargs["title"])
        # Referring someone already in the system looks exactly like a new referral
        # (nothing is revealed) and goes to HR's review queue instead.
        again = asyncio.run(referrals.refer_candidate(self.job["id"], "Meena again", "9988776655", None, None, None, None, self.report))
        self.assertEqual((again["progress"], set(again)), ("Under review", {"id", "name", "job_title", "progress"}))
        self.assertEqual(db["recruitment_submissions"].count_documents({"channel": "referral", "status": "pending"}), 1)
        self.assertEqual(db["candidates"].count_documents({}), 1)
        mine = referrals.my_referrals(self.employee)
        self.assertEqual(mine["items"][0]["progress"], "Under review")
        applications.move_application(str(app["_id"]), ApplicationMovePayload(status="rejected", reason="Skills mismatch"), self.hr)
        self.assertEqual(referrals.my_referrals(self.employee)["items"][0]["progress"], "Closed")
        bad = self._err(referrals.refer_candidate, self.job["id"], "X Y", "9111111111", None, None, None, upload(b"MZ", "cv.pdf"), self.employee)
        self.assertEqual(bad.status_code, 422)

    # ------------------------------------------------------------------ careers
    def test_careers_page_publish_apply_and_privacy(self):
        hidden = jobs.create_job(JobPayload(title="Secret role", hod_id=str(self.hod["_id"])), self.hr)
        listing = referrals.careers_jobs()
        self.assertEqual([item["title"] for item in listing["items"]], ["Backend Developer"])
        self.assertNotIn("budget_max", listing["items"][0])
        self.assertEqual(self._err(referrals.careers_job, hidden["job_code"]).status_code, 404)
        code = self.job["job_code"]

        def apply(name="Divya", mobile="9876512345", email="divya@example.com", consent=True, website=None, resume=None, ip="10.0.0.1"):
            return asyncio.run(referrals.careers_apply(fake_request(ip), code, name, mobile, email, "Acme", 3.5, 30, "Chennai", consent, website, resume or upload()))

        self.assertEqual(self._err(apply, consent=False).status_code, 422)
        result = apply()
        self.assertTrue(result["ok"])
        candidate = db["candidates"].find_one({"mobile": "9876512345"})
        self.assertEqual((candidate["source"], candidate["total_experience"]), ("Company Website", 3.5))
        self.assertIsNotNone(candidate["consent_at"])
        self.assertEqual(db["candidate_applications"].count_documents({"candidate_id": candidate["_id"]}), 1)
        # Same person again: same generic answer, no duplicate profile or application.
        self.assertEqual(apply(name="Someone Else", ip="10.0.0.2")["message"], result["message"])
        self.assertEqual(db["candidates"].count_documents({}), 1)
        self.assertEqual(db["candidate_applications"].count_documents({}), 1)
        # Honeypot filled by a bot: accepted silently, nothing stored.
        apply(name="Bot", mobile="9000011111", email="bot@example.com", website="http://spam", ip="10.0.0.3")
        self.assertEqual(db["candidates"].count_documents({}), 1)
        self.assertEqual(self._err(apply, resume=upload(b"not a pdf"), mobile="9000022222", email="x@example.com", ip="10.0.0.4").status_code, 422)
        for index in range(5):  # 5 per 10 minutes are allowed; the 6th is refused
            apply(mobile=f"90000{index:05d}", email=f"p{index}@example.com", ip="10.9.9.9")
        self.assertEqual(self._err(apply, mobile="9000099999", email="last@example.com", ip="10.9.9.9").status_code, 429)

    # ------------------------------------------------------------------ bulk import
    def _xlsx(self, rows):
        workbook = Workbook()
        for row in rows:
            workbook.active.append(row)
        buffer = io.BytesIO()
        workbook.save(buffer)
        return buffer.getvalue()

    def test_bulk_import_preview_and_commit(self):
        candidates.create_candidate(CandidateCreatePayload(name="Existing", mobile="9123456780", source="Naukri"), self.hr)
        content = self._xlsx([
            ["Candidate Name", "Phone", "Email ID", "Key Skills", "Experience", "Current CTC", "Notice Period", "Hobby"],
            ["Anitha", 9876543210.0, "anitha@example.com", "Python, SQL", "4.5 Yrs", "6 LPA", "2 months", "chess"],
            ["Bala", "98765 43211", "", "Java", 2, 450000, "Immediate", ""],
            ["Anitha copy", "9876543210", "", "", "", "", "", ""],
            ["Old friend", "9123456780", "", "", "", "", "", ""],
            ["", "12", "bad-email", "", "", "", "", ""],
        ])
        preview = asyncio.run(importer.import_preview(upload(content, "naukri.xlsx"), "Naukri", self.hr))
        self.assertEqual(preview["summary"], {"new": 2, "existing": 1, "error": 2})
        self.assertIn("Hobby", preview["ignored_columns"])
        first = preview["rows"][0]["fields"]
        self.assertEqual((first["mobile"], first["total_experience"], first["current_ctc"], first["notice_period_days"], first["skills"]),
                         ("9876543210", 4.5, 600000.0, 60, ["Python", "SQL"]))
        self.assertEqual(preview["rows"][1]["fields"]["notice_period_days"], 0)
        self.assertIn("row 1", preview["rows"][2]["errors"][0])
        self.assertEqual(preview["rows"][3]["duplicate_of"]["name"], "Existing")
        result = importer.import_commit(ImportCommitPayload(rows=[row["fields"] for row in preview["rows"]], job_id=self.job["id"]), self.hr)
        self.assertEqual((result["created"], result["added_to_job"], len(result["errors"])), (2, 3, 2))
        self.assertEqual(db["candidates"].count_documents({}), 3)
        self.assertEqual(db["candidates"].find_one({"mobile": "9876543210"})["source"], "Naukri")
        # Tampered rows are re-validated on the server.
        tampered = importer.import_commit(ImportCommitPayload(rows=[{"name": "Hacker", "mobile": "1", "source": "Naukri"}]), self.hr)
        self.assertEqual((tampered["created"], len(tampered["errors"])), (0, 1))
        self.assertEqual(self._err(importer.import_preview, upload(b"a,b\n1,2", "x.csv"), "Other", self.hr).status_code, 422)
        template = importer.import_template(self.hr)
        self.assertEqual(load_workbook(io.BytesIO(template.body)).active["A1"].value, "Name")

    # ------------------------------------------------------------------ reports
    def test_reports_funnel_sources_offers_and_export(self):
        def candidate(name, mobile, source):
            created = candidates.create_candidate(CandidateCreatePayload(name=name, mobile=mobile, source=source, job_id=self.job["id"]), self.hr)
            return created["application"]["id"]

        a = candidate("Asha", "9000000001", "Naukri")
        b = candidate("Bala", "9000000002", "Referral")
        c = candidate("Chitra", "9000000003", "Naukri")
        activity.log_call(a, activity.CallPayload(outcome="connected_interested"), self.hr)
        activity.log_call(b, activity.CallPayload(outcome="no_answer"), self.hr)
        for stage in ("shortlisted", "interview", "hr_round"):
            applications.move_application(a, ApplicationMovePayload(stage=stage), self.hr)
        applications.move_application(a, ApplicationMovePayload(stage="selected"), self.hod)
        # Simulate the rest of the hire (covered end to end in phase 3 tests).
        db["candidate_applications"].update_one({"_id": ObjectId(a)}, {"$set": {"stage": "joined", "conversion": {"completed_at": datetime.now(timezone.utc)}}})
        applications.move_application(c, ApplicationMovePayload(status="rejected", reason="Skills mismatch"), self.hr)
        db["offers"].insert_many([
            {"job_id": ObjectId(self.job["id"]), "application_id": ObjectId(a), "status": "accepted", "annual_ctc": 900000, "created_at": datetime.now(timezone.utc), "sent_at": datetime.now(timezone.utc)},
            {"job_id": ObjectId(self.job["id"]), "application_id": ObjectId(b), "status": "declined", "decline_reason": "Compensation", "annual_ctc": 800000, "created_at": datetime.now(timezone.utc), "sent_at": datetime.now(timezone.utc)},
        ])
        today = date.today()
        report = reports.build_report(today - timedelta(days=7), today + timedelta(days=1), self.hr)
        self.assertEqual((report["headline"]["applications"], report["headline"]["hires"]), (3, 1))
        funnel = {row["key"]: row["reached"] for row in report["funnel"]}
        self.assertEqual((funnel["applied"], funnel["screening"], funnel["shortlisted"], funnel["selected"], funnel["joined"]), (3, 1, 1, 1, 1))
        naukri = next(row for row in report["sources"] if row["source"] == "Naukri")
        self.assertEqual((naukri["applications"], naukri["joined"], naukri["hire_rate"]), (2, 1, 50.0))
        recruiter = report["recruiters"][0]
        self.assertEqual((recruiter["calls"], recruiter["connected_calls"], recruiter["connect_rate"]), (2, 1, 50.0))
        self.assertEqual((report["offers"]["acceptance_rate"], report["offers"]["joined_after_acceptance"]), (50.0, 1))
        self.assertEqual(report["offers"]["decline_reasons"], [{"reason": "Compensation", "count": 1}])
        self.assertEqual(report["closure_reasons"][0]["reason"], "Skills mismatch")
        self.assertEqual(report["time_to_hire"]["count"], 1)
        # HOD scope: only their jobs.
        self.assertEqual(reports.build_report(today - timedelta(days=7), today, self.other_hod)["headline"]["applications"], 0)
        self.assertEqual(self._err(reports.build_report, today, today - timedelta(days=1), self.hr).status_code, 422)
        export = reports.export_report(today - timedelta(days=7), today + timedelta(days=1), None, None, self.hr)
        sheets = load_workbook(io.BytesIO(export.body)).sheetnames
        self.assertEqual(sheets[:4], ["Summary", "Funnel", "Stage durations", "Sources"])

    # ------------------------------------------------------------------ review fixes (2026-12-23)
    def test_fix6_editing_a_referred_candidate_keeps_the_referrer(self):
        created = asyncio.run(referrals.refer_candidate(self.job["id"], "Meena K", "9988776655", None, None, None, None, self.employee))
        candidates.update_candidate(created["id"], candidates.CandidatePayload(
            name="Meena Krishnan", mobile="9988776655", source="Referral", current_company="Acme"), self.hr)
        stored = db["candidates"].find_one({"_id": ObjectId(created["id"])})
        self.assertEqual((stored["name"], stored["referrer_user_id"]), ("Meena Krishnan", str(self.employee["_id"])))
        self.assertEqual(len(referrals.my_referrals(self.employee)["items"]), 1)

    def test_fix7_cancellation_invites_are_sent_as_cancel(self):
        from datetime import datetime as dt

        from app.recruitment import mailer

        sent = []

        class FakeSMTP:
            def __init__(self, *args, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def starttls(self): pass
            def login(self, *args): pass
            def send_message(self, message): sent.append(message)

        start = dt(2027, 1, 5, 5, 30, tzinfo=timezone.utc)
        with patch.dict(os.environ, {"SMTP_HOST": "smtp.test", "SMTP_FROM": "hr@example.com"}), patch("smtplib.SMTP", FakeSMTP):
            for cancelled in (False, True):
                ics = mailer.build_ics(uid="x", sequence=1, start=start, end=start + timedelta(hours=1), summary="Interview",
                                       description="", location=None, cancelled=cancelled)
                mailer.send_email(["a@example.com"], "Interview", "body", ics)
        methods = [next(part for part in message.iter_attachments()).get_param("method") for message in sent]
        self.assertEqual(methods, ["REQUEST", "CANCEL"])

    def test_fix8_rate_limit_ignores_spoofed_forwarded_for(self):
        def request(peer, forwarded):
            return Request({"type": "http", "method": "POST", "path": "/", "client": (peer, 1),
                            "headers": [(b"x-forwarded-for", forwarded.encode())], "query_string": b""})

        for index in range(5):
            referrals._rate_limit(request("10.1.1.1", f"203.0.113.{index}"))
        with self.assertRaises(HTTPException) as ctx:
            referrals._rate_limit(request("10.1.1.1", "203.0.113.99"))  # a new fake header does not reset the limit
        self.assertEqual(ctx.exception.status_code, 429)
        # Behind a configured proxy the forwarded client address is used.
        with patch.dict(os.environ, {"TRUSTED_PROXY_IPS": "10.9.9.9"}):
            self.assertEqual(referrals._client_ip(request("10.9.9.9", "198.51.100.7, 10.9.9.9")), "198.51.100.7")
            self.assertEqual(referrals._client_ip(request("10.1.1.1", "198.51.100.7")), "10.1.1.1")

    def test_fix9_anonymous_application_cannot_change_an_existing_profile(self):
        existing = candidates.create_candidate(CandidateCreatePayload(name="Real Person", mobile="9876512345", email="real@example.com", source="Naukri"), self.hr)
        result = asyncio.run(referrals.careers_apply(fake_request(), self.job["job_code"], "Impostor", "9000000000", "real@example.com",
                                                     None, None, None, None, True, None, upload(b"%PDF-1.4 fake")))
        self.assertTrue(result["ok"])
        stored = db["candidates"].find_one({"_id": ObjectId(existing["id"])})
        self.assertIsNone(stored["resume"])  # untouched
        self.assertEqual(db["candidate_applications"].count_documents({"candidate_id": stored["_id"]}), 0)  # not enrolled
        queue = referrals.list_submissions("pending", self.hr)
        self.assertEqual((queue["pending"], queue["items"][0]["matched_candidate"]["name"], queue["items"][0]["has_resume"]), (1, "Real Person", True))
        self.assertEqual(referrals.submission_resume(queue["items"][0]["id"], self.hr).body, b"%PDF-1.4 fake")
        # HR confirms it is genuinely the same person: now (and only now) they join the pipeline.
        added = referrals.add_submission_to_job(queue["items"][0]["id"], referrals.SubmissionDecision(), self.hr)
        self.assertEqual(added["status"], "added")
        self.assertEqual(db["candidate_applications"].count_documents({"candidate_id": stored["_id"]}), 1)
        self.assertIsNone(db["candidates"].find_one({"_id": stored["_id"]})["resume"])
        self.assertEqual(self._err(referrals.dismiss_submission, queue["items"][0]["id"], referrals.SubmissionDecision(), self.hr).status_code, 409)

    def test_fix10_referral_of_known_person_reveals_nothing_and_tracks_progress(self):
        candidates.create_candidate(CandidateCreatePayload(name="Known", mobile="9876500001", source="Naukri"), self.hr)
        new = asyncio.run(referrals.refer_candidate(self.job["id"], "Fresh Person", "9876500002", None, None, None, None, self.employee))
        known = asyncio.run(referrals.refer_candidate(self.job["id"], "Known", "9876500001", None, None, None, None, self.employee))
        self.assertEqual(set(new), set(known))
        self.assertEqual(new["progress"], known["progress"])
        progress = {item["candidate_name"]: item["progress"] for item in referrals.my_referrals(self.employee)["items"]}
        self.assertEqual(progress, {"Fresh Person": "Under review", "Known": "Under review"})
        submission = referrals.list_submissions("pending", self.hr)["items"][0]
        self.assertEqual(submission["referrer"]["name"], "Bala")
        referrals.dismiss_submission(submission["id"], referrals.SubmissionDecision(note="Already in process"), self.hr)
        progress = {item["candidate_name"]: item["progress"] for item in referrals.my_referrals(self.employee)["items"]}
        self.assertEqual(progress["Known"], "Closed")

    def test_r2_fix8_referrer_sees_only_the_referred_job(self):
        created = asyncio.run(referrals.refer_candidate(self.job["id"], "Meena K", "9988776655", None, None, None, None, self.employee))
        other_job = jobs.create_job(JobPayload(title="Data Analyst", hod_id=str(self.hod["_id"])), self.hr)
        applications.add_candidate_to_job(applications.ApplicationCreatePayload(candidate_id=created["id"], job_id=other_job["id"]), self.hr)
        items = referrals.my_referrals(self.employee)["items"]
        self.assertEqual([item["job_title"] for item in items], ["Backend Developer"])


if __name__ == "__main__":
    unittest.main()
