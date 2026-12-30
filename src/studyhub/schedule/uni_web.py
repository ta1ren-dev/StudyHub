"""TSU InTime public JSON API client, UTC->local converter, subgroup filter, and cache."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from studyhub.config import ScheduleConfig, SubgroupConfig
from studyhub.schedule.base import BaseScheduleSource, ScheduleFetchError
from studyhub.schedule.models import EventType, FetchResult, UpstreamEvent
from studyhub.utils import atomic_write_json

logger = logging.getLogger("studyhub.schedule.uni_web")

STALE_CACHE_WARNING = "⚠️ Cached data — upstream unreachable"

_SUBGROUP_SUFFIX_RE = re.compile(r"\(([^)]+)\)\s*$")

_LESSON_TYPE_MAP: dict[str, EventType] = {
    "LECTURE": "lecture",
    "PRACTICE": "practice",
    "SEMINAR": "practice",
    "LABORATORY": "lab",
}

# Common Latin lookalike chars accidentally typed by students instead of Cyrillic subgroup letters.
_LATIN_TO_CYRILLIC = str.maketrans(
    {
        "a": "а",
        "c": "с",
        "e": "е",
        "o": "о",
        "p": "р",
        "x": "х",
        "y": "у",
        "k": "к",
        "m": "м",
        "t": "т",
        "h": "н",
    }
)


# Standard sibling subgroup families: if `default` is in a family (e.g. "а"),
# another member of the same family (e.g. "б") is unambiguously a foreign subgroup
# and MUST be dropped even on alternating weeks when `default` has no class for that subject.
_SUBGROUP_FAMILIES: tuple[frozenset[str], ...] = (
    frozenset({"а", "б", "в", "г"}),
    frozenset({"1", "2", "3", "4"}),
)


def _sibling_subgroup_tags(default_norm: str) -> frozenset[str]:
    for family in _SUBGROUP_FAMILIES:
        if default_norm in family:
            return family - {default_norm}
    return frozenset()


def normalize_subgroup_tag(tag: str) -> str:
    """Normalize subgroup tag (case-insensitive + Latin/Cyrillic lookalike folding)."""
    lowered = tag.strip().lower()
    folded = lowered.translate(_LATIN_TO_CYRILLIC)
    if folded != lowered:
        logger.warning(
            "Normalized Latin lookalike characters in subgroup tag %r -> %r",
            tag,
            folded,
        )
    return folded


def _subject_matches_pattern(pattern: str, subject: str) -> bool:
    try:
        return re.search(pattern, subject, re.IGNORECASE) is not None
    except re.error:
        return pattern.lower() in subject.lower()


def _extract_group_subgroup_info(
    groups: list[dict[str, Any]],
    group_id: str,
) -> tuple[bool, list[str]]:
    """Return (is_subgroup_only, extracted_tags) for the target group_id.

    If any matching group entry has isSubgroup == False, the lesson applies to the whole group.
    """
    if not groups:
        return False, []

    matching = [g for g in groups if str(g.get("id", "")).strip() == group_id]
    if not matching:
        matching = groups

    if any(not bool(g.get("isSubgroup", False)) for g in matching):
        return False, []

    tags: list[str] = []
    for entry in matching:
        name = str(entry.get("name") or "").strip()
        match = _SUBGROUP_SUFFIX_RE.search(name)
        if match:
            tag = match.group(1).strip()
            if tag:
                tags.append(tag)
    return True, tags


def _make_fallback_id(
    day_str: str,
    starts: int,
    subject: str,
    raw_type: str,
    subgroup: str | None,
    room: str,
) -> str:
    raw = f"{day_str}|{starts}|{subject}|{raw_type}|{subgroup or ''}|{room}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]
    return f"intime:fp:{digest}"


def parse_intime_payload(
    payload: dict[str, Any],
    *,
    group_id: str,
    tz: ZoneInfo,
    subgroups: SubgroupConfig,
    date_from: date | None = None,
    date_to: date | None = None,
) -> tuple[list[UpstreamEvent], list[str]]:
    """Parse raw InTime JSON into subgroup-filtered, deterministic UpstreamEvents + warnings."""
    grid = payload.get("grid")
    if not isinstance(grid, list):
        raise ValueError("InTime payload missing 'grid' list.")

    parsed: list[UpstreamEvent] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()

    for day_block in grid:
        if not isinstance(day_block, dict):
            continue
        day_str = str(day_block.get("date") or "").strip()
        if not day_str:
            continue
        try:
            day_date = date.fromisoformat(day_str)
        except ValueError:
            logger.warning("Skipping invalid date in InTime grid: %r", day_str)
            continue

        if date_from is not None and day_date < date_from:
            continue
        if date_to is not None and day_date > date_to:
            continue

        base_utc = datetime(day_date.year, day_date.month, day_date.day, tzinfo=UTC)
        lessons = day_block.get("lessons") or []
        if not isinstance(lessons, list):
            continue

        for lesson in lessons:
            if not isinstance(lesson, dict):
                continue
            slot_type = str(lesson.get("type") or "").upper()
            if slot_type == "EMPTY":
                continue
            if slot_type != "LESSON":
                logger.warning("Skipping unknown InTime slot type %r on %s", slot_type, day_str)
                continue

            starts_raw = lesson.get("starts")
            ends_raw = lesson.get("ends")
            if starts_raw is None or ends_raw is None:
                logger.warning("Skipping lesson without starts/ends on %s", day_str)
                continue

            start_dt = (base_utc + timedelta(seconds=int(starts_raw))).astimezone(tz)
            end_dt = (base_utc + timedelta(seconds=int(ends_raw))).astimezone(tz)

            title = str(lesson.get("title") or "").strip() or "Без названия"
            raw_lesson_type = str(lesson.get("lessonType") or "").strip().upper() or "OTHER"
            event_type: EventType = _LESSON_TYPE_MAP.get(raw_lesson_type, "other")

            audience = lesson.get("audience")
            room = ""
            if isinstance(audience, dict):
                room = str(audience.get("shortName") or audience.get("name") or "").strip()

            professor = lesson.get("professor")
            teacher = ""
            if isinstance(professor, dict):
                teacher = str(professor.get("fullName") or "").strip()

            groups = lesson.get("groups")
            group_list = groups if isinstance(groups, list) else []
            is_subgroup, extracted_tags = _extract_group_subgroup_info(group_list, group_id)
            subgroup_display = ", ".join(extracted_tags) if extracted_tags else None

            raw_id = str(lesson.get("id") or "").strip()
            event_id = (
                f"intime:{raw_id}"
                if raw_id
                else _make_fallback_id(
                    day_str, int(starts_raw), title, raw_lesson_type, subgroup_display, room
                )
            )
            if event_id in seen_ids:
                continue
            seen_ids.add(event_id)

            lesson_number_raw = lesson.get("lessonNumber")
            lesson_number = int(lesson_number_raw) if lesson_number_raw is not None else None

            parsed.append(
                UpstreamEvent(
                    id=event_id,
                    start=start_dt,
                    end=end_dt,
                    subject=title,
                    type=event_type,
                    raw_type=raw_lesson_type,
                    room=room,
                    teacher=teacher,
                    source="uni_web",
                    lesson_number=lesson_number,
                    subgroup=subgroup_display,
                    is_subgroup=is_subgroup,
                )
            )

    filtered, subgroup_warnings = filter_events_by_subgroups(parsed, subgroups)
    warnings.extend(subgroup_warnings)
    filtered.sort(key=lambda ev: (ev.start, ev.end, ev.subject, ev.id))
    return filtered, warnings


def filter_events_by_subgroups(
    events: list[UpstreamEvent],
    subgroups: SubgroupConfig,
) -> tuple[list[UpstreamEvent], list[str]]:
    """Filter subgroup-scoped lessons with per-subject overrides and unmatched-tag safety net."""
    warnings: list[str] = []

    # Group subgroup-only events by exact subject title so unmatched-tag detection works per course.
    subgroup_events_by_subject: dict[str, list[UpstreamEvent]] = {}
    for ev in events:
        if ev.is_subgroup:
            subgroup_events_by_subject.setdefault(ev.subject, []).append(ev)

    kept_ids: set[str] = {ev.id for ev in events if not ev.is_subgroup}

    for subject, subj_events in subgroup_events_by_subject.items():
        # 1. Check explicit per-subject override first.
        override_matched = False
        override_value: str | list[str] | None = None
        for pattern, target in subgroups.by_subject.items():
            if _subject_matches_pattern(pattern, subject):
                override_matched = True
                override_value = target
                break

        if override_matched:
            if override_value is None:
                continue  # Explicitly excluded
            if isinstance(override_value, str):
                norm_val = override_value.strip().lower()
                if norm_val in ("none", ""):
                    continue
                if norm_val in ("*", "all"):
                    kept_ids.update(ev.id for ev in subj_events)
                    continue
                targets = {normalize_subgroup_tag(override_value)}
            else:
                if not override_value:
                    continue
                if any(str(v).strip().lower() in ("*", "all") for v in override_value):
                    kept_ids.update(ev.id for ev in subj_events)
                    continue
                targets = {normalize_subgroup_tag(str(v)) for v in override_value if str(v).strip()}

            matched_events = [
                ev
                for ev in subj_events
                if ev.subgroup is not None
                and any(
                    normalize_subgroup_tag(part) in targets
                    for part in ev.subgroup.split(",")
                )
            ]
            if matched_events:
                kept_ids.update(ev.id for ev in matched_events)
            else:
                found_tags = sorted({ev.subgroup for ev in subj_events if ev.subgroup})
                warnings.append(
                    f"Подгруппа для предмета «{subject}» не совпала с правилом by_subject "
                    f"(найдены теги: {found_tags})."
                )
                if subgroups.unmatched_policy == "keep_and_warn":
                    kept_ids.update(ev.id for ev in subj_events)
            continue

        # 2. Fall back to default_subgroup.
        if subgroups.default is None or not subgroups.default.strip():
            kept_ids.update(ev.id for ev in subj_events)
            continue

        default_norm = normalize_subgroup_tag(subgroups.default)
        known_siblings = _sibling_subgroup_tags(default_norm)
        matched_events = [
            ev
            for ev in subj_events
            if ev.subgroup is not None
            and any(
                normalize_subgroup_tag(part) == default_norm
                for part in ev.subgroup.split(",")
            )
        ]
        if matched_events:
            kept_ids.update(ev.id for ev in matched_events)
        else:
            # Separate unambiguously foreign sibling subgroups (e.g. (б) when default='а')
            # from non-standard/special tags (e.g. (Ф) for PE or (б4) for English).
            ambiguous_events = [
                ev
                for ev in subj_events
                if ev.subgroup is None
                or not all(
                    normalize_subgroup_tag(part) in known_siblings
                    for part in ev.subgroup.split(",")
                )
            ]
            if ambiguous_events:
                found_tags = sorted({ev.subgroup for ev in ambiguous_events if ev.subgroup})
                warnings.append(
                    f"Предмет «{subject}» имеет теги подгрупп {found_tags}, ни один не совпал "
                    f"с default='{subgroups.default}'. Задай правило в subgroups.by_subject."
                )
                if subgroups.unmatched_policy == "keep_and_warn":
                    kept_ids.update(ev.id for ev in ambiguous_events)

    kept = [ev for ev in events if ev.id in kept_ids]
    return kept, warnings


def _merge_payloads(payloads: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge multiple InTime chunk payloads deduplicating days and lesson IDs."""
    days_by_date: dict[str, dict[str, Any]] = {}
    base: dict[str, Any] = {}

    for payload in payloads:
        if not base:
            base = {k: v for k, v in payload.items() if k != "grid"}
        for day_block in payload.get("grid") or []:
            if not isinstance(day_block, dict):
                continue
            day_str = str(day_block.get("date") or "").strip()
            if not day_str:
                continue
            if day_str not in days_by_date:
                days_by_date[day_str] = {
                    "date": day_str,
                    "lessons": list(day_block.get("lessons") or []),
                }
            else:
                existing_lessons = days_by_date[day_str]["lessons"]
                seen = {
                    str(item.get("id"))
                    for item in existing_lessons
                    if isinstance(item, dict) and item.get("id")
                }
                for item in day_block.get("lessons") or []:
                    if not isinstance(item, dict):
                        continue
                    item_id = str(item.get("id") or "")
                    if item_id and item_id in seen:
                        continue
                    if item_id:
                        seen.add(item_id)
                    existing_lessons.append(item)

    merged_grid = [days_by_date[d] for d in sorted(days_by_date)]
    base["grid"] = merged_grid
    return base


class InTimeScheduleSource(BaseScheduleSource):
    """Primary schedule source reading TSU InTime public JSON with chunking & cache fallback."""

    source_name = "uni_web"

    def __init__(
        self,
        *,
        config: ScheduleConfig,
        tz: ZoneInfo,
        cache_path: Path,
        client: httpx.Client | None = None,
    ) -> None:
        self._config = config
        self._tz = tz
        self._cache_path = cache_path
        self._client = client

    def _request_window(
        self,
        client: httpx.Client,
        date_from: date,
        date_to: date,
    ) -> dict[str, Any]:
        req_timeout = httpx.Timeout(
            self._config.request_timeout_seconds,
            connect=min(10.0, self._config.request_timeout_seconds),
        )
        response = client.get(
            str(self._config.api_url),
            params={
                "id": self._config.group_id,
                "dateFrom": date_from.isoformat(),
                "dateTo": date_to.isoformat(),
            },
            timeout=req_timeout,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("grid"), list):
            raise ValueError("Unexpected InTime JSON structure: missing 'grid' list.")
        return data

    def _fetch_live_payload(self, date_from: date, date_to: date) -> dict[str, Any]:
        owns_client = self._client is None
        req_timeout = httpx.Timeout(
            self._config.request_timeout_seconds,
            connect=min(10.0, self._config.request_timeout_seconds),
        )
        client = self._client or httpx.Client(follow_redirects=True, timeout=req_timeout)
        try:
            first = self._request_window(client, date_from, date_to)
            expected_days = (date_to - date_from).days + 1
            returned_dates = {
                str(day.get("date"))
                for day in first.get("grid") or []
                if isinstance(day, dict) and day.get("date")
            }

            if len(returned_dates) >= expected_days:
                return first

            # InTime silently truncated the window — fetch remaining 7-day chunks automatically.
            logger.info(
                "InTime returned %d/%d days for %s..%s; fetching missing ranges in 7-day chunks.",
                len(returned_dates),
                expected_days,
                date_from.isoformat(),
                date_to.isoformat(),
            )
            payloads = [first]
            cursor = date_from
            while cursor <= date_to:
                chunk_end = min(cursor + timedelta(days=6), date_to)
                chunk_dates = {
                    (cursor + timedelta(days=i)).isoformat()
                    for i in range((chunk_end - cursor).days + 1)
                }
                if not chunk_dates.issubset(returned_dates):
                    chunk_payload = self._request_window(client, cursor, chunk_end)
                    payloads.append(chunk_payload)
                    for day in chunk_payload.get("grid") or []:
                        if isinstance(day, dict) and day.get("date"):
                            returned_dates.add(str(day["date"]))
                cursor = chunk_end + timedelta(days=1)

            return _merge_payloads(payloads)
        finally:
            if owns_client:
                client.close()

    def _save_cache(
        self,
        payload: dict[str, Any],
        *,
        fetched_at: datetime,
        date_from: date,
        date_to: date,
    ) -> None:
        wrapper = {
            "fetched_at_iso": fetched_at.isoformat(),
            "group_id": self._config.group_id,
            "date_from": date_from.isoformat(),
            "date_to": date_to.isoformat(),
            "payload": payload,
        }
        atomic_write_json(self._cache_path, wrapper)

    def _load_cache(self) -> tuple[dict[str, Any], datetime]:
        if not self._cache_path.exists():
            raise ScheduleFetchError(
                f"No cached schedule found at {self._cache_path} and upstream is unavailable."
            )
        try:
            raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ScheduleFetchError(
                f"Corrupted schedule cache at {self._cache_path}: {exc}"
            ) from exc
        # Support both wrapped cache format and direct InTime JSON (e.g. sample fixture).
        if isinstance(raw, dict) and "payload" in raw and isinstance(raw["payload"], dict):
            fetched_iso = raw.get("fetched_at_iso")
            try:
                fetched_at = (
                    datetime.fromisoformat(fetched_iso)
                    if isinstance(fetched_iso, str)
                    else datetime.now(self._tz)
                )
            except ValueError:
                fetched_at = datetime.now(self._tz)
            return raw["payload"], fetched_at
        if isinstance(raw, dict) and "grid" in raw:
            return raw, datetime.now(self._tz)
        raise ScheduleFetchError(f"Corrupted schedule cache at {self._cache_path}")

    def fetch(
        self,
        date_from: date,
        date_to: date,
        *,
        offline: bool = False,
    ) -> FetchResult:
        now = datetime.now(self._tz)
        is_stale = False
        stale_warning: str | None = None
        fetched_at = now

        if offline:
            payload, fetched_at = self._load_cache()
            is_stale = True
            stale_warning = f"⚠️ Offline mode — using cached data from {fetched_at.isoformat()}"
        else:
            try:
                payload = self._fetch_live_payload(date_from, date_to)
                self._save_cache(payload, fetched_at=now, date_from=date_from, date_to=date_to)
            except Exception as exc:
                logger.warning("InTime fetch failed (%s); falling back to local cache.", exc)
                try:
                    payload, fetched_at = self._load_cache()
                    is_stale = True
                    stale_warning = STALE_CACHE_WARNING
                except ScheduleFetchError as cache_exc:
                    raise ScheduleFetchError(
                        f"InTime upstream failed ({exc}) and cache unavailable ({cache_exc})"
                    ) from exc

        events, warnings = parse_intime_payload(
            payload,
            group_id=self._config.group_id,
            tz=self._tz,
            subgroups=self._config.subgroups,
            date_from=date_from,
            date_to=date_to,
        )
        # When serving stale cache whose dates no longer intersect the requested horizon,
        # parse all cached days rather than returning an empty schedule silently.
        if is_stale and not events:
            events, warnings = parse_intime_payload(
                payload,
                group_id=self._config.group_id,
                tz=self._tz,
                subgroups=self._config.subgroups,
            )

        upstream_hash = str(payload.get("hash")) if payload.get("hash") else None
        return FetchResult(
            events=events,
            fetched_at=fetched_at,
            is_stale=is_stale,
            stale_warning=stale_warning,
            warnings=warnings,
            upstream_hash=upstream_hash,
        )
