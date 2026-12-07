"""Atomic JSON persistence, cross-platform file locks and shared time/id helpers.

Inherited from the butler workspace (`scripts/common.py`) and trimmed to what the
management layer needs. Every management module is file-backed so it keeps working
without RabbitMQ or any external service.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

try:
    from zoneinfo import ZoneInfo

    TZ: tzinfo = ZoneInfo(os.environ.get("HUB_TZ", "Asia/Shanghai"))
except Exception:  # pragma: no cover - tzdata may be missing on bare Windows
    TZ = timezone(timedelta(hours=8))


class LockBusy(RuntimeError):
    """Raised when a non-blocking lock is already held."""


def now() -> datetime:
    return datetime.now(TZ)


def now_ts() -> float:
    return time.time()


def ts_str(stamp: float | None = None) -> str:
    dt = datetime.fromtimestamp(stamp, TZ) if stamp is not None else now()
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def today_str() -> str:
    return now().strftime("%Y-%m-%d")


def stamp_str() -> str:
    return now().strftime("%Y%m%d-%H%M%S")


def new_id(prefix: str) -> str:
    return "%s-%s-%s" % (prefix, stamp_str(), secrets.token_hex(3))


def human_age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "%d 秒" % seconds
    if seconds < 3600:
        return "%d 分钟" % (seconds // 60)
    if seconds < 86400:
        return "%d 小时" % (seconds // 3600)
    return "%d 天" % (seconds // 86400)


def shorten(text: object, limit: int) -> str:
    value = (str(text) if text is not None else "").strip()
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 1)] + "…"


def safe_id(name: object, fallback: str = "item") -> str:
    cleaned = "".join(c for c in str(name) if c.isalnum() or c in "-_.@")
    return cleaned[:80] or fallback


def read_json(path: Path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return default


def write_json(path: Path, data) -> None:
    """Write via a temp file in the same directory, then atomically replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def month_dir(parent: Path, day: str | None = None) -> Path:
    path = parent / (day or today_str())[:7]
    path.mkdir(parents=True, exist_ok=True)
    return path


def _lock_acquire(handle, blocking: bool) -> bool:
    if sys.platform != "win32":
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(handle, flags)
            return True
        except BlockingIOError:
            return False
    else:
        while True:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                if not blocking:
                    return False
                time.sleep(0.1)


def _lock_release(handle) -> None:
    if sys.platform == "win32":
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(handle, fcntl.LOCK_UN)


@contextlib.contextmanager
def file_lock(path: Path, blocking: bool = True):
    """Exclusive lock backed by ``path``; raises :class:`LockBusy` when non-blocking."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+")
    if not _lock_acquire(handle, blocking):
        handle.close()
        raise LockBusy(str(path))
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            _lock_release(handle)
        handle.close()
