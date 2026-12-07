"""Delivery channels: SMTP mail, WeCom group bot, PushPlus.

Ported from the butler's ``push.py``. Channels are tried in ``PUSH_CHANNELS``
order and the first success wins when ``PUSH_STOP_ON_SUCCESS`` is set. WeChat is
not wired in on purpose: the butler's WeChat path depended on a desktop session
window, which is exactly what this project is replacing.
"""

from __future__ import annotations

import json
import logging
import os
import smtplib
import ssl
import time
import urllib.request
from email.header import Header
from email.mime.text import MIMEText
from email.utils import formataddr

from ..config import Settings

log = logging.getLogger(__name__)

WECOM_CHUNK_BYTES = 1900
KNOWN_CHANNELS = ("email", "wecom", "pushplus")


def _expand(path: str) -> str:
    return os.path.expandvars(os.path.expanduser(path)) if path else ""


def _read_file_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _chunk_utf8(text: str, limit: int) -> list[str]:
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = (current + "\n" + line) if current else line
        if len(candidate.encode("utf-8")) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(line.encode("utf-8")) > limit:
            cut = len(line)
            while cut > 0 and len(line[:cut].encode("utf-8")) > limit:
                cut -= 1
            if cut <= 0:
                break
            chunks.append(line[:cut])
            line = line[cut:]
        current = line
    if current:
        chunks.append(current)
    return chunks or [""]


class Notifier:
    """Resolve + send through the configured channels for the current settings."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    # -- email ---------------------------------------------------------------
    def _mail_settings(self) -> dict:
        s = self._settings
        # Credentials may live in a file referenced by env; fall back to env values.
        merged: dict = {}
        path = _expand(s.push_email_credentials_file)
        if path and os.path.exists(path):
            try:
                creds = _read_file_json(path)
                if isinstance(creds, dict):
                    merged.update({k: v for k, v in creds.items() if v})
            except (ValueError, OSError):
                log.warning("could not read mail credentials from %s", path)
        merged.setdefault("smtp_host", s.push_email_smtp_host)
        merged.setdefault("smtp_port", s.push_email_smtp_port)
        merged.setdefault("from", s.push_email_from)
        merged.setdefault("auth_code", s.push_email_auth_code)
        merged.setdefault("to", s.push_email_to)
        merged["enabled"] = s.push_email_enabled
        return merged

    def send_email(self, title: str, text: str) -> tuple[bool, str]:
        mail = self._mail_settings()
        if not mail.get("enabled"):
            return False, "邮件通道未启用"
        need = ("smtp_host", "smtp_port", "from", "auth_code", "to")
        missing = [k for k in need if not mail.get(k)]
        if missing:
            return False, "邮件配置缺失: " + ",".join(missing)
        try:
            msg = MIMEText(text, "plain", "utf-8")
            msg["From"] = formataddr((str(Header("Agent Hub", "utf-8")), mail["from"]))
            msg["To"] = formataddr((str(Header("", "utf-8")), mail["to"]))
            msg["Subject"] = Header(title, "utf-8").encode()
            port = int(mail["smtp_port"])
            server: smtplib.SMTP
            if port == 465:
                server = smtplib.SMTP_SSL(mail["smtp_host"], port, timeout=10,
                                          context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(mail["smtp_host"], port, timeout=10)
                server.starttls(context=ssl.create_default_context())
            with server:
                server.login(mail["from"], mail["auth_code"])
                server.sendmail(mail["from"], [mail["to"]], msg.as_string())
            return True, "邮件已发送"
        except Exception as exc:  # noqa: BLE001 - a channel failure must not raise
            return False, "邮件异常: %s" % exc

    # -- wecom ---------------------------------------------------------------
    def _wecom_webhook(self) -> str:
        path = _expand(self._settings.push_wecom_webhook_file)
        url = ""
        if path and os.path.exists(path):
            try:
                data = _read_file_json(path)
                url = str(data.get("webhook") or data.get("url") or "").strip()
            except (ValueError, OSError):
                url = ""
        if not url:
            url = os.environ.get("WECOM_WEBHOOK", "").strip()
        return url

    def send_wecom(self, text: str) -> tuple[bool, str]:
        url = self._wecom_webhook()
        if not url:
            return False, "未配置企业微信机器人 webhook"
        chunks = _chunk_utf8(text[:12000], WECOM_CHUNK_BYTES)
        for chunk in chunks:
            payload = json.dumps({"msgtype": "text", "text": {"content": chunk}}).encode("utf-8")
            req = urllib.request.Request(url, data=payload, headers={
                "Content-Type": "application/json",
                "User-Agent": "agent-hub/0.1",
            })
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
            except Exception as exc:  # noqa: BLE001
                return False, "wecom 异常: %s" % exc
            if int(data.get("errcode") or 0) != 0:
                return False, "wecom errcode=%s errmsg=%s" % (
                    data.get("errcode"), data.get("errmsg"))
        return True, "wecom 已送达 %d 段" % len(chunks)

    # -- pushplus ------------------------------------------------------------
    def _pushplus_token(self) -> str:
        path = _expand(self._settings.push_pushplus_token_file)
        token = ""
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                token = handle.read().strip()
        return token or os.environ.get("PUSHPLUS_TOKEN", "").strip()

    def send_pushplus(self, title: str, text: str) -> tuple[bool, str]:
        token = self._pushplus_token()
        if not token:
            return False, "未配置 PushPlus token"
        payload = json.dumps({
            "token": token, "title": title, "content": text, "template": "txt",
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://www.pushplus.plus/send",
            data=payload,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                parsed = json.loads(resp.read().decode("utf-8", "replace"))
            if parsed.get("code") == 200:
                return True, "pushplus 已送达"
            return False, "pushplus code=%s msg=%s" % (parsed.get("code"), parsed.get("msg"))
        except Exception as exc:  # noqa: BLE001
            return False, "pushplus 异常: %s" % exc

    # -- dispatch ------------------------------------------------------------
    def available(self) -> list[str]:
        return [c for c in self._settings.push_channels if c in KNOWN_CHANNELS]

    def notify(self, title: str, text: str,
               channels: list[str] | None = None,
               stop_on_success: bool | None = None) -> tuple[bool, dict]:
        channels = list(channels or self._settings.push_channels)
        stop = self._settings.push_stop_on_success if stop_on_success is None else stop_on_success
        results: dict[str, dict] = {}
        ok_any = False
        for channel in channels:
            if channel == "email":
                ok, detail = self.send_email(title, text)
            elif channel == "wecom":
                ok, detail = self.send_wecom("%s\n\n%s" % (title, text))
            elif channel == "pushplus":
                ok, detail = self.send_pushplus(title, text)
            else:
                ok, detail = False, "未知通道: %s" % channel
            results[channel] = {"ok": ok, "detail": detail}
            ok_any = ok_any or ok
            if ok and stop:
                break
            if channel != channels[-1]:
                time.sleep(0.2)
        return ok_any, results
