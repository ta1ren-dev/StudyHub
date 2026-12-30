"""Notification delivery backends (Telegram Bot API, Windows 10 Toast, Stage 2 BaseNotifier)."""

from datetime import datetime

from studyhub.config import SettingsBundle
from studyhub.notifiers.base import (
    BaseNotifier,
    NotificationMessage,
    NotificationSeverity,
    is_in_any_quiet_window,
    is_in_quiet_hours,
)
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
    if bundle.config.notifiers.win_toast.enabled:
        silent = False if ignore_quiet_hours else _is_quiet_now(bundle, now=now)
        notifiers.append(WinToastNotifier(silent_by_default=silent))
    return notifiers


__all__ = [
    "BaseNotifier",
    "NotificationMessage",
    "NotificationSeverity",
    "TelegramNotifier",
    "WinToastNotifier",
    "build_notifiers",
    "build_telegram_notifier",
    "format_telegram_html",
    "is_in_any_quiet_window",
    "is_in_quiet_hours",
    "split_telegram_chunks",
]
