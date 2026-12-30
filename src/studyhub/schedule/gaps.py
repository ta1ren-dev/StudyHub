"""TSU bell-grid gap engine (explicit `Окно` + PE slot matching for human views only)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal

from studyhub.schedule.models import AgentScheduleEvent


@dataclass(frozen=True)
class BellSlot:
    """Single TSU academic bell slot (pairs 1–7)."""

    number: int
    start_hhmm: str
    end_hhmm: str
    start_min: int
    end_min: int


def _hhmm_to_min(hhmm: str) -> int:
    h, m = (int(x) for x in hhmm.split(":"))
    return h * 60 + m


TSU_BELL_SLOTS: tuple[BellSlot, ...] = (
    BellSlot(1, "08:45", "10:20", _hhmm_to_min("08:45"), _hhmm_to_min("10:20")),
    BellSlot(2, "10:35", "12:10", _hhmm_to_min("10:35"), _hhmm_to_min("12:10")),
    BellSlot(3, "12:25", "14:00", _hhmm_to_min("12:25"), _hhmm_to_min("14:00")),
    BellSlot(4, "14:45", "16:20", _hhmm_to_min("14:45"), _hhmm_to_min("16:20")),
    BellSlot(5, "16:35", "18:10", _hhmm_to_min("16:35"), _hhmm_to_min("18:10")),
    BellSlot(6, "18:25", "20:00", _hhmm_to_min("18:25"), _hhmm_to_min("20:00")),
    BellSlot(7, "20:15", "21:50", _hhmm_to_min("20:15"), _hhmm_to_min("21:50")),
)

TSU_BELL_BY_NUMBER: dict[int, BellSlot] = {slot.number: slot for slot in TSU_BELL_SLOTS}
MIN_SLOT_OVERLAP_MINUTES = 30


@dataclass
class DaySlotRow:
    """Single rendered row in a human daily timeline (real classes, interior gap, or PE slot)."""

    kind: Literal["events", "gap", "pe_only"]
    lesson_number: int | None
    start_hhmm: str
    end_hhmm: str
    events: list[AgentScheduleEvent] = field(default_factory=list)
    pe_options: list[AgentScheduleEvent] = field(default_factory=list)


def _event_minutes(event: AgentScheduleEvent) -> tuple[int, int]:
    st = datetime.fromisoformat(event.start_iso)
    en = datetime.fromisoformat(event.end_iso)
    return st.hour * 60 + st.minute, en.hour * 60 + en.minute


def match_event_to_bell_slot(
    event: AgentScheduleEvent,
    *,
    min_overlap_minutes: int = MIN_SLOT_OVERLAP_MINUTES,
) -> int | None:
    """Map an event to TSU pair 1..7 by explicit lesson_number or >=30m interval overlap."""
    if (
        event.source != "vk_pe_xlsx"
        and event.lesson_number is not None
        and event.lesson_number in TSU_BELL_BY_NUMBER
    ):
        return event.lesson_number

    ev_start, ev_end = _event_minutes(event)
    best_num: int | None = None
    best_overlap = 0
    for slot in TSU_BELL_SLOTS:
        overlap = min(ev_end, slot.end_min) - max(ev_start, slot.start_min)
        if overlap >= min_overlap_minutes and overlap > best_overlap:
            best_overlap = overlap
            best_num = slot.number
    return best_num


def _sort_pe_options(options: list[AgentScheduleEvent]) -> list[AgentScheduleEvent]:
    return sorted(
        options,
        key=lambda ev: (
            0 if (ev.pe_meta and ev.pe_meta.is_preferred_teacher) else 1,
            ev.start_iso,
            ev.teacher,
            ev.room,
        ),
    )


def format_pe_short_hint(pe_options: list[AgentScheduleEvent], *, max_items: int = 2) -> str:
    """Format compact Russian hint for PE options inside a gap (e.g. ЛФК (зал №05, Соловьева))."""
    if not pe_options:
        return ""
    ordered = _sort_pe_options(pe_options)
    dept = (ordered[0].pe_meta.department if ordered[0].pe_meta else "") or "Физра"
    shown: list[str] = []
    for ev in ordered[:max_items]:
        star = "⭐ " if (ev.pe_meta and ev.pe_meta.is_preferred_teacher) else ""
        parts = [p for p in (ev.room, f"{star}{ev.teacher}".strip() if ev.teacher else "") if p]
        fallback_t = datetime.fromisoformat(ev.start_iso).strftime("%H:%M")
        shown.append(", ".join(parts) if parts else fallback_t)
    extra = f" +{len(ordered) - max_items}" if len(ordered) > max_items else ""
    return f"{dept} ({'; '.join(shown)}{extra})"


def build_day_timeline(
    day_events: list[AgentScheduleEvent],
    *,
    include_standalone_pe: bool = True,
) -> list[DaySlotRow]:
    """Build ordered daily slots with explicit `gap` rows ONLY between first & last active class.

    - Synthetic `gap` rows are strictly for human renderers (NEVER written to schedule_agent.json).
    - Days with 0 or 1 active (non-skip) class emit zero synthetic `gap` rows.
    - A `skip` class between active classes stays visible as `kind="events"` (never dropped).
    - PE options (`vk_pe_xlsx`) are matched to TSU bell pairs by >=30m time interval overlap.
    """
    class_events = [ev for ev in day_events if ev.source != "vk_pe_xlsx"]
    pe_events = [ev for ev in day_events if ev.source == "vk_pe_xlsx"]

    classes_by_slot: dict[int, list[AgentScheduleEvent]] = {}
    off_grid_classes: list[AgentScheduleEvent] = []
    for ev in class_events:
        slot_num = match_event_to_bell_slot(ev)
        if slot_num is not None:
            classes_by_slot.setdefault(slot_num, []).append(ev)
        else:
            off_grid_classes.append(ev)

    pe_by_slot: dict[int, list[AgentScheduleEvent]] = {}
    off_grid_pe: list[AgentScheduleEvent] = []
    for ev in pe_events:
        slot_num = match_event_to_bell_slot(ev)
        if slot_num is not None:
            pe_by_slot.setdefault(slot_num, []).append(ev)
        else:
            off_grid_pe.append(ev)

    active_slots = sorted(
        slot_num
        for slot_num, evs in classes_by_slot.items()
        if any(e.status != "skip" for e in evs)
    )
    first_active = active_slots[0] if len(active_slots) >= 2 else None
    last_active = active_slots[-1] if len(active_slots) >= 2 else None

    rows: list[DaySlotRow] = []
    for slot in TSU_BELL_SLOTS:
        slot_classes = classes_by_slot.get(slot.number, [])
        slot_pe = _sort_pe_options(pe_by_slot.get(slot.number, []))

        if slot_classes:
            rows.append(
                DaySlotRow(
                    kind="events",
                    lesson_number=slot.number,
                    start_hhmm=slot.start_hhmm,
                    end_hhmm=slot.end_hhmm,
                    events=slot_classes,
                    pe_options=slot_pe,
                )
            )
            continue

        is_interior_gap = (
            first_active is not None
            and last_active is not None
            and first_active < slot.number < last_active
        )
        if is_interior_gap:
            rows.append(
                DaySlotRow(
                    kind="gap",
                    lesson_number=slot.number,
                    start_hhmm=slot.start_hhmm,
                    end_hhmm=slot.end_hhmm,
                    events=[],
                    pe_options=slot_pe,
                )
            )
        elif include_standalone_pe and slot_pe:
            rows.append(
                DaySlotRow(
                    kind="pe_only",
                    lesson_number=slot.number,
                    start_hhmm=slot.start_hhmm,
                    end_hhmm=slot.end_hhmm,
                    events=[],
                    pe_options=slot_pe,
                )
            )

    for ev in off_grid_classes:
        st = datetime.fromisoformat(ev.start_iso).strftime("%H:%M")
        en = datetime.fromisoformat(ev.end_iso).strftime("%H:%M")
        rows.append(
            DaySlotRow(
                kind="events",
                lesson_number=None,
                start_hhmm=st,
                end_hhmm=en,
                events=[ev],
                pe_options=[],
            )
        )

    if include_standalone_pe:
        for ev in _sort_pe_options(off_grid_pe):
            st = datetime.fromisoformat(ev.start_iso).strftime("%H:%M")
            en = datetime.fromisoformat(ev.end_iso).strftime("%H:%M")
            rows.append(
                DaySlotRow(
                    kind="pe_only",
                    lesson_number=None,
                    start_hhmm=st,
                    end_hhmm=en,
                    events=[],
                    pe_options=[ev],
                )
            )

    rows.sort(key=lambda r: (r.start_hhmm, r.lesson_number or 99))
    return rows


def resolve_week_monday(
    anchor: date,
    *,
    this_week: bool = False,
    next_week: bool = False,
) -> date:
    """Resolve Monday for weekly grid rendering / `studyhub schedule send`."""
    monday = anchor - timedelta(days=anchor.weekday())
    if next_week:
        return monday + timedelta(days=7)
    if not this_week and anchor.weekday() == 6:
        # On Sunday default to the upcoming Mon–Sat week unless --week was explicitly requested
        return monday + timedelta(days=7)
    return monday
