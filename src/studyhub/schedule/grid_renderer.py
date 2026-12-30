"""Weekly schedule grid renderers: Markdown (schedule_grid.md) & dark PNG (schedule_grid.png)."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from PIL import Image, ImageDraw, ImageFont

from studyhub.schedule.gaps import (
    TSU_BELL_SLOTS,
    DaySlotRow,
    build_day_timeline,
    format_pe_short_hint,
)
from studyhub.schedule.models import AgentSchedule, AgentScheduleEvent

_RU_WEEKDAYS: tuple[str, ...] = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")

_RAW_TYPE_SHORT: dict[str, str] = {
    "LECTURE": "Лекция",
    "PRACTICE": "Практика",
    "SEMINAR": "Семинар",
    "LABORATORY": "Лаб.",
    "CREDIT": "Зачёт",
    "DIFFERENTIAL_CREDIT": "Диф. зачёт",
    "EXAM": "Экзамен",
    "CONSULTATION": "Консульт.",
    "CONTROL_WORK": "Контрольная",
}

_EVENT_TYPE_SHORT: dict[str, str] = {
    "lecture": "Лекция",
    "practice": "Практика",
    "lab": "Лаб.",
    "other": "Занятие",
}

_HIGH_STAKES_RAW = frozenset({"EXAM", "CREDIT", "DIFFERENTIAL_CREDIT", "CONTROL_WORK"})

# High-contrast dark palette tuned for mobile Telegram readability
_BG_CANVAS = "#0B1220"
_BG_HEADER = "#131F33"
_BG_HEADER_TODAY = "#1D4ED8"
_BG_TIME_COL = "#111A2C"
_BG_CELL_EMPTY = "#0E1626"
_BG_CARD_DEFAULT = "#182438"
_BG_CARD_MANDATORY = "#361823"
_BG_CARD_OPTIONAL = "#2C2414"
_BG_CARD_SKIP = "#121A2A"
_BG_CARD_GAP = "#131D2E"
_BG_CARD_PE = "#0E2922"

_ACCENT_LECTURE = "#38BDF8"
_ACCENT_PRACTICE = "#818CF8"
_ACCENT_LAB = "#C084FC"
_ACCENT_OTHER = "#94A3B8"
_ACCENT_MANDATORY = "#F43F5E"
_ACCENT_OPTIONAL = "#F59E0B"
_ACCENT_SKIP = "#475569"
_ACCENT_PE = "#10B981"
_ACCENT_STAR = "#FBBF24"

_TEXT_PRIMARY = "#F8FAFC"
_TEXT_SECONDARY = "#CBD5E1"
_TEXT_MUTED = "#64748B"
_TEXT_GAP = "#94A3B8"
_TEXT_PE = "#6EE7B7"
_TEXT_MANDATORY = "#FDA4AF"
_BORDER_GRID = "#243247"
_BORDER_GAP = "#3B4C66"


def _type_label(ev: AgentScheduleEvent, raw_types: dict[str, str]) -> str:
    raw = raw_types.get(ev.id)
    if raw and raw in _RAW_TYPE_SHORT:
        return _RAW_TYPE_SHORT[raw]
    return _EVENT_TYPE_SHORT.get(ev.type, ev.type)


def _short_teacher(teacher: str) -> str:
    parts = teacher.strip().split()
    if len(parts) >= 3:
        return f"{parts[0]} {parts[1][0]}.{parts[2][0]}."
    if len(parts) == 2:
        return f"{parts[0]} {parts[1]}"
    return teacher.strip()


def _collect_week_days(
    schedule: AgentSchedule,
    week_start: date,
) -> tuple[list[date], dict[date, dict[int, DaySlotRow]], int]:
    """Return (days_list, slot_rows_by_day_and_pair, total_class_events_in_week)."""
    events_by_day: dict[date, list[AgentScheduleEvent]] = {}
    for ev in schedule.events:
        d = datetime.fromisoformat(ev.start_iso).date()
        events_by_day.setdefault(d, []).append(ev)

    sunday = week_start + timedelta(days=6)
    has_sunday_events = bool(events_by_day.get(sunday))
    day_count = 7 if has_sunday_events else 6
    days = [week_start + timedelta(days=i) for i in range(day_count)]

    grid_rows: dict[date, dict[int, DaySlotRow]] = {}
    total_classes = 0
    for d in days:
        day_evs = events_by_day.get(d, [])
        total_classes += sum(1 for e in day_evs if e.source != "vk_pe_xlsx")
        timeline = build_day_timeline(day_evs, include_standalone_pe=True)
        by_num: dict[int, DaySlotRow] = {}
        for row in timeline:
            if row.lesson_number is not None:
                by_num[row.lesson_number] = row
        grid_rows[d] = by_num
    return days, grid_rows, total_classes


def _escape_md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _format_md_cell(row: DaySlotRow | None, raw_types: dict[str, str]) -> str:
    if row is None:
        return "—"
    if row.kind == "gap":
        if row.pe_options:
            hint = format_pe_short_hint(row.pe_options, max_items=1)
            return _escape_md_cell(f"⬜ Окно<br>🏃 можно на {hint}")
        return "⬜ Окно"

    if row.kind == "pe_only":
        hint = format_pe_short_hint(row.pe_options, max_items=2)
        return _escape_md_cell(f"🏃 {hint}")

    parts: list[str] = []
    for ev in row.events:
        t_lbl = _type_label(ev, raw_types)
        subj = _escape_md_cell(ev.subject)
        if ev.subgroup:
            subj = f"{subj} ({ev.subgroup})"
        if ev.status == "skip":
            title = f"~~{subj}~~ ⏭️"
        elif ev.status == "mandatory" or raw_types.get(ev.id) in _HIGH_STAKES_RAW:
            title = f"🔴 **{subj}**"
        elif ev.status == "optional":
            title = f"🟡 **{subj}**"
        else:
            title = f"**{subj}**"
        meta_bits = [t_lbl]
        if ev.room:
            meta_bits.append(ev.room)
        if ev.teacher:
            meta_bits.append(_short_teacher(ev.teacher))
        meta = _escape_md_cell(" · ".join(meta_bits))
        parts.append(f"{title}<br>_{meta}_")
    return "<br>—<br>".join(parts)


def render_schedule_grid_markdown(
    schedule: AgentSchedule,
    *,
    week_start: date,
    raw_types_by_id: dict[str, str] | None = None,
    pe_summary: str | None = None,
) -> str:
    """Render Mon–Sat (or Mon–Sun) weekly schedule as a Markdown table with explicit gaps."""
    raw_map = raw_types_by_id or {}
    days, grid_rows, total_classes = _collect_week_days(schedule, week_start)
    week_end = days[-1]

    lines: list[str] = [
        f"# Сетка расписания ({week_start.strftime('%d.%m.%Y')} – {week_end.strftime('%d.%m.%Y')})",
        "",
        f"- Обновлено: `{schedule.generated_at_iso}` | Часовой пояс: `{schedule.timezone}`",
    ]
    if pe_summary:
        lines.append(f"- {pe_summary}")
    lines.append("")

    if schedule.is_stale and schedule.stale_warning:
        lines.extend([f"> **{schedule.stale_warning}**", ""])

    has_any_cell = any(bool(day_map) for day_map in grid_rows.values())
    if total_classes == 0 and not has_any_cell:
        lines.extend(["> На этой неделе пар нет.", ""])
        return "\n".join(lines)

    header_cols = ["Пара"] + [f"{_RU_WEEKDAYS[d.weekday()]} {d.strftime('%d.%m')}" for d in days]
    lines.append("| " + " | ".join(header_cols) + " |")
    lines.append("| " + " | ".join(["---"] * len(header_cols)) + " |")

    for slot in TSU_BELL_SLOTS:
        slot_label = f"**{slot.number}**<br>{slot.start_hhmm}–{slot.end_hhmm}"
        row_cells = [slot_label]
        for d in days:
            row_cells.append(_format_md_cell(grid_rows[d].get(slot.number), raw_map))
        lines.append("| " + " | ".join(row_cells) + " |")

    lines.append("")
    return "\n".join(lines)


# ------------------------------------------------------------------------------
# Dark-theme mobile-friendly PNG renderer (Pillow + cross-platform Cyrillic TTF)
# ------------------------------------------------------------------------------

_FONT_PATH_CACHE: dict[tuple[str, bool], Path | None] = {}
_FC_MATCH_CACHE: dict[str, Path | None] = {}

_LINUX_FONT_DIRS: tuple[Path, ...] = (
    Path("/usr/share/fonts/truetype/dejavu"),
    Path("/usr/share/fonts/TTF"),
    Path("/usr/share/fonts/dejavu-sans-fonts"),
    Path("/usr/share/fonts/dejavu"),
    Path("/usr/share/fonts/truetype/liberation"),
    Path("/usr/share/fonts/liberation"),
    Path("/usr/share/fonts/liberation-sans"),
    Path("/usr/share/fonts/truetype/noto"),
    Path("/usr/share/fonts/noto"),
)

_LINUX_REGULAR_FONTS: tuple[str, ...] = (
    "DejaVuSans.ttf",
    "LiberationSans-Regular.ttf",
    "NotoSans-Regular.ttf",
)
_LINUX_BOLD_FONTS: tuple[str, ...] = (
    "DejaVuSans-Bold.ttf",
    "LiberationSans-Bold.ttf",
    "NotoSans-Bold.ttf",
)

_MACOS_REGULAR_FONTS: tuple[Path, ...] = (
    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
    Path("/Library/Fonts/Arial.ttf"),
    Path("/System/Library/Fonts/Supplemental/Tahoma.ttf"),
    Path("/System/Library/Fonts/Helvetica.ttc"),
    Path("/System/Library/Fonts/SFNS.ttf"),
    Path("/System/Library/Fonts/Supplemental/Verdana.ttf"),
)
_MACOS_BOLD_FONTS: tuple[Path, ...] = (
    Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    Path("/Library/Fonts/Arial Bold.ttf"),
    Path("/System/Library/Fonts/Supplemental/Tahoma Bold.ttf"),
    Path("/System/Library/Fonts/Helvetica.ttc"),
    Path("/System/Library/Fonts/SFNS.ttf"),
    Path("/System/Library/Fonts/Supplemental/Verdana Bold.ttf"),
)


def _clear_font_caches() -> None:
    """Clear in-memory font resolution caches (primarily for deterministic tests)."""
    _FONT_PATH_CACHE.clear()
    _FC_MATCH_CACHE.clear()


def _query_fc_match(pattern: str, *, timeout: float = 2.0) -> Path | None:
    """Resolve a font file path via `fc-match` (cached in memory, short timeout)."""
    if pattern in _FC_MATCH_CACHE:
        return _FC_MATCH_CACHE[pattern]

    fc_match = shutil.which("fc-match")
    if not fc_match:
        _FC_MATCH_CACHE[pattern] = None
        return None

    try:
        proc = subprocess.run(
            [fc_match, "-f", "%{file}", pattern],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
        raw_path = (proc.stdout or "").strip()
        if proc.returncode == 0 and raw_path:
            candidate = Path(raw_path)
            if candidate.is_file():
                _FC_MATCH_CACHE[pattern] = candidate
                return candidate
    except Exception:
        pass

    _FC_MATCH_CACHE[pattern] = None
    return None


def _candidate_font_paths(
    *,
    bold: bool = False,
    platform: str | None = None,
    windir: str | None = None,
) -> list[Path]:
    """Build ordered list of Cyrillic-capable TTF/TTC font paths for the target OS."""
    plat = platform or sys.platform
    if plat == "win32":
        win_fonts = Path(windir or os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        names = (
            ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf")
            if bold
            else ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf")
        )
        return [win_fonts / name for name in names]

    if plat == "darwin":
        return list(_MACOS_BOLD_FONTS if bold else _MACOS_REGULAR_FONTS)

    # Linux (Ubuntu/Debian, Arch, Fedora, openSUSE) and other POSIX systems
    names = _LINUX_BOLD_FONTS if bold else _LINUX_REGULAR_FONTS
    dirs = (*_LINUX_FONT_DIRS, Path.home() / ".local" / "share" / "fonts")
    return [d / name for name in names for d in dirs]


def _resolve_font_path(
    *,
    bold: bool = False,
    platform: str | None = None,
    windir: str | None = None,
    search_paths: Sequence[Path] | None = None,
    fc_match_fn: Callable[[str], Path | None] | None = None,
) -> Path | None:
    """Resolve the first existing Cyrillic TTF/TTC path for the current (or target) OS."""
    use_cache = (
        platform is None and windir is None and search_paths is None and fc_match_fn is None
    )
    plat = platform or sys.platform
    cache_key = (plat, bold)
    if use_cache and cache_key in _FONT_PATH_CACHE:
        return _FONT_PATH_CACHE[cache_key]

    candidates = (
        list(search_paths)
        if search_paths is not None
        else _candidate_font_paths(bold=bold, platform=plat, windir=windir)
    )
    resolved: Path | None = None
    for candidate in candidates:
        if candidate.is_file():
            resolved = candidate
            break

    if resolved is None and plat != "win32":
        runner = fc_match_fn if fc_match_fn is not None else _query_fc_match
        patterns = (
            ("DejaVu Sans:bold", "sans-serif:bold") if bold else ("DejaVu Sans", "sans-serif")
        )
        for pat in patterns:
            matched = runner(pat)
            if matched is not None and matched.is_file():
                resolved = matched
                break

    if use_cache:
        _FONT_PATH_CACHE[cache_key] = resolved
    return resolved


@dataclass
class _FontSet:
    title: ImageFont.FreeTypeFont | ImageFont.ImageFont
    subtitle: ImageFont.FreeTypeFont | ImageFont.ImageFont
    header: ImageFont.FreeTypeFont | ImageFont.ImageFont
    time_num: ImageFont.FreeTypeFont | ImageFont.ImageFont
    time_range: ImageFont.FreeTypeFont | ImageFont.ImageFont
    card_title: ImageFont.FreeTypeFont | ImageFont.ImageFont
    card_meta: ImageFont.FreeTypeFont | ImageFont.ImageFont
    badge: ImageFont.FreeTypeFont | ImageFont.ImageFont


def _open_truetype(
    font_path: Path, size: int, *, bold: bool = False
) -> ImageFont.FreeTypeFont | None:
    from PIL import ImageFont

    if bold and font_path.suffix.lower() == ".ttc":
        # macOS Helvetica.ttc stores Bold at face index 1
        with contextlib.suppress(OSError):
            return ImageFont.truetype(str(font_path), size=size, index=1)
    with contextlib.suppress(OSError):
        return ImageFont.truetype(str(font_path), size=size)
    return None


def _load_font(
    candidates: tuple[str, ...], size: int, *, bold: bool = False
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    from PIL import ImageFont

    resolved = _resolve_font_path(bold=bold)
    if resolved is not None:
        loaded = _open_truetype(resolved, size, bold=bold)
        if loaded is not None:
            return loaded

    # Secondary fallback for explicitly supplied candidate names/paths
    win_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    search_dirs = (win_fonts, *_LINUX_FONT_DIRS)
    for name in candidates:
        direct = Path(name)
        if direct.is_file():
            loaded = _open_truetype(direct, size, bold=bold)
            if loaded is not None:
                return loaded
        for directory in search_dirs:
            candidate = directory / name
            if candidate.is_file():
                loaded = _open_truetype(candidate, size, bold=bold)
                if loaded is not None:
                    return loaded

    return ImageFont.load_default()


def _build_font_set() -> _FontSet:
    reg = ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf")
    bold = ("segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf")
    return _FontSet(
        title=_load_font(bold, 28, bold=True),
        subtitle=_load_font(reg, 17, bold=False),
        header=_load_font(bold, 18, bold=True),
        time_num=_load_font(bold, 17, bold=True),
        time_range=_load_font(reg, 15, bold=False),
        card_title=_load_font(bold, 16, bold=True),
        card_meta=_load_font(reg, 15, bold=False),
        badge=_load_font(bold, 13, bold=True),
    )


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: float,
) -> list[str]:
    """Wrap text cleanly to fit within max_width pixels, breaking overly long words if needed."""
    cleaned = " ".join(text.split())
    if not cleaned:
        return []

    lines: list[str] = []
    current = ""
    # Split on whitespace, keeping hyphenated parts breakable right after '-'
    tokens: list[str] = []
    for word in cleaned.split(" "):
        if "-" in word and draw.textlength(word, font=font) > max_width:
            parts = word.split("-")
            for idx, part in enumerate(parts):
                tokens.append(f"{part}-" if idx < len(parts) - 1 else part)
        else:
            tokens.append(word)

    for word in tokens:
        sep = "" if (current.endswith("-") and not current.endswith(" -")) else " "
        candidate = f"{current}{sep}{word}".strip() if current else word
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
            continue

        if current:
            lines.append(current)
            current = ""

        if draw.textlength(word, font=font) <= max_width:
            current = word
        else:
            # Break single very long token gracefully across lines
            chunk = ""
            for ch in word:
                if chunk and draw.textlength(chunk + ch, font=font) > max_width:
                    lines.append(chunk)
                    chunk = ch
                else:
                    chunk += ch
            current = chunk

    if current:
        lines.append(current)
    return lines


@dataclass
class _CardBlock:
    kind: Literal["class", "gap", "pe"]
    fill: str
    accent: str
    title_color: str
    meta_color: str
    title_lines: list[str]
    meta_lines: list[str]
    badge_text: str | None = None
    badge_color: str | None = None
    strikethrough: bool = False
    pe_sublines: list[str] | None = None
    height: int = 0


def _line_height(font: ImageFont.FreeTypeFont | ImageFont.ImageFont, fallback: int) -> int:
    try:
        bbox = font.getbbox("АбвгдЙЩ123")
        return max(fallback, int(bbox[3] - bbox[1]) + 5)
    except Exception:
        return fallback


def _format_pe_png_lines(
    pe_options: list[AgentScheduleEvent],
    draw: ImageDraw.ImageDraw,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_w: float,
    *,
    max_items: int = 2,
) -> list[str]:
    ordered = sorted(
        pe_options,
        key=lambda ev: (
            0 if (ev.pe_meta and ev.pe_meta.is_preferred_teacher) else 1,
            ev.start_iso,
            ev.teacher,
        ),
    )
    lines: list[str] = []
    for ev in ordered[:max_items]:
        pref_mark = "[ТОП] " if (ev.pe_meta and ev.pe_meta.is_preferred_teacher) else ""
        st = datetime.fromisoformat(ev.start_iso).strftime("%H:%M")
        bits = [st]
        if ev.room:
            bits.append(ev.room)
        if ev.teacher:
            bits.append(_short_teacher(ev.teacher))
        raw_line = f"{pref_mark}{' · '.join(bits)}"
        lines.extend(_wrap_text(draw, raw_line, font, max_w))
    if len(ordered) > max_items:
        lines.append(f"+{len(ordered) - max_items} ещё")
    return lines


def _layout_cell_blocks(
    row: DaySlotRow | None,
    *,
    raw_types: dict[str, str],
    draw: ImageDraw.ImageDraw,
    fonts: _FontSet,
    cell_width: int,
) -> list[_CardBlock]:
    if row is None:
        return []

    inner_pad_x = 12
    accent_w = 5
    text_max_w = max(80, cell_width - 2 * 8 - inner_pad_x * 2 - accent_w - 4)
    title_lh = _line_height(fonts.card_title, 21)
    meta_lh = _line_height(fonts.card_meta, 19)
    badge_lh = _line_height(fonts.badge, 17)

    blocks: list[_CardBlock] = []

    if row.kind == "gap":
        pe_sub = (
            _format_pe_png_lines(row.pe_options, draw, fonts.card_meta, text_max_w, max_items=2)
            if row.pe_options
            else None
        )
        has_pref = any(e.pe_meta and e.pe_meta.is_preferred_teacher for e in row.pe_options)
        dept = (
            (row.pe_options[0].pe_meta.department if row.pe_options[0].pe_meta else "") or "Физра"
            if row.pe_options
            else ""
        )
        title_lines = (
            [f"ОКНО · {dept} (ТОП)" if has_pref else f"ОКНО · {dept}"] if pe_sub else ["ОКНО"]
        )
        h = 12 + len(title_lines) * title_lh + 10
        if pe_sub:
            h += 4 + len(pe_sub) * meta_lh
        blocks.append(
            _CardBlock(
                kind="gap",
                fill=_BG_CARD_PE if pe_sub else _BG_CARD_GAP,
                accent=(_ACCENT_STAR if has_pref else _ACCENT_PE) if pe_sub else _BORDER_GAP,
                title_color=_TEXT_PE if pe_sub else _TEXT_GAP,
                meta_color=_TEXT_SECONDARY,
                title_lines=title_lines,
                meta_lines=[],
                pe_sublines=pe_sub,
                height=max(56, h),
            )
        )
        return blocks

    if row.kind == "pe_only":
        first_meta = row.pe_options[0].pe_meta
        dept = (first_meta.department if first_meta else "") or "Физра"
        has_pref = any(e.pe_meta and e.pe_meta.is_preferred_teacher for e in row.pe_options)
        mode_tag = (
            "ОТРАБОТКА"
            if any(e.pe_meta and e.pe_meta.mode == "extra" for e in row.pe_options)
            else ("ФИЗРА · ПРИОРИТЕТ" if has_pref else "ФИЗРА")
        )
        title_lines = _wrap_text(draw, dept, fonts.card_title, text_max_w)
        meta_lines = _format_pe_png_lines(
            row.pe_options, draw, fonts.card_meta, text_max_w, max_items=2
        )
        h = 10 + badge_lh + 4 + len(title_lines) * title_lh + 4 + len(meta_lines) * meta_lh + 10
        blocks.append(
            _CardBlock(
                kind="pe",
                fill=_BG_CARD_PE,
                accent=_ACCENT_STAR if has_pref else _ACCENT_PE,
                title_color=_TEXT_PE,
                meta_color=_TEXT_SECONDARY,
                title_lines=title_lines,
                meta_lines=meta_lines,
                badge_text=mode_tag,
                badge_color=_ACCENT_STAR if has_pref else _ACCENT_PE,
                height=max(64, h),
            )
        )
        return blocks

    for ev in row.events:
        raw_t = raw_types.get(ev.id, "")
        is_high_stakes = ev.status == "mandatory" or raw_t in _HIGH_STAKES_RAW
        t_lbl = _type_label(ev, raw_types)

        if ev.status == "skip":
            fill, accent, t_col, m_col = _BG_CARD_SKIP, _ACCENT_SKIP, _TEXT_MUTED, _TEXT_MUTED
            badge_text, badge_col = "ПРОПУСК", _ACCENT_SKIP
            strike = True
        elif is_high_stakes:
            fill, accent = _BG_CARD_MANDATORY, _ACCENT_MANDATORY
            t_col, m_col = _TEXT_PRIMARY, _TEXT_MANDATORY
            badge_text = t_lbl.upper() if raw_t in _HIGH_STAKES_RAW else "ОБЯЗАТЕЛЬНО"
            badge_col = _ACCENT_MANDATORY
            strike = False
        elif ev.status == "optional":
            fill, accent = _BG_CARD_OPTIONAL, _ACCENT_OPTIONAL
            t_col, m_col = _TEXT_PRIMARY, _TEXT_SECONDARY
            badge_text, badge_col = f"{t_lbl.upper()} · ОПЦ.", _ACCENT_OPTIONAL
            strike = False
        else:
            fill = _BG_CARD_DEFAULT
            accent = {
                "lecture": _ACCENT_LECTURE,
                "practice": _ACCENT_PRACTICE,
                "lab": _ACCENT_LAB,
            }.get(ev.type, _ACCENT_OTHER)
            t_col, m_col = _TEXT_PRIMARY, _TEXT_SECONDARY
            badge_text, badge_col = t_lbl.upper(), accent
            strike = False

        subj = f"{ev.subject} ({ev.subgroup})" if ev.subgroup else ev.subject
        title_lines = _wrap_text(draw, subj, fonts.card_title, text_max_w)

        meta_parts: list[str] = []
        if ev.room:
            meta_parts.append(ev.room)
        if ev.teacher:
            meta_parts.append(_short_teacher(ev.teacher))
        meta_lines: list[str] = []
        if meta_parts:
            meta_lines.extend(_wrap_text(draw, " · ".join(meta_parts), fonts.card_meta, text_max_w))
        if ev.override_note:
            meta_lines.extend(_wrap_text(draw, ev.override_note, fonts.card_meta, text_max_w))

        h = 10 + badge_lh + 4 + len(title_lines) * title_lh + 8
        if meta_lines:
            h += 4 + len(meta_lines) * meta_lh

        blocks.append(
            _CardBlock(
                kind="class",
                fill=fill,
                accent=accent,
                title_color=t_col,
                meta_color=m_col,
                title_lines=title_lines,
                meta_lines=meta_lines,
                badge_text=badge_text,
                badge_color=badge_col,
                strikethrough=strike,
                height=max(70, h),
            )
        )

    return blocks


def _save_png_atomic(img: Image.Image, output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(
        f"{output_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp.png"
    )
    try:
        img.save(tmp_path, format="PNG", optimize=True)
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise
    return output_path


def render_schedule_grid_png(
    schedule: AgentSchedule,
    output_path: Path,
    *,
    week_start: date,
    raw_types_by_id: dict[str, str] | None = None,
    pe_summary: str | None = None,
    today: date | None = None,
) -> Path:
    """Render mobile-readable dark-theme weekly schedule PNG with dynamic row heights."""
    from PIL import Image, ImageDraw

    raw_map = raw_types_by_id or {}
    days, grid_rows, total_classes = _collect_week_days(schedule, week_start)
    week_end = days[-1]
    fonts = _build_font_set()

    width = 1560
    outer_pad = 24
    header_h = 98 if pe_summary or schedule.is_stale else 76
    col_header_h = 52
    time_col_w = 132
    day_col_w = (width - 2 * outer_pad - time_col_w) // len(days)
    # Absorb integer division remainder into right margin cleanly
    table_w = time_col_w + day_col_w * len(days)
    left_x = (width - table_w) // 2

    span_str = f"{week_start.strftime('%d.%m.%Y')} – {week_end.strftime('%d.%m.%Y')}"
    title_text = f"Расписание на неделю · {span_str}"
    subtitle_bits: list[str] = []
    if pe_summary:
        subtitle_bits.append(pe_summary)
    if schedule.is_stale:
        subtitle_bits.append("КЭШ (сервер вуза недоступен)")
    subtitle_text = "   |   ".join(subtitle_bits)

    has_any_cell = any(bool(day_map) for day_map in grid_rows.values())
    if total_classes == 0 and not has_any_cell:
        # Clean vacation / empty-week card
        empty_h = 340
        img = Image.new("RGB", (width, empty_h), _BG_CANVAS)
        draw = ImageDraw.Draw(img)
        draw.text((left_x, 26), title_text, font=fonts.title, fill=_TEXT_PRIMARY)
        if subtitle_text:
            draw.text((left_x, 64), subtitle_text, font=fonts.subtitle, fill=_TEXT_PE)
        card_top = 112
        draw.rounded_rectangle(
            (left_x, card_top, left_x + table_w, empty_h - 32),
            radius=16,
            fill=_BG_HEADER,
            outline=_BORDER_GRID,
            width=2,
        )
        msg = "На этой неделе пар нет"
        msg_w = draw.textlength(msg, font=fonts.title)
        draw.text(
            (left_x + (table_w - msg_w) / 2, card_top + 76),
            msg,
            font=fonts.title,
            fill=_TEXT_SECONDARY,
        )
        return _save_png_atomic(img, output_path)

    # Pass 1: measure every cell so row heights adapt dynamically with zero clipping
    scratch_img = Image.new("RGB", (10, 10), _BG_CANVAS)
    scratch_draw = ImageDraw.Draw(scratch_img)

    cell_pad = 8
    card_gap = 6
    min_row_h = 74

    laid_out: dict[tuple[int, date], list[_CardBlock]] = {}
    row_heights: dict[int, int] = {}

    for slot in TSU_BELL_SLOTS:
        max_h = min_row_h
        for d in days:
            blocks = _layout_cell_blocks(
                grid_rows[d].get(slot.number),
                raw_types=raw_map,
                draw=scratch_draw,
                fonts=fonts,
                cell_width=day_col_w,
            )
            laid_out[(slot.number, d)] = blocks
            if blocks:
                total_cell_h = (
                    2 * cell_pad
                    + sum(b.height for b in blocks)
                    + card_gap * (len(blocks) - 1)
                )
                max_h = max(max_h, total_cell_h)
        row_heights[slot.number] = max_h

    footer_h = 42
    total_h = (
        outer_pad
        + header_h
        + col_header_h
        + sum(row_heights.values())
        + footer_h
        + outer_pad
    )

    # Pass 2: draw full high-contrast dark schedule PNG
    img = Image.new("RGB", (width, total_h), _BG_CANVAS)
    draw = ImageDraw.Draw(img)

    # Top header banner
    draw.text((left_x, outer_pad), title_text, font=fonts.title, fill=_TEXT_PRIMARY)
    if subtitle_text:
        draw.text((left_x, outer_pad + 42), subtitle_text, font=fonts.subtitle, fill=_TEXT_PE)

    table_top = outer_pad + header_h
    table_bottom = table_top + col_header_h + sum(row_heights.values())

    # Outer table frame
    draw.rounded_rectangle(
        (left_x, table_top, left_x + table_w, table_bottom),
        radius=12,
        fill=_BG_CELL_EMPTY,
        outline=_BORDER_GRID,
        width=2,
    )

    # Column header row
    draw.rectangle(
        (left_x + 1, table_top + 1, left_x + table_w - 1, table_top + col_header_h),
        fill=_BG_HEADER,
    )
    time_hdr = "Пара"
    th_w = draw.textlength(time_hdr, font=fonts.header)
    draw.text(
        (left_x + (time_col_w - th_w) / 2, table_top + 14),
        time_hdr,
        font=fonts.header,
        fill=_TEXT_SECONDARY,
    )

    for idx, d in enumerate(days):
        cx = left_x + time_col_w + idx * day_col_w
        is_today = today is not None and d == today
        if is_today:
            draw.rectangle(
                (cx + 1, table_top + 1, cx + day_col_w - 1, table_top + col_header_h - 1),
                fill=_BG_HEADER_TODAY,
            )
        label = f"{_RU_WEEKDAYS[d.weekday()]}  {d.strftime('%d.%m')}"
        lw = draw.textlength(label, font=fonts.header)
        draw.text(
            (cx + (day_col_w - lw) / 2, table_top + 14),
            label,
            font=fonts.header,
            fill=_TEXT_PRIMARY,
        )

    title_lh = _line_height(fonts.card_title, 21)
    meta_lh = _line_height(fonts.card_meta, 19)
    badge_lh = _line_height(fonts.badge, 17)

    # Rows 1..7
    cur_y = table_top + col_header_h
    for slot in TSU_BELL_SLOTS:
        rh = row_heights[slot.number]
        # Horizontal grid line
        draw.line((left_x, cur_y, left_x + table_w, cur_y), fill=_BORDER_GRID, width=1)

        # Time column cell
        draw.rectangle(
            (left_x + 1, cur_y + 1, left_x + time_col_w - 1, cur_y + rh - 1),
            fill=_BG_TIME_COL,
        )
        num_lbl = f"{slot.number} пара"
        rng_lbl = f"{slot.start_hhmm}–{slot.end_hhmm}"
        nw = draw.textlength(num_lbl, font=fonts.time_num)
        rw = draw.textlength(rng_lbl, font=fonts.time_range)
        mid_y = cur_y + (rh - 42) // 2
        draw.text(
            (left_x + (time_col_w - nw) / 2, mid_y),
            num_lbl,
            font=fonts.time_num,
            fill=_TEXT_PRIMARY,
        )
        draw.text(
            (left_x + (time_col_w - rw) / 2, mid_y + 23),
            rng_lbl,
            font=fonts.time_range,
            fill=_TEXT_MUTED,
        )

        # Day cells
        for idx, d in enumerate(days):
            cx = left_x + time_col_w + idx * day_col_w
            blocks = laid_out[(slot.number, d)]
            if not blocks:
                continue

            card_y = cur_y + cell_pad
            for block in blocks:
                x0 = cx + cell_pad
                x1 = cx + day_col_w - cell_pad
                y0 = card_y
                y1 = card_y + block.height

                outline_col = _BORDER_GAP if block.kind == "gap" else block.fill
                draw.rounded_rectangle(
                    (x0, y0, x1, y1),
                    radius=8,
                    fill=block.fill,
                    outline=outline_col,
                    width=1,
                )
                # Left color accent bar
                draw.rounded_rectangle(
                    (x0, y0, x0 + 5, y1),
                    radius=3,
                    fill=block.accent,
                )

                tx = x0 + 13
                ty = y0 + 9

                if block.badge_text:
                    draw.text(
                        (tx, ty),
                        block.badge_text,
                        font=fonts.badge,
                        fill=block.badge_color or block.accent,
                    )
                    ty += badge_lh + 3

                for line in block.title_lines:
                    draw.text((tx, ty), line, font=fonts.card_title, fill=block.title_color)
                    if block.strikethrough:
                        lw = draw.textlength(line, font=fonts.card_title)
                        strike_y = ty + title_lh // 2 - 1
                        draw.line((tx, strike_y, tx + lw, strike_y), fill=_TEXT_MUTED, width=2)
                    ty += title_lh

                if block.meta_lines:
                    ty += 3
                    for line in block.meta_lines:
                        draw.text((tx, ty), line, font=fonts.card_meta, fill=block.meta_color)
                        ty += meta_lh

                if block.pe_sublines:
                    ty += 3
                    for line in block.pe_sublines:
                        draw.text((tx, ty), line, font=fonts.card_meta, fill=block.meta_color)
                        ty += meta_lh

                card_y = y1 + card_gap

        cur_y += rh

    # Vertical grid lines
    draw.line(
        (left_x + time_col_w, table_top, left_x + time_col_w, table_bottom),
        fill=_BORDER_GRID,
        width=1,
    )
    for idx in range(1, len(days)):
        vx = left_x + time_col_w + idx * day_col_w
        draw.line((vx, table_top, vx, table_bottom), fill=_BORDER_GRID, width=1)

    # Compact legend footer
    legend_y = table_bottom + 14
    legend_items = [
        (_ACCENT_LECTURE, "Лекция"),
        (_ACCENT_PRACTICE, "Практика"),
        (_ACCENT_LAB, "Лаб."),
        (_ACCENT_MANDATORY, "Обязательно / Зачёт / Экзамен"),
        (_ACCENT_PE, "Физра / Окно с ЛФК"),
        (_ACCENT_SKIP, "Пропуск"),
    ]
    lx = left_x
    for color, text in legend_items:
        draw.rounded_rectangle((lx, legend_y + 4, lx + 12, legend_y + 16), radius=3, fill=color)
        draw.text((lx + 18, legend_y), text, font=fonts.time_range, fill=_TEXT_SECONDARY)
        lx += int(draw.textlength(text, font=fonts.time_range)) + 42

    return _save_png_atomic(img, output_path)
