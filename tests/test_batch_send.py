"""One attended confirmation for an exact batch, using SQLite and a fake SMTP transport."""
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import commands
import domain
import draft_review
import mail
import plugin_settings
import setup
import storage
import tools


class BatchSendTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        storage.set_data_dir(Path(tmp))
        self.addCleanup(storage.set_data_dir, None)
        self.addCleanup(commands.bind, None)
        self.addCleanup(mail.set_transport_for_tests, None)
        self.enterContext(patch.object(plugin_settings, "_native_settings_entry", return_value={}))
        self.enterContext(patch.object(commands, "_secrets", return_value=("sales@example.test", "dummy", "")))
        demo = json.loads(tools.import_customers({"seed_demo": True}))
        self.business = demo["business_id"]
        with storage.unit_of_work() as conn:
            plugin_settings.save_wizard_account(conn, self.business, {
                "host": "smtp.example.test", "port": 465, "security": "tls",
                "from_address": "sales@example.test", "from_name": "Sales", "signature_text": "Sales team",
            })
        self.first = self.draft("one")
        self.second = self.draft("two")
        self.messages = []
        self.questions = []
        self.answer = "send"
        self.after_prompt = lambda: None
        self.after_message = lambda: (250, False)
        commands.bind(self)
        mail.set_transport_for_tests(self.capture)

    def draft(self, label, business=None, recipient=None):
        business = self.business if business is None else business
        email = recipient or f"{label}@example.test"
        with storage.unit_of_work() as conn:
            lead = storage.save_lead(conn, business, {"company": label, "email": email,
                                     "source_url": "https://example.test", "evidence": "Trade services"},
                                     {"decision": "qualified", "email": domain.normalize_email(email),
                                      "phone": {"digits": "", "valid": False}, "unknowns": [], "score": 90,
                                      "reasons": [], "gates": {}})
            return storage.save_draft(conn, business, {
                "lead_id": lead["id"], "channel": "email", "recipient": email, "subject": f"Hello {label}",
                "body": f"Proposal for {label}", "cta": "Reply if useful", "template_version": "test",
                "idempotency_key": label,
            })[0]

    def capture(self, account, username, password, message):
        self.messages.append(message)
        return self.after_message()

    def ask_choice(self, question, choices):
        self.questions.append((question, choices))
        self.after_prompt()
        return self.answer

    def prepare(self, **overrides):
        args = {"business_id": self.business, "draft_ids": [self.first["id"], self.second["id"]]}
        return json.loads(commands.prepare_batch({**args, **overrides}))

    def send_batch(self, batch):
        return json.loads(commands.slash_send_batch(batch["command"].split(" ", 1)[1]))

    def single_args(self):
        with storage.read_only() as conn:
            account = draft_review.effective_account(conn, self.business)
            _, preview = draft_review.prepare_message(conn, self.first, account)
        return f"{self.first['id']} {preview['revision']}"

    def choose_research_only(self):
        result = setup.save({"action": "skip_mail", "business_id": self.business})
        self.assertTrue(result["mail"]["research_only"], result)

    def delivery_count(self):
        with storage.read_only() as conn:
            return conn.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0]

    def test_batch_preparation_does_not_send_and_one_confirmation_sends_exact_messages(self):
        third = self.draft("three")
        pdf = b"%PDF-1.4\nTrade brochure\n%%EOF\n"
        with storage.unit_of_work() as conn:
            attachment = draft_review.attachment_from_upload("Trade brochure.pdf", base64.b64encode(pdf).decode())
            storage.add_draft_attachment(conn, self.first["id"], attachment)
        batch = self.prepare(draft_ids=[self.first["id"], self.second["id"], third["id"]])
        self.assertTrue(batch["ok"], batch)
        self.assertEqual(len(batch["samples"]), 2)
        self.assertEqual(batch["samples"][0]["body"], "Proposal for one\n\nSales team\n")
        self.assertEqual(self.delivery_count(), 0)
        self.assertEqual(self.questions, [])
        result = self.send_batch(batch)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["smtp_accepted_count"], 3)
        self.assertEqual(len(self.questions), 1)
        self.assertIn("three@example.test", self.questions[0][0])
        self.assertEqual([str(m["To"]) for m in self.messages], ["one@example.test", "two@example.test", "three@example.test"])
        self.assertEqual(self.messages[0].get_body(preferencelist=("plain",)).get_content(), batch["samples"][0]["body"])
        [attachment] = self.messages[0].iter_attachments()
        self.assertEqual(attachment.get_filename(), batch["samples"][0]["attachments"][0]["name"])
        self.assertEqual(attachment.get_payload(decode=True), pdf)
        self.assertEqual(self.delivery_count(), 3)
        self.assertFalse(self.send_batch(batch)["ok"])
        self.assertEqual(len(self.messages), 3)
        self.assertEqual(len(self.questions), 1)

    def test_model_tool_cannot_confirm_or_replace_draft_ids(self):
        self.assertEqual(self.prepare(human_confirmed=True)["code"], "bad_batch")
        batch = self.prepare()
        old_ids = batch["command"].rsplit(" ", 1)[1]
        cmd = batch["command"].replace(old_ids, f"{self.first['id']},{self.draft('replacement')['id']}")
        self.assertEqual(self.send_batch({"command": cmd})["code"], "stale_batch")
        self.assertEqual(self.questions, [])
        self.assertEqual(self.messages, [])

    def test_missing_or_denied_host_confirmation_sends_nothing(self):
        batch = self.prepare()
        commands.bind(None)
        self.assertEqual(self.send_batch(batch)["code"], "host_approval_unavailable")
        commands.bind(self)
        self.answer = "cancel"
        self.assertEqual(self.send_batch(batch)["code"], "host_declined")
        self.assertEqual(self.messages, [])
        self.assertEqual(self.delivery_count(), 0)

    def test_actual_hermes_choice_bridge_fails_closed_without_attended_context(self):
        from types import SimpleNamespace
        from hermes_cli.plugin_choices import ask_choice, bind_asker

        batch = self.prepare()
        commands.bind(SimpleNamespace(ask_choice=ask_choice))
        self.assertEqual(self.send_batch(batch)["code"], "host_approval_unavailable")
        self.assertEqual(self.messages, [])
        with bind_asker(self.ask_choice):
            self.assertEqual(self.send_batch(batch)["smtp_accepted_count"], 2)
        self.assertEqual(len(self.questions), 1)

    def test_content_change_during_prompt_blocks_whole_batch(self):
        batch = self.prepare()

        def modify():
            with storage.unit_of_work() as conn:
                conn.execute("UPDATE drafts SET body=? WHERE id=?", ("Unreviewed text", self.second["id"]))

        self.after_prompt = modify
        self.assertEqual(self.send_batch(batch)["code"], "stale_batch")
        self.assertEqual(self.messages, [])
        self.assertEqual(self.delivery_count(), 0)

    def test_suppression_during_prompt_blocks_whole_batch(self):
        batch = self.prepare()

        def suppress():
            with storage.unit_of_work() as conn:
                storage.add_suppression(conn, self.business, self.second["recipient"], "opt-out")

        self.after_prompt = suppress
        self.assertEqual(self.send_batch(batch)["code"], "suppressed")
        self.assertEqual(self.messages, [])
        self.assertEqual(self.delivery_count(), 0)

    def test_partial_delivery_stops_after_unknown_outcome_and_does_not_retry(self):
        batch = self.prepare()

        def fail():
            raise OSError("Connection lost")

        self.after_message = fail
        result = self.send_batch(batch)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stopped"]["code"], "smtp_unknown")
        self.assertEqual(result["not_attempted"], [self.second["id"]])
        self.assertEqual(self.delivery_count(), 1)
        self.assertFalse(self.send_batch(batch)["ok"])
        self.assertEqual(len(self.messages), 1)
        alternate = self.draft("alternate", recipient=self.first["recipient"])
        self.assertEqual(self.prepare(draft_ids=[alternate["id"], self.second["id"]])["code"], "repeated_contact")

    def test_next_recipient_is_rechecked_between_messages(self):
        batch = self.prepare()

        def first_accepted_then_opt_out():
            with storage.unit_of_work() as conn:
                storage.add_suppression(conn, self.business, self.second["recipient"], "opt-out")
            return 250, False

        self.after_message = first_accepted_then_opt_out
        result = self.send_batch(batch)
        self.assertEqual(result["smtp_accepted_count"], 1)
        self.assertEqual(result["stopped"]["code"], "suppressed")
        self.assertEqual(self.delivery_count(), 1)
        self.assertEqual(len(self.messages), 1)

    def test_research_only_brand_is_blocked_even_with_saved_transport(self):
        with storage.unit_of_work() as conn:
            business = storage.get_business(conn, self.business)
            profile = {**business["profile"], "mail": {"research_only": True}}
            conn.execute("UPDATE businesses SET profile_json=? WHERE id=?", (json.dumps(profile), self.business))
        self.assertEqual(self.prepare()["code"], "research_only")
        self.assertEqual(self.messages, [])

    def test_single_send_research_only_blocks_before_prompt(self):
        args = self.single_args()
        self.choose_research_only()
        result = json.loads(commands.slash_send(args))
        self.assertEqual(result.get("code"), "research_only", result)
        self.assertEqual(self.questions, [])
        self.assertEqual(self.messages, [])
        self.assertEqual(self.delivery_count(), 0)

    def test_single_send_rechecks_research_only_after_confirmation(self):
        args = self.single_args()
        self.after_prompt = self.choose_research_only
        result = json.loads(commands.slash_send(args))
        self.assertEqual(result.get("code"), "research_only", result)
        self.assertEqual(len(self.questions), 1)
        self.assertEqual(self.messages, [])
        self.assertEqual(self.delivery_count(), 0)

    def test_batch_rechecks_research_only_after_confirmation(self):
        batch = self.prepare()
        self.after_prompt = self.choose_research_only
        self.assertEqual(self.send_batch(batch)["code"], "research_only")
        self.assertEqual(self.messages, [])
        self.assertEqual(self.delivery_count(), 0)

    def test_duplicate_recipient_cross_brand_and_cap_are_refused(self):
        duplicate = self.draft("duplicate", recipient=self.first["recipient"])
        self.assertEqual(self.prepare(draft_ids=[self.first["id"], duplicate["id"]])["code"], "duplicate_recipient")
        other = json.loads(tools.onboard_business({"name": "Other brand", "offer": "Trade fixtures",
                                                  "offer_short": "Fixtures", "default_cta": "Reply"}))["business"]["id"]
        foreign = self.draft("foreign", business=other)
        self.assertEqual(self.prepare(draft_ids=[self.first["id"], foreign["id"]])["code"], "draft_not_found")
        with patch.object(storage, "recent_delivery_count", return_value=mail.DAILY_CAP - 1):
            self.assertEqual(self.prepare()["code"], "rate_limited")
        self.assertEqual(self.messages, [])
