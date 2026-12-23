"""Integration tests for Employee Documents (Phase 1: backend, access rules, pre-boarding import)."""

import asyncio
import inspect
import io
import os
import unittest
from datetime import date, timedelta
from unittest.mock import patch

os.environ.setdefault("MONGODB_DATABASE", "hrms_documents_test")

from bson import Binary, ObjectId  # noqa: E402
from fastapi import HTTPException, UploadFile  # noqa: E402

from app import employee_documents as docs  # noqa: E402
from app import notifications  # noqa: E402
from app.db.mongodb import client, db  # noqa: E402
from app.employee_documents import DocumentMeta, ReviewPayload  # noqa: E402

PDF = b"%PDF-1.4 test document"
PNG = b"\x89PNG\r\n\x1a\n rest"


class EmployeeDocumentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not db.name.endswith("_test"):
            raise unittest.SkipTest(f"Refusing to run against database {db.name!r}; use a *_test database.")
        try:
            client.admin.command("ping")
        except Exception as exc:  # noqa: BLE001
            raise unittest.SkipTest(f"MongoDB is not reachable: {exc}")
        client.drop_database(db.name)
        docs.ensure_employee_document_indexes()

    @classmethod
    def tearDownClass(cls):
        if db.name.endswith("_test"):
            client.drop_database(db.name)

    def setUp(self):
        for name in db.list_collection_names():
            if not name.startswith("system."):
                db[name].delete_many({})

        def user(name, role):
            record = {"_id": ObjectId(), "name": name, "role": role, "is_active": True, "employee_id": name[:3].upper()}
            db["users"].insert_one(dict(record))
            return record

        self.hr = user("Priya", "HR Admin")
        self.hr2 = user("Meena", "HR Admin")
        self.emp = user("Arun", "Employee")
        self.other = user("Bala", "Employee")
        self.manager = user("Kumar", "Reporting Manager")
        self.notify = patch.object(docs, "create_system_notification", autospec=True).start()
        self.addCleanup(patch.stopall)

    # ------------------------------------------------------------------ helpers
    def _upload(self, actor, owner=None, content=PDF, name="doc.pdf", **meta):
        meta.setdefault("category", "identity")
        meta.setdefault("doc_type", "aadhaar")
        return docs.save_upload(owner or actor, actor, content, name, DocumentMeta(**meta))

    def _err(self, fn, *args, **kwargs):
        with self.assertRaises(HTTPException) as ctx:
            fn(*args, **kwargs)
        return ctx.exception

    def _verify(self, doc_id, actor=None):
        return docs.review_document(doc_id, ReviewPayload(decision="verify"), actor or self.hr)

    # ------------------------------------------------------------------ tests
    def test_employee_upload_waits_for_verification_and_masks_id_number(self):
        row = self._upload(self.emp, id_number="2345 6789 1234")
        self.assertEqual(row["status"], "uploaded")
        self.assertEqual(row["id_number_masked"], "XXXX XXXX 1234")
        stored = db["employee_documents"].find_one({"_id": ObjectId(row["id"])})
        self.assertNotIn("234567891234", str(stored))
        self.assertNotIn("file_id", row)
        self.assertNotIn("history", row)  # employees do not see the audit trail

        verified = self._verify(row["id"])
        self.assertEqual(verified["status"], "verified")
        listing = docs.list_documents(str(self.emp["_id"]), self.emp)
        aadhaar = next(item for item in listing["checklist"] if item["key"] == "aadhaar")
        self.assertEqual(aadhaar["status"], "verified")
        self.assertFalse(listing["mandatory_complete"])

    def test_access_is_limited_to_self_and_hr_admin(self):
        row = self._upload(self.emp)
        for outsider in (self.other, self.manager):
            self.assertEqual(self._err(docs.list_documents, str(self.emp["_id"]), outsider).status_code, 403)
            self.assertEqual(self._err(docs.open_document_file, row["id"], outsider).status_code, 403)
            self.assertEqual(self._err(self._upload, outsider, owner=self.emp).status_code, 403)
        self.assertEqual(len(docs.list_documents(str(self.emp["_id"]), self.hr)["documents"]), 1)
        self.assertEqual(self._err(docs.get_pending_documents, 200, self.emp).status_code, 403)

    def test_invalid_details_and_files_are_refused(self):
        self.assertEqual(self._err(self._upload, self.emp, content=b"not a pdf").status_code, 422)
        self.assertEqual(self._err(self._upload, self.emp, content=PNG, name="renamed.pdf").status_code, 422)
        self.assertEqual(self._err(self._upload, self.emp, content=b"%PDF-" + b"0" * (5 * 1024 * 1024)).status_code, 413)
        for meta in (
            dict(category="identity", doc_type="pan", id_number="12345"),
            dict(category="education", doc_type="aadhaar"),
            dict(category="experience", doc_type="experience_letter"),
            dict(category="education", doc_type="other_certificate"),
            dict(category="identity", doc_type="passport", issue_date=date.today() + timedelta(days=1)),
            dict(category="education", doc_type="ug", id_number="ABCDE1234F"),
        ):
            with self.assertRaises(HTTPException) as ctx:
                docs._parse_meta(**meta)
            self.assertEqual(ctx.exception.status_code, 422, meta)

    def test_rejected_document_is_replaced_by_reupload(self):
        first = self._upload(self.emp, category="identity", doc_type="pan", id_number="abcde1234f")
        self.assertEqual(first["id_number_masked"], "XXXXXX234F")
        self.assertEqual(self._err(docs.review_document, first["id"], ReviewPayload(decision="reject"), self.hr).status_code, 422)
        rejected = docs.review_document(first["id"], ReviewPayload(decision="reject", remark="Blurred copy"), self.hr)
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["remark"], "Blurred copy")

        second = self._upload(self.emp, category="identity", doc_type="pan")
        active = list(db["employee_documents"].find({"user_id": str(self.emp["_id"]), "doc_type": "pan"}))
        self.assertEqual([str(r["_id"]) for r in active], [second["id"]])
        self.assertEqual(db["employee_document_files.files"].count_documents({}), 1)
        self.assertEqual([h["action"] for h in active[0]["history"]], ["uploaded", "rejected", "uploaded"])

    def test_verified_document_is_archived_only_when_new_version_is_verified(self):
        old = self._verify(self._upload(self.emp, category="photo", doc_type="photo", content=PNG, name="me.png")["id"])
        self.assertFalse(old["can_delete"])
        self.assertEqual(self._err(docs.delete_document, old["id"], self.emp).status_code, 409)

        new = self._upload(self.emp, category="photo", doc_type="photo", content=PNG, name="me2.png")
        self.assertTrue(new["replaces_verified"])
        listing = docs.list_documents(str(self.emp["_id"]), self.emp)["documents"]
        self.assertEqual({d["status"] for d in listing}, {"verified", "uploaded"})

        self._verify(new["id"])
        mine = docs.list_documents(str(self.emp["_id"]), self.emp)["documents"]
        self.assertEqual([d["id"] for d in mine], [new["id"]])
        self.assertEqual(self._err(docs.open_document_file, old["id"], self.emp).status_code, 404)

        hr_view = docs.list_documents(str(self.emp["_id"]), self.hr, include_archived=True)["documents"]
        archived = next(d for d in hr_view if d["id"] == old["id"])
        self.assertEqual(archived["state"], "archived")
        self.assertEqual(archived["superseded_by"], new["id"])
        record, content = docs.open_document_file(old["id"], self.hr)
        self.assertEqual(content, PNG)

    def test_multiple_education_and_experience_documents(self):
        self._upload(self.emp, category="education", doc_type="class_10")
        self._upload(self.emp, category="education", doc_type="class_12")
        ug = self._upload(self.emp, category="education", doc_type="ug", title="B.E. CSE")
        self._upload(self.emp, category="experience", doc_type="experience_letter", employer="Acme Ltd")
        self._upload(self.emp, category="experience", doc_type="relieving_letter", employer="Acme Ltd")
        self.assertEqual(len(docs.list_documents(str(self.emp["_id"]), self.emp)["documents"]), 5)

        self._verify(ug["id"])
        newer = self._upload(self.emp, category="education", doc_type="ug", title="B.E. CSE (corrected)", replaces=ug["id"])
        self.assertTrue(newer["replaces_verified"])
        self.assertEqual(newer["lineage"], ug["lineage"])
        other_category = self._err(self._upload, self.emp, category="other", doc_type="other", title="X", replaces=ug["id"])
        self.assertEqual(other_category.status_code, 422)
        self.assertEqual(self._err(self._upload, self.other, category="education", doc_type="ug", replaces=ug["id"]).status_code, 404)

    def test_review_rules(self):
        own = self._upload(self.hr, category="identity", doc_type="aadhaar")
        self.assertEqual(self._err(self._verify, own["id"], self.hr).status_code, 403)
        self.assertEqual(self._verify(own["id"], self.hr2)["status"], "verified")
        self.assertEqual(self._err(self._verify, own["id"], self.hr2).status_code, 409)

        row = self._upload(self.emp)
        self.assertEqual(self._err(self._verify, row["id"], self.manager).status_code, 403)
        hr_upload = self._upload(self.hr, owner=self.emp, category="bank_proof", doc_type="bank_proof")
        self.assertEqual(hr_upload["uploaded_by_role"], "hr")
        self.assertEqual(hr_upload["status"], "uploaded")

        queue = docs.get_pending_documents(200, self.hr)
        self.assertEqual(queue["count"], 2)
        self.assertEqual(queue["documents"][0]["employee"]["name"], "Arun")

    def test_delete_and_access_log(self):
        row = self._upload(self.emp)
        docs.open_document_file(row["id"], self.emp)
        docs.open_document_file(row["id"], self.hr)
        docs.delete_document(row["id"], self.emp)
        self.assertEqual(db["employee_documents"].count_documents({}), 0)
        self.assertEqual(db["employee_document_files.files"].count_documents({}), 0)
        log = docs.get_access_log(str(self.emp["_id"]), 200, self.hr)["entries"]
        self.assertEqual([entry["action"] for entry in log], ["deleted", "viewed", "viewed"])
        self.assertEqual(log[1]["actor_role"], "HR Admin")
        self.assertEqual(self._err(docs.get_access_log, str(self.emp["_id"]), 200, self.emp).status_code, 403)

    def test_preboarding_documents_are_imported_once(self):
        candidate_id = ObjectId()
        files = {}
        for key, content in (("aadhaar", PDF), ("education", PDF), ("experience", PDF), ("photo", PNG)):
            files[key] = db["candidate_files"].insert_one({
                "candidate_id": candidate_id, "kind": f"preboarding:{key}", "file_name": f"{key}.pdf",
                "content_type": "application/pdf", "size": len(content), "data": Binary(content),
                "employee_user_id": str(self.emp["_id"]),
            }).inserted_id
        stale = db["candidate_files"].insert_one({
            "candidate_id": candidate_id, "kind": "preboarding:pan", "file_name": "old.pdf", "data": Binary(PDF),
            "employee_user_id": str(self.emp["_id"]),
        }).inserted_id
        db["preboarding"].insert_one({"candidate_id": candidate_id, "documents": {
            "aadhaar": {"status": "verified", "file_id": files["aadhaar"], "reviewed_by": str(self.hr["_id"])},
            "education": {"status": "verified", "file_id": files["education"]},
            "experience": {"status": "uploaded", "file_id": files["experience"]},
            "photo": {"status": "rejected", "file_id": files["photo"], "remark": "Too dark"},
            "pan": {"status": "verified", "file_id": ObjectId()},
        }})
        self.assertEqual(docs.import_preboarding_documents(), 4)
        self.assertEqual(docs.import_preboarding_documents(), 0)
        self.assertFalse(db["employee_documents"].find_one({"source.candidate_file_id": stale}))

        listing = docs.list_documents(str(self.emp["_id"]), self.hr)
        by_type = {d["doc_type"]: d for d in listing["documents"]}
        self.assertEqual(by_type["aadhaar"]["status"], "verified")
        self.assertEqual(by_type["other_certificate"]["title"], "Highest education certificate")
        self.assertEqual(by_type["photo"]["remark"], "Too dark")
        self.assertEqual(by_type["experience_letter"]["source"], "preboarding")
        checklist = {row["key"]: row["status"] for row in listing["checklist"]}
        self.assertEqual(checklist, {"photo": "rejected", "aadhaar": "verified", "pan": "missing",
                                     "education": "verified", "bank_proof": "missing"})
        _, content = docs.open_document_file(by_type["aadhaar"]["id"], self.emp)
        self.assertEqual(content, PDF)

    def _recipients(self):
        return [(call.kwargs["user_ids"], call.kwargs["title"]) for call in self.notify.call_args_list]

    def test_notifications(self):
        # No HR Admin assigned: every HR Admin hears about the upload.
        row = self._upload(self.emp)
        ids, title = self._recipients()[-1]
        self.assertEqual(set(ids), {str(self.hr["_id"]), str(self.hr2["_id"])})
        self.assertIn("Arun", title)
        # The link is sent only where the notification service supports one.
        if "action_url" in inspect.signature(notifications.create_system_notification).parameters:
            self.assertEqual(self.notify.call_args.kwargs["action_url"], "/documents")
        else:
            self.assertNotIn("action_url", self.notify.call_args.kwargs)

        # Assigned HR Admin only.
        db["users"].update_one({"_id": self.emp["_id"]}, {"$set": {"hr_admin_id": str(self.hr2["_id"])}})
        self._upload(self.emp, category="identity", doc_type="pan")
        self.assertEqual(self._recipients()[-1][0], [str(self.hr2["_id"])])

        docs.review_document(row["id"], ReviewPayload(decision="reject", remark="Blurred"), self.hr)
        ids, title = self._recipients()[-1]
        self.assertEqual((ids, title), ([str(self.emp["_id"])], "Please re-upload a document"))
        self.assertIn("Blurred", self.notify.call_args.kwargs["message"])

        hr_row = self._upload(self.hr, owner=self.emp, category="bank_proof", doc_type="bank_proof")
        self.assertEqual(self._recipients()[-1][0], [str(self.emp["_id"])])
        self._verify(hr_row["id"])
        self.assertEqual(self._recipients()[-1], ([str(self.emp["_id"])], "Document verified"))

        # A failing notification never breaks the action.
        self.notify.side_effect = RuntimeError("mail server down")
        self.assertEqual(self._upload(self.emp, category="photo", doc_type="photo", content=PNG, name="p.png")["status"], "uploaded")

    def test_upload_route_reads_form_and_file(self):
        upload = UploadFile(file=io.BytesIO(PDF), filename="pan.pdf")
        row = asyncio.run(docs.upload_my_document(
            file=upload, category="identity", doc_type="pan", title=None, employer=None, id_number="ABCDE1234F",
            issue_date=None, expiry_date=None, replaces=None, user=self.emp))
        self.assertEqual(row["doc_type"], "pan")
        refused = UploadFile(file=io.BytesIO(PDF), filename="x.pdf")
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(docs.upload_employee_document(
                str(self.other["_id"]), file=refused, category="identity", doc_type="pan", title=None, employer=None,
                id_number=None, issue_date=None, expiry_date=None, replaces=None, user=self.emp))
        self.assertEqual(ctx.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
