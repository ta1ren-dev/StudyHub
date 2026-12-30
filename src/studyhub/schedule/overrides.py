"""Anchored recurring overrides (PE Trap protection), dated queue, and custom events."""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from studyhub.schedule.models import (
    WEEKDAY_NAMES,
    AgentSchedule,
    AgentScheduleEvent,
    BuildScheduleResult,
    CustomEvent,
    EventStatus,
    FetchResult,
    ScheduleOverrides,
    TrapAlert,
    UpstreamEvent,
)
from studyhub.utils import atomic_write_yaml

logger = logging.getLogger("studyhub.schedule.overrides")


def subject_matches(pattern: str, subject: str) -> bool:
    """Case-insensitive regex match with safe fallback to literal substring."""
    try:
        return re.search(pattern, subject, re.IGNORECASE) is not None
    except re.error:
        return pattern.lower() in subject.lower()


def compute_blocks_time(status: EventStatus, *, optional_blocks_time: bool) -> bool:
    """Compute AgentScheduleEvent.blocks_time according to status and user preference."""
    if status == "skip":
        return False
    if status == "optional":
        return optional_blocks_time
    return True


def load_overrides(path: Path) -> ScheduleOverrides:
    """Load and validate state/schedule_overrides.yaml (empty defaults if missing)."""
    if not path.exists():
        return ScheduleOverrides()
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return ScheduleOverrides()
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping at top level of {path}")
    return ScheduleOverrides.model_validate(raw)


def save_overrides(path: Path, overrides: ScheduleOverrides) -> Path:
    """Atomically write ScheduleOverrides back to YAML with ISO date strings."""
    payload = overrides.model_dump(mode="json", exclude_none=True)
    return atomic_write_yaml(path, payload)


def prune_overrides(
    overrides: ScheduleOverrides,
    *,
    today: date,
) -> tuple[ScheduleOverrides, int]:
    """Remove expired dated queue items, custom events, and expired recurring rules."""
    kept_rules = [
        r for r in overrides.recurring_rules if r.valid_until is None or r.valid_until >= today
    ]
    kept_queue = [q for q in overrides.queue if q.date >= today]
    kept_custom = [c for c in overrides.custom_events if c.date >= today]

    removed = (
        (len(overrides.recurring_rules) - len(kept_rules))
        + (len(overrides.queue) - len(kept_queue))
        + (len(overrides.custom_events) - len(kept_custom))
    )
    return (
        ScheduleOverrides(
            recurring_rules=kept_rules,
            queue=kept_queue,
            custom_events=kept_custom,
        ),
        removed,
    )


def _build_custom_event(
    custom: CustomEvent,
    *,
    tz: ZoneInfo,
    optional_blocks_time: bool,
) -> AgentScheduleEvent:
    sh, sm = (int(x) for x in custom.start_time.split(":"))
    eh, em = (int(x) for x in custom.end_time.split(":"))
    start_dt = datetime.combine(custom.date, time(sh, sm), tzinfo=tz)
    end_dt = datetime.combine(custom.date, time(eh, em), tzinfo=tz)

    if custom.id and custom.id.strip():
        event_id = f"custom:{custom.id.strip()}"
    else:
        raw_fp = (
            f"{custom.date.isoformat()}|{custom.start_time}|{custom.end_time}"
            f"|{custom.subject}|{custom.room}"
        )
        digest = hashlib.sha1(raw_fp.encode("utf-8")).hexdigest()[:10]
        event_id = f"custom:{custom.date.isoformat()}:{custom.start_time}:{digest}"

    return AgentScheduleEvent(
        id=event_id,
        start_iso=start_dt.isoformat(),
        end_iso=end_dt.isoformat(),
        subject=custom.subject.strip(),
        type=custom.type,
        room=custom.room.strip(),
        teacher=custom.teacher.strip(),
        status=custom.status,
        blocks_time=compute_blocks_time(
            custom.status, optional_blocks_time=optional_blocks_time
        ),
        source="custom",
        override_note=custom.note.strip() or None,
        lesson_number=None,
        subgroup=None,
    )


def apply_overrides(
    fetch_result: FetchResult,
    overrides: ScheduleOverrides,
    *,
    group_id: str,
    tz: ZoneInfo,
    horizon_days: int,
    optional_blocks_time: bool,
    today: date,
    date_from: date,
    date_to: date,
    generated_at: datetime | None = None,
) -> BuildScheduleResult:
    """Apply anchored recurring rules (with PE Trap checks), dated queue, and custom events.

    Assumes fetch_result.events are ALREADY filtered by user subgroups so foreign subgroup
    classes in the same time slot can never trigger a false PE Trap.
    """
    now = generated_at or datetime.now(tz)
    upstream_events = fetch_result.events

    # Index subgroup-filtered events by (date, HH:MM) so PE Trap detection checks the whole slot:
    # - Empty slot -> NO PE Trap (alternating weeks / holidays).
    # - Slot has a matching event -> rule applies, NO PE Trap.
    # - Non-empty slot where NO event matches rule.match_subject -> PE Trap!
    events_by_slot: dict[tuple[date, str], list[UpstreamEvent]] = {}
    for ev in upstream_events:
        ev_local = ev.start.astimezone(tz)
        events_by_slot.setdefault((ev_local.date(), ev_local.strftime("%H:%M")), []).append(ev)

    trap_alerts: list[TrapAlert] = []
    seen_trap_keys: set[str] = set()

    # Pre-detect PE Traps on anchored recurring rules (never mutating overrides YAML).
    for (slot_date, slot_hhmm), slot_events in sorted(events_by_slot.items()):
        slot_weekday = WEEKDAY_NAMES[slot_date.weekday()]
        for rule in overrides.recurring_rules:
            if not rule.enabled or rule.start_time is None:
                continue
            if rule.valid_until is not None and slot_date > rule.valid_until:
                continue
            if rule.weekday != slot_weekday or rule.start_time != slot_hhmm:
                continue
            if any(subject_matches(rule.match_subject, ev.subject) for ev in slot_events):
                continue

            for actual_ev in slot_events:
                alert = TrapAlert(
                    rule_id=rule.id,
                    date=slot_date,
                    weekday=slot_weekday,
                    start_time=slot_hhmm,
                    expected_subject=rule.match_subject,
                    actual_subject=actual_ev.subject,
                    message=(
                        f"⚠️ PE Trap: правило '{rule.id}' ({slot_weekday} {slot_hhmm}, "
                        f"ожидалось '{rule.match_subject}') проигнорировано на "
                        f"{slot_date.isoformat()} — в этом слоте теперь «{actual_ev.subject}»!"
                    ),
                )
                if alert.dedup_key not in seen_trap_keys:
                    seen_trap_keys.add(alert.dedup_key)
                    trap_alerts.append(alert)
                    logger.warning("%s", alert.message)

    active_queue = [q for q in overrides.queue if q.date >= today]

    final_events: list[AgentScheduleEvent] = []
    raw_types_by_id: dict[str, str] = {}

    for ev in upstream_events:
        start_local = ev.start.astimezone(tz)
        end_local = ev.end.astimezone(tz)
        ev_date = start_local.date()
        ev_weekday = WEEKDAY_NAMES[ev_date.weekday()]
        ev_hhmm = start_local.strftime("%H:%M")

        status: EventStatus = "normal"
        room = ev.room
        override_note: str | None = None

        # Layer 1: Anchored recurring rules
        for rule in overrides.recurring_rules:
            if not rule.enabled:
                continue
            if rule.valid_until is not None and ev_date > rule.valid_until:
                continue
            if rule.weekday != ev_weekday:
                continue
            if rule.start_time is not None and rule.start_time != ev_hhmm:
                continue
            if not subject_matches(rule.match_subject, ev.subject):
                continue
            if rule.match_type is not None and rule.match_type != ev.type:
                continue
            status = rule.status
            override_note = rule.note.strip() or f"Правило: {rule.id}"

        # Layer 2: Date-specific queue (always wins over recurring rules)
        for item in active_queue:
            if item.date != ev_date:
                continue
            if item.start_time is not None and item.start_time != ev_hhmm:
                continue
            if item.match_type is not None and item.match_type != ev.type:
                continue
            if not subject_matches(item.match_subject, ev.subject):
                continue
            status = item.status
            if item.room_override and item.room_override.strip():
                room = item.room_override.strip()
            override_note = item.note.strip() or f"Правка на {item.date.isoformat()}"

        final_events.append(
            AgentScheduleEvent(
                id=ev.id,
                start_iso=start_local.isoformat(),
                end_iso=end_local.isoformat(),
                subject=ev.subject,
                type=ev.type,
                room=room,
                teacher=ev.teacher,
                status=status,
                blocks_time=compute_blocks_time(
                    status, optional_blocks_time=optional_blocks_time
                ),
                source=ev.source,
                override_note=override_note,
                lesson_number=ev.lesson_number,
                subgroup=ev.subgroup,
            )
        )
        if ev.raw_type:
            raw_types_by_id[ev.id] = ev.raw_type

    # Layer 3: Custom / rescheduled events inside [date_from, date_to]
    for custom in overrides.custom_events:
        if custom.date < today:
            continue
        if custom.date < date_from or custom.date > date_to:
            continue
        final_events.append(
            _build_custom_event(
                custom,
                tz=tz,
                optional_blocks_time=optional_blocks_time,
            )
        )

    final_events.sort(key=lambda item: (item.start_iso, item.end_iso, item.subject, item.id))

    warnings = list(fetch_result.warnings)
    warnings.extend(alert.message for alert in trap_alerts)

    agent_schedule = AgentSchedule(
        generated_at_iso=now.isoformat(),
        timezone=str(tz.key),
        group_id=group_id,
        horizon_days=horizon_days,
        is_stale=fetch_result.is_stale,
        stale_warning=fetch_result.stale_warning,
        warnings=warnings,
        events=final_events,
    )
    return BuildScheduleResult(
        agent_schedule=agent_schedule,
        trap_alerts=trap_alerts,
        raw_types_by_id=raw_types_by_id,
    )
