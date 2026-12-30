"""Windows 10/11 native Toast notifier with zero flashing console windows and safe Cyrillic XML."""

from __future__ import annotations

import base64
import logging
import shutil
import subprocess
import sys

from studyhub.logging_setup import redact_text
from studyhub.notifiers.base import BaseNotifier, NotificationMessage
from studyhub.utils import windows_no_window_flags

logger = logging.getLogger("studyhub.notifiers.win_toast")

# Built-in Windows PowerShell AUMID is pre-registered in Windows 10 Action Center,
# so native toasts display reliably without requiring custom Start Menu shortcut registration.
_WIN10_DEFAULT_AUMID = (
    r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
)

_PS_TOAST_TEMPLATE = (
    "$ErrorActionPreference = 'Stop'\n"
    "$title = [System.Text.Encoding]::UTF8.GetString("
    "[System.Convert]::FromBase64String('__TITLE_B64__'))\n"
    "$body  = [System.Text.Encoding]::UTF8.GetString("
    "[System.Convert]::FromBase64String('__BODY_B64__'))\n"
    "[Windows.UI.Notifications.ToastNotificationManager, "
    "Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
    "[Windows.Data.Xml.Dom.XmlDocument, "
    "Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
    "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(\n"
    "    [Windows.UI.Notifications.ToastTemplateType]::ToastText02\n"
    ")\n"
    "$nodes = $xml.GetElementsByTagName('text')\n"
    "$nodes.Item(0).AppendChild($xml.CreateTextNode($title)) | Out-Null\n"
    "$nodes.Item(1).AppendChild($xml.CreateTextNode($body)) | Out-Null\n"
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)\n"
    "[Windows.UI.Notifications.ToastNotificationManager]"
    "::CreateToastNotifier('__AUMID__').Show($toast)\n"
)


def build_toast_powershell_command(
    *,
    title: str,
    body: str,
    app_id: str = _WIN10_DEFAULT_AUMID,
) -> list[str]:
    """Build a hidden PowerShell -EncodedCommand argv with UTF-8 base64 title/body payloads."""
    title_b64 = base64.b64encode(title[:120].encode("utf-8")).decode("ascii")
    body_b64 = base64.b64encode(body[:300].encode("utf-8")).decode("ascii")
    safe_app_id = app_id.replace("'", "''")
    script = (
        _PS_TOAST_TEMPLATE.replace("__TITLE_B64__", title_b64)
        .replace("__BODY_B64__", body_b64)
        .replace("__AUMID__", safe_app_id)
    )
    encoded_script = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    ps_exe = shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
    return [
        ps_exe,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded_script,
    ]


class WinToastNotifier(BaseNotifier):
    """Native Windows 10 Toast notifier using hidden WinRT PowerShell (zero console flash)."""

    name = "win_toast"

    def __init__(
        self,
        *,
        app_id: str = _WIN10_DEFAULT_AUMID,
        timeout_seconds: int = 15,
        silent_by_default: bool = False,
    ) -> None:
        self._app_id = app_id
        self._timeout = timeout_seconds
        self._silent_by_default = silent_by_default

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        compact_body = " ".join(message.body.split())[:280]
        if message.silent or self._silent_by_default:
            logger.info("Quiet hours active — suppressing Windows Toast: %s", message.title)
            return False
        if dry_run:
            logger.info("[DRY-RUN WinToast] %s — %s", message.title, compact_body[:100])
            return True

        if sys.platform != "win32":
            logger.debug("Skipping WinToast on non-Windows platform (%s).", sys.platform)
            return False

        cmd = build_toast_powershell_command(
            title=f"StudyHub: {message.title}",
            body=compact_body,
            app_id=self._app_id,
        )
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0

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
                startupinfo=startupinfo,
                creationflags=windows_no_window_flags(),
            )
            if completed.returncode != 0:
                logger.warning(
                    "WinToast PowerShell exited with %d: %s",
                    completed.returncode,
                    redact_text((completed.stderr or "")[:300]),
                )
                return False
            return True
        except Exception as exc:
            logger.warning("WinToast notification failed: %s", redact_text(str(exc)))
            return False
