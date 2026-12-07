"""IMAP poller: fetch unseen mail, normalize to Events, publish immediately."""

from __future__ import annotations

import email
import email.header
import email.message
import email.utils
import imaplib
import logging
import re
from datetime import datetime, timezone
from email.header import decode_header

from ..config import Settings
from ..events import Event, digest, squeeze
from ..intake import Intake

log = logging.getLogger(__name__)

HTML_TAG = re.compile(r"<[^>]+>")
WHITESPACE_RUN = re.compile(r"[ \t]{2,}")


def _decode(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def _body_text(msg: email.message.Message) -> str:
    """Prefer plain text; fall back to de-tagged HTML."""
    if msg.is_multipart():
        plain = None
        html = None
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            ctype = part.get_content_type()
            if ctype == "text/plain" and plain is None and not part.get_filename():
                plain = part
            elif ctype == "text/html" and html is None and not part.get_filename():
                html = part
        target = plain or html
    else:
        target = msg

    if target is None:
        return ""
    payload = target.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ""
    charset = target.get_content_charset() or "utf-8"
    try:
        text = payload.decode(charset, errors="replace")
    except LookupError:
        text = payload.decode("utf-8", errors="replace")
    if target.get_content_type() == "text/html":
        text = HTML_TAG.sub(" ", text)
    return WHITESPACE_RUN.sub(" ", text)


def _message_kind(msg: email.message.Message) -> str:
    subject = _decode(msg.get("Subject")).lower()
    headers = " ".join(msg.get_all("List-Id", []) or []).lower()
    sender = (msg.get("From") or "").lower()
    if "gitlab" in headers or "gitlab" in sender:
        return "gitlab_mail"
    if subject.startswith(("re:", "fw:", "fwd:")):
        return "email_reply"
    if "noreply" in sender or "no-reply" in sender:
        return "email_notification"
    return "email"


def _received_at(msg: email.message.Message) -> str:
    raw = msg.get("Date")
    if not raw:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        parsed = email.utils.parsedate_to_datetime(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).isoformat(timespec="seconds")


def event_from_message(msg: email.message.Message, uid: str) -> Event:
    subject = _decode(msg.get("Subject")) or "(no subject)"
    sender = _decode(msg.get("From"))
    message_id = (msg.get("Message-ID") or "").strip()
    body = squeeze(_body_text(msg), 8000)
    return Event(
        source="email",
        kind=_message_kind(msg),
        title=subject,
        body=body,
        event_id=message_id or f"uid:{uid}",
        dedupe_key=digest("email", message_id or uid, subject, sender),
        received_at=_received_at(msg),
        actor=sender,
        project="",
        labels=[],
        raw={
            "uid": uid,
            "message_id": message_id,
            "from": sender,
            "to": _decode(msg.get("To")),
            "cc": _decode(msg.get("Cc")),
        },
    )


class EmailPoller:
    def __init__(self, settings: Settings, intake: Intake) -> None:
        self._settings = settings
        self._intake = intake

    def _connect(self) -> imaplib.IMAP4:
        s = self._settings
        if not s.email_imap_host or not s.email_imap_user:
            raise ValueError("EMAIL_IMAP_HOST and EMAIL_IMAP_USER must be set to poll mail")
        conn: imaplib.IMAP4
        if s.email_imap_ssl:
            conn = imaplib.IMAP4_SSL(s.email_imap_host, s.email_imap_port)
        else:
            conn = imaplib.IMAP4(s.email_imap_host, s.email_imap_port)
        conn.login(s.email_imap_user, s.email_imap_password)
        return conn

    def poll_once(self) -> int:
        """Fetch unseen mail and submit it. Returns number of accepted events."""
        s = self._settings
        accepted = 0
        conn = self._connect()
        try:
            status, _ = conn.select(s.email_mailbox)
            if status != "OK":
                raise RuntimeError(f"cannot select mailbox {s.email_mailbox}")
            status, data = conn.uid("search", "UNSEEN")
            if status != "OK" or not data or not data[0]:
                return 0
            uids = data[0].split()[-s.email_max_per_poll :]
            for uid_bytes in uids:
                uid = uid_bytes.decode()
                status, fetched = conn.uid("fetch", uid_bytes, "(RFC822)")
                if status != "OK" or not fetched:
                    log.warning("could not fetch mail uid=%s", uid)
                    continue
                raw = next((part[1] for part in fetched if isinstance(part, tuple)), None)
                if raw is None:
                    continue
                message = email.message_from_bytes(raw)
                event = event_from_message(message, uid)
                try:
                    if self._intake.submit(event):
                        accepted += 1
                    # Mark read only after the event is safely on the broker.
                    conn.uid("store", uid_bytes, "+FLAGS", "(\\Seen)")
                except Exception:  # noqa: BLE001 - leave unread so the next poll retries
                    log.exception("failed to enqueue mail uid=%s; leaving unread", uid)
            return accepted
        finally:
            try:
                conn.close()
            except imaplib.IMAP4.error:
                pass
            conn.logout()
