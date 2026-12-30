"""Abstract notifier interface shared by Stage 1 (Telegram, WinToast) and Stage 2 plugins."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

from pydantic import BaseModel

NotificationSeverity = Literal["critical", "action", "info"]


class NotificationMessage(BaseModel):
    """Structured notification payload delivered to any BaseNotifier."""

    title: str
    body: str
    severity: NotificationSeverity = "info"
    source: str = "studyhub"
    url: str | None = None


class BaseNotifier(ABC):
    """Abstract notifier contract for Telegram, Windows Toast, and Stage 2 exporters."""

    name: str

    @abstractmethod
    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        """Deliver a notification. Return True on success (or dry-run), False on failure."""
