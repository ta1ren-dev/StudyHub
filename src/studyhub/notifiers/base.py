"""Abstract notifier interface shared by Stage 1 (Telegram, WinToast) and Stage 2 plugins."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

NotificationSeverity = Literal["critical", "action", "info"]


def is_in_quiet_hours(
    now: datetime,
    *,
    enabled: bool,
    start_hhmm: str,
    end_hhmm: str,
) -> bool:
    """Return True if local `now` falls within [start_hhmm, end_hhmm) (supports midnight wrap)."""
    if not enabled:
        return False
    sh, sm = (int(x) for x in start_hhmm.strip().split(":"))
    eh, em = (int(x) for x in end_hhmm.strip().split(":"))
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    cur_m = now.hour * 60 + now.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    return cur_m >= start_m or cur_m < end_m


def is_in_any_quiet_window(
    now: datetime,
    *,
    enabled: bool,
    windows: Sequence[tuple[str, str]],
) -> bool:
    """Return True if local `now` falls into ANY configured quiet-hours window."""
    if not enabled:
        return False
    return any(
        is_in_quiet_hours(now, enabled=True, start_hhmm=st, end_hhmm=en)
        for st, en in windows
    )


class NotificationMessage(BaseModel):
    """Structured notification payload delivered to any BaseNotifier."""

    title: str
    body: str
    severity: NotificationSeverity = "info"
    source: str = "studyhub"
    url: str | None = None
    silent: bool = False


class BaseNotifier(ABC):
    """Abstract notifier contract for Telegram, Windows Toast, and Stage 2 exporters."""

    name: str

    @abstractmethod
    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        """Deliver a notification. Return True on success (or dry-run), False on failure."""
