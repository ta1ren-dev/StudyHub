"""Linux desktop notification backend powered by libnotify (`notify-send`)."""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys

from studyhub.logging_setup import redact_text
from studyhub.notifiers.base import BaseNotifier, NotificationMessage, NotificationSeverity

logger = logging.getLogger("studyhub.notifiers.linux_notify")

_SEVERITY_TO_URGENCY: dict[NotificationSeverity, str] = {
    "critical": "critical",
    "action": "normal",
    "info": "low",
}


def build_notify_send_command(
    *,
    title: str,
    body: str,
    severity: NotificationSeverity = "info",
    app_name: str = "StudyHub",
    executable: str | None = None,
) -> list[str]:
    """Build a safe `notify-send` argv with `--` terminator so leading `-` never acts as a flag."""
    exe = executable or shutil.which("notify-send") or "notify-send"
    urgency = _SEVERITY_TO_URGENCY.get(severity, "normal")
    return [
        exe,
        f"--app-name={app_name}",
        f"--urgency={urgency}",
        "--",
        title[:120],
        body[:280],
    ]


class LinuxNotifyNotifier(BaseNotifier):
    """Native Linux desktop notifier using `notify-send` (Freedesktop Notifications)."""

    name = "linux_notify"

    def __init__(
        self,
        *,
        app_name: str = "StudyHub",
        timeout_seconds: int = 10,
        silent_by_default: bool = False,
    ) -> None:
        self._app_name = app_name
        self._timeout = timeout_seconds
        self._silent_by_default = silent_by_default

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        compact_body = " ".join(message.body.split())[:280]
        if message.silent or self._silent_by_default:
            logger.info("Quiet hours active — suppressing Linux notification: %s", message.title)
            return False
        if dry_run:
            logger.info("[DRY-RUN LinuxNotify] %s — %s", message.title, compact_body[:100])
            return True

        if not sys.platform.startswith("linux"):
            logger.debug("Skipping LinuxNotify on non-Linux platform (%s).", sys.platform)
            return False

        exe = shutil.which("notify-send")
        if exe is None:
            logger.warning(
                "notify-send not found in PATH — install libnotify-bin / libnotify to enable "
                "Linux desktop notifications."
            )
            return False

        cmd = build_notify_send_command(
            title=f"StudyHub: {message.title}",
            body=compact_body,
            severity=message.severity,
            app_name=self._app_name,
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
                    "notify-send exited with %d: %s",
                    completed.returncode,
                    redact_text((completed.stderr or "")[:300]),
                )
                return False
            return True
        except Exception as exc:
            logger.warning("Linux notification failed: %s", redact_text(str(exc)))
            return False
