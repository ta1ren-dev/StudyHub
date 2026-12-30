"""Schedule export (output/schedule_human.md + output/schedule_agent.json) and sync service."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

from studyhub.config import SettingsBundle
from studyhub.schedule.base import BaseScheduleSource
from studyhub.schedule.gaps import (
    build_day_timeline,
    format_pe_short_hint,
    resolve_week_monday,
)
from studyhub.schedule.grid_renderer import (
    render_schedule_grid_markdown,
    render_schedule_grid_png,
)
from studyhub.schedule.models import AgentSchedule, AgentScheduleEvent, BuildScheduleResult
from studyhub.schedule.overrides import apply_overrides, load_overrides
from studyhub.schedule.uni_web import InTimeScheduleSource
from studyhub.schedule.vk_pe_xlsx import (
    count_semester_visits,
    count_weekly_visits,
    load_pe_tracker,
    merge_pe_windows_into_schedule,
)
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

    pe_prefix = "🏃 " if event.source == "vk_pe_xlsx" else ""
    subject_display = f"{pe_prefix}**{event.subject}**{subgroup_suffix}"
    status_badge = ""
    if event.status == "mandatory":
        status_badge = " 🔴 `[Обязательно]`"
    elif event.status == "optional":
        if event.source == "vk_pe_xlsx" and event.pe_meta is not None:
            mode_tag = "Отработка" if event.pe_meta.mode == "extra" else "Физра"
            status_badge = f" 🟢 `[{mode_tag}]`"
        else:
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
        timeline = build_day_timeline(events_by_day[day], include_standalone_pe=True)
        for row in timeline:
            if row.kind == "gap":
                pair_prefix = f"№{row.lesson_number} " if row.lesson_number is not None else ""
                pe_suffix = ""
                if row.pe_options:
                    pe_suffix = f" · 🏃 можно на {format_pe_short_hint(row.pe_options)}"
                lines.append(
                    f"- **{pair_prefix}{row.start_hhmm}–{row.end_hhmm}** | ⬜ **Окно**{pe_suffix}"
                )
            elif row.kind == "pe_only":
                for pe_ev in row.pe_options:
                    lines.append(_format_event_line(pe_ev, raw_map))
            else:
                for ev in row.events:
                    lines.append(_format_event_line(ev, raw_map))
        lines.append("")

    return "\n".join(lines)


def _build_pe_summary_banner(bundle: SettingsBundle, *, reference_date: date) -> str | None:
    pe_cfg = bundle.config.pe
    if not pe_cfg.enabled:
        return None
    tracker = load_pe_tracker(bundle.paths.pe_tracker_file)
    w_done = count_weekly_visits(tracker, reference_date)
    s_done = count_semester_visits(tracker)
    dept = pe_cfg.department or "Физра"
    return (
        f"Физра ({dept}): {w_done}/{pe_cfg.weekly_quota} на неделе "
        f"({s_done}/{pe_cfg.semester_target} за семестр)"
    )


def export_schedule(
    result: BuildScheduleResult,
    *,
    human_path: Path,
    agent_path: Path,
    grid_md_path: Path | None = None,
    grid_png_path: Path | None = None,
    grid_result: BuildScheduleResult | None = None,
    week_start: date | None = None,
    pe_summary: str | None = None,
    today: date | None = None,
) -> tuple[Path, Path]:
    """Atomically write schedule_human.md, schedule_agent.json, and optional weekly MD/PNG grids."""
    markdown = render_schedule_markdown(
        result.agent_schedule,
        raw_types_by_id=result.raw_types_by_id,
    )
    atomic_write_text(human_path, markdown)
    atomic_write_json(agent_path, result.agent_schedule.model_dump(mode="json"))

    if grid_md_path is not None or grid_png_path is not None:
        anchor = week_start or resolve_week_monday(today or date.today())
        grid_src = grid_result or result
        if grid_md_path is not None:
            grid_md = render_schedule_grid_markdown(
                grid_src.agent_schedule,
                week_start=anchor,
                raw_types_by_id=grid_src.raw_types_by_id,
                pe_summary=pe_summary,
            )
            atomic_write_text(grid_md_path, grid_md)
        if grid_png_path is not None:
            render_schedule_grid_png(
                grid_src.agent_schedule,
                grid_png_path,
                week_start=anchor,
                raw_types_by_id=grid_src.raw_types_by_id,
                pe_summary=pe_summary,
                today=today,
            )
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
    week_monday = resolve_week_monday(date_from, this_week=(start_date is not None))
    # When exporting mid-week, include Monday..date_from in the upstream fetch so the weekly
    # grid (schedule_grid.md/.png) renders Mon/Tue too while keeping schedule_agent.json scoped
    # strictly to [date_from, date_to].
    fetch_from = min(date_from, week_monday) if not dry_run else date_from
    fetch_to = max(date_to, week_monday + timedelta(days=6)) if not dry_run else date_to

    active_source = source or InTimeScheduleSource(
        config=cfg.schedule,
        tz=tz,
        cache_path=bundle.paths.upstream_schedule_file,
    )
    fetch_result = active_source.fetch(fetch_from, fetch_to, offline=offline)
    overrides = load_overrides(bundle.paths.overrides_file)

    agent_fetch = fetch_result
    if fetch_from < date_from or fetch_to > date_to:
        scoped_events = [
            ev
            for ev in fetch_result.events
            if date_from <= ev.start.astimezone(tz).date() <= date_to
        ]
        if scoped_events or not fetch_result.is_stale:
            agent_fetch = fetch_result.model_copy(update={"events": scoped_events})

    result = apply_overrides(
        agent_fetch,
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

    if cfg.pe.enabled:
        merged_schedule = merge_pe_windows_into_schedule(
            result.agent_schedule,
            pe_cfg=cfg.pe,
            tracker_path=bundle.paths.pe_tracker_file,
            tz=tz,
            date_from=date_from,
            date_to=date_to,
        )
        if merged_schedule is not result.agent_schedule:
            result = result.model_copy(update={"agent_schedule": merged_schedule})

    if not dry_run:
        grid_result = result
        if week_monday < date_from:
            week_end = week_monday + timedelta(days=6)
            week_events = [
                ev
                for ev in fetch_result.events
                if week_monday <= ev.start.astimezone(tz).date() <= week_end
            ]
            week_fetch = fetch_result.model_copy(update={"events": week_events})
            grid_result = apply_overrides(
                week_fetch,
                overrides,
                group_id=cfg.schedule.group_id,
                tz=tz,
                horizon_days=7,
                optional_blocks_time=cfg.schedule.optional_blocks_time,
                today=today,
                date_from=week_monday,
                date_to=week_end,
                generated_at=now,
            )
            if cfg.pe.enabled:
                grid_pe = merge_pe_windows_into_schedule(
                    grid_result.agent_schedule,
                    pe_cfg=cfg.pe,
                    tracker_path=bundle.paths.pe_tracker_file,
                    tz=tz,
                    date_from=week_monday,
                    date_to=week_end,
                )
                if grid_pe is not grid_result.agent_schedule:
                    grid_result = grid_result.model_copy(update={"agent_schedule": grid_pe})

        pe_banner = _build_pe_summary_banner(bundle, reference_date=week_monday)
        export_schedule(
            result,
            human_path=bundle.paths.schedule_human_file,
            agent_path=bundle.paths.schedule_agent_file,
            grid_md_path=bundle.paths.schedule_grid_md_file,
            grid_png_path=bundle.paths.schedule_grid_png_file,
            grid_result=grid_result,
            week_start=week_monday,
            pe_summary=pe_banner,
            today=today,
        )

    return result
