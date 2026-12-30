"""Deadlines engine: YAML overrides, offline Moodle cache, deduplicated merge, and audit."""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from studyhub.config import SettingsBundle
from studyhub.deadlines.models import (
    CachedMoodleAssignment,
    CustomDeadline,
    DeadlineOverrides,
    DeadlinesSnapshot,
    MoodleDeadlineOverride,
    MoodleDeadlinesCache,
    MoodleOverrideStatus,
    SuspiciousDeadline,
    UnifiedDeadline,
)
from studyhub.moodle.client import MoodleAPIError, MoodleClient, _matches_course_selector
from studyhub.moodle.models import MoodleCourse
from studyhub.utils import atomic_write_json, atomic_write_yaml

logger = logging.getLogger("studyhub.deadlines.manager")

SUSPICIOUS_OVERDUE_DAYS = 30
_CUSTOM_ID_NUM_RE = re.compile(r"^c-(\d+)$", re.IGNORECASE)
_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_MOODLE_DUE_SUFFIX_RE = re.compile(
    r"\s*[-–—]\s*(?:срок\s+сдачи|is\s+due|закрывается|окончание).*$",
    re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")


def _norm_title_for_dedup(title: str) -> str:
    cleaned = html.unescape(title)
    cleaned = _MOODLE_DUE_SUFFIX_RE.sub("", cleaned)
    return _WS_RE.sub(" ", cleaned).strip().lower()


def load_deadline_overrides(path: Path) -> DeadlineOverrides:
    """Load state/deadline_overrides.yaml (returns empty model if missing)."""
    if not path.is_file():
        return DeadlineOverrides()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {path}")
    return DeadlineOverrides.model_validate(raw)


def save_deadline_overrides(path: Path, overrides: DeadlineOverrides) -> Path:
    """Atomically persist state/deadline_overrides.yaml."""
    data = overrides.model_dump(mode="json", exclude_none=True)
    return atomic_write_yaml(path, data)


def load_moodle_deadlines_cache(path: Path) -> MoodleDeadlinesCache | None:
    """Load state/moodle_deadlines.json offline cache if present and valid."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return MoodleDeadlinesCache.model_validate(raw)
    except Exception as exc:
        logger.warning("Corrupted Moodle deadlines cache %s: %s", path, exc)
        return None


def save_moodle_deadlines_cache(path: Path, cache: MoodleDeadlinesCache) -> Path:
    """Atomically save state/moodle_deadlines.json."""
    return atomic_write_json(path, cache.model_dump(mode="json"))


def parse_due_datetime_iso(
    due_str: str,
    *,
    due_time: str | None = None,
    tz: ZoneInfo,
) -> str:
    """Parse YYYY-MM-DD (+ optional HH:MM, default 23:59) or ISO-8601 into tz-aware ISO string."""
    raw = due_str.strip()
    if "T" in raw or " " in raw:
        dt = datetime.fromisoformat(raw.replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        return dt.isoformat()

    parsed_date = date.fromisoformat(raw)
    hour, minute = 23, 59
    if due_time is not None and due_time.strip():
        m = _HHMM_RE.match(due_time.strip())
        if not m:
            raise ValueError(f"Invalid time '{due_time}': expected HH:MM (24-hour)")
        hour, minute = int(m.group(1)), int(m.group(2))
    return datetime.combine(parsed_date, time(hour, minute), tzinfo=tz).isoformat()


def parse_moodle_id_list(
    *,
    single_id: int | None = None,
    ids_csv: str | None = None,
) -> list[int]:
    """Parse --id and/or comma-separated --ids into a deduplicated list of positive integers."""
    result: list[int] = []
    if single_id is not None:
        if single_id <= 0:
            raise ValueError("Moodle assignment ID must be positive")
        result.append(single_id)
    if ids_csv:
        for chunk in re.split(r"[\s,;]+", ids_csv.strip()):
            if not chunk:
                continue
            cleaned = re.sub(r"^(?:assign|cal):", "", chunk, flags=re.IGNORECASE)
            if not cleaned.isdigit():
                raise ValueError(f"Invalid Moodle ID '{chunk}': expected integer")
            val = int(cleaned)
            if val <= 0:
                raise ValueError(f"Moodle ID '{chunk}' must be positive")
            result.append(val)
    return list(dict.fromkeys(result))


def generate_next_custom_id(overrides: DeadlineOverrides) -> str:
    """Generate the next short readable custom deadline ID (c-01, c-02, ...)."""
    max_num = 0
    for item in overrides.custom_deadlines:
        m = _CUSTOM_ID_NUM_RE.match(item.id.strip())
        if m:
            max_num = max(max_num, int(m.group(1)))
    return f"c-{max_num + 1:02d}"


def add_custom_deadline(
    overrides_path: Path,
    *,
    course: str,
    title: str,
    due_str: str,
    due_time: str | None = None,
    note: str = "",
    tz: ZoneInfo,
    custom_id: str | None = None,
) -> CustomDeadline:
    """Append a manual deadline with a short readable ID to state/deadline_overrides.yaml."""
    overrides = load_deadline_overrides(overrides_path)
    due_iso = parse_due_datetime_iso(due_str, due_time=due_time, tz=tz)
    cid = custom_id.strip() if (custom_id and custom_id.strip()) else generate_next_custom_id(
        overrides
    )
    if any(existing.id.lower() == cid.lower() for existing in overrides.custom_deadlines):
        raise ValueError(f"Custom deadline with ID '{cid}' already exists")

    entry = CustomDeadline(
        id=cid,
        course=course.strip(),
        title=title.strip(),
        due_iso=due_iso,
        status="open",
        note=note.strip(),
    )
    overrides.custom_deadlines.append(entry)
    save_deadline_overrides(overrides_path, overrides)
    return entry


def set_moodle_deadline_overrides(
    overrides_path: Path,
    *,
    ids: list[int],
    course_id: int | None = None,
    title: str | None = None,
    due_override_iso: str | None = None,
    status: MoodleOverrideStatus | None = None,
    note: str | None = None,
) -> list[MoodleDeadlineOverride]:
    """Upsert one or multiple Moodle deadline overrides (supports batch --ids 101,102,103)."""
    if not ids and not (course_id is not None and title):
        raise ValueError("Provide --id / --ids or both --course-id and --title")

    overrides = load_deadline_overrides(overrides_path)
    updated: list[MoodleDeadlineOverride] = []

    if ids:
        for mid in ids:
            existing = next(
                (ov for ov in overrides.moodle_overrides if ov.assignment_id == mid),
                None,
            )
            if existing is not None:
                if due_override_iso is not None:
                    existing.due_override_iso = due_override_iso
                if status is not None:
                    existing.status = status
                if note is not None:
                    existing.note = note.strip()
                updated.append(existing)
            else:
                new_ov = MoodleDeadlineOverride(
                    assignment_id=mid,
                    due_override_iso=due_override_iso,
                    status=status or "active",
                    note=(note or "").strip(),
                )
                overrides.moodle_overrides.append(new_ov)
                updated.append(new_ov)
    else:
        assert course_id is not None and title is not None
        norm_title = title.strip().lower()
        existing = next(
            (
                ov
                for ov in overrides.moodle_overrides
                if ov.assignment_id is None
                and ov.course_id == course_id
                and (ov.title or "").strip().lower() == norm_title
            ),
            None,
        )
        if existing is not None:
            if due_override_iso is not None:
                existing.due_override_iso = due_override_iso
            if status is not None:
                existing.status = status
            if note is not None:
                existing.note = note.strip()
            updated.append(existing)
        else:
            new_ov = MoodleDeadlineOverride(
                course_id=course_id,
                title=title.strip(),
                due_override_iso=due_override_iso,
                status=status or "active",
                note=(note or "").strip(),
            )
            overrides.moodle_overrides.append(new_ov)
            updated.append(new_ov)

    save_deadline_overrides(overrides_path, overrides)
    return updated


def mark_deadline_done(overrides_path: Path, deadline_id: str) -> tuple[str, str]:
    """Mark a custom deadline (e.g. c-01) or Moodle deadline (123 / assign:123) as done."""
    raw = deadline_id.strip()
    overrides = load_deadline_overrides(overrides_path)

    for item in overrides.custom_deadlines:
        if item.id.lower() == raw.lower():
            item.status = "done"
            save_deadline_overrides(overrides_path, overrides)
            return "custom", item.id

    cleaned_num = re.sub(r"^(?:assign|cal):", "", raw, flags=re.IGNORECASE)
    if cleaned_num.isdigit():
        mid = int(cleaned_num)
        set_moodle_deadline_overrides(overrides_path, ids=[mid], status="done")
        return "moodle", str(mid)

    raise ValueError(
        f"Deadline '{deadline_id}' not found. Check `studyhub deadline list --all` for valid IDs."
    )


def _course_passes_config(
    course_id: int | None,
    course_name: str,
    bundle: SettingsBundle,
) -> bool:
    mcfg = bundle.config.moodle
    dummy = MoodleCourse(id=course_id or 0, fullname=course_name or "", shortname="")
    if mcfg.tracked_courses and not _matches_course_selector(
        dummy, mcfg.tracked_courses, mcfg.course_aliases
    ):
        return False
    return not (
        mcfg.ignored_courses
        and _matches_course_selector(dummy, mcfg.ignored_courses, mcfg.course_aliases)
    )


def _find_matching_override(
    overrides: list[MoodleDeadlineOverride],
    *,
    candidate_ids: set[int],
    course_id: int | None,
    title: str,
    modulename: str = "assign",
) -> MoodleDeadlineOverride | None:
    mod_low = modulename.strip().lower()
    for ov in overrides:
        if ov.assignment_id is not None and ov.assignment_id in candidate_ids:
            # Prevent numeric ID collisions across distinct Moodle module types:
            # default assignment_id overrides (modulename=None) only match 'assign' items.
            target_mod = (ov.modulename or "assign").strip().lower()
            if target_mod == mod_low:
                return ov
    low_title = title.strip().lower()
    for ov in overrides:
        if (
            ov.assignment_id is None
            and ov.course_id is not None
            and ov.course_id == course_id
            and ov.title
            and ov.title.strip().lower() in low_title
        ):
            return ov
    return None


def fetch_or_load_moodle_deadlines(
    bundle: SettingsBundle,
    *,
    days_ahead: int = 30,
    offline: bool = False,
    moodle_client: MoodleClient | None = None,
    now: datetime | None = None,
) -> tuple[MoodleDeadlinesCache | None, bool, str | None]:
    """Fetch live Moodle assignments + calendar events (updating cache) or degrade to cache."""
    tz = bundle.config.tzinfo
    current = now or datetime.now(tz)
    cache_path = bundle.paths.moodle_deadlines_cache_file

    if offline:
        cached = load_moodle_deadlines_cache(cache_path)
        if cached is None:
            return None, True, "ℹ️ Offline: локальный кэш дедлайнов Moodle пока пуст."
        return cached, False, None

    owns_client = False
    client = moodle_client
    if client is None and bundle.secrets.moodle_token is not None:
        client = MoodleClient(
            base_url=str(bundle.config.moodle.base_url),
            token=bundle.secrets.moodle_token.get_secret_value(),
            timeout_seconds=bundle.config.moodle.request_timeout_seconds,
        )
        owns_client = True

    if client is None:
        cached = load_moodle_deadlines_cache(cache_path)
        return cached, False, None

    mcfg = bundle.config.moodle
    base_url = str(mcfg.base_url).rstrip("/")
    try:
        courses = client.get_courses(
            active_only=mcfg.active_only,
            tracked_courses=mcfg.tracked_courses,
            ignored_courses=mcfg.ignored_courses,
            course_aliases=mcfg.course_aliases,
        )
        course_ids = [c.id for c in courses]
        course_names = {c.id: c.fullname for c in courses}

        cached_assigns: list[CachedMoodleAssignment] = []
        if course_ids:
            try:
                raw_assigns = client.get_assignments(course_ids)
                for a in raw_assigns:
                    cached_assigns.append(
                        CachedMoodleAssignment(
                            id=a.id,
                            cmid=a.cmid,
                            course_id=a.course_id,
                            course_name=html.unescape(
                                a.course_name or course_names.get(a.course_id, "")
                            ).strip(),
                            name=html.unescape(a.name).strip(),
                            duedate=a.duedate,
                            cutoffdate=a.cutoffdate,
                            timemodified=a.timemodified,
                            url=f"{base_url}/mod/assign/view.php?id={a.cmid}",
                        )
                    )
            except MoodleAPIError as exc:
                logger.warning("mod_assign_get_assignments failed: %s", exc)

        raw_cal = client.get_upcoming_deadlines(
            days_ahead=max(days_ahead, 30),
            include_overdue_days=7,
            now_ts=int(current.timestamp()),
        )
        filtered_cal = [
            ev
            for ev in raw_cal
            if _course_passes_config(ev.course_id, ev.course_name or ev.name, bundle)
        ]

        cache = MoodleDeadlinesCache(
            fetched_at_iso=current.isoformat(),
            assignments=cached_assigns,
            calendar_events=filtered_cal,
        )
        save_moodle_deadlines_cache(cache_path, cache)
        return cache, False, None
    except MoodleAPIError as exc:
        logger.warning("Moodle deadlines fetch failed (%s); falling back to cache.", exc)
        cached = load_moodle_deadlines_cache(cache_path)
        if cached is not None:
            return (
                cached,
                True,
                f"⚠️ Кэш дедлайнов Moodle от {cached.fetched_at_iso[:16]} — сервер недоступен.",
            )
        return None, True, "⚠️ Moodle недоступен и локальный кэш дедлайнов пуст."
    finally:
        if owns_client:
            client.close()


def build_deadlines_snapshot(
    bundle: SettingsBundle,
    *,
    days_ahead: int = 14,
    include_all: bool = False,
    offline: bool = False,
    moodle_client: MoodleClient | None = None,
    now: datetime | None = None,
) -> DeadlinesSnapshot:
    """Merge Moodle assignments + calendar events (deduped) + custom deadlines + audit."""
    tz = bundle.config.tzinfo
    current = now or datetime.now(tz)
    now_ts = int(current.timestamp())
    horizon_dt = current + timedelta(days=days_ahead)
    overdue_cutoff_sec = SUSPICIOUS_OVERDUE_DAYS * 86400

    overrides = load_deadline_overrides(bundle.paths.deadline_overrides_file)
    cache, is_stale, stale_warning = fetch_or_load_moodle_deadlines(
        bundle,
        days_ahead=days_ahead,
        offline=offline,
        moodle_client=moodle_client,
        now=current,
    )

    unified: list[UnifiedDeadline] = []
    suspicious: list[SuspiciousDeadline] = []

    seen_assign_ids: set[int] = set()
    seen_assign_cmids: set[int] = set()
    seen_assign_course_titles: set[tuple[int, str]] = set()

    if cache is not None:
        # 1. Process mod_assign_get_assignments (authoritative source for assignments & audit)
        for assign in cache.assignments:
            if not _course_passes_config(assign.course_id, assign.course_name, bundle):
                continue
            seen_assign_ids.add(assign.id)
            seen_assign_cmids.add(assign.cmid)
            seen_assign_course_titles.add((assign.course_id, _norm_title_for_dedup(assign.name)))

            ov = _find_matching_override(
                overrides.moodle_overrides,
                candidate_ids={assign.id, assign.cmid},
                course_id=assign.course_id,
                title=assign.name,
                modulename="assign",
            )

            # Suspicious detector: ONLY unresolved assignments with duedate == 0 or >30d overdue
            if ov is None:
                if assign.duedate == 0:
                    suspicious.append(
                        SuspiciousDeadline(
                            assignment_id=assign.id,
                            cmid=assign.cmid,
                            course_id=assign.course_id,
                            course=assign.course_name,
                            title=assign.name,
                            reason="no_due_date",
                            due_iso=None,
                            days_overdue=None,
                            url=assign.url,
                        )
                    )
                elif (now_ts - assign.duedate) > overdue_cutoff_sec:
                    due_dt_orig = datetime.fromtimestamp(assign.duedate, tz=tz)
                    suspicious.append(
                        SuspiciousDeadline(
                            assignment_id=assign.id,
                            cmid=assign.cmid,
                            course_id=assign.course_id,
                            course=assign.course_name,
                            title=assign.name,
                            reason="overdue_over_30_days",
                            due_iso=due_dt_orig.isoformat(),
                            days_overdue=(now_ts - assign.duedate) // 86400,
                            url=assign.url,
                        )
                    )

            status = ov.status if ov is not None else "active"
            note = ov.note if ov is not None else ""
            effective_due: datetime | None = None
            if ov is not None and ov.due_override_iso:
                effective_due = datetime.fromisoformat(ov.due_override_iso)
                if effective_due.tzinfo is None:
                    effective_due = effective_due.replace(tzinfo=tz)
            elif assign.duedate > 0:
                effective_due = datetime.fromtimestamp(assign.duedate, tz=tz)

            is_overdue = effective_due is not None and effective_due < current
            is_stale_overdue = (
                effective_due is not None
                and ov is None
                and (current - effective_due).total_seconds() > overdue_cutoff_sec
            )

            if not include_all:
                if status in ("done", "ignored"):
                    continue
                if effective_due is None or is_stale_overdue:
                    continue
                if effective_due > horizon_dt:
                    continue

            unified.append(
                UnifiedDeadline(
                    id=f"assign:{assign.id}",
                    moodle_id=assign.id,
                    cmid=assign.cmid,
                    source="moodle_assign",
                    modulename="assign",
                    course_id=assign.course_id,
                    course=assign.course_name,
                    title=assign.name,
                    due_iso=effective_due.isoformat() if effective_due else None,
                    status=status,
                    overdue=is_overdue,
                    is_overridden=ov is not None,
                    note=note,
                    url=assign.url,
                )
            )

        # 2. Merge Moodle calendar events (quizzes, forums, etc.), deduplicating against assigns
        for ev in cache.calendar_events:
            if not _course_passes_config(ev.course_id, ev.course_name or ev.name, bundle):
                continue

            mod_low = ev.modulename.lower()
            if mod_low == "assign":
                if ev.cmid is not None and ev.cmid in seen_assign_cmids:
                    continue
                if ev.instance is not None and (
                    ev.instance in seen_assign_ids or ev.instance in seen_assign_cmids
                ):
                    continue
                if (
                    ev.course_id is not None
                    and (ev.course_id, _norm_title_for_dedup(ev.name)) in seen_assign_course_titles
                ):
                    continue

            cand_ids = {ev.id}
            if ev.instance is not None:
                cand_ids.add(ev.instance)
            if ev.cmid is not None:
                cand_ids.add(ev.cmid)

            ov = _find_matching_override(
                overrides.moodle_overrides,
                candidate_ids=cand_ids,
                course_id=ev.course_id,
                title=ev.name,
                modulename=mod_low or "calendar",
            )
            status = ov.status if ov is not None else "active"
            note = ov.note if ov is not None else ""

            effective_due = None
            if ov is not None and ov.due_override_iso:
                effective_due = datetime.fromisoformat(ov.due_override_iso)
                if effective_due.tzinfo is None:
                    effective_due = effective_due.replace(tzinfo=tz)
            elif ev.due_timestamp > 0:
                effective_due = datetime.fromtimestamp(ev.due_timestamp, tz=tz)

            is_overdue = ev.overdue or (effective_due is not None and effective_due < current)
            is_stale_overdue = (
                effective_due is not None
                and ov is None
                and (current - effective_due).total_seconds() > overdue_cutoff_sec
            )

            if not include_all:
                if status in ("done", "ignored"):
                    continue
                if effective_due is None or is_stale_overdue:
                    continue
                if effective_due > horizon_dt:
                    continue

            unified.append(
                UnifiedDeadline(
                    id=f"cal:{ev.id}",
                    moodle_id=ev.instance or ev.id,
                    cmid=ev.cmid,
                    source="moodle_calendar",
                    modulename=ev.modulename or "event",
                    course_id=ev.course_id,
                    course=ev.course_name,
                    title=ev.name,
                    due_iso=effective_due.isoformat() if effective_due else None,
                    status=status,
                    overdue=is_overdue,
                    is_overridden=ov is not None,
                    note=note,
                    url=ev.url,
                )
            )

    # 3. Merge manual custom_deadlines
    for cd in overrides.custom_deadlines:
        due_dt = datetime.fromisoformat(cd.due_iso)
        if due_dt.tzinfo is None:
            due_dt = due_dt.replace(tzinfo=tz)
        is_overdue = due_dt < current

        if not include_all:
            if cd.status in ("done", "ignored"):
                continue
            if due_dt > horizon_dt:
                continue

        unified.append(
            UnifiedDeadline(
                id=cd.id,
                moodle_id=None,
                cmid=None,
                source="custom",
                modulename="custom",
                course_id=None,
                course=cd.course,
                title=cd.title,
                due_iso=due_dt.isoformat(),
                status=cd.status,
                overdue=is_overdue,
                is_overridden=False,
                note=cd.note,
                url=None,
            )
        )

    unified.sort(
        key=lambda d: (
            d.due_iso is None,
            d.due_iso or "9999-99-99",
            d.course.lower(),
            d.title.lower(),
            d.id,
        )
    )
    suspicious.sort(key=lambda s: (s.course.lower(), s.reason, s.title.lower(), s.assignment_id))

    return DeadlinesSnapshot(
        generated_at_iso=current.isoformat(),
        is_stale=is_stale,
        stale_warning=stale_warning,
        deadlines=unified,
        suspicious_deadlines=suspicious,
    )
