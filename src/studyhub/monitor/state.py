"""Atomic monitor state persistence and Windows-safe stale-recovering file lock."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from studyhub.bundler.extractors import html_to_markdown
from studyhub.moodle.models import MoodleIncomingItem
from studyhub.utils import atomic_write_json

logger = logging.getLogger("studyhub.monitor.state")

DEFAULT_LOCK_STALE_SECONDS = 15 * 60  # 15 minutes
CONTENT_HASH_TTL_SECONDS = 72 * 3600  # 72 hours
SHORT_CONTENT_THRESHOLD = 50
_MAX_SEEN_IDS = 3000
_MAX_ALERT_KEYS = 2000
_MAX_RECENT_FILES = 300
_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_for_hash(text: str) -> str:
    cleaned = html_to_markdown(text) if "<" in text and ">" in text else text
    return _WHITESPACE_RE.sub(" ", cleaned).strip().lower()


def compute_item_content_hash(item: MoodleIncomingItem) -> str:
    """Compute a deterministic content hash for anti-spam deduplication.

    - Long messages (>50 normalized body chars): hashed globally by (title, body) across all courses
      so dean/admin cross-posts into 10 courses trigger only 1 alert.
    - Short messages (<=50 normalized body chars, e.g. 'Пара отменена'): includes course_id and
      author so distinct short alerts from different courses/teachers are never suppressed.
    """
    norm_title = _normalize_for_hash(item.subject)
    norm_body = _normalize_for_hash(item.text)

    if len(norm_body) > SHORT_CONTENT_THRESHOLD:
        basis = f"global|{norm_title}|{norm_body}"
    else:
        norm_author = _normalize_for_hash(item.author)
        course_part = str(item.course_id) if item.course_id is not None else ""
        basis = f"short|{course_part}|{norm_author}|{norm_title}|{norm_body}"

    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:24]


class MonitorLockError(RuntimeError):
    """Raised when another active monitor process currently holds state/monitor.lock."""


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        process_query_limited_info = 0x1000
        still_active = 259
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_info, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == still_active
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


class MonitorLock:
    """Exclusive file lock (state/monitor.lock) with stale-lock recovery (>15 min or dead PID)."""

    def __init__(
        self,
        lock_path: Path,
        *,
        stale_seconds: int = DEFAULT_LOCK_STALE_SECONDS,
        wait_seconds: float = 0.0,
        poll_interval_seconds: float = 0.2,
    ) -> None:
        self._lock_path = lock_path
        self._stale_seconds = stale_seconds
        self._wait_seconds = max(0.0, wait_seconds)
        self._poll_interval = max(0.05, poll_interval_seconds)
        self._acquired = False

    def _is_lock_stale(self) -> bool:
        try:
            raw = json.loads(self._lock_path.read_text(encoding="utf-8"))
            created_at = float(raw.get("created_at", 0.0))
            pid = int(raw.get("pid", 0))
        except Exception:
            try:
                mtime = self._lock_path.stat().st_mtime
                return (time.time() - mtime) >= self._stale_seconds
            except OSError:
                return True

        age = time.time() - created_at
        if age >= self._stale_seconds:
            return True
        return pid > 0 and not _is_pid_alive(pid)

    def acquire(self) -> None:
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self._wait_seconds
        attempts = 0
        while True:
            attempts += 1
            try:
                fd = os.open(
                    str(self._lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                try:
                    payload = json.dumps({"pid": os.getpid(), "created_at": time.time()})
                    os.write(fd, payload.encode("utf-8"))
                finally:
                    os.close(fd)
                self._acquired = True
                return
            except FileExistsError:
                if self._is_lock_stale():
                    logger.warning(
                        "Removing stale monitor lock at %s", self._lock_path
                    )
                    with contextlib.suppress(OSError):
                        self._lock_path.unlink()
                    if attempts <= 2:
                        continue
                if time.monotonic() < deadline:
                    time.sleep(self._poll_interval)
                    continue
                raise MonitorLockError(
                    f"Another StudyHub monitor tick holds active lock: {self._lock_path}"
                ) from None

    def release(self) -> None:
        if self._acquired:
            with contextlib.suppress(OSError):
                self._lock_path.unlink()
            self._acquired = False

    def __enter__(self) -> MonitorLock:
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()


class RecentFileChange(BaseModel):
    """File addition or silent-edit record shown in the 0-token Morning Digest."""

    course_id: int
    course_name: str
    filename: str
    change_type: Literal["new", "updated"]
    detected_at_iso: str
    diff_preview: str | None = None


class MonitorState(BaseModel):
    """Persistent watermark & deduplication state stored in state/monitor_state.json."""

    bootstrapped_at_iso: str | None = None
    last_poll_iso: str | None = None
    last_file_poll_iso: str | None = None
    last_pe_poll_iso: str | None = None
    last_update_check_iso: str | None = None
    notified_update_sha: str | None = None
    auto_vacation_active: bool = False
    last_vacation_check_iso: str | None = None
    last_digest_date: str | None = None
    seen_message_ids: list[str] = Field(default_factory=list)
    seen_canonical_refs: list[str] = Field(default_factory=list)
    seen_forum_mod_map: dict[str, int] = Field(default_factory=dict)
    seen_content_hashes: dict[str, int] = Field(default_factory=dict)
    sent_alert_keys: list[str] = Field(default_factory=list)
    last_schedule_snapshot: dict[str, dict[str, str]] = Field(default_factory=dict)
    recent_file_changes: list[RecentFileChange] = Field(default_factory=list)

    def prune_expired_content_hashes(
        self,
        *,
        now_ts: int | None = None,
        ttl_seconds: int = CONTENT_HASH_TTL_SECONDS,
    ) -> int:
        """Drop content-hash dedup entries older than ttl_seconds (default 72h)."""
        current = now_ts if now_ts is not None else int(time.time())
        cutoff = current - ttl_seconds
        before = len(self.seen_content_hashes)
        self.seen_content_hashes = {
            h: ts for h, ts in self.seen_content_hashes.items() if ts >= cutoff
        }
        return before - len(self.seen_content_hashes)

    def trim_bounds(self, *, now_ts: int | None = None) -> None:
        self.prune_expired_content_hashes(now_ts=now_ts)
        if len(self.seen_message_ids) > _MAX_SEEN_IDS:
            self.seen_message_ids = self.seen_message_ids[-_MAX_SEEN_IDS:]
        if len(self.seen_canonical_refs) > _MAX_SEEN_IDS:
            self.seen_canonical_refs = self.seen_canonical_refs[-_MAX_SEEN_IDS:]
        if len(self.sent_alert_keys) > _MAX_ALERT_KEYS:
            self.sent_alert_keys = self.sent_alert_keys[-_MAX_ALERT_KEYS:]
        if len(self.recent_file_changes) > _MAX_RECENT_FILES:
            self.recent_file_changes = self.recent_file_changes[-_MAX_RECENT_FILES:]


def load_monitor_state(path: Path) -> tuple[MonitorState, bool]:
    """Load state/monitor_state.json; returns (state, existed_on_disk).

    Recovers safely from corrupted JSON or invalid schema by logging a warning and returning
    a clean MonitorState() with existed_on_disk=False (triggering silent bootstrap).
    """
    if not path.is_file():
        return MonitorState(), False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return MonitorState.model_validate(raw), True
    except (json.JSONDecodeError, ValidationError, ValueError, OSError) as exc:
        logger.warning(
            "Corrupted monitor state at %s (%s) — falling back to clean state.",
            path,
            exc,
        )
        return MonitorState(), False


def save_monitor_state(path: Path, state: MonitorState) -> Path:
    """Trim bounded histories and atomically save state/monitor_state.json."""
    state.trim_bounds()
    return atomic_write_json(path, state.model_dump(mode="json"))
