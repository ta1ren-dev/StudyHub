"""macOS native Notification Center backend powered by `osascript` with safe argv passing."""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
from pathlib import Path

from studyhub.logging_setup import redact_text
from studyhub.notifiers.base import BaseNotifier, NotificationMessage

logger = logging.getLogger("studyhub.notifiers.macos_notify")


def _find_osascript() -> str | None:
    found = shutil.which("osascript")
    if found:
        return found
    default_bin = Path("/usr/bin/osascript")
    return str(default_bin) if default_bin.is_file() else None


def build_osascript_command(
    *,
    title: str,
    body: str,
    executable: str | None = None,
) -> list[str]:
    """Build an injection-safe `osascript` argv passing title and body strictly via `argv`."""
    exe = executable or _find_osascript() or "osascript"
    return [
        exe,
        "-e",
        "on run argv",
        "-e",
        "display notification (item 2 of argv) with title (item 1 of argv)",
        "-e",
        "end run",
        "--",
        title[:120],
        body[:280],
    ]


class MacOSNotifier(BaseNotifier):
    """Native macOS Notification Center notifier using `osascript` with argv parameter passing."""

    name = "macos_notify"

    def __init__(
        self,
        *,
        timeout_seconds: int = 10,
        silent_by_default: bool = False,
    ) -> None:
        self._timeout = timeout_seconds
        self._silent_by_default = silent_by_default

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        compact_body = " ".join(message.body.split())[:280]
        if message.silent or self._silent_by_default:
            logger.info("Quiet hours active — suppressing macOS notification: %s", message.title)
            return False
        if dry_run:
            logger.info("[DRY-RUN MacOSNotify] %s — %s", message.title, compact_body[:100])
            return True

        if sys.platform != "darwin":
            logger.debug("Skipping MacOSNotify on non-macOS platform (%s).", sys.platform)
            return False

        exe = _find_osascript()
        if exe is None:
            logger.warning("osascript not found — cannot deliver macOS notifications.")
            return False

        cmd = build_osascript_command(
            title=f"StudyHub: {message.title}",
            body=compact_body,
            executable=exe,
        )
        try:
            completed = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self._timeout,
                shell=False,
            )
            if completed.returncode != 0:
                logger.warning(
                    "osascript exited with %d: %s",
                    completed.returncode,
                    redact_text((completed.stderr or "")[:300]),
                )
                return False
            return True
        except Exception as exc:
            logger.warning("macOS notification failed: %s", redact_text(str(exc)))
            return False
