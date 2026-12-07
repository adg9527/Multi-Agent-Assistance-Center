"""Outbox: persist a message before sending, retry on failure, dead-letter on give-up.

Ported from the butler's ``outbox.py``. The queue never drops a message on a
transient failure: it retries every ``outbox_retry_minutes`` until it succeeds,
and only moves to ``failed/`` once ``outbox_max_attempts`` (>0) is exhausted.
"""

from __future__ import annotations

import logging
from typing import Callable

from ..config import Settings
from .notify import Notifier
from .paths import Paths
from .store import (
    LockBusy,
    file_lock,
    human_age,
    new_id,
    now_ts,
    read_json,
    shorten,
    ts_str,
    write_json,
)

log = logging.getLogger(__name__)

# Called with (item) when a message is abandoned; used to raise an incident.
GiveUpHook = Callable[[dict], None]


class Outbox:
    def __init__(self, paths: Paths, settings: Settings, notifier: Notifier) -> None:
        self._paths = paths
        self._settings = settings
        self._notifier = notifier

    def enqueue(self, title: str, text: str, kind: str = "notice",
                report_ids: list[str] | None = None,
                channels: list[str] | None = None,
                stop_on_success: bool | None = None,
                max_attempts: int | None = None) -> str:
        msg_id = new_id("MSG")
        item: dict = {
            "id": msg_id,
            "kind": kind,
            "title": title,
            "text": text,
            "report_ids": report_ids or [],
            "channels": channels or [],
            "stop_on_success": stop_on_success,
            "attempts": 0,
            "created_ts": now_ts(),
            "created_at": ts_str(),
            "max_attempts": int(
                max_attempts if max_attempts is not None else self._settings.outbox_max_attempts),
            "last_attempt_ts": 0,
            "results": {},
        }
        with file_lock(self._paths.lock("outbox")):
            write_json(self._paths.outbox_pending / (msg_id + ".json"), item)
        return msg_id

    def _record(self, item: dict) -> None:
        report_ids = item.get("report_ids") or []
        if not report_ids:
            return
        with file_lock(self._paths.lock("reports")):
            states = read_json(self._paths.reports, {}) or {}
            for rid in report_ids:
                record = states.get(rid)
                if not record:
                    continue
                record.setdefault("push", {})
                record["push"].update({
                    "queued": True,
                    "msg_id": item["id"],
                    "attempts": item["attempts"],
                    "sent_at": item.get("sent_at"),
                    "last_detail": item.get("results"),
                })
            write_json(self._paths.reports, states)

    def flush(self, limit: int = 3, force: bool = False,
              on_giveup: GiveUpHook | None = None) -> dict:
        retry_after = self._settings.outbox_retry_minutes * 60
        stats = {"tried": 0, "sent": 0, "failed": 0, "skipped": 0}
        try:
            with file_lock(self._paths.lock("outbox-flow"), blocking=False):
                for path in sorted(self._paths.outbox_pending.glob("*.json")):
                    if stats["tried"] >= limit:
                        break
                    item = read_json(path)
                    if not isinstance(item, dict):
                        path.unlink(missing_ok=True)
                        continue
                    attempts = int(item.get("attempts", 0))
                    last = float(item.get("last_attempt_ts") or 0)
                    if not force and attempts and now_ts() - last < retry_after:
                        stats["skipped"] += 1
                        continue
                    max_attempts = int(item.get("max_attempts") or 0)
                    if max_attempts > 0 and attempts >= max_attempts:
                        item["gave_up_at"] = ts_str()
                        write_json(self._paths.outbox_failed / path.name, item)
                        path.unlink(missing_ok=True)
                        self._give_up(item, on_giveup)
                        stats["failed"] += 1
                        continue
                    item["attempts"] = attempts + 1
                    item["last_attempt_ts"] = now_ts()
                    write_json(path, item)
                    stats["tried"] += 1
                    ok, results = self._notifier.notify(
                        item.get("title") or "通知",
                        item.get("text") or "",
                        channels=item.get("channels") or None,
                        stop_on_success=item.get("stop_on_success"),
                    )
                    item["results"] = results
                    if ok:
                        item["sent_at"] = ts_str()
                        write_json(self._paths.outbox_sent / path.name, item)
                        path.unlink(missing_ok=True)
                        stats["sent"] += 1
                    else:
                        write_json(path, item)
                        stats["failed"] += 1
                        if 0 < max_attempts <= item["attempts"]:
                            item["gave_up_at"] = ts_str()
                            write_json(self._paths.outbox_failed / path.name, item)
                            path.unlink(missing_ok=True)
                            self._give_up(item, on_giveup)
                    self._record(item)
        except LockBusy:
            stats["skipped"] += 1
        return stats

    def _give_up(self, item: dict, on_giveup: GiveUpHook | None) -> None:
        log.warning("outbox gave up on %s after %s attempts", item.get("id"), item.get("attempts"))
        if on_giveup:
            on_giveup(item)

    def retry_all(self, on_giveup: GiveUpHook | None = None) -> int:
        requeued = 0
        for path in sorted(self._paths.outbox_failed.glob("*.json")):
            item = read_json(path) or {}
            item["attempts"] = 0
            item["last_attempt_ts"] = 0
            item["results"] = {}
            item.pop("gave_up_at", None)
            write_json(self._paths.outbox_pending / path.name, item)
            path.unlink(missing_ok=True)
            requeued += 1
        for _ in range(3):
            result = self.flush(limit=5, force=True, on_giveup=on_giveup)
            if result["tried"] == 0 and result["failed"] == 0:
                break
        return requeued

    def stats(self) -> dict:
        return {
            "pending": len(list(self._paths.outbox_pending.glob("*.json"))),
            "sent": len(list(self._paths.outbox_sent.glob("*.json"))),
            "failed": len(list(self._paths.outbox_failed.glob("*.json"))),
        }

    def oldest_pending_seconds(self) -> float:
        items = []
        for path in self._paths.outbox_pending.glob("*.json"):
            item = read_json(path) or {}
            items.append(float(item.get("created_ts") or now_ts()))
        if not items:
            return 0.0
        return now_ts() - min(items)

    def render_stats(self) -> str:
        lines = [str(self.stats())]
        for path in sorted(self._paths.outbox_pending.glob("*.json"))[:20]:
            item = read_json(path) or {}
            lines.append("- %s 尝试 %s 次，已排队 %s：%s" % (
                item.get("id"), item.get("attempts"),
                human_age(now_ts() - float(item.get("created_ts") or now_ts())),
                shorten(item.get("title"), 40),
            ))
        return "\n".join(lines)
