"""Integration tests for Recruitment Phase 3: offers, candidate portal, pre-boarding and conversion."""

import asyncio
import io
import os
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_recruitment_test")

from bson import ObjectId  # noqa: E402
from fastapi import HTTPException, UploadFile  # noqa: E402

from app.db.mongodb import client, db  # noqa: E402
from app.recruitment import applications, candidates, common, conversion, jobs, offers, preboarding  # noqa: E402
from app.recruitment.applications import ApplicationMovePayload  # noqa: E402
from app.recruitment.candidates import CandidateCreatePayload  # noqa: E402
from app.recruitment.conversion import ConvertPayload  # noqa: E402
from app.recruitment.jobs import JobPayload  # noqa: E402
from app.recruitment.offers import ApprovalPayload, OfferComponent, OfferPayload, RespondPayload, WithdrawPayload  # noqa: E402
from app.recruitment.preboarding import PreboardingDetails, ReviewPayload  # noqa: E402
from app.session import create_session  # noqa: E402

TODAY = date.today()
DETAILS = dict(
    date_of_birth=date(1995, 4, 12), gender="Female", blood_group="O+ve", marital_status="Single", address="12 Lake Road",
    city="Chennai", state="Tamil Nadu", pincode="600001", emergency_contact_name="Ravi", emergency_contact_relation="Brother",
    emergency_contact_phone="9876500000", bank_account_name="Anitha R", bank_name="HDFC Bank",
    bank_account_number="50100012345678", ifsc_code="HDFC0001234", pan_number="ABCDE1234F", aadhaar_last4="4321",
)


class RecruitmentPhase3Tests(unittest.TestCase):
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
        db["users"].create_index("employee_id", unique=True, partialFilterExpression={"employee_id": {"$type": "string"}})
        db["users"].create_index("work_email", unique=True, partialFilterExpression={"work_email": {"$type": "string"}})

    @classmethod
    def tearDownClass(cls):
        if db.name.endswith("_test"):
            client.drop_database(db.name)

    def setUp(self):
        for name in db.list_collection_names():
            if name != "system.indexes":
                db[name].delete_many({})
        self.notify = patch("app.notifications.create_system_notification").start()
        self.mail = patch.object(offers.mailer, "send_in_background").start()
        patch.object(preboarding.mailer, "send_in_background", self.mail).start()
        patch.dict(os.environ, {"SMTP_HOST": "", "SMTP_FROM": "", "SMTP_USERNAME": ""}).start()
        self.addCleanup(patch.stopall)

        def user(name, role, employee_id):
            record = {"_id": ObjectId(), "name": name, "role": role, "is_active": True, "employee_id": employee_id,
                      "work_email": f"{name.lower()}@co.test", "mobile": f"90000{len(name):05d}{employee_id[-1]}"}
            db["users"].insert_one(dict(record))
            return record

        self.hr = user("Priya", "HR Admin", "HR001")
        self.hod = user("Kumar", "HR Manager", "HD001")
        self.mgr = user("Ravi", "Employee", "EM001")
        self.token = create_session(str(self.hr["_id"]))
        self.auth = f"Bearer {self.token}"
        self.job = jobs.create_job(JobPayload(title="Backend Developer", hod_id=str(self.hod["_id"]), budget_max=1200000, location="Chennai"), self.hr)
        self.app_id, self.candidate_id = self._selected_candidate("Anitha", "9876543210", "anitha@example.com")

    # ------------------------------------------------------------------ helpers
    def _selected_candidate(self, name, mobile, email):
        created = candidates.create_candidate(CandidateCreatePayload(
            name=name, mobile=mobile, email=email, source="Naukri", job_id=self.job["id"], current_location="Chennai"), self.hr)
        app_id = created["application"]["id"]
        with patch("app.notifications.create_system_notification"):
            for stage in ("screening", "shortlisted", "interview", "hr_round"):
                applications.move_application(app_id, ApplicationMovePayload(stage=stage), self.hr)
            applications.move_application(app_id, ApplicationMovePayload(stage="selected"), self.hod)
        return app_id, created["id"]

    def _offer_payload(self, annual=960000, **overrides):
        monthly = annual / 12
        values = dict(
            designation_name="Software Engineer", department_name="Engineering", annual_ctc=annual,
            components=[OfferComponent(name="Basic", monthly_amount=round(monthly * 0.5, 2)),
                        OfferComponent(name="HRA", monthly_amount=round(monthly * 0.2, 2)),
                        OfferComponent(name="Special Allowance", monthly_amount=round(monthly - round(monthly * 0.5, 2) - round(monthly * 0.2, 2), 2)),
                        OfferComponent(name="Professional Tax", monthly_amount=200, category="deduction")],
            joining_date=TODAY + timedelta(days=30), expires_on=TODAY + timedelta(days=7),
            probation_months=6, reporting_manager_id=str(self.mgr["_id"]),
        )
        values.update(overrides)
        return OfferPayload(**values)

    def _send(self, app_id=None, **overrides):
        offer = offers.create_offer(app_id or self.app_id, self._offer_payload(**overrides), self.hr)
        sent = offers.send_offer(offer["id"], self.hr)
        return sent, sent["portal_url"].split("token=")[1]

    def _accept(self, token):
        return offers.portal_respond(token, RespondPayload(decision="accept", accepted_name="Anitha R"))

    def _err(self, fn, *args, **kwargs):
        with self.assertRaises(HTTPException) as ctx:
            fn(*args, **kwargs)
        return ctx.exception

    def _upload(self, token, key, content=b"%PDF-1.4 doc", name="doc.pdf"):
        return asyncio.run(preboarding.portal_upload_document(token, key, UploadFile(file=io.BytesIO(content), filename=name)))

    def _complete_preboarding(self, token):
        preboarding.portal_save_details(token, PreboardingDetails(**DETAILS))
        for item in common.PREBOARDING_DOCUMENTS:
            if item["required"]:
                self._upload(token, item["key"])
        preboarding.portal_submit(token)
        record = db["preboarding"].find_one({"application_id": ObjectId(self.app_id)})
        for item in common.PREBOARDING_DOCUMENTS:
            if item["required"]:
                preboarding.review_document(str(record["_id"]), item["key"], ReviewPayload(decision="verify"), self.hr)
        return str(record["_id"])

    def _app(self, app_id=None):
        return db["candidate_applications"].find_one({"_id": ObjectId(app_id or self.app_id)})

    def _convert(self, **overrides):
        values = dict(employee_id="EMP900", work_email="anitha@example.com", scheduled_work_start_time="09:30",
                      scheduled_work_end_time="18:30", reporting_manager_id=str(self.mgr["_id"]),
                      hod_id=str(self.hod["_id"]), hr_admin_id=str(self.hr["_id"]))
        values.update(overrides)
        return conversion.convert_to_employee(self.app_id, ConvertPayload(**values), self.hr, authorization=self.auth)

    # ------------------------------------------------------------------ offers
    def test_offer_validation_and_selection_gate(self):
        with self.assertRaises(ValueError):
            self._offer_payload(annual=960000, components=[OfferComponent(name="Basic", monthly_amount=10000)])
        with self.assertRaises(ValueError):
            self._offer_payload(components=[OfferComponent(name="Basic", monthly_amount=40000), OfferComponent(name="basic", monthly_amount=40000)])
        self.assertEqual(self._err(offers.create_offer, self.app_id, self._offer_payload(expires_on=TODAY + timedelta(days=40)), self.hr).status_code, 422)
        self.assertEqual(self._err(offers.create_offer, self.app_id, self._offer_payload(joining_date=TODAY - timedelta(days=1)), self.hr).status_code, 422)
        self.assertEqual(self._err(offers.create_offer, self.app_id, self._offer_payload(), self.hod).status_code, 403)
        unselected = candidates.create_candidate(CandidateCreatePayload(name="Bala", mobile="9123456780", source="Naukri", job_id=self.job["id"]), self.hr)
        self.assertEqual(self._err(offers.create_offer, unselected["application"]["id"], self._offer_payload(), self.hr).status_code, 409)

    def test_within_budget_is_ready_and_over_budget_needs_hod(self):
        within = offers.create_offer(self.app_id, self._offer_payload(), self.hr)
        self.assertEqual((within["status"], within["over_budget"]), ("approved", False))
        over = offers.create_offer(self.app_id, self._offer_payload(annual=1500000), self.hr)
        self.assertEqual(over["status"], "pending_approval")
        self.assertEqual(db["offers"].find_one({"_id": ObjectId(within["id"])})["status"], "superseded")
        self.assertEqual(self.notify.call_args.kwargs["user_ids"], [str(self.hod["_id"])])
        self.assertEqual(self._err(offers.send_offer, over["id"], self.hr).status_code, 409)
        self.assertEqual(self._err(offers.approve_offer, over["id"], ApprovalPayload(decision="approve"), self.hr).status_code, 403)
        self.assertEqual(self._err(offers.approve_offer, over["id"], ApprovalPayload(decision="reject"), self.hod).status_code, 422)
        approved = offers.approve_offer(over["id"], ApprovalPayload(decision="approve", remark="Strong candidate"), self.hod)
        self.assertEqual((approved["status"], approved["approved_by"]), ("approved", str(self.hod["_id"])))
        listing = offers.list_offers(self.app_id, self.hr)
        self.assertEqual([item["version"] for item in listing["offers"]], [2, 1])
        self.assertEqual(listing["live_offer_id"], over["id"])

    def test_pdf_and_send_moves_stage_and_emails_candidate(self):
        offer = offers.create_offer(self.app_id, self._offer_payload(), self.hr)
        draft = offers.offer_pdf(offer["id"], self.hr)
        self.assertTrue(draft.body.startswith(b"%PDF"))
        self.assertIn("DRAFT", draft.headers["content-disposition"])
        sent, token = self._send()
        self.assertEqual(sent["status"], "sent")
        self.assertEqual(self._app()["stage"], "offered")
        recipients, subject = self.mail.call_args.args[0], self.mail.call_args.args[1]
        self.assertEqual(recipients, ["anitha@example.com"])
        self.assertIn("Offer of employment", subject)
        attachment = self.mail.call_args.kwargs["attachments"][0]
        self.assertTrue(attachment[1].startswith(b"%PDF"))
        self.assertIn(token, self.mail.call_args.args[2])
        self.assertEqual(sent["email_delivery"], "not_configured")

    def test_portal_accept_starts_preboarding(self):
        self.assertEqual(self._err(offers.portal_home, "x" * 43).status_code, 404)
        _sent, token = self._send()
        view = offers.portal_home(token)
        self.assertEqual(view["offer"]["designation_name"], "Software Engineer")
        self.assertNotIn("portal_token_hash", view["offer"])
        self.assertIsNone(view["preboarding"])
        self.assertTrue(offers.portal_offer_pdf(token).body.startswith(b"%PDF"))
        self.assertEqual(self._err(offers.portal_respond, token, RespondPayload(decision="accept", accepted_name=" ")).status_code, 422)
        result = self._accept(token)
        self.assertEqual(result["offer"]["status"], "accepted")
        self.assertEqual(result["preboarding"]["status"], "not_started")
        self.assertEqual(self._app()["stage"], "offer_accepted")
        self.assertEqual(self._err(self._accept, token).status_code, 409)
        self.assertTrue(any("Offer accepted" in call.kwargs["title"] for call in self.notify.call_args_list))
        # An accepted offer cannot be silently replaced.
        self.assertEqual(self._err(offers.create_offer, self.app_id, self._offer_payload(), self.hr).status_code, 409)

    def test_decline_revision_and_superseded_link(self):
        _sent, token = self._send()
        self.assertEqual(self._err(offers.portal_respond, token, RespondPayload(decision="decline", decline_reason="Money")).status_code, 422)
        result = offers.portal_respond(token, RespondPayload(decision="decline", decline_reason="Compensation", comments="Expected 11 L"))
        self.assertEqual(result["offer"]["status"], "declined")
        self.assertEqual(self._app()["stage"], "offered")
        _sent2, token2 = self._send(annual=1080000)
        self.assertEqual(self._err(offers.portal_home, token).status_code, 404)  # a revision retires every older link
        self.assertEqual(offers.portal_home(token2)["offer"]["version"], 2)

    def test_expiry_and_withdrawal(self):
        sent, token = self._send()
        db["offers"].update_one({"_id": ObjectId(sent["id"])}, {"$set": {"expires_at": datetime.now(timezone.utc) - timedelta(minutes=1)}})
        self.assertEqual(offers.process_offer_expiry(), 1)
        self.assertEqual(offers.portal_home(token)["offer"]["status"], "expired")
        self.assertEqual(self._err(self._accept, token).status_code, 409)

        sent, token = self._send()
        self._accept(token)
        withdrawn = offers.withdraw_offer(sent["id"], WithdrawPayload(reason="Position put on hold"), self.hr)
        self.assertEqual(withdrawn["status"], "withdrawn")
        self.assertEqual(self._app()["stage"], "selected")
        self.assertEqual(self._err(offers.portal_home, token).status_code, 404)

    def test_rejecting_application_withdraws_live_offer(self):
        sent, token = self._send()
        applications.move_application(self.app_id, ApplicationMovePayload(status="withdrawn", reason="Not interested"), self.hr)
        self.assertEqual(db["offers"].find_one({"_id": ObjectId(sent["id"])})["status"], "withdrawn")
        self.assertEqual(self._err(offers.portal_home, token).status_code, 404)

    # ------------------------------------------------------------------ pre-boarding
    def test_preboarding_details_documents_and_review(self):
        _sent, token = self._send()
        self.assertEqual(self._err(preboarding.portal_submit, token).status_code, 409)  # not accepted yet
        self._accept(token)
        with self.assertRaises(ValueError):
            PreboardingDetails(pan_number="12345")
        view = preboarding.portal_save_details(token, PreboardingDetails(**DETAILS))
        self.assertIsNone(view["details"]["bank_account_number"])
        self.assertTrue(view["details"]["bank_account_number_masked"].endswith("5678"))
        # Saving again without the masked account number keeps it.
        preboarding.portal_save_details(token, PreboardingDetails(**{**DETAILS, "bank_account_number": None, "city": "Madurai"}))
        record = db["preboarding"].find_one({"application_id": ObjectId(self.app_id)})
        self.assertEqual((record["details"]["bank_account_number"], record["details"]["city"]), ("50100012345678", "Madurai"))

        self.assertEqual(self._err(self._upload, token, "pan", b"MZ fake", "pan.pdf").status_code, 422)
        self.assertEqual(self._err(self._upload, token, "unknown").status_code, 404)
        error = self._err(preboarding.portal_submit, token)
        self.assertEqual(error.status_code, 422)
        self.assertIn("PAN card", error.detail["missing"])
        for item in common.PREBOARDING_DOCUMENTS:
            if item["required"]:
                self._upload(token, item["key"], b"\x89PNG\r\n\x1a\nimg" if item["key"] == "photo" else b"%PDF-1.4", "photo.png" if item["key"] == "photo" else "doc.pdf")
        self.assertEqual(preboarding.portal_submit(token)["status"], "submitted")
        pid = str(record["_id"])

        # HOD sees progress, not bank/PAN, and cannot open files.
        hod_view = preboarding.get_preboarding(self.app_id, self.hod)
        self.assertNotIn("pan_number", hod_view["details"])
        self.assertEqual(self._err(preboarding.download_document, pid, "pan", self.hod).status_code, 403)
        self.assertEqual(preboarding.download_document(pid, "pan", self.hr).body, b"%PDF-1.4")

        self.assertEqual(self._err(preboarding.review_document, pid, "pan", ReviewPayload(decision="reject"), self.hr).status_code, 422)
        after = preboarding.review_document(pid, "pan", ReviewPayload(decision="reject", remark="Blurred image"), self.hr)
        self.assertEqual(after["status"], "changes_requested")
        self.assertIn("re-upload", self.mail.call_args.args[1].lower())
        self.assertEqual(offers.portal_home(token)["preboarding"]["status"], "changes_requested")
        self._upload(token, "pan")
        preboarding.portal_submit(token)
        for item in common.PREBOARDING_DOCUMENTS:
            if item["required"]:
                result = preboarding.review_document(pid, item["key"], ReviewPayload(decision="verify"), self.hr)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self._err(preboarding.portal_save_details, token, PreboardingDetails(city="X")).status_code, 409)
        self.assertEqual(self._err(self._upload, token, "pan").status_code, 409)
        self.assertEqual(preboarding.reopen_preboarding(pid, self.hr)["status"], "in_progress")

    # ------------------------------------------------------------------ conversion
    def test_convert_to_employee_end_to_end(self):
        _sent, token = self._send()
        self._accept(token)
        context = conversion.conversion_context(self.app_id, self.hr)
        self.assertEqual(context["defaults"]["work_stage"], "Probation")
        self.assertEqual(context["defaults"]["monthly_salary"], 80000)
        self.assertEqual(self._err(self._convert).status_code, 409)  # documents not verified
        self.assertEqual(self._err(self._convert, allow_unverified_documents=True).status_code, 422)  # remark required
        self._complete_preboarding(token)

        result = self._convert()
        self.assertIsNone(result["stopped_at"])
        self.assertEqual([step["status"] for step in result["steps"]], ["done"] * 6)
        user = db["users"].find_one({"employee_id": "EMP900"})
        self.assertFalse(user["is_active"])  # activates through the emailed link
        self.assertIsNotNone(user.get("activation_token_hash"))
        self.assertEqual((user["mobile"], user["role"], user["reporting_manager_id"], user["hod_id"]),
                         ("9876543210", "Employee", str(self.mgr["_id"]), str(self.hod["_id"])))
        self.assertEqual(result["activation"]["delivery"], "development_console")
        master = db["employee_details"].find_one({"user_id": str(user["_id"])})
        self.assertEqual((master["designation"], master["department"], master["work_stage"], master["city"]),
                         ("Software Engineer", "Engineering", "Probation", "Chennai"))
        self.assertEqual(str(master["date_of_joining"])[:10], (TODAY + timedelta(days=30)).isoformat())
        salary = db["salary_profiles"].find_one({"employee_id": "EMP900"}) or db[next(n for n in db.list_collection_names() if "salary" in n)].find_one({"employee_id": "EMP900"})
        self.assertEqual(salary["monthly_salary"], 80000)
        self.assertEqual((salary["bank_account_number"], salary["pan_card_number"]), ("50100012345678", "ABCDE1234F"))
        self.assertTrue(all(c["included_in_monthly_salary"] for c in salary["components"] if c["category"] == "earning"))
        app = self._app()
        self.assertEqual(app["stage"], "joined")
        self.assertEqual(jobs.get_job(self.job["id"], self.hr)["status"], "filled")
        self.assertEqual(db["candidates"].find_one({"_id": ObjectId(self.candidate_id)})["employee_user_id"], str(user["_id"]))
        self.assertGreater(db["candidate_files"].count_documents({"employee_user_id": str(user["_id"])}), 0)
        self.assertEqual(self._err(self._convert).status_code, 409)
        self.assertEqual(self._err(applications.move_application, self.app_id, ApplicationMovePayload(status="withdrawn", reason="Other"), self.hr).status_code, 409)
        self.assertEqual(self._err(preboarding.portal_save_details, token, PreboardingDetails(city="X")).status_code, 409)

    def test_conversion_failures_are_resumable(self):
        _sent, token = self._send()
        self._accept(token)
        self._complete_preboarding(token)
        # Duplicate employee ID: nothing is created.
        error = self._err(self._convert, employee_id="EM001")
        self.assertEqual(error.status_code, 409)
        self.assertIn("Employee ID", error.detail)
        self.assertEqual(db["users"].count_documents({}), 3)
        # Employee Master step fails after the user exists...
        with patch("app.employee_details.save_employee_details", side_effect=HTTPException(422, "Bad schedule")):
            result = self._convert()
        self.assertEqual(result["stopped_at"], "employee_details")
        self.assertEqual(db["users"].count_documents({"employee_id": "EMP900"}), 1)
        self.assertEqual(next(s for s in result["steps"] if s["key"] == "employee_details")["error"], "Bad schedule")
        # ...and the retry continues without creating a second user.
        result = self._convert()
        self.assertIsNone(result["stopped_at"])
        self.assertEqual(db["users"].count_documents({"employee_id": "EMP900"}), 1)
        self.assertEqual(self._app()["stage"], "joined")

    def test_salary_step_is_optional_and_non_blocking(self):
        _sent, token = self._send()
        self._accept(token)
        self._complete_preboarding(token)
        with patch("app.payroll.upsert_salary_profile", side_effect=HTTPException(422, "Payroll locked")):
            result = self._convert()
        steps = {step["key"]: step for step in result["steps"]}
        self.assertEqual(steps["salary"]["status"], "failed")
        self.assertEqual(steps["finalize"]["status"], "done")
        self.assertEqual(self._app()["stage"], "joined")

    # ------------------------------------------------------------------ review fixes (2026-12-23)
    def test_fix1_retry_context_returns_the_created_login_details(self):
        _sent, token = self._send()
        self._accept(token)
        self._complete_preboarding(token)
        with patch("app.employee_details.save_employee_details", side_effect=HTTPException(422, "Bad schedule")):
            self._convert(role="HR Manager")
        context = conversion.conversion_context(self.app_id, self.hr)
        # The UI pre-fills these after a reload, so the locked fields are valid on retry.
        self.assertEqual((context["conversion"]["employee_id"], context["conversion"]["work_email"], context["conversion"]["role"]),
                         ("EMP900", "anitha@example.com", "HR Manager"))

    def test_fix2_retry_never_uses_a_different_employee_id(self):
        _sent, token = self._send()
        self._accept(token)
        self._complete_preboarding(token)
        with patch("app.payroll.upsert_salary_profile", side_effect=HTTPException(422, "Payroll locked")):
            self._convert()
        db["candidate_applications"].update_one({"_id": ObjectId(self.app_id)}, {"$unset": {"conversion.steps.salary": "", "conversion.steps.documents": "", "conversion.steps.finalize": "", "conversion.completed_at": ""}})
        # A retry that (wrongly) sends an existing employee's ID must not touch that employee.
        self._convert(employee_id="EM001")
        salary_collection = next(name for name in db.list_collection_names() if "salar" in name)
        self.assertIsNone(db[salary_collection].find_one({"employee_id": "EM001"}))
        self.assertIsNotNone(db[salary_collection].find_one({"employee_id": "EMP900"}))

    def test_fix3_moving_back_before_selection_withdraws_the_offer(self):
        sent, token = self._send()
        applications.move_application(self.app_id, ApplicationMovePayload(stage="interview", remark="Re-check technical depth"), self.hr)
        self.assertEqual(db["offers"].find_one({"_id": ObjectId(sent["id"])})["status"], "withdrawn")
        self.assertEqual(self._err(self._accept, token).status_code, 404)
        self.assertEqual(self._err(self._convert).status_code, 409)

    def test_fix4_only_hr_admin_can_convert(self):
        admin = {"_id": ObjectId(), "name": "Root", "role": "Administrator", "is_active": True, "employee_id": "AD001",
                 "work_email": "root@co.test", "mobile": "9000099991"}
        db["users"].insert_one(dict(admin))
        _sent, token = self._send()
        self._accept(token)
        self._complete_preboarding(token)
        context = conversion.conversion_context(self.app_id, admin)
        self.assertFalse(context["ready"])
        self.assertTrue(any("HR Admin" in item for item in context["blockers"]))
        with self.assertRaises(HTTPException) as ctx:
            conversion.convert_to_employee(self.app_id, ConvertPayload(employee_id="EMP901", work_email="anitha@example.com"), admin, authorization=self.auth)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIsNone(db["users"].find_one({"employee_id": "EMP901"}))

    def test_fix5_hr_verified_documents_count_without_candidate_submit(self):
        _sent, token = self._send()
        self._accept(token)
        preboarding.portal_save_details(token, PreboardingDetails(**DETAILS))
        record = db["preboarding"].find_one({"application_id": ObjectId(self.app_id)})
        pid = str(record["_id"])
        for item in common.PREBOARDING_DOCUMENTS:
            if item["required"]:
                # HR uploads the copies handed over in person; the candidate never presses Submit.
                asyncio.run(preboarding.hr_upload_document(pid, item["key"], UploadFile(file=io.BytesIO(b"%PDF-1.4"), filename="doc.pdf"), self.hr))
                result = preboarding.review_document(pid, item["key"], ReviewPayload(decision="verify"), self.hr)
        self.assertEqual(result["status"], "verified")
        self.assertTrue(conversion.conversion_context(self.app_id, self.hr)["documents_verified"])
        # Reopening still hands the record back to the candidate for edits.
        self.assertEqual(preboarding.reopen_preboarding(pid, self.hr)["status"], "in_progress")
        preboarding.portal_save_details(token, PreboardingDetails(city="Coimbatore"))
        # The candidate's changes now wait for HR to confirm them (review fix 2, #1).
        self.assertEqual(preboarding.portal_submit(token)["status"], "submitted")
        self.assertEqual(preboarding.confirm_preboarding(pid, self.hr)["status"], "verified")

    # ------------------------------------------------------------------ review fixes, round 2 (2026-12-23)
    def test_r2_fix1_reopened_changes_need_hr_confirmation(self):
        _sent, token = self._send()
        self._accept(token)
        pid = self._complete_preboarding(token)
        preboarding.reopen_preboarding(pid, self.hr)
        self.assertEqual(self._err(preboarding.confirm_preboarding, pid, self.hr).status_code, 409)  # not resubmitted yet
        preboarding.portal_save_details(token, PreboardingDetails(bank_account_number="99990000111122"))
        self.assertEqual(preboarding.portal_submit(token)["status"], "submitted")
        view = preboarding.get_preboarding(self.app_id, self.hr)
        self.assertTrue(view["awaiting_confirmation"])
        self.assertEqual(view["changed_fields"], ["Bank account number"])
        # Unchecked bank details must not flow into payroll.
        self.assertFalse(conversion.conversion_context(self.app_id, self.hr)["documents_verified"])
        self.assertEqual(self._err(self._convert).status_code, 409)
        self.assertEqual(self._err(preboarding.confirm_preboarding, pid, self.hod).status_code, 403)
        self.assertEqual(preboarding.confirm_preboarding(pid, self.hr)["status"], "verified")

    def test_r2_fix2_revising_a_sent_offer_keeps_it_until_the_revision_is_sent(self):
        sent, token = self._send()
        over = offers.create_offer(self.app_id, self._offer_payload(annual=1500000), self.hr)
        self.assertEqual(db["offers"].find_one({"_id": ObjectId(sent["id"])})["status"], "sent")
        self.assertEqual(offers.portal_home(token)["offer"]["version"], 1)  # candidate's link still works
        self.assertEqual(offers.list_offers(self.app_id, self.hr)["held_offer_id"], sent["id"])
        offers.approve_offer(over["id"], ApprovalPayload(decision="reject", remark="Too high"), self.hod)
        self.assertEqual(offers.portal_home(token)["offer"]["status"], "sent")  # HOD rejection leaves v1 intact
        # A new revision that is actually sent replaces v1.
        v3 = offers.create_offer(self.app_id, self._offer_payload(annual=1080000), self.hr)
        sent3 = offers.send_offer(v3["id"], self.hr)
        self.assertEqual(self._err(offers.portal_home, token).status_code, 404)
        self.assertEqual(db["offers"].find_one({"_id": ObjectId(sent["id"])})["status"], "superseded")
        self.assertEqual(offers.portal_home(sent3["portal_url"].split("token=")[1])["offer"]["version"], 3)

    def test_r2_fix2_accepting_the_held_offer_retires_the_pending_revision(self):
        _sent, token = self._send()
        draft = offers.create_offer(self.app_id, self._offer_payload(annual=1000000), self.hr)
        self._accept(token)
        self.assertEqual(db["offers"].find_one({"_id": ObjectId(draft["id"])})["status"], "superseded")
        self.assertEqual(self._err(offers.send_offer, draft["id"], self.hr).status_code, 409)

    def test_r2_fix3_and_fix5_preboarding_locked_after_conversion_and_hidden_from_hod(self):
        _sent, token = self._send()
        self._accept(token)
        pid = self._complete_preboarding(token)
        hod_view = preboarding.get_preboarding(self.app_id, self.hod)
        self.assertEqual(hod_view["details"], {})  # progress only
        self.assertFalse(hod_view["is_hr"])
        self._convert()
        upload = UploadFile(file=io.BytesIO(b"%PDF-1.4"), filename="pan.pdf")
        self.assertEqual(self._err(asyncio.run, preboarding.hr_upload_document(pid, "pan", upload, self.hr)).status_code, 409)
        self.assertEqual(self._err(preboarding.review_document, pid, "pan", ReviewPayload(decision="verify"), self.hr).status_code, 409)
        self.assertEqual(self._err(preboarding.reopen_preboarding, pid, self.hr).status_code, 409)
        view = preboarding.get_preboarding(self.app_id, self.hr)
        self.assertEqual((view["is_hr"], view["can_review"]), (True, False))  # HR can still look

    def test_r2_fix7_invalid_approvers_fail_before_anything_is_created(self):
        admin = {"_id": ObjectId(), "name": "Root", "role": "Administrator", "is_active": True, "employee_id": "AD001",
                 "work_email": "root@co.test", "mobile": "9000099991"}
        db["users"].insert_one(dict(admin))
        _sent, token = self._send()
        self._accept(token)
        self._complete_preboarding(token)
        options = conversion.conversion_context(self.app_id, self.hr)["approver_options"]
        self.assertNotIn(str(admin["_id"]), [item["id"] for item in options["hr_admins"]])
        self.assertEqual([item["id"] for item in options["hods"]], [str(self.hod["_id"])])
        error = self._err(self._convert, hr_admin_id=str(admin["_id"]))
        self.assertEqual(error.status_code, 422)
        self.assertIn("HR Admin", error.detail)
        self.assertIsNone(db["users"].find_one({"employee_id": "EMP900"}))
        self.assertEqual(self._app().get("conversion", {}).get("steps"), None)


if __name__ == "__main__":
    unittest.main()
