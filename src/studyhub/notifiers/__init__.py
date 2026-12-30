"""Notification delivery backends (Telegram Bot API, Windows/Linux/macOS native OS notifiers)."""

import sys
from datetime import datetime

from studyhub.config import SettingsBundle
from studyhub.notifiers.base import (
    BaseNotifier,
    NotificationMessage,
    NotificationSeverity,
    is_in_any_quiet_window,
    is_in_quiet_hours,
)
from studyhub.notifiers.linux_notify import LinuxNotifyNotifier
from studyhub.notifiers.macos_notify import MacOSNotifier
from studyhub.notifiers.telegram import (
    TelegramNotifier,
    format_telegram_html,
    split_telegram_chunks,
)
from studyhub.notifiers.win_toast import WinToastNotifier


def _is_quiet_now(bundle: SettingsBundle, *, now: datetime | None = None) -> bool:
    mcfg = bundle.config.monitor
    current = now or datetime.now(bundle.config.tzinfo)
    return is_in_any_quiet_window(
        current,
        enabled=mcfg.quiet_hours_enabled,
        windows=mcfg.effective_quiet_windows,
    )


def build_os_notifier(
    *,
    silent_by_default: bool = False,
    platform: str | None = None,
) -> BaseNotifier | None:
    """Select the native OS desktop notifier for the active (or given) platform."""
    plat = platform or sys.platform
    if plat == "win32":
        return WinToastNotifier(silent_by_default=silent_by_default)
    if plat == "darwin":
        return MacOSNotifier(silent_by_default=silent_by_default)
    if plat.startswith("linux"):
        return LinuxNotifyNotifier(silent_by_default=silent_by_default)
    return None


def build_telegram_notifier(
    bundle: SettingsBundle,
    *,
    now: datetime | None = None,
    ignore_quiet_hours: bool = False,
) -> TelegramNotifier | None:
    """Instantiate TelegramNotifier if enabled and credentials are present in .env."""
    ncfg = bundle.config.notifiers
    secrets = bundle.secrets
    if not (ncfg.telegram.enabled and secrets.telegram_bot_token and secrets.telegram_chat_id):
        return None
    proxy_secret = (
        secrets.telegram_proxy_secret.get_secret_value()
        if secrets.telegram_proxy_secret is not None
        else None
    )
    silent = False if ignore_quiet_hours else _is_quiet_now(bundle, now=now)
    return TelegramNotifier(
        bot_token=secrets.telegram_bot_token.get_secret_value(),
        chat_id=secrets.telegram_chat_id.get_secret_value(),
        api_base_url=str(ncfg.telegram.api_base_url),
        proxy_secret=proxy_secret,
        proxy_url=ncfg.telegram.proxy_url,
        silent_by_default=silent,
    )


def build_notifiers(
    bundle: SettingsBundle,
    *,
    now: datetime | None = None,
    ignore_quiet_hours: bool = False,
) -> list[BaseNotifier]:
    """Instantiate enabled notifiers from config.yaml + .env secrets (respecting quiet hours)."""
    notifiers: list[BaseNotifier] = []
    tg = build_telegram_notifier(bundle, now=now, ignore_quiet_hours=ignore_quiet_hours)
    if tg is not None:
        notifiers.append(tg)
    # Keep legacy config key `notifiers.win_toast.enabled` for 100% config.yaml compatibility,
    # while automatically selecting the native notifier for Windows, macOS, or Linux.
    if bundle.config.notifiers.win_toast.enabled:
        silent = False if ignore_quiet_hours else _is_quiet_now(bundle, now=now)
        os_notifier = build_os_notifier(silent_by_default=silent)
        if os_notifier is not None:
            notifiers.append(os_notifier)
    return notifiers


__all__ = [
    "BaseNotifier",
    "LinuxNotifyNotifier",
    "MacOSNotifier",
    "NotificationMessage",
    "NotificationSeverity",
    "TelegramNotifier",
    "WinToastNotifier",
    "build_notifiers",
    "build_os_notifier",
    "build_telegram_notifier",
    "format_telegram_html",
    "is_in_any_quiet_window",
    "is_in_quiet_hours",
    "split_telegram_chunks",
]
