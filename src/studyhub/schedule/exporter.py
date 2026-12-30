"""Schedule export (output/schedule_human.md + output/schedule_agent.json) and sync service."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from studyhub.config import SettingsBundle
from studyhub.schedule.base import BaseScheduleSource
from studyhub.schedule.models import AgentSchedule, AgentScheduleEvent, BuildScheduleResult
from studyhub.schedule.overrides import apply_overrides, load_overrides
from studyhub.schedule.uni_web import InTimeScheduleSource
from studyhub.utils import atomic_write_json, atomic_write_text

_RU_WEEKDAYS: tuple[str, ...] = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")

_RAW_TYPE_LABELS: dict[str, str] = {
    "LECTURE": "Лекция",
    "PRACTICE": "Практика",
    "SEMINAR": "Семинар",
    "LABORATORY": "Лабораторная",
    "CREDIT": "Зачёт",
    "DIFFERENTIAL_CREDIT": "Диф. зачёт",
    "EXAM": "Экзамен",
    "CONSULTATION": "Консультация",
    "CONTROL_WORK": "Контрольная",
}

_EVENT_TYPE_LABELS: dict[str, str] = {
    "lecture": "Лекция",
    "practice": "Практика",
    "lab": "Лабораторная",
    "other": "Занятие",
}


def _format_type_label(event: AgentScheduleEvent, raw_types_by_id: dict[str, str]) -> str:
    raw = raw_types_by_id.get(event.id)
    if raw and raw in _RAW_TYPE_LABELS:
        return _RAW_TYPE_LABELS[raw]
    return _EVENT_TYPE_LABELS.get(event.type, event.type)


def _format_event_line(event: AgentScheduleEvent, raw_types_by_id: dict[str, str]) -> str:
    start_dt = datetime.fromisoformat(event.start_iso)
    end_dt = datetime.fromisoformat(event.end_iso)
    time_range = f"{start_dt.strftime('%H:%M')}–{end_dt.strftime('%H:%M')}"
    pair_prefix = f"№{event.lesson_number} " if event.lesson_number is not None else ""
    type_label = _format_type_label(event, raw_types_by_id)
    subgroup_suffix = f" ({event.subgroup})" if event.subgroup else ""

    details: list[str] = [type_label]
    if event.room:
        details.append(event.room)
    if event.teacher:
        details.append(event.teacher)
    details_str = " · ".join(details)

    subject_display = f"**{event.subject}**{subgroup_suffix}"
    status_badge = ""
    if event.status == "mandatory":
        status_badge = " 🔴 `[Обязательно]`"
    elif event.status == "optional":
        status_badge = " 🟡 `[По желанию]`"
    elif event.status == "skip":
        subject_display = f"~~{event.subject}{subgroup_suffix}~~"
        status_badge = " ⏭️ `[Пропуск]`"

    note_suffix = f" — *{event.override_note}*" if event.override_note else ""
    return (
        f"- **{pair_prefix}{time_range}** | "
        f"{subject_display}{status_badge} — {details_str}{note_suffix}"
    )


def render_schedule_markdown(
    schedule: AgentSchedule,
    *,
    raw_types_by_id: dict[str, str] | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> str:
    """Render AgentSchedule as readable Russian Markdown grouped by date."""
    raw_map = raw_types_by_id or {}
    lines: list[str] = [
        "# Расписание занятий (StudyHub)",
        "",
        (
            f"- Обновлено: `{schedule.generated_at_iso}`  "
            f"| Часовой пояс: `{schedule.timezone}`  "
            f"| Горизонт: `{schedule.horizon_days}` дн."
        ),
        "",
    ]

    if schedule.is_stale and schedule.stale_warning:
        lines.extend([f"> **{schedule.stale_warning}**", ""])

    if schedule.warnings:
        lines.append("## ⚠️ Предупреждения")
        lines.append("")
        for warn in schedule.warnings:
            lines.append(f"- {warn}")
        lines.append("")

    events_by_day: dict[date, list[AgentScheduleEvent]] = {}
    for ev in schedule.events:
        ev_date = datetime.fromisoformat(ev.start_iso).date()
        if date_from is not None and ev_date < date_from:
            continue
        if date_to is not None and ev_date > date_to:
            continue
        events_by_day.setdefault(ev_date, []).append(ev)

    if not events_by_day:
        lines.append("_Занятий в выбранном периоде нет._")
        lines.append("")
        return "\n".join(lines)

    for day in sorted(events_by_day):
        wd = _RU_WEEKDAYS[day.weekday()]
        lines.append(f"## {wd}, {day.strftime('%d.%m.%Y')}")
        lines.append("")
        for ev in events_by_day[day]:
            lines.append(_format_event_line(ev, raw_map))
        lines.append("")

    return "\n".join(lines)


def export_schedule(
    result: BuildScheduleResult,
    *,
    human_path: Path,
    agent_path: Path,
) -> tuple[Path, Path]:
    """Atomically write output/schedule_human.md and output/schedule_agent.json."""
    markdown = render_schedule_markdown(
        result.agent_schedule,
        raw_types_by_id=result.raw_types_by_id,
    )
    atomic_write_text(human_path, markdown)
    atomic_write_json(agent_path, result.agent_schedule.model_dump(mode="json"))
    return human_path, agent_path


def sync_schedule(
    bundle: SettingsBundle,
    *,
    days: int | None = None,
    start_date: date | None = None,
    offline: bool = False,
    dry_run: bool = False,
    source: BaseScheduleSource | None = None,
) -> BuildScheduleResult:
    """Run the full schedule pipeline: upstream -> subgroups -> overrides/PE Trap -> export."""
    cfg = bundle.config
    tz = cfg.tzinfo
    now = datetime.now(tz)
    today = now.date()

    horizon = days if days is not None else cfg.schedule.horizon_days
    if horizon < 1 or horizon > 30:
        raise ValueError("days must be between 1 and 30")

    date_from = start_date or today
    date_to = date_from + timedelta(days=horizon - 1)

    active_source = source or InTimeScheduleSource(
        config=cfg.schedule,
        tz=tz,
        cache_path=bundle.paths.upstream_schedule_file,
    )
    fetch_result = active_source.fetch(date_from, date_to, offline=offline)
    overrides = load_overrides(bundle.paths.overrides_file)

    result = apply_overrides(
        fetch_result,
        overrides,
        group_id=cfg.schedule.group_id,
        tz=tz,
        horizon_days=horizon,
        optional_blocks_time=cfg.schedule.optional_blocks_time,
        today=today,
        date_from=date_from,
        date_to=date_to,
        generated_at=now,
    )

    if not dry_run:
        export_schedule(
            result,
            human_path=bundle.paths.schedule_human_file,
            agent_path=bundle.paths.schedule_agent_file,
        )

    return result
