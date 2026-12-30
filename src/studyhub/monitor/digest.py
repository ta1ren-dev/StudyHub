"""0-token Morning Digest generator (today's schedule + upcoming deadlines + 24h file changes)."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from pydantic import BaseModel

from studyhub.config import SettingsBundle
from studyhub.deadlines import build_deadlines_snapshot
from studyhub.monitor.state import (
    MonitorLock,
    MonitorLockError,
    RecentFileChange,
    load_monitor_state,
    save_monitor_state,
)
from studyhub.moodle import MoodleClient
from studyhub.notifiers import BaseNotifier, NotificationMessage, build_notifiers
from studyhub.schedule import (
    AgentScheduleEvent,
    BaseScheduleSource,
    ScheduleFetchError,
    build_day_timeline,
    count_semester_visits,
    count_weekly_visits,
    format_pe_short_hint,
    load_pe_tracker,
    sync_schedule,
)

logger = logging.getLogger("studyhub.monitor.digest")

_RU_WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
MAX_DIGEST_DEADLINES = 5


class DigestResult(BaseModel):
    """Result of building and (optionally) sending the 0-token Morning Digest."""

    target_date: date
    skipped_duplicate: bool = False
    skipped_due_to_pause: bool = False
    delivered_count: int = 0
    classes_count: int = 0
    deadlines_count: int = 0
    file_changes_count: int = 0
    title: str = ""
    body: str = ""


def _recent_file_changes_in_window(
    changes: list[RecentFileChange],
    *,
    now: datetime,
    window_hours: int,
) -> list[RecentFileChange]:
    cutoff = now - timedelta(hours=window_hours)
    recent: list[RecentFileChange] = []
    for ch in changes:
        try:
            dt = datetime.fromisoformat(ch.detected_at_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=now.tzinfo)
            if dt >= cutoff:
                recent.append(ch)
        except ValueError:
            continue
    return recent


def _format_pe_digest_line(
    bundle: SettingsBundle,
    *,
    day: date,
    today_pe_events: list[AgentScheduleEvent],
) -> str | None:
    pe_cfg = bundle.config.pe
    if not pe_cfg.enabled:
        return None
    tracker = load_pe_tracker(bundle.paths.pe_tracker_file)
    w_done = count_weekly_visits(tracker, day)
    s_done = count_semester_visits(tracker)
    dept = pe_cfg.department or "Физра"
    prefix = (
        f"🏃 Физра ({dept}): {w_done}/{pe_cfg.weekly_quota} на неделе "
        f"({s_done}/{pe_cfg.semester_target})"
    )
    if w_done >= pe_cfg.weekly_quota:
        return f"{prefix} · квота закрыта ✅"
    if not today_pe_events:
        return f"{prefix} · сегодня свободных окон нет"

    ordered = sorted(
        today_pe_events,
        key=lambda ev: (
            0 if (ev.pe_meta and ev.pe_meta.is_preferred_teacher) else 1,
            ev.start_iso,
            ev.teacher,
        ),
    )
    slots_fmt: list[str] = []
    for ev in ordered[:3]:
        st = datetime.fromisoformat(ev.start_iso).strftime("%H:%M")
        star = "⭐" if (ev.pe_meta and ev.pe_meta.is_preferred_teacher) else ""
        teacher_short = ev.teacher.split()[0] if ev.teacher else ""
        detail = f"{star}{teacher_short}".strip() or ev.room
        slots_fmt.append(f"{st} ({detail})" if detail else st)
    more = f" (+{len(ordered) - 3})" if len(ordered) > 3 else ""
    return f"{prefix} · сегодня свободно: {', '.join(slots_fmt)}{more}"


def generate_morning_digest(
    bundle: SettingsBundle,
    *,
    target_date: date | None = None,
    force: bool = False,
    dry_run: bool = False,
    schedule_source: BaseScheduleSource | None = None,
    moodle_client: MoodleClient | None = None,
    notifiers: list[BaseNotifier] | None = None,
) -> DigestResult:
    """Build and deliver the 0-token Morning Digest with sleep/CatchUp date deduplication."""
    tz = bundle.config.tzinfo
    now = datetime.now(tz)
    day = target_date or now.date()
    day_iso = day.isoformat()

    lock_path = bundle.paths.state_dir / "monitor.lock"
    try:
        with MonitorLock(lock_path, wait_seconds=30.0):
            state, _existed = load_monitor_state(bundle.paths.monitor_state_file)
    except MonitorLockError:
        logger.warning("Monitor lock busy during digest state read; reading snapshot directly.")
        state, _existed = load_monitor_state(bundle.paths.monitor_state_file)
    auto_vac = (
        bundle.config.monitor.auto_vacation
        and not bundle.config.monitor.paused_by_user
        and state.auto_vacation_active
    )
    if (bundle.config.monitor.paused or auto_vac) and not force:
        logger.info(
            "Morning digest skipped (paused=%s, auto_vacation=%s).",
            bundle.config.monitor.paused,
            auto_vac,
        )
        return DigestResult(target_date=day, skipped_due_to_pause=True)
    if not force and not dry_run and state.last_digest_date == day_iso:
        logger.info("Morning digest for %s already sent; skipping duplicate.", day_iso)
        return DigestResult(target_date=day, skipped_duplicate=True)

    wd = _RU_WEEKDAYS[day.weekday()]
    title = f"Утренняя сводка — {wd}, {day.strftime('%d.%m.%Y')}"
    sections: list[str] = []

    # 1. Today's classes (with explicit interior gaps + PE hints + graceful stale-cache fallback)
    classes_count = 0
    today_pe_events: list[AgentScheduleEvent] = []
    try:
        built = sync_schedule(
            bundle,
            start_date=day,
            dry_run=dry_run,
            source=schedule_source,
        )
        sched = built.agent_schedule
        today_events = [
            ev
            for ev in sched.events
            if datetime.fromisoformat(ev.start_iso).date() == day
        ]
        today_class_events = [ev for ev in today_events if ev.source != "vk_pe_xlsx"]
        today_pe_events = [ev for ev in today_events if ev.source == "vk_pe_xlsx"]
        classes_count = len(today_class_events)

        sched_lines: list[str] = ["📅 Пары на сегодня:"]
        if sched.is_stale and sched.stale_warning:
            sched_lines.append(f"  {sched.stale_warning}")
        if not today_class_events:
            sched_lines.append("  Занятий нет.")
        else:
            timeline = build_day_timeline(today_events, include_standalone_pe=False)
            for row in timeline:
                if row.kind == "gap":
                    pe_hint = (
                        f" · 🏃 можно на {format_pe_short_hint(row.pe_options, max_items=1)}"
                        if row.pe_options
                        else ""
                    )
                    pair_tag = f"№{row.lesson_number} " if row.lesson_number is not None else ""
                    sched_lines.append(
                        f"  • {pair_tag}{row.start_hhmm}–{row.end_hhmm} ⬜ Окно{pe_hint}"
                    )
                    continue
                for ev in row.events:
                    st = datetime.fromisoformat(ev.start_iso).strftime("%H:%M")
                    en = datetime.fromisoformat(ev.end_iso).strftime("%H:%M")
                    badge = {
                        "mandatory": " [ОБЯЗАТЕЛЬНО]",
                        "optional": " [по желанию]",
                        "skip": " [ПРОПУСК]",
                    }.get(ev.status, "")
                    room = f" · {ev.room}" if ev.room else ""
                    note = f" ({ev.override_note})" if ev.override_note else ""
                    sched_lines.append(f"  • {st}–{en} {ev.subject}{badge}{room}{note}")
        for warn in sched.warnings:
            sched_lines.append(f"  {warn}")
        sections.append("\n".join(sched_lines))
    except ScheduleFetchError as exc:
        logger.warning("Digest schedule sync failed: %s", exc)
        sections.append(f"📅 Пары на сегодня:\n  ⚠️ Расписание недоступно ({exc})")

    # 1b. Compact PE status line (if PE enabled)
    pe_line = _format_pe_digest_line(bundle, day=day, today_pe_events=today_pe_events)
    if pe_line:
        sections.append(pe_line)

    # 2. Unified upcoming deadlines (compact: max 5 items for 1 phone screen)
    dl_horizon = bundle.config.monitor.deadline_horizon_days
    dl_lines: list[str] = [f"⏰ Дедлайны (ближайшие {dl_horizon} дн.):"]
    dl_ref_now = (
        now
        if day == now.date()
        else datetime(day.year, day.month, day.day, now.hour, now.minute, tzinfo=tz)
    )
    dl_snap = build_deadlines_snapshot(
        bundle,
        days_ahead=dl_horizon,
        include_all=False,
        offline=False,
        moodle_client=moodle_client,
        now=dl_ref_now,
    )
    if dl_snap.is_stale and dl_snap.stale_warning:
        dl_lines.append(f"  {dl_snap.stale_warning}")

    deadlines_count = len(dl_snap.deadlines)
    if not dl_snap.deadlines:
        if (
            moodle_client is None
            and bundle.secrets.moodle_token is None
            and not bundle.paths.moodle_deadlines_cache_file.is_file()
        ):
            dl_lines.append("  Горящих дедлайнов нет (MOODLE_TOKEN не задан).")
        else:
            dl_lines.append("  Горящих дедлайнов нет.")
    else:
        for dl in dl_snap.deadlines[:MAX_DIGEST_DEADLINES]:
            due_str = (
                datetime.fromisoformat(dl.due_iso).strftime("%d.%m %H:%M")
                if dl.due_iso
                else "без даты"
            )
            tag = " [ПРОСРОЧЕНО]" if dl.overdue else ""
            src_tag = " [ручной]" if dl.source == "custom" else ""
            course_prefix = f"[{dl.course[:35]}] " if dl.course else ""
            note_suffix = f" ({dl.note})" if dl.note else ""
            dl_lines.append(
                f"  • {due_str}{tag}{src_tag} — {course_prefix}{dl.title}{note_suffix}"
            )
        if deadlines_count > MAX_DIGEST_DEADLINES:
            dl_lines.append(f"  … и ещё {deadlines_count - MAX_DIGEST_DEADLINES}")
    if dl_snap.suspicious_deadlines:
        dl_lines.append(
            f"  ℹ️ Подозрительных в Moodle: {len(dl_snap.suspicious_deadlines)} "
            "(studyhub deadline audit)"
        )
    sections.append("\n".join(dl_lines))

    # 3. New/updated files in last N hours
    window_h = bundle.config.monitor.file_changes_window_hours
    recent_files = _recent_file_changes_in_window(
        state.recent_file_changes,
        now=now,
        window_hours=window_h,
    )
    file_changes_count = len(recent_files)
    file_lines: list[str] = [f"📁 Изменения файлов за {window_h} ч.:"]
    if not recent_files:
        file_lines.append("  Новых или изменённых файлов нет.")
    else:
        for ch in recent_files[-12:]:
            label = "ОБНОВЛЁН (тихая правка)" if ch.change_type == "updated" else "НОВЫЙ"
            file_lines.append(f"  • [{label}] {ch.course_name[:35]} — {ch.filename}")
    sections.append("\n".join(file_lines))

    body = "\n\n".join(sections)
    msg = NotificationMessage(title=title, body=body, severity="info", source="digest")

    active_notifiers = notifiers if notifiers is not None else build_notifiers(bundle, now=now)
    delivered = 0
    for notifier in active_notifiers:
        if notifier.send(msg, dry_run=dry_run):
            delivered += 1

    if not dry_run and (delivered > 0 or not active_notifiers):
        try:
            with MonitorLock(lock_path, wait_seconds=30.0):
                fresh_state, _ = load_monitor_state(bundle.paths.monitor_state_file)
                fresh_state.last_digest_date = day_iso
                save_monitor_state(bundle.paths.monitor_state_file, fresh_state)
        except MonitorLockError:
            logger.warning(
                "Could not acquire monitor.lock to record last_digest_date; skipping state write "
                "to avoid clobbering concurrent monitor tick."
            )

    return DigestResult(
        target_date=day,
        skipped_duplicate=False,
        delivered_count=delivered,
        classes_count=classes_count,
        deadlines_count=deadlines_count,
        file_changes_count=file_changes_count,
        title=title,
        body=body,
    )
