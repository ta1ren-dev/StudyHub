"""TSU PE schedule parser (.xlsx regular + extra), PEFeed, VK/Feed sync, tracker, and merger."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date, datetime, time, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
import openpyxl
from pydantic import BaseModel, Field

from studyhub.config import PEConfig
from studyhub.llm import BaseLLMAdapter, LLMError
from studyhub.logging_setup import redact_text, register_secrets
from studyhub.schedule.models import (
    WEEKDAY_NAMES,
    AgentSchedule,
    AgentScheduleEvent,
    PEMeta,
    Weekday,
)
from studyhub.utils import atomic_write_json

logger = logging.getLogger("studyhub.schedule.vk_pe_xlsx")

VK_API_VERSION = "5.199"
VK_WALL_GET_URL = "https://api.vk.com/method/wall.get"

_WEEKDAY_RU_MAP: dict[str, Weekday] = {
    "понедельник": "monday",
    "вторник": "tuesday",
    "среда": "wednesday",
    "четверг": "thursday",
    "пятница": "friday",
    "суббота": "saturday",
    "воскресенье": "sunday",
}

_MONTH_RU_MAP: dict[str, int] = {
    "январ": 1,
    "феврал": 2,
    "март": 3,
    "апрел": 4,
    "ма": 5,
    "июн": 6,
    "июл": 7,
    "август": 8,
    "сентябр": 9,
    "октябр": 10,
    "ноябр": 11,
    "декабр": 12,
}

_SERVICE_SHEET_KEYWORDS: tuple[str, ...] = (
    "спорт. корпус",
    "спорт.корпус",
    "атлет",
    "6 зал",
    "бассейн",
    "расписание врачей",
    "медицинский кабинет",
    "кураторский час",
    "приема врачей",
)

_SERVICE_HEADER_KEYWORDS: tuple[str, ...] = (
    "занятость залов",
    "график приема",
    "расписание бассейна",
    "расписание спорт.зала",
    "2019-20",
    "2019–20",
)

_NOISE_POST_KEYWORDS: tuple[str, ...] = (
    "спартакиад",
    "соревнован",
    "турнир",
    "первенств",
    "чемпионат",
    "поздравляем",
    "фотоотчет",
    "фотоотчёт",
    "розыгрыш",
    "волонтер",
    "волонтёр",
)

_EXTRA_KEYWORDS: tuple[str, ...] = (
    "дополнительн",
    "отработ",
    "доп.занят",
    "доп занят",
    "доп. занят",
)

_REGULAR_KEYWORDS: tuple[str, ...] = (
    "распис",
    "raspisanie",
    "raspisan",
)

_TIME_RANGE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\s*[.:]\s*(\d{2})\s*[-–—]\s*(\d{1,2})\s*[.:]\s*(\d{2})(?!\d)"
)
_SINGLE_TIME_RE = re.compile(r"(?<!\d)(\d{1,2})\s*[.:]\s*(\d{2})(?!\d)")
_EXTRA_EXCEPTION_RE = re.compile(
    r"кроме\s+([а-яёa-z0-9\s/.\-]+?)\s*[-–—]\s*(\d{1,2})\s*[.:]\s*(\d{2})",
    re.IGNORECASE,
)
_RU_DATE_RE = re.compile(r"(\d{1,2})\s+([а-яё]+)(?:\s+(\d{4}))?", re.IGNORECASE)
_HEADER_DATE_YEAR_RE = re.compile(r"(\d{1,2})\s+([а-яё]+)\s+(\d{4})", re.IGNORECASE)
_TEACHER_RE = re.compile(
    r"(?:ст\.?\s*преп\.?|трен\.?\s*[-.]?\s*преп\.?|трне\.?\s*[-.]?\s*преп\.?"
    r"|доц(?:ент)?\.?|проф\.?|преп\.?)(?![а-яёa-z])\s*"
    r"([А-ЯЁA-Z][а-яёa-z\-]+\.?(?:\s+[А-ЯЁA-Z]\s*\.?\s*[А-ЯЁA-Z]?\.?)?)",
    re.IGNORECASE,
)
_COURSE_RANGE_RE = re.compile(r"(\d)\s*[-–—]\s*(\d)\s*курс", re.IGNORECASE)
_COURSE_SINGLE_RE = re.compile(r"(?<!\d)(\d)\s*курс", re.IGNORECASE)
_WS_RE = re.compile(r"\s+")

_LOCATION_HINTS: tuple[str, ...] = (
    "зал",
    "ауд",
    "маяк",
    "бассейн",
    "роща",
    "стадион",
    "с/к",
    "с/з",
    "корпус",
    "атлет",
    "кабинет",
    "общежити",
)

_SPORT_WORDS: tuple[str, ...] = (
    "волейбол",
    "баскетбол",
    "баксетбол",
    "футбол",
    "ушу",
    "каратэ",
    "карате",
    "хип-хоп",
    "плавание",
    "фитнес",
    "лыжи",
    "ходьба",
)

_DEPT_SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("баскетбол", "баксетбол"),
    ("бодибилдинг", "пауэртренинг", "пауэр"),
    ("гфп", "групповые фитнес", "групповой фитнес"),
    ("лыжи", "л/г", "лыжные гонки"),
    ("северная ходьба", "ходьба", "с/х"),
    ("легкая атлетика", "лёгкая атлетика", "легк.атл", "л/а"),
    ("каратэ", "карате"),
    ("плавание", "плаванье"),
)

_PE_DEPARTMENT_ALIASES: dict[str, str] = {
    "плаванье": "плавание",
    "бассеин": "бассейн",
    "баксетбол": "баскетбол",
    "карате": "каратэ",
    "лечебная физкультура": "лфк",
}


class PEError(RuntimeError):
    """Raised on PE workbook parsing, VK API, or PEFeed fetch errors."""


class PERegularSlot(BaseModel):
    """Unfiltered recurring weekly PE slot extracted from a regular TSU workbook."""

    weekday: Weekday
    start_time: str
    end_time: str
    department: str
    sport: str = ""
    teacher: str = ""
    location: str = ""
    course_min: int | None = None
    course_max: int | None = None
    gender: Literal["юноши", "девушки"] | None = None
    sheet_name: str = ""
    raw_text: str = ""


class PEExtraSlot(BaseModel):
    """Unfiltered dated extra/makeup PE slot extracted from an extra TSU workbook."""

    date: date
    start_time: str
    end_time: str | None = None
    specialization: str
    location: str = ""
    teacher: str = ""
    gender: Literal["юноши", "девушки"] | None = None


class VKTextPost(BaseModel):
    """Relevant non-xlsx announcement post from vk.com/sportclubtsu."""

    post_id: int
    date_ts: int
    text: str
    url: str
    has_photo: bool = False


class PEFeed(BaseModel):
    """Unfiltered universal TSU PE schedule feed (usable locally or via GitHub Actions)."""

    generated_at_iso: str
    vk_group_domain: str = "sportclubtsu"
    regular_sha256: str | None = None
    regular_source_name: str | None = None
    regular_slots: list[PERegularSlot] = Field(default_factory=list)
    extra_sha256: str | None = None
    extra_source_name: str | None = None
    extra_date_from: date | None = None
    extra_date_to: date | None = None
    extra_announcement: str | None = None
    extra_slots: list[PEExtraSlot] = Field(default_factory=list)
    text_posts: list[VKTextPost] = Field(default_factory=list)


class PEVisitRecord(BaseModel):
    """Single logged PE attendance visit."""

    id: str
    date: date
    note: str = ""
    logged_at_iso: str


class PETrackerState(BaseModel):
    """Persistent PE attendance tracker & cached feed stored in state/pe_tracker.json."""

    initial_semester_offset: int = 0
    visits: list[PEVisitRecord] = Field(default_factory=list)
    feed: PEFeed | None = None
    seen_vk_post_ids: list[int] = Field(default_factory=list)
    last_sync_iso: str | None = None


class PESyncReport(BaseModel):
    """Outcome summary of `sync_pe_from_source`."""

    source_used: Literal["vk", "feed", "local_import"]
    regular_updated: bool = False
    extra_updated: bool = False
    regular_slots_total: int = 0
    extra_slots_total: int = 0
    matching_regular_slots: int = 0
    matching_extra_slots: int = 0
    relevant_text_posts: list[VKTextPost] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    llm_fallback_used: bool = False


class _LLMFallbackRegularPayload(BaseModel):
    slots: list[PERegularSlot] = Field(default_factory=list)


class _LLMFallbackExtraPayload(BaseModel):
    announcement: str | None = None
    slots: list[PEExtraSlot] = Field(default_factory=list)


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", text.replace("\xa0", " ")).strip()


def _format_hhmm(h: str | int, m: str | int) -> str:
    return f"{int(h):02d}:{int(m):02d}"


def _extract_time_range(text: str) -> tuple[str, str] | None:
    m = _TIME_RANGE_RE.search(text)
    if not m:
        return None
    h1, m1, h2, m2 = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        return None
    return _format_hhmm(h1, m1), _format_hhmm(h2, m2)


def _extract_course_bounds(text: str) -> tuple[int | None, int | None]:
    m_range = _COURSE_RANGE_RE.search(text)
    if m_range:
        a, b = int(m_range.group(1)), int(m_range.group(2))
        return min(a, b), max(a, b)
    m_single = _COURSE_SINGLE_RE.search(text)
    if m_single:
        c = int(m_single.group(1))
        return c, c
    return None, None


def _extract_gender(text: str) -> Literal["юноши", "девушки"] | None:
    low = text.lower()
    has_male = bool(re.search(r"\b(?:юнош|муж|юн\.)", low))
    # Note real TSU typo "юн. и две." in extra schedules
    has_female = bool(re.search(r"\b(?:девуш|жен|дев\.|две\.)", low))
    if has_male and has_female:
        return None
    if has_female:
        return "девушки"
    if has_male:
        return "юноши"
    return None


def _extract_teacher(text: str) -> str:
    matches = _TEACHER_RE.findall(text)
    if not matches:
        return ""
    cleaned: list[str] = []
    for m in matches:
        # Remove stray dot after surname like "Ли. А.А." -> "Ли А.А"
        norm = re.sub(r"^([А-ЯЁA-Z][а-яёa-z\-]+)\.\s+", r"\1 ", _norm_ws(m))
        norm = norm.rstrip(",.;")
        if norm:
            cleaned.append(norm)
    return ", ".join(dict.fromkeys(cleaned))


def _extract_sport(text: str) -> str:
    low = text.lower()
    for word in _SPORT_WORDS:
        if word in low:
            return "баскетбол" if word == "баксетбол" else word
    return ""


def _extract_location_from_cell(text: str, default_location: str) -> str:
    # Remove teacher fragment so location tokens stand out cleanly
    without_teacher = _TEACHER_RE.sub("", text)
    lines = [_norm_ws(part) for part in re.split(r"[\n/]+", without_teacher) if part.strip()]
    loc_parts: list[str] = []
    for line in lines:
        low = line.lower()
        if any(h in low for h in _LOCATION_HINTS):
            # Drop course/faculty boilerplate if mixed on same line
            cleaned = re.sub(r"все\s+факультеты.*", "", line, flags=re.IGNORECASE).strip(" ,;-")
            if cleaned:
                loc_parts.append(cleaned)
    if loc_parts:
        return ", ".join(dict.fromkeys(loc_parts))
    return default_location


def _sheet_cell_map(
    ws: Any,
) -> tuple[dict[tuple[int, int], str], dict[tuple[int, int], tuple[int, int]]]:
    """Return (master_values, cell_to_master) with merged ranges indexed cleanly."""
    cell_to_master: dict[tuple[int, int], tuple[int, int]] = {}
    for mrange in ws.merged_cells.ranges:
        master = (mrange.min_row, mrange.min_col)
        for r in range(mrange.min_row, mrange.max_row + 1):
            for c in range(mrange.min_col, mrange.max_col + 1):
                cell_to_master[(r, c)] = master

    values: dict[tuple[int, int], str] = {}
    for r in range(1, (ws.max_row or 0) + 1):
        for c in range(1, (ws.max_column or 0) + 1):
            raw = ws.cell(r, c).value
            if raw is None:
                continue
            text = str(raw).strip()
            if text:
                values[(r, c)] = text
    return values, cell_to_master


def _expanded_value(
    r: int,
    c: int,
    values: dict[tuple[int, int], str],
    cell_to_master: dict[tuple[int, int], tuple[int, int]],
) -> str:
    if (r, c) in values:
        return values[(r, c)]
    master = cell_to_master.get((r, c))
    if master is not None:
        return values.get(master, "")
    return ""


def detect_pe_workbook_kind(wb: openpyxl.Workbook) -> Literal["regular", "extra"]:
    """Auto-detect whether an openpyxl Workbook is a regular semester or extra makeup schedule."""
    for ws in wb.worksheets:
        top_text = " ".join(
            str(ws.cell(r, c).value or "")
            for r in range(1, min(6, (ws.max_row or 0) + 1))
            for c in range(1, min(14, (ws.max_column or 0) + 1))
        ).lower()
        if "дата" in top_text and "время" in top_text and "специализац" in top_text:
            return "extra"
        if any(kw in top_text for kw in ("доп.занят", "доп занят", "дополнительн", "отработ")):
            return "extra"
    return "regular"


def _is_regular_department_sheet(ws: Any, values: dict[tuple[int, int], str]) -> bool:
    tab_low = ws.title.strip().lower().strip('"')
    # Only skip service tabs if tab matches AND header isn't a department schedule
    top_blob = " ".join(
        val for (r, _c), val in values.items() if r <= 4
    ).lower()

    if any(k in top_blob for k in _SERVICE_HEADER_KEYWORDS):
        return False
    if "расписание занятий" not in top_blob and any(k in tab_low for k in _SERVICE_SHEET_KEYWORDS):
        return False

    weekdays_found = 0
    for (_r, c), val in values.items():
        if c == 1 and (
            _norm_ws(val).lower() in _WEEKDAY_RU_MAP
            or any(wd in val.lower() for wd in _WEEKDAY_RU_MAP)
        ):
            weekdays_found += 1
    if weekdays_found < 2:
        return False

    has_time = any(_extract_time_range(val) is not None for val in values.values())
    return has_time


def _extract_regular_header_meta(
    ws: Any,
    values: dict[tuple[int, int], str],
    first_day_row: int,
) -> tuple[str, Literal["юноши", "девушки"] | None, str, str, dict[str, str]]:
    """Return (department, default_gender, default_location, single_teacher, teacher_sport_map)."""
    header_rows = {
        (r, c): val for (r, c), val in values.items() if r < first_day_row
    }
    r1_text = _norm_ws(" ".join(val for (r, _c), val in sorted(header_rows.items()) if r == 1))
    dept = ws.title.strip()
    m_dept = re.search(
        r"РАСПИСАНИЕ\s+ЗАНЯТИЙ\s+(?:ОТДЕЛЕНИЯ\s+)?(.+?)\s*НА\s+",
        r1_text,
        re.IGNORECASE,
    )
    if m_dept:
        dept = _norm_ws(m_dept.group(1)).strip(" -:")
    elif "освобожден" in r1_text.lower():
        dept = "Освобожденные"

    default_gender = _extract_gender(r1_text)

    # Extract default location next to "место занятий" / "место проведения"
    default_location = ""
    for (r, c), val in sorted(header_rows.items()):
        low = val.lower()
        if "место" in low and ("занят" in low or "проведен" in low):
            # Location may be inline in the same cell or in columns to the right on the same row
            after = re.sub(
                r".*?место\s+(?:занятий|проведения)\s*:?\s*", "", val, flags=re.IGNORECASE
            ).strip()
            if after:
                default_location = _norm_ws(after)
                break
            right_vals = [
                _norm_ws(v)
                for (rr, cc), v in sorted(header_rows.items())
                if rr == r and cc > c
            ]
            if right_vals:
                default_location = _norm_ws(" ".join(right_vals))
                break

    # Check header for single teacher (Освобожденные) or teacher->sport map (Ушу/Каратэ)
    teacher_header = " ".join(
        val for (r, _c), val in sorted(header_rows.items()) if 2 <= r <= 3
    )
    header_teachers = _TEACHER_RE.findall(teacher_header)
    single_teacher = (
        re.sub(r"^([А-ЯЁA-Z][а-яёa-z\-]+)\.\s+", r"\1 ", _norm_ws(header_teachers[0])).rstrip(",.;")
        if len(header_teachers) == 1
        else ""
    )

    teacher_sport_map: dict[str, str] = {}
    for m in re.finditer(
        r"(?:ст\.?\s*преп\.?|преп\.?)(?![а-яёa-z])\s*([А-ЯЁA-Z][а-яёa-z\-]+)[^,(]*\(\s*([а-яёa-z\s\-]+?)\s*\)",
        teacher_header,
        re.IGNORECASE,
    ):
        surname = m.group(1).strip().lower()
        sp = _extract_sport(m.group(2))
        if surname and sp:
            teacher_sport_map[surname] = sp

    return dept, default_gender, default_location, single_teacher, teacher_sport_map


def _looks_like_metadata_prefix_cell(text: str) -> bool:
    """True for 3-row volleyball/basketball top cells ('баскетбол', 'девушки', 'юноши (1 курс)')."""
    if _TEACHER_RE.search(text):
        return False
    low = _norm_ws(text).lower()
    if any(h in low for h in _LOCATION_HINTS):
        return False
    if len(low) > 45:
        return False
    return bool(
        _extract_sport(low) or _extract_gender(low) or _extract_course_bounds(low) != (None, None)
    )


def parse_regular_workbook(wb: openpyxl.Workbook) -> list[PERegularSlot]:
    """Parse ALL department sheets in a regular TSU PE workbook into unfiltered PERegularSlots."""
    slots: list[PERegularSlot] = []

    for ws in wb.worksheets:
        values, cell_to_master = _sheet_cell_map(ws)
        if not _is_regular_department_sheet(ws, values):
            continue

        # Identify weekday header rows in column 1
        day_rows: list[tuple[int, Weekday]] = []
        for r in range(1, (ws.max_row or 0) + 1):
            val = values.get((r, 1), "")
            if not val:
                continue
            low = _norm_ws(val).lower()
            for ru_day, en_day in _WEEKDAY_RU_MAP.items():
                if low == ru_day or low.startswith(ru_day):
                    day_rows.append((r, en_day))
                    break

        if not day_rows:
            continue

        dept, default_gender, default_location, single_teacher, teacher_sport_map = (
            _extract_regular_header_meta(ws, values, day_rows[0][0])
        )

        # Find footer row (e.g., "Все расписания доступны...")
        max_row = ws.max_row or 0
        footer_row = max_row + 1
        for (r, _c), val in values.items():
            if r > day_rows[-1][0] and ("vk.com" in val.lower() or "все расписания" in val.lower()):
                footer_row = min(footer_row, r)

        max_col = ws.max_column or 0

        for idx, (day_start, weekday) in enumerate(day_rows):
            day_end = (day_rows[idx + 1][0] - 1) if idx + 1 < len(day_rows) else (footer_row - 1)
            if day_end < day_start:
                continue

            # Process EVERY column independently top-to-bottom (handles R32 mixed time+class rows!)
            for col in range(2, max_col + 1):
                active_time: tuple[str, str] | None = None
                pending_prefix: list[str] = []
                visited_masters: set[tuple[int, int]] = set()

                def _emit_slot(
                    raw_parts: list[str],
                    t_range: tuple[str, str],
                    wd: Weekday = weekday,
                    s_teacher: str = single_teacher,
                    def_loc: str = default_location,
                    t_sport_map: dict[str, str] = teacher_sport_map,
                    def_gender: Literal["юноши", "девушки"] | None = default_gender,
                    s_dept: str = dept,
                    s_title: str = ws.title,
                ) -> None:
                    combined = "\n".join(raw_parts)
                    clean_raw = _norm_ws(combined)
                    if not clean_raw or "vk.com" in clean_raw.lower():
                        return
                    teacher = _extract_teacher(combined) or s_teacher
                    location = _extract_location_from_cell(combined, def_loc)
                    sport = _extract_sport(combined)
                    if not sport and teacher and t_sport_map:
                        t_low = teacher.lower()
                        for surname, mapped_sport in t_sport_map.items():
                            if surname in t_low:
                                sport = mapped_sport
                                break
                    c_min, c_max = _extract_course_bounds(combined)
                    gender = _extract_gender(combined) or def_gender
                    slots.append(
                        PERegularSlot(
                            weekday=wd,
                            start_time=t_range[0],
                            end_time=t_range[1],
                            department=s_dept,
                            sport=sport,
                            teacher=teacher,
                            location=location,
                            course_min=c_min,
                            course_max=c_max,
                            gender=gender,
                            sheet_name=s_title,
                            raw_text=clean_raw,
                        )
                    )

                for row in range(day_start, day_end + 1):
                    master = cell_to_master.get((row, col), (row, col))
                    if master in visited_masters:
                        continue
                    visited_masters.add(master)

                    cell_val = values.get(master, "")
                    if not cell_val:
                        continue

                    t_range = _extract_time_range(cell_val)
                    if t_range is not None:
                        if pending_prefix and active_time is not None:
                            _emit_slot(pending_prefix, active_time)
                            pending_prefix = []
                        active_time = t_range
                        continue

                    if active_time is None:
                        continue

                    if _looks_like_metadata_prefix_cell(cell_val):
                        pending_prefix.append(cell_val)
                        continue

                    parts = [*pending_prefix, cell_val]
                    pending_prefix = []
                    _emit_slot(parts, active_time)

                if pending_prefix and active_time is not None:
                    _emit_slot(pending_prefix, active_time)

    return slots


def _parse_ru_month(word: str) -> int | None:
    low = word.strip().lower()
    for prefix, num in _MONTH_RU_MAP.items():
        if low.startswith(prefix):
            return num
    return None


def _extract_year_map_from_header(header_text: str, *, fallback_year: int) -> dict[int, int]:
    year_map: dict[int, int] = {}
    for _day_s, month_s, year_s in _HEADER_DATE_YEAR_RE.findall(header_text):
        m_num = _parse_ru_month(month_s)
        if m_num is not None:
            year_map[m_num] = int(year_s)

    if len(year_map) == 1:
        only_month, only_year = next(iter(year_map.items()))
        # If range spans Dec -> Jan and only Jan year was explicitly written
        if only_month == 1 and "декабр" in header_text.lower():
            year_map[12] = only_year - 1
        elif only_month == 12 and "январ" in header_text.lower():
            year_map[1] = only_year + 1

    if not year_map:
        year_map = {m: fallback_year for m in range(1, 13)}
    return year_map


def _parse_extra_date(text: str, year_map: dict[int, int], fallback_year: int) -> date | None:
    m = _RU_DATE_RE.search(text)
    if not m:
        return None
    day_num = int(m.group(1))
    month_num = _parse_ru_month(m.group(2))
    if month_num is None:
        return None
    year_num = int(m.group(3)) if m.group(3) else year_map.get(month_num, fallback_year)
    try:
        return date(year_num, month_num, day_num)
    except ValueError:
        return None


def _resolve_extra_start_time(time_cell: str, spec_text: str) -> str | None:
    base_m = _SINGLE_TIME_RE.search(time_cell)
    if not base_m:
        return None
    start_hhmm = _format_hhmm(base_m.group(1), base_m.group(2))

    spec_low = spec_text.lower()
    for exc_target, exc_h, exc_m in _EXTRA_EXCEPTION_RE.findall(time_cell):
        target_low = _norm_ws(exc_target).lower()
        exc_time = _format_hhmm(exc_h, exc_m)
        if "гфп" in target_low or "группов" in target_low:
            if "групповые фитнес" in spec_low or "гфп" in spec_low:
                return exc_time
        elif "фитнес" in target_low:
            # Match standalone "Фитнес", NOT "Групповые фитнес прогр."
            if "фитнес" in spec_low and "группов" not in spec_low:
                return exc_time
        elif target_low and target_low[:4] in spec_low:
            return exc_time

    return start_hhmm


def _extra_dept_bucket(spec_text: str) -> str:
    low = _norm_ws(spec_text).lower()
    if "лфк" in low:
        return "лфк"
    if "смг" in low:
        g = _extract_gender(low)
        return f"смг:{g}" if g else "смг"
    if "освобожден" in low:
        return "освобожденные"
    if "офп" in low:
        return "офп"
    if "игровые" in low:
        return "игровые"
    if "группов" in low or "гфп" in low:
        return "гфп"
    if "фитнес" in low:
        return "фитнес"
    if "пауэр" in low:
        return "пауэртренинг"
    if "плаван" in low:
        return "плавание"
    return re.sub(r"\([^)]*\)", "", low).strip()[:30]


def _extract_extra_blocks(
    ws: Any,
    *,
    fallback_year: int,
) -> tuple[list[tuple[date, str, str, str]], dict[int, int]]:
    """Extract (date, time_raw, spec_raw, col4_raw) tuples across arbitrary N 4-column blocks."""
    values, cell_to_master = _sheet_cell_map(ws)
    header_r1 = _norm_ws(
        " ".join(val for (r, _c), val in sorted(values.items()) if r == 1)
    )
    year_map = _extract_year_map_from_header(header_r1, fallback_year=fallback_year)

    # Locate header row containing repeating 'ДАТА' columns
    header_row = 2
    block_starts: list[int] = []
    for r in range(1, min(6, (ws.max_row or 0) + 1)):
        found = [
            c
            for c in range(1, (ws.max_column or 0) + 1)
            if _norm_ws(values.get((r, c), "")).lower() == "дата"
        ]
        if found:
            header_row = r
            block_starts = found
            break

    if not block_starts:
        return [], year_map

    rows_out: list[tuple[date, str, str, str]] = []
    max_row = ws.max_row or 0

    for c_date in block_starts:
        c_time = c_date + 1
        c_spec = c_date + 2
        c_col4 = c_date + 3

        current_date: date | None = None
        current_time_raw = ""
        seen_spec_masters: set[tuple[int, int]] = set()

        for row in range(header_row + 1, max_row + 1):
            date_val = _expanded_value(row, c_date, values, cell_to_master)
            if date_val:
                parsed_d = _parse_extra_date(date_val, year_map, fallback_year)
                if parsed_d is not None:
                    current_date = parsed_d

            time_val = _expanded_value(row, c_time, values, cell_to_master)
            if time_val and _SINGLE_TIME_RE.search(time_val):
                current_time_raw = time_val

            spec_master = cell_to_master.get((row, c_spec), (row, c_spec))
            if spec_master in seen_spec_masters:
                continue
            spec_val = values.get(spec_master, "")
            if not spec_val or current_date is None or not current_time_raw:
                continue
            seen_spec_masters.add(spec_master)

            col4_val = _expanded_value(row, c_col4, values, cell_to_master)
            rows_out.append(
                (current_date, current_time_raw, _norm_ws(spec_val), _norm_ws(col4_val))
            )

    return rows_out, year_map


def parse_extra_workbook(
    wb: openpyxl.Workbook,
    *,
    fallback_year: int | None = None,
) -> tuple[list[PEExtraSlot], str | None, date | None, date | None]:
    """Parse extra/makeup PE workbook: announcement from sheet 1, slots from authoritative sheet 2,
    and optional duty-teacher enrichment from sheet 4 by (date, specialization)."""
    year_fb = fallback_year or date.today().year

    # 1. Extract first-sheet text announcement regardless of tab name ('Лист1' / 'Прием ...')
    announcement: str | None = None
    if wb.worksheets:
        first_ws = wb.worksheets[0]
        f_vals, _ = _sheet_cell_map(first_ws)
        f_blob = " ".join(f_vals.values()).lower()
        if (
            len(f_vals) <= 10
            and "специализац" not in f_blob
            and "врач" not in first_ws.title.lower()
        ):
            lines = [_norm_ws(v) for (_r, _c), v in sorted(f_vals.items()) if v.strip()]
            if lines:
                announcement = "\n".join(lines)

    # 2. Identify authoritative schedule sheet vs duty-teacher enrichment sheet
    main_ws = None
    duty_ws = None
    for ws in wb.worksheets:
        low_title = ws.title.strip().lower()
        if "врач" in low_title:
            continue
        top = " ".join(
            str(ws.cell(r, c).value or "")
            for r in range(1, min(5, (ws.max_row or 0) + 1))
            for c in range(1, min(14, (ws.max_column or 0) + 1))
        ).lower()
        if not ("дата" in top and "время" in top and "специализац" in top):
            continue
        if "дежурн" in low_title or "преподаватель" in top:
            duty_ws = ws
        elif main_ws is None:
            main_ws = ws

    if main_ws is None:
        main_ws = duty_ws
        duty_ws = None
    if main_ws is None:
        return [], announcement, None, None

    # 3. Build optional duty-teacher map from sheet 4 keyed by (date, start_time, dept_bucket)
    #    and fallback (date, dept_bucket) — NEVER leaking stale weeks from sheet 4!
    duty_by_date_time_bucket: dict[tuple[date, str, str], str] = {}
    duty_by_date_bucket: dict[tuple[date, str], str] = {}
    if duty_ws is not None:
        duty_rows, _ = _extract_extra_blocks(duty_ws, fallback_year=year_fb)
        for d, t_raw, spec_txt, teacher_raw in duty_rows:
            t_hhmm = _resolve_extra_start_time(t_raw, spec_txt) or ""
            # Strip trailing inline time like "Крупицкая О.Н.12.30."
            clean_teacher = _SINGLE_TIME_RE.sub("", teacher_raw).strip(" .,;")
            if not clean_teacher:
                continue
            bucket = _extra_dept_bucket(spec_txt)
            duty_by_date_time_bucket[(d, t_hhmm, bucket)] = clean_teacher
            duty_by_date_bucket.setdefault((d, bucket), clean_teacher)
            if bucket.startswith("смг:"):
                duty_by_date_bucket.setdefault((d, "смг"), clean_teacher)

    # 4. Parse authoritative main sheet
    main_rows, _ = _extract_extra_blocks(main_ws, fallback_year=year_fb)
    slots: list[PEExtraSlot] = []
    for d, t_raw, spec_txt, loc_txt in main_rows:
        start_hhmm = _resolve_extra_start_time(t_raw, spec_txt)
        if not start_hhmm:
            continue
        bucket = _extra_dept_bucket(spec_txt)
        teacher = (
            duty_by_date_time_bucket.get((d, start_hhmm, bucket))
            or duty_by_date_bucket.get((d, bucket))
            or (duty_by_date_bucket.get((d, "смг")) if bucket.startswith("смг") else "")
            or ""
        )
        slots.append(
            PEExtraSlot(
                date=d,
                start_time=start_hhmm,
                specialization=spec_txt,
                location=loc_txt,
                teacher=teacher,
                gender=_extract_gender(spec_txt),
            )
        )

    date_from = min((s.date for s in slots), default=None)
    date_to = max((s.date for s in slots), default=None)
    slots.sort(key=lambda s: (s.date, s.start_time, s.specialization))
    return slots, announcement, date_from, date_to


def _compact_workbook_dump(wb: openpyxl.Workbook, *, max_chars: int = 12_000) -> str:
    parts: list[str] = []
    total = 0
    for ws in wb.worksheets:
        lines = [f"=== SHEET: {ws.title} ==="]
        for r in range(1, min(60, (ws.max_row or 0) + 1)):
            vals = [
                f"C{c}={_norm_ws(str(ws.cell(r, c).value))}"
                for c in range(1, min(14, (ws.max_column or 0) + 1))
                if ws.cell(r, c).value is not None and str(ws.cell(r, c).value).strip()
            ]
            if vals:
                lines.append(f"R{r}: " + " | ".join(vals))
        block = "\n".join(lines)
        if total + len(block) > max_chars:
            break
        parts.append(block)
        total += len(block)
    return "\n\n".join(parts)


def parse_pe_xlsx_bytes(
    data: bytes,
    *,
    kind: Literal["auto", "regular", "extra"] = "auto",
    llm_adapter: BaseLLMAdapter | None = None,
    fallback_year: int | None = None,
) -> tuple[
    Literal["regular", "extra"],
    list[PERegularSlot],
    list[PEExtraSlot],
    str | None,
    date | None,
    date | None,
    bool,
]:
    """Parse raw .xlsx bytes into regular or extra slots with optional LLM fallback.

    Returns (kind, regular_slots, extra_slots, announcement, extra_from, extra_to, used_llm).
    """
    wb = openpyxl.load_workbook(BytesIO(data), data_only=True)
    detected: Literal["regular", "extra"] = (
        detect_pe_workbook_kind(wb) if kind == "auto" else kind
    )
    non_empty = any(
        (ws.max_row or 0) > 2 and (ws.max_column or 0) > 1 for ws in wb.worksheets
    )

    try:
        if detected == "regular":
            reg_slots = parse_regular_workbook(wb)
            if reg_slots or not non_empty:
                return "regular", reg_slots, [], None, None, None, False
        else:
            ext_slots, ann, d_from, d_to = parse_extra_workbook(wb, fallback_year=fallback_year)
            if ext_slots or not non_empty:
                return "extra", [], ext_slots, ann, d_from, d_to, False
    except Exception as exc:
        logger.warning("Python PE .xlsx parser failed (%s); checking LLM fallback.", exc)
        if llm_adapter is None:
            raise PEError(f"PE .xlsx parsing failed: {exc}") from exc

    # Sanity-check triggered (0 slots on non-empty workbook) -> optional LLM fallback
    if llm_adapter is None:
        return detected, [], [], None, None, None, False

    dump = _compact_workbook_dump(wb)
    try:
        if detected == "regular":
            prompt = (
                "Извлеки расписание физкультуры из таблицы Excel в JSON по схеме "
                '{"slots":[{"weekday":"monday..sunday","start_time":"HH:MM","end_time":"HH:MM",'
                '"department":"...","sport":"","teacher":"...","location":"...",'
                '"course_min":null,"course_max":null,"gender":null}]}.\n\n'
                f"{dump}"
            )
            parsed = llm_adapter.complete_json(prompt, _LLMFallbackRegularPayload)
            return "regular", parsed.slots, [], None, None, None, True

        prompt = (
            "Извлеки допзанятия физкультуры из таблицы Excel в JSON по схеме "
            '{"announcement":null,"slots":[{"date":"YYYY-MM-DD","start_time":"HH:MM",'
            '"specialization":"...","location":"...","teacher":"","gender":null}]}.\n\n'
            f"{dump}"
        )
        parsed_ex = llm_adapter.complete_json(prompt, _LLMFallbackExtraPayload)
        d_from = min((s.date for s in parsed_ex.slots), default=None)
        d_to = max((s.date for s in parsed_ex.slots), default=None)
        return "extra", [], parsed_ex.slots, parsed_ex.announcement, d_from, d_to, True
    except LLMError as exc:
        logger.error("LLM fallback for PE .xlsx failed: %s", redact_text(str(exc)))
        return detected, [], [], None, None, None, False


# ------------------------------------------------------------------------------
# Filtering PEFeed per student PEConfig
# ------------------------------------------------------------------------------

def _fold_ru(text: str) -> str:
    """Normalize whitespace, lowercase, and fold Russian 'ё' -> 'е'."""
    return _norm_ws(text).lower().replace("ё", "е")


def normalize_pe_department(dept: str) -> str:
    """Normalize PE department query (case, whitespace, ё/е, and colloquial aliases)."""
    folded = _fold_ru(dept)
    if not folded:
        return ""
    return _PE_DEPARTMENT_ALIASES.get(folded, folded)


def _expand_department_patterns(dept_query: str) -> list[str]:
    q_raw = _fold_ru(dept_query)
    if not q_raw:
        return []
    q_norm = normalize_pe_department(dept_query)
    variants = [q_norm]
    if q_raw != q_norm:
        variants.append(q_raw)
    for group in _DEPT_SYNONYM_GROUPS:
        folded_group = tuple(term.replace("ё", "е") for term in group)
        if any(term in q_norm or term in q_raw for term in folded_group):
            variants.extend(folded_group)
    return list(dict.fromkeys(variants))


def matches_pe_department(
    dept_query: str,
    haystack: str,
    *,
    is_extra: bool = False,
) -> bool:
    """Case-insensitive department match with regex + TSU synonym & typo handling."""
    q = dept_query.strip()
    if not q:
        return True
    low_hay = _fold_ru(haystack)
    q_low = normalize_pe_department(q)

    # Prevent plain "фитнес" from accidentally matching "групповые фитнес программы"
    if q_low == "фитнес" and "группов" in low_hay and "офп" not in low_hay:
        return False

    try:
        if re.search(q, haystack, re.IGNORECASE):
            return True
    except re.error:
        if q_low in low_hay:
            return True

    for variant in _expand_department_patterns(q):
        if variant in low_hay:
            return True

    # In extra schedules, ball games are grouped under "игровые виды"
    return bool(
        is_extra and q_low in ("футбол", "волейбол", "баскетбол") and "игровые" in low_hay
    )


def _matches_teacher_list(teacher: str, names: list[str]) -> bool:
    if not names:
        return True
    t_low = teacher.lower()
    return any(n.strip().lower() in t_low for n in names if n.strip())


def _is_preferred_teacher(teacher: str, preferred: list[str]) -> bool:
    if not preferred or not teacher:
        return False
    t_low = teacher.lower()
    return any(p.strip().lower() in t_low for p in preferred if p.strip())


def _is_specific_sport_query(dept_query: str) -> bool:
    variants = _expand_department_patterns(dept_query)
    return any(w in v for v in variants for w in _SPORT_WORDS)


def filter_regular_slots(
    slots: list[PERegularSlot],
    pe_cfg: PEConfig,
) -> list[PERegularSlot]:
    """Filter unfiltered regular PE slots according to student's PEConfig."""
    out: list[PERegularSlot] = []
    specific_sport = _is_specific_sport_query(pe_cfg.department)
    for slot in slots:
        # On multi-sport sheets (e.g. "волейбол, баскетбол", "Ушу Каратэ"), if a cell explicitly
        # specifies a sport and the student queries a specific sport, match strictly on slot.sport.
        if specific_sport and slot.sport:
            if not matches_pe_department(pe_cfg.department, slot.sport, is_extra=False):
                continue
        else:
            haystack = f"{slot.department} {slot.sport} {slot.sheet_name} {slot.raw_text}"
            if not matches_pe_department(pe_cfg.department, haystack, is_extra=False):
                continue
        if pe_cfg.allowed_teachers and not _matches_teacher_list(
            slot.teacher, pe_cfg.allowed_teachers
        ):
            continue
        if (
            pe_cfg.course_filter is not None
            and slot.course_min is not None
            and slot.course_max is not None
            and not (slot.course_min <= pe_cfg.course_filter <= slot.course_max)
        ):
            continue
        if (
            pe_cfg.gender_filter is not None
            and slot.gender is not None
            and slot.gender != pe_cfg.gender_filter
        ):
            continue
        out.append(slot)
    return out


def filter_extra_slots(
    slots: list[PEExtraSlot],
    pe_cfg: PEConfig,
) -> list[PEExtraSlot]:
    """Filter extra/makeup PE slots by department & gender (allowed_teachers never drops extra)."""
    out: list[PEExtraSlot] = []
    for slot in slots:
        if not matches_pe_department(pe_cfg.department, slot.specialization, is_extra=True):
            continue
        if (
            pe_cfg.gender_filter is not None
            and slot.gender is not None
            and slot.gender != pe_cfg.gender_filter
        ):
            continue
        out.append(slot)
    return out


def _teacher_mentioned_in_text(teacher_query: str, text_low: str) -> bool:
    """Match Russian teacher surname across grammatical cases (e.g. Соловьева -> Соловьевой)."""
    stripped = teacher_query.strip()
    surname = stripped.split()[0].lower().rstrip(".,;") if stripped else ""
    if not surname:
        return False
    if len(surname) <= 3:
        return bool(re.search(rf"(?<![а-яёa-z]){re.escape(surname)}(?![а-яёa-z])", text_low))
    if surname in text_low:
        return True
    # Strip feminine/adjectival case suffix to match declined Russian forms ("у Соловьевой")
    if len(surname) >= 6 and surname.endswith(("ая", "яя", "ой", "ей")):
        stem = surname[:-2]
    elif len(surname) >= 5 and surname.endswith(("а", "я", "у", "ю", "е")):
        stem = surname[:-1]
    else:
        stem = surname
    return stem in text_low


def filter_relevant_text_posts(
    posts: list[VKTextPost],
    pe_cfg: PEConfig,
) -> list[VKTextPost]:
    """Select Branch C text/photo VK posts mentioning student's dept or teachers (0 tokens)."""
    teacher_terms = [
        t.strip()
        for t in (*pe_cfg.allowed_teachers, *pe_cfg.preferred_teachers)
        if t.strip()
    ]
    matched: list[VKTextPost] = []
    for post in posts:
        low = post.text.lower()
        if any(noise in low for noise in _NOISE_POST_KEYWORDS):
            continue
        dept_hit = bool(pe_cfg.department.strip()) and matches_pe_department(
            pe_cfg.department, post.text, is_extra=True
        )
        teacher_hit = any(_teacher_mentioned_in_text(term, low) for term in teacher_terms)
        if dept_hit or teacher_hit:
            matched.append(post)
    return matched


# ------------------------------------------------------------------------------
# VK API Client (POST-only access_token) & Feed Client
# ------------------------------------------------------------------------------

class VKWallClient:
    """Minimal POST-only VK API wall.get client with strict secret redaction."""

    def __init__(
        self,
        *,
        access_token: str,
        timeout_seconds: float = 20.0,
        client: httpx.Client | None = None,
    ) -> None:
        if not access_token or not access_token.strip():
            raise PEError("VK_ACCESS_TOKEN is missing.")
        self._token = access_token.strip()
        register_secrets([self._token])
        self._timeout = timeout_seconds
        self._external_client = client

    def get_wall_posts(self, domain: str, *, count: int = 30) -> list[dict[str, Any]]:
        owns = self._external_client is None
        req_timeout = httpx.Timeout(self._timeout, connect=min(10.0, self._timeout))
        client = self._external_client or httpx.Client(
            follow_redirects=True, timeout=req_timeout
        )
        try:
            resp = client.post(
                VK_WALL_GET_URL,
                data={
                    "access_token": self._token,
                    "domain": domain,
                    "count": str(count),
                    "v": VK_API_VERSION,
                },
                timeout=req_timeout,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            raise PEError(f"VK wall.get failed: {redact_text(str(exc))}") from exc
        finally:
            if owns:
                client.close()

        if isinstance(payload, dict) and "error" in payload:
            err = redact_text(str(payload["error"]))
            raise PEError(f"VK API error: {err}")
        items = (payload.get("response") or {}).get("items") if isinstance(payload, dict) else []
        return items if isinstance(items, list) else []

    def download_attachment(self, url: str) -> bytes:
        owns = self._external_client is None
        dl_timeout = httpx.Timeout(30.0, connect=10.0)
        client = self._external_client or httpx.Client(
            follow_redirects=True, timeout=dl_timeout
        )
        try:
            resp = client.get(url, timeout=dl_timeout, follow_redirects=True)
            resp.raise_for_status()
            return resp.content
        except Exception as exc:
            raise PEError(f"Failed downloading VK attachment: {redact_text(str(exc))}") from exc
        finally:
            if owns:
                client.close()


def _classify_vk_post(
    post: dict[str, Any],
    domain: str,
) -> tuple[Literal["regular", "extra", "text", "ignore"], dict[str, Any] | None, VKTextPost | None]:
    """Classify a VK wall post into Branch A (regular xlsx), B (extra xlsx), C (text), or ignore."""
    post_id = int(post.get("id") or 0)
    owner_id = int(post.get("owner_id") or 0)
    date_ts = int(post.get("date") or 0)
    text = str(post.get("text") or "").strip()
    low_text = text.lower()
    attachments = post.get("attachments") or []

    xlsx_docs: list[dict[str, Any]] = []
    has_photo = False
    for att in attachments:
        if not isinstance(att, dict):
            continue
        atype = att.get("type")
        if atype == "photo":
            has_photo = True
        elif atype == "doc" and isinstance(att.get("doc"), dict):
            doc = att["doc"]
            ext = str(doc.get("ext") or "").lower().lstrip(".")
            title = str(doc.get("title") or "").lower()
            if ext == "xlsx" or title.endswith(".xlsx"):
                xlsx_docs.append(doc)

    if xlsx_docs:
        for doc in xlsx_docs:
            combined = f"{low_text} {str(doc.get('title') or '').lower()}"
            if any(k in combined for k in _EXTRA_KEYWORDS):
                return "extra", doc, None
            if any(k in combined for k in _REGULAR_KEYWORDS) and not any(
                k in combined for k in ("спартакиад", "соревнован", "турнир")
            ):
                return "regular", doc, None
        return "ignore", None, None

    if not text or any(k in low_text for k in _NOISE_POST_KEYWORDS):
        return "ignore", None, None

    wall_ref = f"wall{owner_id}_{post_id}" if owner_id else f"wall_{post_id}"
    url = f"https://vk.com/{domain}?w={wall_ref}"
    return (
        "text",
        None,
        VKTextPost(
            post_id=post_id,
            date_ts=date_ts,
            text=text,
            url=url,
            has_photo=has_photo,
        ),
    )


def build_pe_feed_from_vk(
    *,
    vk_token: str,
    domain: str = "sportclubtsu",
    tz: ZoneInfo | None = None,
    existing_feed: PEFeed | None = None,
    vk_client: VKWallClient | None = None,
    llm_adapter: BaseLLMAdapter | None = None,
    posts_count: int = 35,
) -> tuple[PEFeed, bool, bool, bool]:
    """Build or update an unfiltered PEFeed from VK wall posts.

    Returns (feed, regular_updated, extra_updated, llm_fallback_used).
    """
    active_tz = tz or ZoneInfo("Asia/Tomsk")
    now = datetime.now(active_tz)
    client = vk_client or VKWallClient(access_token=vk_token)
    posts = client.get_wall_posts(domain, count=posts_count)

    regular_doc: dict[str, Any] | None = None
    extra_doc: dict[str, Any] | None = None
    text_posts: list[VKTextPost] = []

    for post in posts:
        branch, doc, text_post = _classify_vk_post(post, domain)
        if branch == "regular" and regular_doc is None and doc is not None:
            regular_doc = doc
        elif branch == "extra" and extra_doc is None and doc is not None:
            extra_doc = doc
        elif branch == "text" and text_post is not None:
            text_posts.append(text_post)

    feed = (
        existing_feed.model_copy(deep=True)
        if existing_feed is not None
        else PEFeed(generated_at_iso=now.isoformat(), vk_group_domain=domain)
    )
    feed.generated_at_iso = now.isoformat()
    feed.vk_group_domain = domain
    feed.text_posts = text_posts[:30]

    regular_updated = False
    extra_updated = False
    llm_used = False

    if regular_doc is not None and regular_doc.get("url"):
        raw_bytes = client.download_attachment(str(regular_doc["url"]))
        sha = hashlib.sha256(raw_bytes).hexdigest()
        if sha != feed.regular_sha256:
            _, reg_slots, _, _, _, _, used = parse_pe_xlsx_bytes(
                raw_bytes, kind="regular", llm_adapter=llm_adapter, fallback_year=now.year
            )
            feed.regular_sha256 = sha
            feed.regular_source_name = str(regular_doc.get("title") or "regular.xlsx")
            feed.regular_slots = reg_slots
            regular_updated = True
            llm_used = llm_used or used

    if extra_doc is not None and extra_doc.get("url"):
        raw_bytes = client.download_attachment(str(extra_doc["url"]))
        sha = hashlib.sha256(raw_bytes).hexdigest()
        if sha != feed.extra_sha256:
            _, _, ext_slots, ann, d_from, d_to, used = parse_pe_xlsx_bytes(
                raw_bytes, kind="extra", llm_adapter=llm_adapter, fallback_year=now.year
            )
            feed.extra_sha256 = sha
            feed.extra_source_name = str(extra_doc.get("title") or "extra.xlsx")
            feed.extra_slots = ext_slots
            feed.extra_announcement = ann
            feed.extra_date_from = d_from
            feed.extra_date_to = d_to
            extra_updated = True
            llm_used = llm_used or used

    return feed, regular_updated, extra_updated, llm_used


def fetch_pe_feed_from_url(
    feed_url: str,
    *,
    timeout_seconds: float = 20.0,
    client: httpx.Client | None = None,
) -> PEFeed:
    """Download a prebuilt unfiltered PEFeed JSON (e.g. from GitHub Actions `pe-feed` branch)."""
    owns = client is None
    req_timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
    hc = client or httpx.Client(follow_redirects=True, timeout=req_timeout)
    try:
        resp = hc.get(feed_url, timeout=req_timeout)
        resp.raise_for_status()
        return PEFeed.model_validate(resp.json())
    except Exception as exc:
        raise PEError(f"Failed fetching PE feed from {feed_url}: {redact_text(str(exc))}") from exc
    finally:
        if owns:
            hc.close()


# ------------------------------------------------------------------------------
# PE Tracker Persistence & Schedule Merger
# ------------------------------------------------------------------------------

def load_pe_tracker(path: Path) -> PETrackerState:
    if not path.is_file():
        return PETrackerState()
    raw = json.loads(path.read_text(encoding="utf-8"))
    return PETrackerState.model_validate(raw)


def save_pe_tracker(path: Path, tracker: PETrackerState) -> Path:
    if len(tracker.seen_vk_post_ids) > 1000:
        tracker.seen_vk_post_ids = tracker.seen_vk_post_ids[-1000:]
    return atomic_write_json(path, tracker.model_dump(mode="json"))


def count_weekly_visits(tracker: PETrackerState, target_date: date) -> int:
    iso_year, iso_week, _ = target_date.isocalendar()
    return sum(
        1 for v in tracker.visits if v.date.isocalendar()[:2] == (iso_year, iso_week)
    )


def count_semester_visits(tracker: PETrackerState) -> int:
    return tracker.initial_semester_offset + len(tracker.visits)


def log_pe_visit(
    tracker_path: Path,
    *,
    visit_date: date,
    note: str = "",
    tz: ZoneInfo | None = None,
) -> tuple[PETrackerState, PEVisitRecord]:
    """Append a PE attendance visit to state/pe_tracker.json atomically."""
    active_tz = tz or ZoneInfo("Asia/Tomsk")
    now_iso = datetime.now(active_tz).isoformat()
    tracker = load_pe_tracker(tracker_path)
    visit_id = f"pe-visit:{visit_date.isoformat()}:{len(tracker.visits) + 1}"
    rec = PEVisitRecord(id=visit_id, date=visit_date, note=note.strip(), logged_at_iso=now_iso)
    tracker.visits.append(rec)
    save_pe_tracker(tracker_path, tracker)
    return tracker, rec


def set_pe_semester_offset(tracker_path: Path, offset: int) -> PETrackerState:
    """Set initial semester PE visit count so past visits need not be logged one by one."""
    if offset < 0:
        raise ValueError("offset must be >= 0")
    tracker = load_pe_tracker(tracker_path)
    tracker.initial_semester_offset = offset
    save_pe_tracker(tracker_path, tracker)
    return tracker


def import_pe_xlsx_into_tracker(
    xlsx_path: Path,
    *,
    tracker_path: Path,
    pe_cfg: PEConfig,
    tz: ZoneInfo,
    kind: Literal["auto", "regular", "extra"] = "auto",
    llm_adapter: BaseLLMAdapter | None = None,
) -> PESyncReport:
    """Parse a local .xlsx file directly into state/pe_tracker.json (offline-friendly)."""
    raw_bytes = xlsx_path.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    now = datetime.now(tz)
    detected, reg_slots, ext_slots, ann, d_from, d_to, used_llm = parse_pe_xlsx_bytes(
        raw_bytes, kind=kind, llm_adapter=llm_adapter, fallback_year=now.year
    )

    tracker = load_pe_tracker(tracker_path)
    feed = tracker.feed or PEFeed(
        generated_at_iso=now.isoformat(),
        vk_group_domain=pe_cfg.vk_group_domain,
    )
    feed.generated_at_iso = now.isoformat()

    reg_upd = False
    ext_upd = False
    if detected == "regular":
        feed.regular_sha256 = sha
        feed.regular_source_name = xlsx_path.name
        feed.regular_slots = reg_slots
        reg_upd = True
    else:
        feed.extra_sha256 = sha
        feed.extra_source_name = xlsx_path.name
        feed.extra_slots = ext_slots
        feed.extra_announcement = ann
        feed.extra_date_from = d_from
        feed.extra_date_to = d_to
        ext_upd = True

    tracker.feed = feed
    tracker.last_sync_iso = now.isoformat()
    save_pe_tracker(tracker_path, tracker)

    warnings: list[str] = []
    if used_llm:
        warnings.append(
            f"⚠️ PE-парсер использовал LLM-fallback для файла {xlsx_path.name} — проверь слоты."
        )

    return PESyncReport(
        source_used="local_import",
        regular_updated=reg_upd,
        extra_updated=ext_upd,
        regular_slots_total=len(feed.regular_slots),
        extra_slots_total=len(feed.extra_slots),
        matching_regular_slots=len(filter_regular_slots(feed.regular_slots, pe_cfg)),
        matching_extra_slots=len(filter_extra_slots(feed.extra_slots, pe_cfg)),
        warnings=warnings,
        llm_fallback_used=used_llm,
    )


def sync_pe_from_source(
    *,
    pe_cfg: PEConfig,
    tracker_path: Path,
    tz: ZoneInfo,
    vk_token: str | None = None,
    dry_run: bool = False,
    vk_client: VKWallClient | None = None,
    http_client: httpx.Client | None = None,
    llm_adapter: BaseLLMAdapter | None = None,
) -> PESyncReport:
    """Sync PE schedule via configured source_mode ('auto' | 'vk' | 'feed')."""
    tracker = load_pe_tracker(tracker_path)
    prev_feed = tracker.feed
    now = datetime.now(tz)

    mode = pe_cfg.source_mode
    use_vk = (mode == "vk") or (mode == "auto" and bool(vk_token or vk_client))

    warnings: list[str] = []
    llm_used = False

    if use_vk:
        if not vk_token and vk_client is None:
            raise PEError("pe.source_mode='vk' requires VK_ACCESS_TOKEN in .env.")
        new_feed, reg_upd, ext_upd, llm_used = build_pe_feed_from_vk(
            vk_token=vk_token or "",
            domain=pe_cfg.vk_group_domain,
            tz=tz,
            existing_feed=prev_feed,
            vk_client=vk_client,
            llm_adapter=llm_adapter,
        )
        source_used: Literal["vk", "feed"] = "vk"
    else:
        if not pe_cfg.feed_url:
            raise PEError(
                "Neither VK_ACCESS_TOKEN nor pe.feed_url is configured for PE sync."
            )
        new_feed = fetch_pe_feed_from_url(pe_cfg.feed_url, client=http_client)
        reg_upd = bool(new_feed.regular_sha256) and (
            prev_feed is None or new_feed.regular_sha256 != prev_feed.regular_sha256
        )
        ext_upd = bool(new_feed.extra_sha256) and (
            prev_feed is None or new_feed.extra_sha256 != prev_feed.extra_sha256
        )
        source_used = "feed"

    if llm_used:
        warnings.append(
            "⚠️ Для разбора таблицы физкультуры сработал LLM-fallback — проверь расписание."
        )

    seen_ids = set(tracker.seen_vk_post_ids)
    unseen_posts = [p for p in new_feed.text_posts if p.post_id not in seen_ids]
    relevant_posts = filter_relevant_text_posts(unseen_posts, pe_cfg)

    if not dry_run:
        tracker.feed = new_feed
        tracker.last_sync_iso = now.isoformat()
        for p in new_feed.text_posts:
            if p.post_id not in seen_ids:
                tracker.seen_vk_post_ids.append(p.post_id)
                seen_ids.add(p.post_id)
        save_pe_tracker(tracker_path, tracker)

    return PESyncReport(
        source_used=source_used,
        regular_updated=reg_upd,
        extra_updated=ext_upd,
        regular_slots_total=len(new_feed.regular_slots),
        extra_slots_total=len(new_feed.extra_slots),
        matching_regular_slots=len(filter_regular_slots(new_feed.regular_slots, pe_cfg)),
        matching_extra_slots=len(filter_extra_slots(new_feed.extra_slots, pe_cfg)),
        relevant_text_posts=relevant_posts,
        warnings=warnings,
        llm_fallback_used=llm_used,
    )


def _hhmm_to_time(hhmm: str) -> time:
    h, m = (int(x) for x in hhmm.split(":"))
    return time(h, m)


def _overlaps_busy(
    start_dt: datetime,
    end_dt: datetime,
    busy_intervals: list[tuple[datetime, datetime]],
    buffer_minutes: int,
) -> bool:
    buf = timedelta(minutes=buffer_minutes)
    for b_start, b_end in busy_intervals:
        if start_dt < (b_end + buf) and end_dt > (b_start - buf):
            return True
    return False


def build_pe_schedule_events(
    *,
    feed: PEFeed,
    pe_cfg: PEConfig,
    tracker: PETrackerState,
    date_from: date,
    date_to: date,
    tz: ZoneInfo,
    busy_intervals: list[tuple[datetime, datetime]] | None = None,
) -> list[AgentScheduleEvent]:
    """Generate conflict-free PE windows in [date_from, date_to] (quota & extra priority)."""
    if not pe_cfg.enabled:
        return []

    reg_filtered = filter_regular_slots(feed.regular_slots, pe_cfg)
    ext_filtered = filter_extra_slots(feed.extra_slots, pe_cfg)
    ext_by_date: dict[date, list[PEExtraSlot]] = {}
    for ex in ext_filtered:
        ext_by_date.setdefault(ex.date, []).append(ex)

    reg_by_weekday: dict[Weekday, list[PERegularSlot]] = {}
    for rg in reg_filtered:
        reg_by_weekday.setdefault(rg.weekday, []).append(rg)

    has_extra_range = (
        bool(feed.extra_slots)
        and feed.extra_date_from is not None
        and feed.extra_date_to is not None
    )
    busy = busy_intervals or []
    semester_done = count_semester_visits(tracker)
    events: list[AgentScheduleEvent] = []

    cursor = date_from
    while cursor <= date_to:
        weekly_done = count_weekly_visits(tracker, cursor)
        if weekly_done >= pe_cfg.weekly_quota:
            cursor += timedelta(days=1)
            continue

        in_extra_window = (
            has_extra_range
            and feed.extra_date_from is not None
            and feed.extra_date_to is not None
            and feed.extra_date_from <= cursor <= feed.extra_date_to
        )

        if in_extra_window:
            for ex in ext_by_date.get(cursor, []):
                st_dt = datetime.combine(cursor, _hhmm_to_time(ex.start_time), tzinfo=tz)
                en_dt = (
                    datetime.combine(cursor, _hhmm_to_time(ex.end_time), tzinfo=tz)
                    if ex.end_time
                    else st_dt + timedelta(minutes=pe_cfg.default_extra_duration_minutes)
                )
                if _overlaps_busy(st_dt, en_dt, busy, pe_cfg.travel_buffer_minutes):
                    continue
                is_pref = _is_preferred_teacher(ex.teacher, pe_cfg.preferred_teachers)
                dept_label = pe_cfg.department or ex.specialization[:40]
                fp = hashlib.sha1(
                    f"extra|{cursor.isoformat()}|{ex.start_time}|{ex.specialization}|{ex.location}".encode()
                ).hexdigest()[:10]
                note_parts = ["Допзанятие / отработка"]
                if is_pref:
                    note_parts.insert(0, "⭐ Любимый преподаватель")
                events.append(
                    AgentScheduleEvent(
                        id=f"vk_pe:extra:{cursor.isoformat()}:{ex.start_time}:{fp}",
                        start_iso=st_dt.isoformat(),
                        end_iso=en_dt.isoformat(),
                        subject=f"Физкультура ({dept_label})",
                        type="practice",
                        room=ex.location,
                        teacher=ex.teacher,
                        status="optional",
                        blocks_time=False,
                        source="vk_pe_xlsx",
                        override_note=" · ".join(note_parts),
                        pe_meta=PEMeta(
                            is_preferred_teacher=is_pref,
                            mode="extra",
                            department=dept_label,
                            weekly_done=weekly_done,
                            weekly_quota=pe_cfg.weekly_quota,
                            semester_done=semester_done,
                            semester_target=pe_cfg.semester_target,
                        ),
                    )
                )
        else:
            wd = WEEKDAY_NAMES[cursor.weekday()]
            day_slots = reg_by_weekday.get(wd, [])
            # Sort preferred teachers first within the same time slot
            day_slots_sorted = sorted(
                day_slots,
                key=lambda s: (
                    s.start_time,
                    0 if _is_preferred_teacher(s.teacher, pe_cfg.preferred_teachers) else 1,
                    s.teacher,
                ),
            )
            for rg in day_slots_sorted:
                st_dt = datetime.combine(cursor, _hhmm_to_time(rg.start_time), tzinfo=tz)
                en_dt = datetime.combine(cursor, _hhmm_to_time(rg.end_time), tzinfo=tz)
                if en_dt <= st_dt:
                    continue
                if _overlaps_busy(st_dt, en_dt, busy, pe_cfg.travel_buffer_minutes):
                    continue
                is_pref = _is_preferred_teacher(rg.teacher, pe_cfg.preferred_teachers)
                dept_label = pe_cfg.department or rg.department
                if rg.sport and rg.sport.lower() not in dept_label.lower():
                    subj = f"Физкультура ({dept_label} — {rg.sport})"
                else:
                    subj = f"Физкультура ({dept_label})"
                fp = hashlib.sha1(
                    f"reg|{cursor.isoformat()}|{rg.start_time}|{rg.department}|{rg.teacher}|{rg.location}".encode()
                ).hexdigest()[:10]
                events.append(
                    AgentScheduleEvent(
                        id=f"vk_pe:reg:{cursor.isoformat()}:{rg.start_time}:{fp}",
                        start_iso=st_dt.isoformat(),
                        end_iso=en_dt.isoformat(),
                        subject=subj,
                        type="practice",
                        room=rg.location,
                        teacher=rg.teacher,
                        status="optional",
                        blocks_time=False,
                        source="vk_pe_xlsx",
                        override_note="⭐ Любимый преподаватель" if is_pref else None,
                        pe_meta=PEMeta(
                            is_preferred_teacher=is_pref,
                            mode="regular",
                            department=dept_label,
                            weekly_done=weekly_done,
                            weekly_quota=pe_cfg.weekly_quota,
                            semester_done=semester_done,
                            semester_target=pe_cfg.semester_target,
                        ),
                    )
                )

        cursor += timedelta(days=1)

    events.sort(
        key=lambda ev: (
            ev.start_iso,
            0 if (ev.pe_meta and ev.pe_meta.is_preferred_teacher) else 1,
            ev.subject,
            ev.id,
        )
    )
    return events


def merge_pe_windows_into_schedule(
    schedule: AgentSchedule,
    *,
    pe_cfg: PEConfig,
    tracker_path: Path,
    tz: ZoneInfo,
    date_from: date,
    date_to: date,
) -> AgentSchedule:
    """Merge conflict-free PE windows into an AgentSchedule (non-blocking optional slots)."""
    if not pe_cfg.enabled:
        return schedule
    tracker = load_pe_tracker(tracker_path)
    if tracker.feed is None:
        return schedule

    busy_intervals = [
        (datetime.fromisoformat(ev.start_iso), datetime.fromisoformat(ev.end_iso))
        for ev in schedule.events
        if ev.blocks_time and ev.source != "vk_pe_xlsx"
    ]
    pe_events = build_pe_schedule_events(
        feed=tracker.feed,
        pe_cfg=pe_cfg,
        tracker=tracker,
        date_from=date_from,
        date_to=date_to,
        tz=tz,
        busy_intervals=busy_intervals,
    )
    if not pe_events:
        return schedule

    merged = [*schedule.events, *pe_events]
    merged.sort(key=lambda item: (item.start_iso, item.end_iso, item.subject, item.id))
    return schedule.model_copy(update={"events": merged})
