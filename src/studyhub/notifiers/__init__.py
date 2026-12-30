"""Notification delivery backends (Telegram Bot API, Windows 10 Toast, Stage 2 BaseNotifier)."""

from studyhub.config import SettingsBundle
from studyhub.notifiers.base import BaseNotifier, NotificationMessage, NotificationSeverity
from studyhub.notifiers.telegram import (
    TelegramNotifier,
    format_telegram_html,
    split_telegram_chunks,
)
from studyhub.notifiers.win_toast import WinToastNotifier


def build_notifiers(bundle: SettingsBundle) -> list[BaseNotifier]:
    """Instantiate enabled notifiers from config.yaml + .env secrets."""
    notifiers: list[BaseNotifier] = []
    ncfg = bundle.config.notifiers
    secrets = bundle.secrets

    if ncfg.telegram.enabled and secrets.telegram_bot_token and secrets.telegram_chat_id:
        proxy_secret = (
            secrets.telegram_proxy_secret.get_secret_value()
            if secrets.telegram_proxy_secret is not None
            else None
        )
        notifiers.append(
            TelegramNotifier(
                bot_token=secrets.telegram_bot_token.get_secret_value(),
                chat_id=secrets.telegram_chat_id.get_secret_value(),
                api_base_url=str(ncfg.telegram.api_base_url),
                proxy_secret=proxy_secret,
            )
        )
    if ncfg.win_toast.enabled:
        notifiers.append(WinToastNotifier())
    return notifiers


__all__ = [
    "BaseNotifier",
    "NotificationMessage",
    "NotificationSeverity",
    "TelegramNotifier",
    "WinToastNotifier",
    "build_notifiers",
    "format_telegram_html",
    "split_telegram_chunks",
]
