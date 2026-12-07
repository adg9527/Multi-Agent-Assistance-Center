"""GitLab webhook receiver: verify, normalize, publish to RabbitMQ immediately."""

from __future__ import annotations

import hmac
import logging
import time
from threading import Lock
from typing import Any

from flask import Flask, abort, jsonify, request

from ..config import Settings
from ..events import Event, digest
from ..intake import Intake

log = logging.getLogger(__name__)

# GitLab's X-Gitlab-Event header -> our internal kind.
EVENT_KINDS = {
    "Push Hook": "push",
    "Tag Push Hook": "tag_push",
    "Issue Hook": "issue",
    "Confidential Issue Hook": "issue",
    "Merge Request Hook": "merge_request",
    "Note Hook": "note",
    "Confidential Note Hook": "note",
    "Pipeline Hook": "pipeline",
    "Job Hook": "job",
    "Deployment Hook": "deployment",
    "Release Hook": "release",
    "Wiki Page Hook": "wiki",
    "Feature Flag Hook": "feature_flag",
}


def _labels(payload: dict[str, Any]) -> list[str]:
    labels = payload.get("labels") or []
    out: list[str] = []
    for label in labels:
        out.append(str(label.get("title")) if isinstance(label, dict) else str(label))
    return out


def _summarize(kind: str, payload: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """Return (title, body, actor, url, project) for any supported hook."""
    project = (payload.get("project") or {}).get("path_with_namespace") or (payload.get("repository") or {}).get("name", "")
    actor = (payload.get("user") or {}).get("username") or payload.get("user_username", "")
    attrs = payload.get("object_attributes") or {}
    commits = payload.get("commits") or []

    if kind in {"push", "tag_push"}:
        title = f"push to {payload.get('ref', '')}".strip()
        body = "\n".join(f"{c.get('id', '')[:8]} {c.get('title', '')}" for c in commits[:20])
        url = (payload.get("project") or {}).get("web_url", "")
    elif kind in {"merge_request", "issue"}:
        title = attrs.get("title", "")
        body = attrs.get("description") or ""
        url = attrs.get("url", "")
    elif kind == "note":
        title = f"comment on {attrs.get('noteable_type', '')}"
        body = attrs.get("note") or ""
        url = attrs.get("url", "")
    elif kind == "pipeline":
        title = f"pipeline {attrs.get('status', '')} #{attrs.get('id', '')} on {attrs.get('ref', '')}"
        body = "\n".join(c.get("title", "") for c in commits[:10])
        url = (payload.get("project") or {}).get("web_url", "")
    elif kind == "job":
        title = f"job {payload.get('build_status', '')} {payload.get('build_name', '')}"
        body = payload.get("build_failure_reason") or ""
        url = (payload.get("repository") or {}).get("homepage", "")
    elif kind == "deployment":
        title = f"deployment {payload.get('status', '')} {payload.get('environment', '')}"
        body = payload.get("deployable_url") or ""
        url = payload.get("deployable_url") or ""
    elif kind == "release":
        title = f"release {payload.get('action', '')} {payload.get('name', '')}"
        body = payload.get("description") or ""
        url = payload.get("url") or ""
    else:
        title = payload.get("object_kind", kind)
        body = ""
        url = ""

    return title, body, actor, url, project


def event_from_payload(kind: str, payload: dict[str, Any], headers: dict[str, str]) -> Event:
    title, body, actor, url, project = _summarize(kind, payload)
    event_uuid = headers.get("X-Gitlab-Event-UUID") or payload.get("id") or digest(title, body, url)
    return Event(
        source="gitlab",
        kind=kind,
        title=title,
        body=body,
        event_id=str(event_uuid),
        dedupe_key=digest("gitlab", kind, str(event_uuid), url),
        actor=actor,
        url=url,
        project=project,
        labels=_labels(payload),
        raw=payload,
    )


def _verify(settings: Settings, body: bytes, token_header: str) -> bool:
    if not settings.gitlab_secret:
        return True
    expected = settings.gitlab_secret
    if token_header and hmac.compare_digest(token_header, expected):
        return True
    return False


def create_app(settings: Settings, intake: Intake) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
    counts = {"accepted": 0, "duplicate": 0, "unauthorized": 0, "limited": 0}
    lock = Lock()
    window = time.monotonic()
    received = 0

    @app.post(settings.gitlab_webhook_path)
    def gitlab_webhook():
        nonlocal window, received
        with lock:
            now = time.monotonic()
            if now - window >= 60:
                window, received = now, 0
            if settings.webhook_per_minute and received >= settings.webhook_per_minute:
                counts["limited"] += 1
                abort(429)
            received += 1
        raw = request.get_data()
        token = request.headers.get("X-Gitlab-Token", "")
        if not _verify(settings, raw, token):
            with lock:
                counts["unauthorized"] += 1
            log.warning("rejected gitlab webhook: bad token")
            abort(401)

        header_kind = request.headers.get("X-Gitlab-Event", "")
        kind = EVENT_KINDS.get(header_kind, header_kind.replace(" Hook", "").lower() or "unknown")
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            abort(400, "expected JSON body")

        if settings.webhook_signing_key:
            stamp = request.headers.get("X-Hub-Timestamp", "")
            signature = request.headers.get("X-Hub-Signature", "")
            fresh = stamp.isascii() and stamp.isdigit() and len(stamp) <= 12 and abs(time.time() - int(stamp)) <= 300
            expected = hmac.digest(settings.webhook_signing_key.encode(), stamp.encode() + b"." + raw, "sha256").hex()
            if not fresh or not hmac.compare_digest(expected.encode(), signature.encode()):
                with lock:
                    counts["unauthorized"] += 1
                abort(401)
        event = event_from_payload(kind, payload, {"X-Gitlab-Event-UUID": request.headers.get("X-Gitlab-Event-UUID", "")})
        with lock:
            accepted = intake.submit(event)
            counts["accepted" if accepted else "duplicate"] += 1
        return jsonify({"accepted": accepted, "event_id": event.event_id, "kind": kind}), (202 if accepted else 200)

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    @app.get("/metrics")
    def metrics():
        with lock:
            lines = [f'agent_hub_webhooks_total{{result="{key}"}} {value}' for key, value in counts.items()]
        return app.response_class("\n".join(lines) + "\n", mimetype="text/plain")

    return app


def serve(settings: Settings, intake: Intake) -> None:
    app = create_app(settings, intake)
    log.info(
        "gitlab webhook listening on http://%s:%s%s",
        settings.gitlab_bind_host,
        settings.gitlab_bind_port,
        settings.gitlab_webhook_path,
    )
    app.run(host=settings.gitlab_bind_host, port=settings.gitlab_bind_port, threaded=True)
