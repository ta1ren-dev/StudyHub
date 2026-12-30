"""Pydantic schemas for manual deadlines, Moodle overrides, offline cache, and audit."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from studyhub.moodle.models import MoodleDeadlineEvent

CustomDeadlineStatus = Literal["open", "done", "ignored"]
MoodleOverrideStatus = Literal["active", "done", "ignored"]
UnifiedDeadlineStatus = Literal["open", "active", "done", "ignored"]
SuspiciousReason = Literal["no_due_date", "overdue_over_30_days"]


def _validate_iso_datetime(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    datetime.fromisoformat(cleaned)
    return cleaned


class CustomDeadline(BaseModel):
    """Manual student-added deadline stored in state/deadline_overrides.yaml."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    course: str = Field(min_length=1)
    title: str = Field(min_length=1)
    due_iso: str = Field(min_length=1)
    status: CustomDeadlineStatus = "open"
    note: str = ""

    @field_validator("due_iso")
    @classmethod
    def _check_due_iso(cls, value: str) -> str:
        validated = _validate_iso_datetime(value)
        if validated is None:
            raise ValueError("due_iso cannot be empty")
        return validated


class MoodleDeadlineOverride(BaseModel):
    """Override or resolution for a Moodle assignment/event (by ID or course_id + title)."""

    model_config = ConfigDict(extra="forbid")

    assignment_id: int | None = None
    modulename: str | None = None
    course_id: int | None = None
    title: str | None = None
    due_override_iso: str | None = None
    status: MoodleOverrideStatus = "active"
    note: str = ""

    @field_validator("due_override_iso")
    @classmethod
    def _check_override_iso(cls, value: str | None) -> str | None:
        return _validate_iso_datetime(value)

    @model_validator(mode="after")
    def _check_matcher(self) -> MoodleDeadlineOverride:
        if self.assignment_id is None and not (self.course_id is not None and self.title):
            raise ValueError(
                "MoodleDeadlineOverride requires `assignment_id` or both `course_id` and `title`"
            )
        return self


class DeadlineOverrides(BaseModel):
    """Root schema for state/deadline_overrides.yaml."""

    model_config = ConfigDict(extra="forbid")

    custom_deadlines: list[CustomDeadline] = Field(default_factory=list)
    moodle_overrides: list[MoodleDeadlineOverride] = Field(default_factory=list)


class CachedMoodleAssignment(BaseModel):
    """Compact cached assignment metadata (no raw HTML) stored in state/moodle_deadlines.json."""

    id: int
    cmid: int
    course_id: int
    course_name: str = ""
    name: str
    duedate: int = 0
    cutoffdate: int = 0
    timemodified: int = 0
    url: str | None = None


class MoodleDeadlinesCache(BaseModel):
    """Offline cache of Moodle assignments and calendar events in state/moodle_deadlines.json."""

    fetched_at_iso: str
    assignments: list[CachedMoodleAssignment] = Field(default_factory=list)
    calendar_events: list[MoodleDeadlineEvent] = Field(default_factory=list)


class UnifiedDeadline(BaseModel):
    """Merged, deduplicated deadline from Moodle assignments, calendar events, or manual entries."""

    id: str
    moodle_id: int | None = None
    cmid: int | None = None
    source: Literal["custom", "moodle_assign", "moodle_calendar"]
    modulename: str = ""
    course_id: int | None = None
    course: str
    title: str
    due_iso: str | None = None
    status: UnifiedDeadlineStatus
    overdue: bool = False
    is_overridden: bool = False
    note: str = ""
    url: str | None = None


class SuspiciousDeadline(BaseModel):
    """Moodle assignment with duedate == 0 or overdue > 30 days and no user override yet."""

    assignment_id: int
    cmid: int
    course_id: int
    course: str
    title: str
    reason: SuspiciousReason
    due_iso: str | None = None
    days_overdue: int | None = None
    url: str | None = None


class DeadlinesSnapshot(BaseModel):
    """Combined result of merging Moodle + manual deadlines and running suspicious audit."""

    generated_at_iso: str
    is_stale: bool = False
    stale_warning: str | None = None
    deadlines: list[UnifiedDeadline] = Field(default_factory=list)
    suspicious_deadlines: list[SuspiciousDeadline] = Field(default_factory=list)
