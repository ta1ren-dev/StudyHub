"""Schedule engine: InTime parser, subgroup filtering, PE Trap overrides, and exporters."""

from studyhub.schedule.base import BaseScheduleSource, ScheduleFetchError
from studyhub.schedule.exporter import export_schedule, render_schedule_markdown, sync_schedule
from studyhub.schedule.models import (
    AgentSchedule,
    AgentScheduleEvent,
    BuildScheduleResult,
    CustomEvent,
    DateOverride,
    EventStatus,
    EventType,
    FetchResult,
    RecurringRule,
    ScheduleOverrides,
    TrapAlert,
    UpstreamEvent,
    Weekday,
)
from studyhub.schedule.overrides import (
    apply_overrides,
    compute_blocks_time,
    load_overrides,
    prune_overrides,
    save_overrides,
    subject_matches,
)
from studyhub.schedule.uni_web import (
    InTimeScheduleSource,
    filter_events_by_subgroups,
    parse_intime_payload,
)

__all__ = [
    "AgentSchedule",
    "AgentScheduleEvent",
    "BaseScheduleSource",
    "BuildScheduleResult",
    "CustomEvent",
    "DateOverride",
    "EventStatus",
    "EventType",
    "FetchResult",
    "InTimeScheduleSource",
    "RecurringRule",
    "ScheduleFetchError",
    "ScheduleOverrides",
    "TrapAlert",
    "UpstreamEvent",
    "Weekday",
    "apply_overrides",
    "compute_blocks_time",
    "export_schedule",
    "filter_events_by_subgroups",
    "load_overrides",
    "parse_intime_payload",
    "prune_overrides",
    "render_schedule_markdown",
    "save_overrides",
    "subject_matches",
    "sync_schedule",
]
