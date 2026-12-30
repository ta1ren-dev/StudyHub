"""Abstract interface for schedule sources (InTime web API, future Stage 2 VK PE parser)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date

from studyhub.schedule.models import FetchResult


class ScheduleFetchError(RuntimeError):
    """Raised when an upstream schedule source fails and no cached fallback is available."""


class BaseScheduleSource(ABC):
    """Abstract schedule provider contract for Stage 1 and Stage 2 sources."""

    source_name: str

    @abstractmethod
    def fetch(
        self,
        date_from: date,
        date_to: date,
        *,
        offline: bool = False,
    ) -> FetchResult:
        """Fetch normalized (and source-filtered) events for [date_from, date_to] inclusive."""
