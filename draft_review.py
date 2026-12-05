"""Local draft collateral and the canonical message used for review and sending."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import unicodedata
from email.message import EmailMessage
from pathlib import PurePath
from typing import Any

try:
    from . import domain, mail, plugin_settings, storage
except ImportError:
    import domain
    import mail
    import plugin_settings
    import storage

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 12 * 1024 * 1024
MAX_FILES = 5
MAX_BASE64_CHARS = ((MAX_FILE_BYTES + 2) // 3) * 4
MAX_REQUEST_BYTES = MAX_BASE64_CHARS + 4096
_TYPES = {
    ".pdf": ("application/pdf", b"%PDF-"),
    ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
    ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
}


def attachment_from_upload(name: Any, encoded: Any) -> dict[str, Any]:
    if (not isinstance(name, str) or not 1 <= len(name) <= 180 or name != name.strip()
            or re.search(r'[<>:"/\\|?*]', name)
            or any(unicodedata.category(c).startswith("C") for c in name)):
        raise ValueError("Use a file name without paths or control characters.")
    file_type = _TYPES.get(PurePath(name).suffix.lower())
    if not file_type:
        raise ValueError("Choose a PDF, JPG, or PNG file.")
    if not isinstance(encoded, str) or not encoded or len(encoded) > MAX_BASE64_CHARS:
        raise ValueError("Choose a non-empty file up to 8 MiB.")
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("The uploaded file could not be read.") from exc
    if len(content) > MAX_FILE_BYTES:
        raise ValueError("Choose a file up to 8 MiB.")
    mime_type, magic = file_type
    if not content.startswith(magic):
        raise ValueError("File contents do not match the selected file type.")
    return {"id": domain.new_id("att"), "name": name, "mime_type": mime_type, "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(), "content": content}


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def attachment_version(items: list[dict]) -> str:
    return _digest([(a["id"], a["name"], a["mime_type"], a["size"], a["sha256"]) for a in items])


def prepare_message(conn, draft: dict, account: dict | None) -> tuple[EmailMessage, dict[str, Any]]:
    """Project the exact composed content. Date, Message-ID and MIME boundaries are not review fields."""
    account = account or {}
    attachments = storage.list_draft_attachments(conn, draft["id"], include_content=True)
    for item in attachments:
        if len(item["content"]) != item["size"] or hashlib.sha256(item["content"]).hexdigest() != item["sha256"]:
            raise ValueError("A stored attachment is damaged. Remove it and attach the original again.")
    message = mail.compose(account, {**draft, "attachments": attachments})
    body = message.get_body(preferencelist=("plain",)).get_content()
    html_part = message.get_body(preferencelist=("html",))
    html_body = html_part.get_content() if html_part is not None else ""
    sender, recipient, subject = (str(message.get(h, "")) for h in ("From", "To", "Subject"))
    version = attachment_version(attachments)
    revision = _digest([draft["business_id"], draft["lead_id"], draft["id"], sender, recipient, subject,
                        body, html_body, version, [account.get(k) for k in ("host", "port", "security")]])
    review = {"business_id": draft["business_id"], "lead_id": draft["lead_id"], "draft_id": draft["id"],
              "from": sender, "to": recipient, "subject": subject, "body": body, "revision": revision,
              "attachment_version": version,
              "attachments": [{k: item[k] for k in ("id", "name", "mime_type", "size")} for item in attachments]}
    return message, review


def effective_account(conn, business_id: str, *, dashboard: bool = False) -> dict | None:
    return plugin_settings.effective_account(storage.get_mail_settings(conn, business_id), dashboard=dashboard)[0]