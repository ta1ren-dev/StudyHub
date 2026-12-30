"""0-token Morning Digest generator (today's schedule + upcoming deadlines + 24h file changes)."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from pydantic import BaseModel

from studyhub.config import SettingsBundle
from studyhub.monitor.state import (
    RecentFileChange,
    load_monitor_state,
    save_monitor_state,
)
from studyhub.moodle import MoodleAPIError, MoodleClient, MoodleDeadlineEvent
from studyhub.moodle.client import _matches_course_selector
from studyhub.moodle.models import MoodleCourse
from studyhub.notifiers import BaseNotifier, NotificationMessage, build_notifiers
from studyhub.schedule import BaseScheduleSource, ScheduleFetchError, sync_schedule

logger = logging.getLogger("studyhub.monitor.digest")

_RU_WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


class DigestResult(BaseModel):
    """Result of building and (optionally) sending the 0-token Morning Digest."""

    target_date: date
    skipped_duplicate: bool = False
    delivered_count: int = 0
    classes_count: int = 0
    deadlines_count: int = 0
    file_changes_count: int = 0
    title: str = ""
    body: str = ""


def _filter_deadlines_by_config(
    deadlines: list[MoodleDeadlineEvent],
    bundle: SettingsBundle,
) -> list[MoodleDeadlineEvent]:
    mcfg = bundle.config.moodle
    filtered: list[MoodleDeadlineEvent] = []
    for ev in deadlines:
        dummy_course = MoodleCourse(
            id=ev.course_id or 0,
            fullname=ev.course_name or ev.name,
            shortname="",
        )
        if mcfg.tracked_courses and not _matches_course_selector(
            dummy_course, mcfg.tracked_courses, mcfg.course_aliases
        ):
            continue
        if mcfg.ignored_courses and _matches_course_selector(
            dummy_course, mcfg.ignored_courses, mcfg.course_aliases
        ):
            continue
        filtered.append(ev)
    return filtered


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

    state, _existed = load_monitor_state(bundle.paths.monitor_state_file)
    if not force and not dry_run and state.last_digest_date == day_iso:
        logger.info("Morning digest for %s already sent; skipping duplicate.", day_iso)
        return DigestResult(target_date=day, skipped_duplicate=True)

    wd = _RU_WEEKDAYS[day.weekday()]
    title = f"Утренняя сводка — {wd}, {day.strftime('%d.%m.%Y')}"
    sections: list[str] = []

    # 1. Today's classes (with overrides + graceful stale-cache fallback)
    classes_count = 0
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
        classes_count = len(today_events)
        sched_lines: list[str] = ["📅 Пары на сегодня:"]
        if sched.is_stale and sched.stale_warning:
            sched_lines.append(f"  {sched.stale_warning}")
        if not today_events:
            sched_lines.append("  Занятий нет.")
        else:
            for ev in today_events:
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

    # 2. Upcoming Moodle deadlines (0 tokens)
    deadlines_count = 0
    dl_lines: list[str] = [
        f"⏰ Дедлайны (ближайшие {bundle.config.monitor.deadline_horizon_days} дн.):"
    ]
    owns_moodle = False
    active_moodle = moodle_client
    if active_moodle is None and bundle.secrets.moodle_token is not None:
        active_moodle = MoodleClient(
            base_url=str(bundle.config.moodle.base_url),
            token=bundle.secrets.moodle_token.get_secret_value(),
            timeout_seconds=bundle.config.moodle.request_timeout_seconds,
        )
        owns_moodle = True

    if active_moodle is not None:
        try:
            raw_deadlines = active_moodle.get_upcoming_deadlines(
                days_ahead=bundle.config.monitor.deadline_horizon_days,
            )
            deadlines = _filter_deadlines_by_config(raw_deadlines, bundle)
            deadlines_count = len(deadlines)
            if not deadlines:
                dl_lines.append("  Горящих дедлайнов нет.")
            else:
                for dl in deadlines[:10]:
                    due_str = datetime.fromtimestamp(dl.due_timestamp, tz=tz).strftime(
                        "%d.%m %H:%M"
                    )
                    tag = " [ПРОСРОЧЕНО]" if dl.overdue else ""
                    course_prefix = f"[{dl.course_name[:35]}] " if dl.course_name else ""
                    dl_lines.append(f"  • {due_str}{tag} — {course_prefix}{dl.name}")
        except MoodleAPIError as exc:
            logger.warning("Digest Moodle deadlines unavailable: %s", exc)
            dl_lines.append("  ⚠️ Moodle недоступен — дедлайны не получены.")
        finally:
            if owns_moodle:
                active_moodle.close()
    else:
        dl_lines.append("  (MOODLE_TOKEN не задан)")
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

    active_notifiers = notifiers if notifiers is not None else build_notifiers(bundle)
    delivered = 0
    for notifier in active_notifiers:
        if notifier.send(msg, dry_run=dry_run):
            delivered += 1

    if not dry_run and (delivered > 0 or not active_notifiers):
        state.last_digest_date = day_iso
        save_monitor_state(bundle.paths.monitor_state_file, state)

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
