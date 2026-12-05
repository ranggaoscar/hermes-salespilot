"""Draft review uses the real plugin routes, SQLite and MIME, with no SMTP I/O."""
from __future__ import annotations

import base64
import json
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from hermes_cli.plugin_host_http_auth import with_hosted_admission

import commands
import mail
import plugin_settings
import storage
import tools
from dashboard.plugin_api import router

PDF = b"%PDF-1.4\nexample brochure\n%%EOF\n"


def call(fn, args):
    return json.loads(fn(args))


class DraftPreviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        storage.set_data_dir(Path(tmp.name))
        self.addCleanup(storage.set_data_dir, None)
        self.addCleanup(commands.bind, None)
        self.addCleanup(mail.set_transport_for_tests, None)
        app = FastAPI()
        app.include_router(router)
        self.app = app
        self.client = TestClient(with_hosted_admission(app, True))
        self.addCleanup(self.client.close)
        demo = call(tools.import_customers, {"seed_demo": True})
        self.scope = {"business_id": demo["business_id"],
                      "lead_id": next(p["id"] for p in demo["prospects"] if p["decision"] == "qualified")}
        draft = self.client.post("/draft", json=self.scope).json()["draft"]
        self.scope["draft_id"] = draft["id"]
        self.account = {"business_id": self.scope["business_id"], "host": "smtp.example.test", "port": 465,
                        "security": "tls", "from_address": "sales@example.test", "from_name": "Cedarline Sales",
                        "signature_text": "Thanks,\nCedarline Sales"}
        self.save_account()
        self.messages = []
        self.questions = []
        mail.set_transport_for_tests(self.capture_message)
        commands.bind(self)
        self.enterContext(patch.object(commands, "_secrets", return_value=("sales@example.test", "dummy", "")))

    def capture_message(self, account, username, password, message):
        self.messages.append(BytesParser(policy=policy.default).parsebytes(message.as_bytes()))
        return 250, False

    def ask_choice(self, question, choices):
        self.questions.append(question)
        return "send"

    def save_account(self, **updates):
        with storage.unit_of_work() as conn:
            plugin_settings.save_wizard_account(conn, self.scope["business_id"], {**self.account, **updates})

    def preview(self, **scope):
        response = self.client.get("/draft/preview", params={**self.scope, **scope})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def change(self, version, **payload):
        response = self.client.post("/draft/attachments", json={**self.scope, "attachment_version": version, **payload})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def add(self, version, name="Trade brochure.pdf", content=PDF, **kwargs):
        return self.change(version, action="add", name=name, content_b64=base64.b64encode(content).decode(), **kwargs)

    def send(self, revision=""):
        return json.loads(commands.slash_send(f"{self.scope['draft_id']} {revision}"))

    def test_preview_and_confirmed_send_use_the_same_message_and_attachment_bytes(self):
        initial = self.preview()
        self.assertTrue(initial["ok"], initial)
        self.assertEqual(initial["attachments"], [])
        added = self.add(initial["attachment_version"])
        self.assertTrue(added["ok"], added)
        preview = self.preview()
        self.assertEqual(preview["attachments"][0]["name"], "Trade brochure.pdf")
        self.assertEqual(preview["attachments"][0]["size"], len(PDF))
        self.assertNotIn("content_b64", preview["attachments"][0])
        self.assertIn("Thanks,\nCedarline Sales", preview["body"])
        self.assertNotEqual(initial["revision"], preview["revision"])
        self.assertEqual(self.messages, [])
        self.assertTrue(self.send(preview["revision"])["smtp_accepted"])
        self.assertIn("Trade brochure.pdf", self.questions[0])
        [message] = self.messages
        self.assertEqual(str(message["From"]), preview["from"])
        self.assertEqual(str(message["To"]), preview["to"])
        self.assertEqual(str(message["Subject"]), preview["subject"])
        self.assertEqual(message.get_body(preferencelist=("plain",)).get_content(), preview["body"])
        [attachment] = message.iter_attachments()
        self.assertEqual(attachment.get_filename(), preview["attachments"][0]["name"])
        self.assertEqual(attachment.get_content_type(), "application/pdf")
        self.assertEqual(attachment.get_payload(decode=True), PDF)
        self.assertTrue(self.send(preview["revision"])["reused"])
        self.assertEqual(len(self.messages), 1)

    def test_changed_attachments_require_a_new_review_before_the_prompt(self):
        earlier = self.preview()
        self.assertTrue(self.add(earlier["attachment_version"])["ok"])
        self.assertEqual(self.send()["code"], "preview_required")
        self.assertEqual(self.send(earlier["revision"])["code"], "stale_preview")
        self.assertEqual(self.questions, [])
        self.assertEqual(self.messages, [])

    def test_attachment_removed_during_confirmation_prevents_smtp(self):
        self.assertTrue(self.add(self.preview()["attachment_version"])["ok"])
        before = self.preview()

        def remove_and_confirm(question, choices):
            result = self.change(before["attachment_version"], action="remove", attachment_id=before["attachments"][0]["id"])
            self.assertTrue(result["ok"], result)
            return "send"

        with patch.object(self, "ask_choice", side_effect=remove_and_confirm):
            result = self.send(before["revision"])
        self.assertEqual(result["code"], "stale_preview")
        self.assertEqual(self.preview()["attachments"], [])
        self.assertEqual(self.messages, [])
        self.assertEqual(self.client.get("/outreach", params=self.scope).json()["history"], [])

    def test_current_settings_are_bound_to_the_review(self):
        before = self.preview()
        self.save_account(from_name="Other sender name", signature_text="Updated signature")
        self.assertEqual(self.send(before["revision"])["code"], "stale_preview")
        self.assertEqual(self.messages, [])
        self.assertIn("Updated signature", self.preview()["body"])

    def test_preview_without_sender_is_readable_but_cannot_send(self):
        with storage.unit_of_work() as conn:
            conn.execute("DELETE FROM mail_settings WHERE business_id=?", (self.scope["business_id"],))
        with patch.object(plugin_settings, "_native_settings_entry", return_value={}):
            result = self.preview()
            self.assertEqual(self.send(result["revision"])["code"], "not_ready")
        self.assertTrue(result["ok"])
        self.assertEqual(result["from"], "")
        self.assertFalse(result["mail_configured"])
        self.assertEqual(self.messages, [])

    def test_review_routes_require_host_admission(self):
        before = self.preview()
        with TestClient(with_hosted_admission(self.app, False)) as client:
            headers = {"hosted_http_authenticated": "true"}
            self.assertEqual(client.get("/draft/preview", params=self.scope, headers=headers).status_code, 401)
            payload = {**self.scope, "action": "add", "name": "Brochure.pdf", "content_b64": base64.b64encode(PDF).decode(),
                       "attachment_version": before["attachment_version"]}
            self.assertEqual(client.post("/draft/attachments", json=payload, headers=headers).status_code, 401)
        self.assertEqual(self.preview()["attachments"], [])

    def test_native_settings_preview_agrees_with_registered_sender(self):
        class Ctx:
            def get_config(self, key, default):
                return settings.get(key, default)

        settings = {"smtp_host": "smtp.example.test", "from_address": "sales@example.test", "from_name": "Native sender",
                    "signature_text": "Native signature", "smtp_security": "tls", "smtp_port": 465}
        with storage.unit_of_work() as conn:
            conn.execute("DELETE FROM mail_settings WHERE business_id=?", (self.scope["business_id"],))
        with patch.object(plugin_settings, "_native_settings_entry", return_value={"settings": settings}):
            preview = self.preview()
        self.assertIn("Native sender", preview["from"])
        with patch.object(plugin_settings, "_CTX", Ctx()):
            self.assertTrue(self.send(preview["revision"])["smtp_accepted"])
        self.assertIn("Native signature", self.messages[0].get_body(preferencelist=("plain",)).get_content())

    def test_routes_reject_cross_brand_and_cross_lead_drafts(self):
        version = self.preview()["attachment_version"]
        other = call(tools.onboard_business, {"name": "Other brand", "offer": "Trade fixtures",
                                              "offer_short": "Fixtures", "default_cta": "Reply if useful."})["business"]["id"]
        for wrong in ({"business_id": other}, {"lead_id": "different_lead"}):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.preview(**wrong)["code"], "draft_not_found")
                self.assertEqual(self.add(version, **wrong)["code"], "draft_not_found")
        self.assertEqual(self.preview()["attachments"], [])

    def test_only_selected_file_bytes_and_allowed_type_are_accepted(self):
        version = self.preview()["attachment_version"]
        for name, contents in (("../brochure.pdf", PDF), ("brochure.exe", PDF), ("brochure.png", PDF),
                               ("bad\nname.pdf", PDF)):
            with self.subTest(name=name):
                self.assertEqual(self.add(version, name, contents)["code"], "bad_attachment")
        self.assertEqual(self.change(version, action="add", name="brochure.pdf", content_b64="bad!")["code"], "bad_attachment")
        self.assertEqual(self.add(version, path="C:/private.pdf")["code"], "bad_attachment_action")
        self.assertEqual(self.preview()["attachments"], [])

    def test_attachment_edit_uses_the_current_set_version(self):
        earlier = self.preview()
        self.assertTrue(self.add(earlier["attachment_version"], "Katalog Édition.pdf")["ok"])
        self.assertEqual(self.add(earlier["attachment_version"])["code"], "stale_attachments")
        preview = self.preview()
        self.assertEqual(self.add(preview["attachment_version"], "Katalog Édition.pdf")["code"], "duplicate_attachment")
        self.assertTrue(self.change(preview["attachment_version"], action="remove", attachment_id=preview["attachments"][0]["id"])["ok"])
        self.assertEqual(self.preview()["attachments"], [])

    def test_schema_six_remains_readable_before_additive_migration(self):
        with storage.unit_of_work() as conn:
            conn.execute("DROP TABLE draft_attachments")
            conn.execute("UPDATE meta SET value='6' WHERE key='schema_version'")
        panel = self.client.get("/pipeline", params=self.scope).json()
        self.assertTrue(panel["ok"], panel)
        self.assertIn(self.scope["lead_id"], {p["id"] for p in panel["prospects"]})
        before = self.preview()
        with storage.read_only() as conn:
            self.assertEqual(storage.schema_version(conn), 6)
        self.assertTrue(self.add(before["attachment_version"])["ok"])
        with storage.read_only() as conn:
            self.assertEqual(storage.schema_version(conn), 7)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_refusal_during_confirmation_stops_the_reviewed_message(self):
        before = self.preview()

        def opt_out_and_confirm(question, choices):
            with storage.unit_of_work() as conn:
                storage.set_pipeline_fields(conn, self.scope["lead_id"], pipeline_status="do_not_contact")
            return "send"

        with patch.object(self, "ask_choice", side_effect=opt_out_and_confirm):
            self.assertEqual(self.send(before["revision"])["code"], "lead_do_not_contact")
        self.assertEqual(self.messages, [])

    def test_sent_draft_cannot_be_changed(self):
        before = self.preview()
        self.assertTrue(self.send(before["revision"])["smtp_accepted"])
        self.assertTrue(self.preview()["frozen"])
        self.assertEqual(self.add(before["attachment_version"])["code"], "draft_frozen")

    def test_attachment_budgets_and_request_limit(self):
        from draft_review import MAX_FILE_BYTES, MAX_REQUEST_BYTES
        version = self.preview()["attachment_version"]
        large = PDF + b"x" * (MAX_FILE_BYTES - len(PDF))
        self.assertTrue(self.add(version, "Large.pdf", large)["ok"])
        current = self.preview()["attachment_version"]
        self.assertEqual(self.add(current, "Second.pdf", large)["code"], "attachment_limit")
        result = self.change(current, action="add", name="Over.pdf", content_b64="A" * MAX_REQUEST_BYTES)
        self.assertEqual(result["code"], "attachment_too_large")