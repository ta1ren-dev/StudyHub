"""Zero-token compact JSON planning context (`studyhub plan context --days 7`)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from studyhub.config import SettingsBundle
from studyhub.deadlines.manager import build_deadlines_snapshot
from studyhub.deadlines.models import SuspiciousDeadline
from studyhub.monitor.state import load_monitor_state
from studyhub.moodle.client import MoodleClient
from studyhub.schedule import (
    BaseScheduleSource,
    ScheduleFetchError,
    count_semester_visits,
    count_weekly_visits,
    load_pe_tracker,
    sync_schedule,
)

logger = logging.getLogger("studyhub.deadlines.planner")


class PlanScheduleItem(BaseModel):
    date: str
    start: str
    end: str
    subject: str
    type: str
    room: str = ""
    status: str
    blocks_time: bool
    source: str
    is_preferred_pe: bool = False
    note: str | None = None


class PlanPEStatus(BaseModel):
    enabled: bool
    department: str = ""
    weekly_done: int = 0
    weekly_quota: int = 2
    remaining_this_week: int = 0
    semester_done: int = 0
    semester_target: int = 30
    extra_period: str | None = None
    extra_announcement: str | None = None
    available_windows_count: int = 0


class PlanDeadlineItem(BaseModel):
    id: str
    moodle_id: int | None = None
    source: Literal["custom", "moodle_assign", "moodle_calendar"]
    modulename: str = ""
    course: str
    title: str
    due_iso: str | None = None
    overdue: bool = False
    note: str = ""


class PlanRecentFile(BaseModel):
    course: str
    filename: str
    change_type: str
    updated_iso: str


class PlanContext(BaseModel):
    """Compact 0-token JSON context for AI weekly planning (zero raw HTML or file contents)."""

    generated_at_iso: str
    timezone: str
    date_from: str
    date_to: str
    days: int
    warnings: list[str] = Field(default_factory=list)
    schedule: list[PlanScheduleItem] = Field(default_factory=list)
    pe_status: PlanPEStatus
    deadlines: list[PlanDeadlineItem] = Field(default_factory=list)
    suspicious_deadlines: list[SuspiciousDeadline] = Field(default_factory=list)
    recent_course_files: list[PlanRecentFile] = Field(default_factory=list)


def _collect_recent_course_files(
    bundle: SettingsBundle,
    *,
    now: datetime,
    lookback_days: int = 7,
) -> list[PlanRecentFile]:
    """Collect filenames under courses/ changed or synced in the last N days (0 tokens, no text)."""
    cutoff = now - timedelta(days=lookback_days)
    seen: dict[tuple[str, str], PlanRecentFile] = {}

    # 1. Recent file changes logged by the monitor (has exact new/updated label & course name)
    mon_state, _ = load_monitor_state(bundle.paths.monitor_state_file)
    for ch in mon_state.recent_file_changes:
        try:
            dt = datetime.fromisoformat(ch.detected_at_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=now.tzinfo)
        except ValueError:
            continue
        if dt < cutoff:
            continue
        key = (ch.course_name.strip().lower(), ch.filename.strip().lower())
        existing = seen.get(key)
        if existing is None or ch.detected_at_iso > existing.updated_iso:
            seen[key] = PlanRecentFile(
                course=ch.course_name,
                filename=ch.filename,
                change_type=ch.change_type,
                updated_iso=dt.isoformat(),
            )

    # 2. Course ID -> human name map from local manifests, deadlines cache, and aliases
    course_names_by_id: dict[int, str] = {}
    for alias, target in bundle.config.moodle.course_aliases.items():
        if isinstance(target, int) or (isinstance(target, str) and target.isdigit()):
            course_names_by_id.setdefault(int(target), str(alias))
    if bundle.paths.moodle_deadlines_cache_file.is_file():
        try:
            dl_raw = json.loads(
                bundle.paths.moodle_deadlines_cache_file.read_text(encoding="utf-8")
            )
            for a in dl_raw.get("assignments") or []:
                cid = a.get("course_id")
                cname = str(a.get("course_name") or "").strip()
                if isinstance(cid, int) and cname:
                    course_names_by_id[cid] = cname
        except Exception:
            pass
    if bundle.paths.courses_dir.is_dir():
        for manifest_path in bundle.paths.courses_dir.glob("*/manifest.json"):
            try:
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                cid = raw.get("course_id")
                cname = raw.get("course_name")
                if isinstance(cid, int) and isinstance(cname, str) and cname.strip():
                    course_names_by_id[cid] = cname.strip()
            except Exception:
                continue

    # 3. Recently synced files from state/moodle_hashes.json (covers manual `studyhub fetch`)
    hashes_path: Path = bundle.paths.moodle_hashes_file
    if hashes_path.is_file():
        try:
            raw_hashes = json.loads(hashes_path.read_text(encoding="utf-8"))
        except Exception:
            raw_hashes = {}
        if isinstance(raw_hashes, dict):
            for entry in raw_hashes.values():
                if not isinstance(entry, dict):
                    continue
                synced_iso = str(entry.get("last_synced_iso") or "").strip()
                filename = str(entry.get("filename") or "").strip()
                if not synced_iso or not filename:
                    continue
                try:
                    dt = datetime.fromisoformat(synced_iso)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=now.tzinfo)
                except ValueError:
                    continue
                if dt < cutoff:
                    continue
                cid_raw = entry.get("course_id")
                rel = str(entry.get("local_rel_path") or "")
                rel_parts = Path(rel).parts if rel else ()
                if len(rel_parts) >= 2 and rel_parts[0].lower() != "raw":
                    folder_fallback = rel_parts[0]
                elif isinstance(cid_raw, int):
                    folder_fallback = f"course_{cid_raw}"
                else:
                    folder_fallback = "unknown_course"
                course_label = (
                    course_names_by_id.get(int(cid_raw), folder_fallback)
                    if isinstance(cid_raw, int)
                    else folder_fallback
                )
                key = (course_label.strip().lower(), filename.lower())
                if key not in seen:
                    seen[key] = PlanRecentFile(
                        course=course_label,
                        filename=filename,
                        change_type="synced",
                        updated_iso=dt.isoformat(),
                    )

    items = list(seen.values())
    items.sort(
        key=lambda item: (item.updated_iso, item.course.lower(), item.filename.lower()),
        reverse=True,
    )
    return items[:40]


def build_plan_context(
    bundle: SettingsBundle,
    *,
    days: int = 7,
    deadline_days: int = 14,
    offline: bool = False,
    schedule_source: BaseScheduleSource | None = None,
    moodle_client: MoodleClient | None = None,
    now: datetime | None = None,
) -> PlanContext:
    """Assemble compact 0-token JSON context: schedule + PE quota + deadlines + recent files."""
    tz = bundle.config.tzinfo
    current = now or datetime.now(tz)
    today = current.date()
    date_to = today + timedelta(days=days - 1)
    warnings: list[str] = []

    # 1. Schedule + merged conflict-free PE windows over [today, today + days - 1]
    schedule_items: list[PlanScheduleItem] = []
    pe_windows_count = 0
    try:
        built = sync_schedule(
            bundle,
            days=days,
            start_date=today,
            offline=offline,
            dry_run=True,
            source=schedule_source,
        )
        sched = built.agent_schedule
        if sched.is_stale and sched.stale_warning:
            warnings.append(sched.stale_warning)
        warnings.extend(sched.warnings)
        for ev in sched.events:
            st_dt = datetime.fromisoformat(ev.start_iso)
            en_dt = datetime.fromisoformat(ev.end_iso)
            is_pref = bool(ev.pe_meta and ev.pe_meta.is_preferred_teacher)
            if ev.source == "vk_pe_xlsx":
                pe_windows_count += 1
            schedule_items.append(
                PlanScheduleItem(
                    date=st_dt.date().isoformat(),
                    start=st_dt.strftime("%H:%M"),
                    end=en_dt.strftime("%H:%M"),
                    subject=ev.subject,
                    type=ev.type,
                    room=ev.room,
                    status=ev.status,
                    blocks_time=ev.blocks_time,
                    source=ev.source,
                    is_preferred_pe=is_pref,
                    note=ev.override_note,
                )
            )
    except ScheduleFetchError as exc:
        logger.warning("Plan context schedule unavailable: %s", exc)
        warnings.append(f"⚠️ Расписание недоступно: {exc}")

    # 2. PE quota status
    pe_cfg = bundle.config.pe
    tracker = load_pe_tracker(bundle.paths.pe_tracker_file)
    weekly_done = count_weekly_visits(tracker, today)
    semester_done = count_semester_visits(tracker)
    extra_period: str | None = None
    extra_ann: str | None = None
    if tracker.feed is not None:
        if tracker.feed.extra_date_from and tracker.feed.extra_date_to:
            extra_period = (
                f"{tracker.feed.extra_date_from.isoformat()}.."
                f"{tracker.feed.extra_date_to.isoformat()}"
            )
        if tracker.feed.extra_announcement:
            extra_ann = " ".join(tracker.feed.extra_announcement.split())[:220]

    pe_status = PlanPEStatus(
        enabled=pe_cfg.enabled,
        department=pe_cfg.department,
        weekly_done=weekly_done,
        weekly_quota=pe_cfg.weekly_quota,
        remaining_this_week=max(0, pe_cfg.weekly_quota - weekly_done),
        semester_done=semester_done,
        semester_target=pe_cfg.semester_target,
        extra_period=extra_period,
        extra_announcement=extra_ann,
        available_windows_count=pe_windows_count,
    )

    # 3. Unified deadlines (14d) + suspicious_deadlines audit
    dl_snap = build_deadlines_snapshot(
        bundle,
        days_ahead=deadline_days,
        include_all=False,
        offline=offline,
        moodle_client=moodle_client,
        now=current,
    )
    if dl_snap.is_stale and dl_snap.stale_warning:
        warnings.append(dl_snap.stale_warning)

    deadline_items = [
        PlanDeadlineItem(
            id=d.id,
            moodle_id=d.moodle_id,
            source=d.source,
            modulename=d.modulename,
            course=d.course,
            title=d.title,
            due_iso=d.due_iso,
            overdue=d.overdue,
            note=d.note,
        )
        for d in dl_snap.deadlines
    ]

    # 4. Files changed/synced under courses/ within last 7 days
    recent_files = _collect_recent_course_files(bundle, now=current, lookback_days=7)

    return PlanContext(
        generated_at_iso=current.isoformat(),
        timezone=bundle.config.timezone,
        date_from=today.isoformat(),
        date_to=date_to.isoformat(),
        days=days,
        warnings=warnings,
        schedule=schedule_items,
        pe_status=pe_status,
        deadlines=deadline_items,
        suspicious_deadlines=dl_snap.suspicious_deadlines,
        recent_course_files=recent_files,
    )
