"""Pydantic schemas for upstream events, schedule overrides, PE Trap alerts, and agent JSON."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

EventStatus = Literal["mandatory", "normal", "optional", "skip"]
EventType = Literal["lecture", "practice", "lab", "other"]
Weekday = Literal[
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]

WEEKDAY_NAMES: tuple[Weekday, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _validate_hhmm_value(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not _HHMM_RE.match(cleaned):
        raise ValueError(f"Time '{value}' must be in HH:MM (24-hour) format")
    return cleaned


class UpstreamEvent(BaseModel):
    """Normalized class event emitted by any BaseScheduleSource before overrides."""

    id: str
    start: datetime
    end: datetime
    subject: str
    type: EventType
    raw_type: str | None = None
    room: str = ""
    teacher: str = ""
    source: str = "uni_web"
    lesson_number: int | None = None
    subgroup: str | None = None
    is_subgroup: bool = False


class FetchResult(BaseModel):
    """Result returned by BaseScheduleSource.fetch(), including stale-cache metadata."""

    events: list[UpstreamEvent] = Field(default_factory=list)
    fetched_at: datetime
    is_stale: bool = False
    stale_warning: str | None = None
    warnings: list[str] = Field(default_factory=list)
    upstream_hash: str | None = None


class RecurringRule(BaseModel):
    """Recurring weekday override rule with mandatory subject anchor (PE Trap protection)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    enabled: bool = True
    weekday: Weekday
    start_time: str | None = None
    match_subject: str = Field(min_length=1)
    match_type: EventType | None = None
    status: EventStatus
    valid_until: date | None = None
    note: str = ""

    @field_validator("start_time")
    @classmethod
    def _check_start_time(cls, value: str | None) -> str | None:
        return _validate_hhmm_value(value)


class DateOverride(BaseModel):
    """Date-specific override in queue (higher precedence than recurring_rules)."""

    model_config = ConfigDict(extra="forbid")

    date: date
    match_subject: str = Field(min_length=1)
    start_time: str | None = None
    match_type: EventType | None = None
    status: EventStatus
    room_override: str | None = None
    note: str = ""

    @field_validator("start_time")
    @classmethod
    def _check_start_time(cls, value: str | None) -> str | None:
        return _validate_hhmm_value(value)


class CustomEvent(BaseModel):
    """Optional extra or rescheduled class not yet reflected in upstream InTime."""

    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    date: date
    start_time: str
    end_time: str
    subject: str = Field(min_length=1)
    type: EventType = "other"
    room: str = ""
    teacher: str = ""
    status: EventStatus = "normal"
    note: str = ""

    @field_validator("start_time", "end_time")
    @classmethod
    def _check_times(cls, value: str) -> str:
        validated = _validate_hhmm_value(value)
        assert validated is not None
        return validated

    @model_validator(mode="after")
    def _check_order(self) -> CustomEvent:
        if self.end_time <= self.start_time:
            raise ValueError("end_time must be strictly after start_time")
        return self


class ScheduleOverrides(BaseModel):
    """Root schema for state/schedule_overrides.yaml."""

    model_config = ConfigDict(extra="forbid")

    recurring_rules: list[RecurringRule] = Field(default_factory=list)
    queue: list[DateOverride] = Field(default_factory=list)
    custom_events: list[CustomEvent] = Field(default_factory=list)


class TrapAlert(BaseModel):
    """High-priority PE Trap alert emitted when an anchored slot changes subject."""

    rule_id: str
    date: date
    weekday: Weekday
    start_time: str
    expected_subject: str
    actual_subject: str
    message: str

    @property
    def dedup_key(self) -> str:
        subj = self.actual_subject.strip().lower()
        return f"pe_trap:{self.rule_id}:{self.date.isoformat()}:{subj}"


class PEMeta(BaseModel):
    """Additional PE metadata attached to available PE windows in output/schedule_agent.json."""

    is_preferred_teacher: bool = False
    mode: Literal["regular", "extra"]
    department: str = ""
    weekly_done: int = 0
    weekly_quota: int = 2
    semester_done: int = 0
    semester_target: int = 30


class AgentScheduleEvent(BaseModel):
    """Strict event contract for output/schedule_agent.json."""

    id: str
    start_iso: str
    end_iso: str
    subject: str
    type: EventType
    room: str
    teacher: str
    status: EventStatus
    blocks_time: bool
    source: str
    override_note: str | None = None
    lesson_number: int | None = None
    subgroup: str | None = None
    pe_meta: PEMeta | None = None


class AgentSchedule(BaseModel):
    """Strict top-level schema for output/schedule_agent.json (14–30 day horizon)."""

    generated_at_iso: str
    timezone: str
    group_id: str
    horizon_days: int
    is_stale: bool = False
    stale_warning: str | None = None
    warnings: list[str] = Field(default_factory=list)
    events: list[AgentScheduleEvent] = Field(default_factory=list)


class BuildScheduleResult(BaseModel):
    """Combined result of schedule build pipeline ready for export and alerting."""

    agent_schedule: AgentSchedule
    trap_alerts: list[TrapAlert] = Field(default_factory=list)
    raw_types_by_id: dict[str, str] = Field(default_factory=dict)
