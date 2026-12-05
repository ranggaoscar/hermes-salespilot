"""Read-only batch preparation and attended mail commands."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

try:
    from . import accounts, domain, draft_review, inbox, mail, pipeline, plugin_settings, storage
except ImportError:
    import accounts
    import domain
    import draft_review
    import inbox
    import mail
    import pipeline
    import plugin_settings
    import storage

_CTX = None
SECRET_USER = plugin_settings.SECRET_USERNAME
SECRET_PASSWORD = plugin_settings.SECRET_PASSWORD
_SECRET_ARGS = {"password", "secret", "username", "smtp_password", "smtp_username"}


def bind(ctx) -> None:
    global _CTX
    _CTX = ctx


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _fail(code: str, error: str, **extra: Any) -> str:
    body = {"ok": False, "code": code, "error": error, "sent": False, "sending_enabled": False}
    body.update(extra)
    return _dump(body)


def _secrets() -> tuple[str, str, str]:
    return plugin_settings.credentials()


def secret_flags() -> tuple[bool, bool]:
    username, password, error = _secrets()
    if error:
        return False, False
    return bool(username), bool(password)


def configure_mail(args: dict, **kwargs) -> str:
    del kwargs
    args = args or {}
    if _SECRET_ARGS.intersection(args):
        return _fail("secret_in_args", "SMTP username and password belong in Hermes secrets, not this call.")
    allowed = {"action", "business_id", "brand", "email", "reason"}
    if set(args) - allowed:
        return _fail("operator_settings_only", "SMTP transport and sender identity can only be changed in Hermes Settings or the confirmed Desktop wizard.")
    action = str(args.get("action") or "status").strip().lower()
    if action not in {"status", "check", "suppress"}:
        return _fail("operator_settings_only", "Use Hermes Settings or the confirmed Desktop wizard to configure SMTP.")
    business_id = str(args.get("business_id") or "")
    with storage.unit_of_work() as conn:
        business = storage.get_business(conn, business_id)
        if business is None:
            return _fail("missing_business", "Onboard a business first.")
        business_id = business["id"]
        if action == "suppress":
            email = str(args.get("email") or "")
            if not mail.valid_email(email):
                return _fail("bad_email", "Suppression needs one valid email.")
            storage.add_suppression(conn, business_id, email, str(args.get("reason") or "opt-out"))
            return _dump({"ok": True, "suppressed": email.lower(), "sent": False})
        if action == "status":
            current = storage.get_mail_settings(conn, business_id)
            account, source = plugin_settings.effective_account(current)
            return _dump({"ok": True, "settings": _public_settings(account), "source": source, "sent": False})
        if action == "check":
            current = storage.get_mail_settings(conn, business_id)
            account, source = plugin_settings.effective_account(current)
            if account is None:
                return _fail("mail_not_configured", "Save SMTP settings, or fill SMTP host and sender email in Settings → Plugins → SalesPilot.", source=source)
            username, password, reason = _secrets()
            if reason:
                return _fail(reason, "Hermes secret scope did not return SMTP credentials.", credentials_logged=False)
            result = mail.probe(account, username, password)
            result["sent"] = False
            result["source"] = source
            result["password_present"] = bool(password)
            result["username_present"] = bool(username)
            result["error"] = "" if result.get("ok") else "The SMTP server did not accept this connection. No email was sent."
            return _dump(result)


class _SendBlocked(Exception):
    def __init__(self, code: str, error: str):
        super().__init__(error)
        self.code = code


def _check_send(conn, draft: dict, recipient: str, *, batch: bool = False) -> None:
    business_id = draft["business_id"]
    lead = storage.get_lead(conn, draft["lead_id"])
    if lead is None or lead["business_id"] != business_id:
        raise _SendBlocked("not_ready", "The draft needs a lead in its own brand.")
    if recipient.lower() != str(lead.get("email") or "").lower() or not lead.get("email_valid"):
        raise _SendBlocked("unverified_recipient", "Recipient must be the lead's format-valid email. Nothing was sent.")
    block = pipeline.send_block_reason(lead)
    if block:
        raise _SendBlocked(block, "This prospect must not receive email now. Nothing was sent.")
    if batch and lead.get("decision") != "qualified":
        raise _SendBlocked("lead_not_qualified", "Only qualified prospects can be included in a batch.")
    if batch:
        _check_batch_brand(conn, business_id)
    if storage.is_suppressed(conn, business_id, recipient):
        raise _SendBlocked("suppressed", "That address is on the suppression list.")
    if storage.bounced_recipient(conn, business_id, recipient):
        raise _SendBlocked("recipient_bounced", "A previous message to this address bounced. Nothing was sent.")
    if storage.recent_delivery_count(conn, business_id) >= mail.DAILY_CAP:
        raise _SendBlocked("rate_limited", "Daily send cap reached. Nothing was sent.")
    if storage.recent_recipient(conn, business_id, recipient, mail.REPEAT_DAYS):
        raise _SendBlocked("repeated_contact", "That recipient was already contacted. Nothing was sent.")


def _reused(existing: dict) -> str:
    return _dump({"ok": True, "reused": True, "delivery": {**existing, "retried": False, "sent": False,
                                                             "inbox_delivery_proven": False}})


def _validate_batch(business_id, draft_ids) -> None:
    if (not isinstance(business_id, str) or not re.fullmatch(r"biz_[0-9a-f]{12}", business_id)
            or not isinstance(draft_ids, list) or not 2 <= len(draft_ids) <= mail.DAILY_CAP
            or any(not isinstance(d, str) or not re.fullmatch(r"dft_[0-9a-f]{12}", d) for d in draft_ids)
            or len(set(draft_ids)) != len(draft_ids)):
        raise _SendBlocked("bad_batch", f"Specify one business ID and 2–{mail.DAILY_CAP} distinct draft IDs.")


def _check_batch_brand(conn, business_id: str) -> dict:
    if not storage.schema_ready(conn):
        raise _SendBlocked("schema_pending", "Set up or migrate SalesPilot before preparing a batch.")
    business = storage.get_business(conn, business_id)
    if business is None:
        raise _SendBlocked("missing_business", "That SalesPilot brand was not found.")
    profile = business.get("profile") or {}
    if profile.get("research_only") or (profile.get("mail") or {}).get("research_only"):
        raise _SendBlocked("research_only", "This brand is configured for research only.")
    return business


def _batch_snapshot(conn, business_id: str, draft_ids: list[str], nonce: str) -> tuple[str, list[dict], str]:
    business = _check_batch_brand(conn, business_id)
    account = draft_review.effective_account(conn, business_id)
    if account is None:
        raise _SendBlocked("not_ready", "The batch needs operator-configured mail settings.")
    if storage.recent_delivery_count(conn, business_id) + len(draft_ids) > mail.DAILY_CAP:
        raise _SendBlocked("rate_limited", "The full batch exceeds the remaining rolling 24-hour send cap.")
    previews = []
    recipients = set()
    for draft_id in draft_ids:
        draft = storage.get_draft(conn, draft_id)
        if not draft or draft["business_id"] != business_id or draft["channel"] != "email":
            raise _SendBlocked("draft_not_found", "Each draft must be an email in this brand.")
        if storage.prior_draft_delivery(conn, business_id, draft_id):
            raise _SendBlocked("already_attempted", "A draft has an existing delivery or uncertain attempt. Prepare a new batch without it.")
        recipient = str(draft.get("recipient") or "")
        _check_send(conn, draft, recipient, batch=True)
        if recipient.lower() in recipients:
            raise _SendBlocked("duplicate_recipient", "A batch can contain only one email per address.")
        recipients.add(recipient.lower())
        _, preview = draft_review.prepare_message(conn, draft, account)
        previews.append(preview)
    name = str(business["name"])
    data = [business_id, name, nonce, [p["revision"] for p in previews]]
    return name, previews, hashlib.sha256(_dump(data).encode("utf-8")).hexdigest()


def prepare_batch(args: dict, **kwargs) -> str:
    """Expose exact draft samples and a command, not a capability to send."""
    if not isinstance(args, dict) or set(args) != {"business_id", "draft_ids"}:
        return _fail("bad_batch", "Specify only business_id and draft_ids. A tool cannot approve or send email.")
    business_id, draft_ids = args["business_id"], args["draft_ids"]
    nonce = domain.new_id("batch")
    try:
        _validate_batch(business_id, draft_ids)
        with storage.read_only() as conn:
            name, previews, digest = _batch_snapshot(conn, business_id, draft_ids, nonce)
    except _SendBlocked as exc:
        return _fail(exc.code, str(exc))
    except ValueError as exc:
        return _fail("bad_message", str(exc))
    return _dump({"ok": True, "brand": name, "business_id": business_id, "count": len(previews),
                  "samples": previews[:2], "items": [{k: p[k] for k in ("draft_id", "lead_id", "to", "subject", "attachments")} for p in previews],
                  "command": f"/salespilot-send-batch {business_id} {nonce} {digest} {','.join(draft_ids)}",
                  "requires_host_approval": True, "sent": False})


def slash_send_batch(raw_args: str) -> str:
    args = str(raw_args or "").strip().split()
    if len(args) != 4:
        return _fail("bad_batch", "Use the exact command from salespilot_prepare_batch.")
    business_id, nonce, digest, joined_ids = args
    if not re.fullmatch(r"batch_[0-9a-f]{12}", nonce) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return _fail("bad_batch", "Use the exact command from salespilot_prepare_batch.")
    draft_ids = joined_ids.split(",")
    ask = getattr(_CTX, "ask_choice", None)
    if ask is None:
        return _fail("host_approval_unavailable", "Batch sending needs an attended Hermes choice prompt.")
    try:
        _validate_batch(business_id, draft_ids)
        with storage.read_only() as conn:
            if storage.batch_confirmation_recorded(conn, business_id, digest):
                return _fail("batch_already_used", "This batch was already confirmed. Check the delivery records.")
            name, previews, actual = _batch_snapshot(conn, business_id, draft_ids, nonce)
            if digest != actual:
                return _fail("stale_batch", "The batch changed. Prepare and review it again.")
        question = f"Send {len(previews)} emails for {name} from {previews[0]['from']}?\n" + "\n".join(
            f"{p['to']} — {p['subject']} ({len(p['attachments'])} attachment(s))" for p in previews
        )
        choice = ask(question, ["send", "cancel"])
        if choice != "send":
            return _fail("host_declined" if choice else "host_approval_unavailable", "Hermes did not confirm the batch. Nothing was sent.")
        with storage.unit_of_work() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if storage.batch_confirmation_recorded(conn, business_id, digest):
                return _fail("batch_already_used", "This batch was already confirmed. Check the delivery records.")
            _, previews, current = _batch_snapshot(conn, business_id, draft_ids, nonce)
            if digest != current:
                return _fail("stale_batch", "The batch changed during confirmation. Nothing was sent.")
            storage.add_event(conn, "batch_send_confirmed", business_id, digest, {"draft_ids": draft_ids})
    except _SendBlocked as exc:
        return _fail(exc.code, str(exc))
    except ValueError as exc:
        return _fail("bad_message", str(exc))

    accepted = []
    for index, preview in enumerate(previews):
        result = json.loads(_send_confirmed(preview, business_id, batch=True))
        if not result.get("smtp_accepted"):
            return _dump({"ok": False, "smtp_accepted_count": len(accepted), "accepted": accepted,
                          "stopped": {"draft_id": preview["draft_id"], **result},
                          "not_attempted": draft_ids[index + 1:], "inbox_delivery_proven": False})
        accepted.append({"draft_id": preview["draft_id"], **result["delivery"]})
    return _dump({"ok": True, "smtp_accepted_count": len(accepted), "accepted": accepted,
                  "not_attempted": [], "inbox_delivery_proven": False})


def slash_send(raw_args: str) -> str:
    args = str(raw_args or "").strip().split()
    if not 1 <= len(args) <= 2:
        return "Usage: /salespilot-send <draft_id> <revision> (open Preview email in SalesPilot)"
    draft_id, expected_revision = args[0], args[1] if len(args) == 2 else ""
    ctx = _CTX
    ask = getattr(ctx, "ask_choice", None) if ctx is not None else None
    if ask is None:
        return _fail("host_approval_unavailable", "Sending needs the Hermes slash-command choice prompt.")
    with storage.unit_of_work() as conn:
        draft = storage.get_draft(conn, draft_id)
        if draft is None:
            return _fail("draft_not_found", "draft_id was not found.")
        if draft.get("channel") != "email":
            return _fail("not_email", "This command sends email drafts only.")
        recipient = str(draft.get("recipient") or "")
        existing = storage.prior_draft_delivery(conn, draft["business_id"], draft_id)
        if existing:
            return _reused(existing)
        account = draft_review.effective_account(conn, draft["business_id"])
        if account is None:
            return _fail("not_ready", "The draft needs configured mail settings.")
        try:
            _check_send(conn, draft, recipient)
            if not expected_revision:
                return _fail("preview_required", "Open Preview email in SalesPilot, then choose Send with approval.")
            _, preview = draft_review.prepare_message(conn, draft, account)
        except _SendBlocked as exc:
            return _fail(exc.code, str(exc))
        except ValueError as exc:
            return _fail("bad_message", str(exc))
        revision = preview["revision"]
        if expected_revision != revision:
            return _fail("stale_preview", "The email changed. Review the current preview before sending.")
        filenames = ", ".join(a["name"] for a in preview["attachments"]) or "none"
        question = (
            f"Send one email from {preview['from']} to {recipient}? Subject: {preview['subject']}. "
            f"Attachments: {filenames}. Reviewed revision: {revision[:12]}."
        )
    choice = ask(question, ["send", "cancel"])
    if choice != "send":
        with storage.unit_of_work() as conn:
            storage.add_event(conn, "send_denied", draft["business_id"], draft_id, {"choice": choice or ""})
        return _fail("host_declined" if choice else "host_approval_unavailable", "Host did not choose send. Nothing was sent.")
    return _send_confirmed(preview, draft["business_id"])


def _send_confirmed(preview: dict, business_id: str, *, batch: bool = False) -> str:
    draft_id, revision = preview["draft_id"], preview["revision"]
    with storage.unit_of_work() as conn:
        # Freeze the reviewed snapshot and reserve delivery in one transaction. The UI may have
        # changed the draft, or a reply may have stopped outreach, while the prompt was open.
        conn.execute("BEGIN IMMEDIATE")
        current = storage.get_draft(conn, draft_id)
        if not current or current["channel"] != "email" or current["business_id"] != business_id:
            return _fail("stale_preview", "The draft changed. Nothing was sent.")
        existing = storage.prior_draft_delivery(conn, current["business_id"], draft_id)
        if existing:
            return _reused(existing)
        account = draft_review.effective_account(conn, current["business_id"])
        if account is None:
            return _fail("stale_preview", "Sender settings changed. Nothing was sent.")
        try:
            recipient = str(current.get("recipient") or "")
            _check_send(conn, current, recipient, batch=batch)
            message, checked = draft_review.prepare_message(conn, current, account)
        except _SendBlocked as exc:
            return _fail(exc.code, str(exc))
        except ValueError as exc:
            return _fail("bad_message", str(exc))
        if checked["revision"] != revision:
            return _fail("stale_preview", "The email changed during confirmation. Review it again. Nothing was sent.")
        prepared = {
            "business_id": current["business_id"], "lead_id": current["lead_id"], "draft_id": draft_id,
            "revision": revision, "recipient": recipient, "message_id": str(message["Message-ID"]),
            "subject": checked["subject"],
        }
        delivery_id = storage.begin_delivery(conn, prepared)
    username, password, reason = _secrets()
    if reason:
        _finish(delivery_id, "failed", 0)
        return _fail(reason, "SMTP secrets are not available. Nothing was sent.")
    if "@" in username and str(account.get("from_address") or "").strip().lower() != username.strip().lower():
        _finish(delivery_id, "failed", 0)
        return _fail(
            "sender_mismatch",
            "This Hermes profile holds one SMTP identity, so a second brand would send under the first "
            "brand's account. Nothing was sent.",
            multi_mailbox_supported=False,
        )
    try:
        result = mail.deliver(account, username, password, message)
    except Exception:
        _finish(delivery_id, "unknown", 0)
        return _fail("smtp_unknown", "SMTP outcome is unknown. It will not be retried.", inbox_delivery_proven=False)
    state = "unknown" if result["state"] == "unknown" else result["state"]
    if state == "rejected":
        state = "failed"
    _finish(delivery_id, state, int(result.get("smtp_code") or 0))
    if state == "accepted":
        _record_sent_message(prepared, current, account, result, checked)
    return _dump({
        "ok": state == "accepted",
        "sent": False,
        "smtp_accepted": state == "accepted",
        "delivery_status": "smtp_handoff" if state == "accepted" else state,
        "delivery_meaning": "The SMTP server accepted the message. Inbox delivery was not observed." if state == "accepted" else "No inbox delivery was observed.",
        "inbox_delivery_proven": False,
        "delivery": {
            "id": delivery_id,
            "state": state,
            "message_id": result["message_id"],
            "recipient": recipient,
            "revision": revision,
            "smtp_code": result.get("smtp_code"),
        },
    })


def _finish(delivery_id: str, state: str, smtp_code: int) -> None:
    with storage.unit_of_work() as conn:
        storage.finish_delivery(conn, delivery_id, state, smtp_code)


def _record_sent_message(prepared: dict, draft: dict, account: dict, result: dict, checked: dict) -> None:
    """Persist outbound evidence and the metadata of the reviewed attachment snapshots."""

    with storage.unit_of_work() as conn:
        account_row = accounts.ensure_account(
            conn, prepared["business_id"], account.get("from_address", ""),
            display_name=account.get("from_name", ""),
        )
        stored = inbox.record_message(
            conn,
            prepared["business_id"],
            {
                "message_id": result.get("message_id", ""),
                "in_reply_to": "",
                "references": [],
                "subject": str(draft.get("subject") or ""),
                "sender": str(account.get("from_address") or "").lower(),
                "recipient": str(prepared.get("recipient") or "").lower(),
                "sent_at": domain.iso(),
                "received_at": "",
                "body": checked["body"][:1000],
                "body_sha256": prepared["revision"],
            },
            direction="outbound",
            lead_id=str(draft.get("lead_id") or ""),
            account_id=(account_row or {}).get("id", ""),
            delivery_state="accepted",
            evidence_level="smtp_accepted",
        )
        if draft.get("lead_id"):
            storage.set_pipeline_fields(
                conn,
                draft["lead_id"],
                contacted_at=domain.iso(),
                account_id=(account_row or {}).get("id", ""),
                pipeline_status="contacted" if (storage.get_lead(conn, draft["lead_id"]) or {}).get("pipeline_status") in {"discovered", "qualified", "draft_ready"} else (storage.get_lead(conn, draft["lead_id"]) or {}).get("pipeline_status", "contacted"),
            )
        storage.add_event(conn, "message_sent", prepared["business_id"], draft.get("lead_id") or "", {
            "message_id": result.get("message_id"),
            "account_id": (account_row or {}).get("id", ""),
            "revision": prepared["revision"],
            "attachments": checked["attachments"],
            "evidence_level": "smtp_accepted",
            "stored": stored is not None,
        })


def _public_settings(account: dict[str, Any] | None) -> dict[str, Any] | None:
    if not account:
        return None
    hidden = {"signature_html"}
    return {key: value for key, value in account.items() if key not in hidden and "password" not in key}
