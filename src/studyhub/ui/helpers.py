"""Testable pure-Python backend helpers for the StudyHub desktop GUI."""

from __future__ import annotations

import base64
import difflib
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote

import httpx
from pydantic import BaseModel, Field

from studyhub.config import (
    DEFAULT_PE_FEED_URL,
    AppConfig,
    StudyHubPaths,
    extract_url_secrets,
    load_settings,
)
from studyhub.deadlines.models import DeadlineOverrides
from studyhub.llm import CLIAdapter
from studyhub.logging_setup import redact_text, register_secrets
from studyhub.moodle import MoodleClient
from studyhub.schedule.models import ScheduleOverrides
from studyhub.schedule.vk_pe_xlsx import (
    PEFeed,
    PETrackerState,
    matches_pe_department,
    normalize_pe_department,
    save_pe_tracker,
)
from studyhub.scheduler import get_background_tasks_status
from studyhub.utils import (
    atomic_write_text,
    atomic_write_yaml,
    get_setup_script_hint,
    windows_no_window_flags,
)
from studyhub.utils import get_launcher_name as get_launcher_name

ClipboardAction = Literal["paste", "copy", "cut", "select_all"]

_NATIVE_EN_CLIP_KEYSYMS: frozenset[str] = frozenset({"v", "c", "x"})

_KEYSYM_CLIPBOARD_MAP: dict[str, ClipboardAction] = {
    "cyrillic_em": "paste",
    "cyrillic_es": "copy",
    "cyrillic_che": "cut",
    "a": "select_all",
    "cyrillic_ef": "select_all",
}
_WIN_KEYCODE_MAP: dict[int, ClipboardAction] = {
    86: "paste",
    67: "copy",
    88: "cut",
    65: "select_all",
}
_LINUX_KEYCODE_MAP: dict[int, ClipboardAction] = {
    55: "paste",
    54: "copy",
    53: "cut",
    38: "select_all",
}
_MACOS_KEYCODE_MAP: dict[int, ClipboardAction] = {
    9: "paste",
    8: "copy",
    7: "cut",
}


def resolve_clipboard_action(
    *,
    keycode: int,
    keysym: str = "",
    platform: str | None = None,
) -> ClipboardAction | None:
    """Resolve fallback Ctrl/Cmd clipboard actions for non-ASCII layouts and Select All.

    On English layouts (`v`, `c`, `x`), Tk widget-class bindings already fire `<<Paste>>`,
    `<<Copy>>`, and `<<Cut>>` before `bind_all` runs — returning `None` prevents double paste.
    `select_all` is still intercepted for both EN and RU because X11/macOS Tk do not bind
    Ctrl+A/Cmd+A to select-all by default.
    """
    ks = keysym.strip().lower()
    if ks in _NATIVE_EN_CLIP_KEYSYMS:
        return None
    if ks in _KEYSYM_CLIPBOARD_MAP:
        return _KEYSYM_CLIPBOARD_MAP[ks]

    plat = platform or sys.platform
    if plat == "win32":
        return _WIN_KEYCODE_MAP.get(keycode)
    if plat.startswith("linux"):
        return _LINUX_KEYCODE_MAP.get(keycode)
    if plat == "darwin":
        # Tk Aqua may encode the macOS virtual keycode either directly or in bits 24..31.
        mac_kc = (keycode >> 24) & 0xFF if keycode > 0xFFFF else keycode
        if mac_kc in _MACOS_KEYCODE_MAP:
            return _MACOS_KEYCODE_MAP[mac_kc]
        # macOS virtual keycode 0 corresponds to 'A' / 'Ф', but synthetic/modifier events
        # can also carry keycode 0 — only match when keysym does not identify another key.
        if mac_kc == 0 and ks in ("", "??", "a", "cyrillic_ef"):
            return "select_all"
    return None


def format_missing_tkinter_message(
    platform: str | None = None,
    *,
    tk_version: float | None = None,
) -> str:
    """Build actionable Russian guidance when tkinter is missing or Tk is too old on macOS."""
    plat = platform or sys.platform
    if plat == "darwin" and tk_version is not None and tk_version < 8.6:
        return (
            f"Обнаружен устаревший Apple Tk {tk_version} (для GUI StudyHub требуется Tk >= 8.6).\n"
            "Установи Python 3.11+ с поддержкой современного Tk:\n"
            "  • Homebrew:  brew install python-tk\n"
            "  • Официальный установщик: https://www.python.org/downloads/macos/\n"
            "Затем пересоздай .venv через scripts/setup.command."
        )
    if plat.startswith("linux"):
        return (
            "Не удалось запустить GUI StudyHub: отсутствует модуль tkinter.\n"
            "Установи пакет Tk для своего дистрибутива Linux:\n"
            "  • Ubuntu / Debian:  sudo apt install python3-tk\n"
            "  • Arch Linux:       sudo pacman -S tk\n"
            "  • Fedora:           sudo dnf install python3-tkinter"
        )
    if plat == "darwin":
        return (
            "Не удалось запустить GUI StudyHub: отсутствует модуль tkinter.\n"
            "Установи Python с поддержкой Tk >= 8.6:\n"
            "  • Homebrew:  brew install python-tk\n"
            "  • Официальный установщик: https://www.python.org/downloads/macos/"
        )
    return (
        "Не удалось запустить GUI StudyHub: отсутствует tkinter или customtkinter.\n"
        f"Проверь установку Python (компонент tcl/tk) и запусти {get_setup_script_hint(plat)}."
    )


def format_command_timeout_message(
    timeout: int | float | None,
    *,
    action_label: str = "",
) -> str:
    """Build a clear Russian error message when a background CLI command exceeds its timeout."""
    sec_part = f" ({int(timeout)} сек)" if timeout else ""
    prefix = f"Операция «{action_label}»" if action_label else "Команда StudyHub"
    return (
        f"{prefix} не успела завершиться за отведённое время{sec_part} и была остановлена.\n"
        "Обычно это бывает из-за медленного ответа Moodle/InTime или большого числа курсов.\n"
        "Подробности смотри в state/studyhub.log (вкладка «Другое» → «Открыть папку логов»)."
    )

_ENV_ACTIVE_LINE_RE = re.compile(r"^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_ENV_COMMENTED_LINE_RE = re.compile(r"^(\s*#\s*)([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_MOODLE_HEX_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{24,64}$")

INTIME_FACULTIES_URL = "https://intime.tsu.ru/api/web/v1/faculties"

LLM_PRESETS: tuple[tuple[str, str], ...] = (
    ("Antigravity", "agy -p"),
    ("Claude Code", "claude -p"),
    ("Codex", "codex exec"),
    ("Gemini CLI", "gemini -p"),
    ("Другое", ""),
)

KNOWN_PE_DEPARTMENTS: tuple[str, ...] = (
    "ЛФК",
    "ОФП",
    "СМГ",
    "футбол",
    "волейбол",
    "баскетбол",
    "плавание",
    "пауэртренинг",
    "фитнес",
    "ГФП",
    "ушу",
    "каратэ",
    "хип-хоп",
    "лыжи",
    "ходьба",
    "легкая атлетика",
    "освобожденные",
)


class InTimeGroupMatch(BaseModel):
    """Single university group resolved from TSU InTime public API."""

    id: str
    name: str
    faculty_name: str = ""


class DiagnosticItem(BaseModel):
    """Single health-check indicator shown on the GUI Status tab."""

    key: str
    label: str
    status: Literal["ok", "warn", "error", "disabled"]
    detail: str


class NewSemesterReport(BaseModel):
    """Result of archiving old semester overrides/tracker and resetting for a new term."""

    archive_dir: Path
    archived_files: list[str] = Field(default_factory=list)
    reset_files: list[str] = Field(default_factory=list)


def ensure_onboarding_files(root_dir: Path) -> list[str]:
    """Create missing user files from *.example.* templates without overwriting existing ones."""
    pairs: tuple[tuple[str, str], ...] = (
        ("config.example.yaml", "config.yaml"),
        (".env.example", ".env"),
        ("state/schedule_overrides.example.yaml", "state/schedule_overrides.yaml"),
        ("state/deadline_overrides.example.yaml", "state/deadline_overrides.yaml"),
    )
    created: list[str] = []
    for src_rel, dst_rel in pairs:
        src = root_dir / src_rel
        dst = root_dir / dst_rel
        if dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_file():
            shutil.copyfile(src, dst)
        else:
            dst.write_text("", encoding="utf-8")
        created.append(dst_rel)
    return created


def read_env_file(env_path: Path) -> dict[str, str]:
    """Read key=value pairs from .env (ignoring comments; stripping optional matching quotes)."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        m = _ENV_ACTIVE_LINE_RE.match(raw_line)
        if not m:
            continue
        key = m.group(2).strip()
        val = m.group(3).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        values[key] = val
    return values


def _format_env_value(value: str) -> str:
    cleaned = value.replace("\r", "").replace("\n", "").strip()
    if any(ch in cleaned for ch in (" ", "#", '"')):
        escaped = cleaned.replace('"', '\\"')
        return f'"{escaped}"'
    return cleaned


def merge_write_env_file(env_path: Path, updates: dict[str, str]) -> Path:
    """Merge updates into .env atomically, preserving ALL comments and unknown/extra keys."""
    existing_lines = (
        env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    )

    # First pass: note which target keys already appear as active (uncommented) lines.
    active_keys: set[str] = set()
    for line in existing_lines:
        m = _ENV_ACTIVE_LINE_RE.match(line)
        if m:
            active_keys.add(m.group(2))

    written_keys: set[str] = set()
    new_lines: list[str] = []

    for line in existing_lines:
        m_act = _ENV_ACTIVE_LINE_RE.match(line)
        if m_act:
            prefix, key = m_act.group(1), m_act.group(2)
            if key in updates:
                new_lines.append(f"{prefix}{key}={_format_env_value(updates[key])}")
                written_keys.add(key)
            else:
                new_lines.append(line)
            continue

        m_com = _ENV_COMMENTED_LINE_RE.match(line)
        if m_com:
            key = m_com.group(2)
            if key in updates and key not in active_keys and key not in written_keys:
                val = updates[key].strip()
                if val:
                    # Uncomment template line when user provides a non-empty secret value
                    new_lines.append(f"{key}={_format_env_value(val)}")
                    written_keys.add(key)
                    continue
        new_lines.append(line)

    for key, val in updates.items():
        if key in written_keys:
            continue
        if val.strip():
            new_lines.append(f"{key}={_format_env_value(val)}")
            written_keys.add(key)

    content = "\n".join(new_lines).rstrip("\n") + "\n"
    return atomic_write_text(env_path, content, encoding="utf-8")


def decode_moodle_launch_token(raw_input: str) -> str:
    """Locally decode TSU iDO `moodlemobile://token=<BASE64>` launch URL into MOODLE_TOKEN."""
    text = unquote(raw_input.strip())
    if not text:
        raise ValueError("Вставь ссылку `moodlemobile://token=...` или Base64-строку.")

    if "token=" in text:
        text = text.split("token=", 1)[1]
    # Trim any stray trailing query/fragment/whitespace
    text = re.split(r"[&#\s]", text, maxsplit=1)[0].strip()

    # If user already pasted a raw 32-char hex Moodle token, accept it directly
    if _MOODLE_HEX_TOKEN_RE.match(text):
        return text

    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    try:
        decoded = base64.b64decode(padded, validate=False).decode("utf-8")
    except Exception as exc:
        raise ValueError("Не удалось декодировать Base64 — проверь скопированную строку.") from exc

    if ":::" in decoded:
        parts = decoded.split(":::")
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip()
    if _MOODLE_HEX_TOKEN_RE.match(decoded.strip()):
        return decoded.strip()
    raise ValueError(
        "Неожиданный формат ответа launch.php (ожидается `<signature>:::<token>` в Base64)."
    )


def save_app_config(config_path: Path, raw_data: dict[str, Any]) -> AppConfig:
    """Validate config dict via Pydantic AppConfig and write config.yaml atomically."""
    validated = AppConfig.model_validate(raw_data)
    atomic_write_yaml(config_path, validated.model_dump(mode="json"))
    return validated


def reset_for_new_semester(
    root_dir: Path,
    *,
    today: date | None = None,
) -> NewSemesterReport:
    """Archive old semester overrides/PE tracker and reset cleanly (NEVER touches .env/config)."""
    paths = StudyHubPaths.from_root(root_dir)
    stamp = (today or date.today()).isoformat()
    archive_dir = paths.state_dir / "archive" / stamp
    suffix = 1
    while archive_dir.exists():
        archive_dir = paths.state_dir / "archive" / f"{stamp}_{suffix}"
        suffix += 1
    archive_dir.mkdir(parents=True, exist_ok=True)

    archived: list[str] = []
    for src in (
        paths.overrides_file,
        paths.deadline_overrides_file,
        paths.pe_tracker_file,
    ):
        if src.is_file():
            shutil.copy2(src, archive_dir / src.name)
            archived.append(src.name)

    reset_files: list[str] = []
    atomic_write_yaml(
        paths.overrides_file,
        ScheduleOverrides().model_dump(mode="json"),
    )
    reset_files.append(paths.overrides_file.name)

    atomic_write_yaml(
        paths.deadline_overrides_file,
        DeadlineOverrides().model_dump(mode="json"),
    )
    reset_files.append(paths.deadline_overrides_file.name)

    save_pe_tracker(paths.pe_tracker_file, PETrackerState())
    reset_files.append(paths.pe_tracker_file.name)

    # Drop stale Moodle deadlines cache from the previous semester
    if paths.moodle_deadlines_cache_file.is_file():
        paths.moodle_deadlines_cache_file.unlink()
        reset_files.append(paths.moodle_deadlines_cache_file.name)

    return NewSemesterReport(
        archive_dir=archive_dir,
        archived_files=archived,
        reset_files=reset_files,
    )


def run_hidden_command(
    cmd: list[str],
    *,
    cwd: Path,
    timeout: int = 180,
    action_label: str = "",
) -> tuple[int, str]:
    """Run a subprocess hidden on Windows (CREATE_NO_WINDOW) -> (returncode, redacted_output)."""
    startupinfo = None
    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            startupinfo=startupinfo,
            creationflags=windows_no_window_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        return 124, format_command_timeout_message(
            exc.timeout or timeout, action_label=action_label
        )
    combined = "\n".join(p for p in (proc.stdout.strip(), proc.stderr.strip()) if p)
    return proc.returncode, redact_text(combined)


def is_background_tasks_active(root_dir: Path) -> bool:
    """Return True if StudyHub background scheduler jobs are currently active on this OS."""
    try:
        return get_background_tasks_status(root_dir).is_active
    except Exception:
        return False


def search_intime_group(
    group_query: str,
    *,
    timeout_seconds: float = 10.0,
    client: httpx.Client | None = None,
) -> list[InTimeGroupMatch]:
    """Find TSU InTime group UUID(s) by human group number (e.g. '932501') via public API."""
    q = group_query.strip()
    if not q:
        raise ValueError("Введи номер группы (например, 932501).")
    q_low = q.lower()

    owns = client is None
    hc = client or httpx.Client(follow_redirects=True, timeout=timeout_seconds)
    try:
        fac_resp = hc.get(INTIME_FACULTIES_URL, timeout=timeout_seconds)
        fac_resp.raise_for_status()
        faculties = fac_resp.json()
        if not isinstance(faculties, list):
            return []

        # Prioritize IPMKN first so most classmates resolve in ~150ms
        def _fac_priority(fac: dict[str, Any]) -> int:
            name_low = str(fac.get("name") or "").lower()
            return 0 if ("прикладной математики" in name_low or "ипмкн" in name_low) else 1

        ordered = sorted(
            [f for f in faculties if isinstance(f, dict) and f.get("id")],
            key=_fac_priority,
        )

        exact: list[InTimeGroupMatch] = []
        partial: list[InTimeGroupMatch] = []

        def _fetch_fac(fac: dict[str, Any]) -> list[tuple[str, str, str]]:
            fid = str(fac["id"])
            fname = str(fac.get("name") or "").strip()
            r = hc.get(f"{INTIME_FACULTIES_URL}/{fid}/groups", timeout=timeout_seconds)
            if r.status_code != 200:
                return []
            groups = r.json()
            if not isinstance(groups, list):
                return []
            out: list[tuple[str, str, str]] = []
            for g in groups:
                if not isinstance(g, dict) or g.get("isSubgroup"):
                    continue
                gid = str(g.get("id") or "").strip()
                gname = str(g.get("name") or "").strip()
                if gid and gname:
                    out.append((gid, gname, fname))
            return out

        # Check top priority faculty first (avoids 31 extra HTTP requests for IPMKN students)
        if ordered:
            for gid, gname, fname in _fetch_fac(ordered[0]):
                if gname.lower() == q_low:
                    exact.append(InTimeGroupMatch(id=gid, name=gname, faculty_name=fname))
                elif q_low in gname.lower():
                    partial.append(InTimeGroupMatch(id=gid, name=gname, faculty_name=fname))
            if exact:
                return exact

        rest = ordered[1:]
        if rest:
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(_fetch_fac, fac) for fac in rest]
                for fut in as_completed(futures):
                    try:
                        entries = fut.result()
                    except Exception:
                        continue
                    for gid, gname, fname in entries:
                        if gname.lower() == q_low:
                            exact.append(InTimeGroupMatch(id=gid, name=gname, faculty_name=fname))
                        elif q_low in gname.lower():
                            partial.append(InTimeGroupMatch(id=gid, name=gname, faculty_name=fname))
                    if exact:
                        break

        return exact if exact else partial[:15]
    finally:
        if owns:
            hc.close()


def detect_telegram_chat_id(
    *,
    bot_token: str,
    api_base_url: str = "https://api.telegram.org",
    proxy_url: str | None = None,
    proxy_secret: str | None = None,
    timeout_seconds: float = 10.0,
    client: httpx.Client | None = None,
) -> tuple[str, str]:
    """Auto-detect personal Telegram chat_id from latest bot getUpdates message."""
    tok = bot_token.strip()
    if not tok:
        raise ValueError("Сначала введи токен ТГ бота.")
    # Register secrets BEFORE network calls so proxy passwords/tokens never leak in errors
    secrets_to_mask: list[str] = [tok]
    if proxy_secret and proxy_secret.strip():
        secrets_to_mask.append(proxy_secret.strip())
    secrets_to_mask.extend(extract_url_secrets(proxy_url))
    register_secrets(secrets_to_mask)
    base = api_base_url.rstrip("/")
    url = f"{base}/bot{tok}/getUpdates"
    headers = (
        {"X-StudyHub-Secret": proxy_secret.strip()}
        if proxy_secret and proxy_secret.strip()
        else None
    )

    owns = client is None
    if client is not None:
        hc = client
    elif proxy_url and proxy_url.strip():
        hc = httpx.Client(timeout=timeout_seconds, proxy=proxy_url.strip())
    else:
        hc = httpx.Client(timeout=timeout_seconds)

    try:
        resp = hc.get(url, headers=headers, timeout=timeout_seconds)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        raise ValueError(
            f"Не удалось подключиться к Telegram: {redact_text(str(exc))}"
        ) from exc
    finally:
        if owns:
            hc.close()

    updates = payload.get("result") if isinstance(payload, dict) else []
    if not isinstance(updates, list):
        updates = []

    for upd in reversed(updates):
        if not isinstance(upd, dict):
            continue
        chat = None
        for key in ("message", "edited_message", "my_chat_member"):
            node = upd.get(key)
            if isinstance(node, dict) and isinstance(node.get("chat"), dict):
                chat = node["chat"]
                break
        if not chat or chat.get("id") is None:
            continue
        cid = str(chat["id"])
        uname = str(chat.get("username") or "").strip()
        first = str(chat.get("first_name") or "").strip()
        label = f"@{uname}" if uname else (first or f"ID {cid}")
        if uname and first:
            label = f"@{uname} ({first})"
        return cid, label

    raise ValueError(
        "Сообщений боту пока нет. Открой своего бота в Telegram, нажми /start и попробуй снова."
    )


def detect_available_llm_clis() -> dict[str, Path | None]:
    """Check which preset headless LLM CLIs are installed in PATH on this machine."""
    found: dict[str, Path | None] = {}
    for label, cmd in LLM_PRESETS:
        if not cmd:
            continue
        adapter = CLIAdapter(command=cmd)
        found[label] = adapter.resolve_executable()
    return found


def match_llm_preset(cli_command: str) -> str:
    """Return preset label matching cli_command, or 'Другое' for custom commands."""
    norm = " ".join(cli_command.strip().lower().split())
    for label, cmd in LLM_PRESETS:
        if cmd and norm == cmd.lower():
            return label
    return "Другое"


def validate_pe_settings(
    *,
    department: str,
    allowed_teachers: list[str],
    preferred_teachers: list[str],
    feed: PEFeed | None,
) -> list[str]:
    """Validate PE department and teacher surnames against PEFeed, suggesting typo fixes."""
    warnings: list[str] = []
    dept = department.strip()
    if not dept:
        warnings.append("Не указано отделение (например: ЛФК, ОФП, СМГ, футбол).")
        return warnings

    norm_dept = normalize_pe_department(dept)

    # 1. Validate department name
    if feed is not None and feed.regular_slots:
        matched_slots = [
            s
            for s in feed.regular_slots
            if matches_pe_department(
                dept, f"{s.department} {s.sport} {s.sheet_name} {s.raw_text}", is_extra=False
            )
        ]
        if not matched_slots:
            pool = sorted(
                {*KNOWN_PE_DEPARTMENTS, *(s.department for s in feed.regular_slots if s.department)}
            )
            norm_pool = [normalize_pe_department(p) for p in pool]
            close = difflib.get_close_matches(norm_dept, norm_pool, n=3, cutoff=0.45)
            suggestions = [p for p, np in zip(pool, norm_pool, strict=True) if np in close][:3]
            hint = f" Возможно: {', '.join(suggestions)}?" if suggestions else ""
            warnings.append(f"Отделение «{dept}» не найдено в расписании.{hint}")
            return warnings

        # 2. Collect real teacher names in this department
        dept_teachers_full = sorted({s.teacher for s in matched_slots if s.teacher})
        surname_to_full: dict[str, str] = {}
        for full in dept_teachers_full:
            for part in full.split(","):
                clean = part.strip()
                if not clean:
                    continue
                sur = clean.split()[0].lower().rstrip(".,;")
                surname_to_full.setdefault(sur, clean)

        surnames = list(surname_to_full.keys())
        for label, names in (
            ("разрешённый преподаватель", allowed_teachers),
            ("любимый преподаватель", preferred_teachers),
        ):
            for raw_name in names:
                q = raw_name.strip()
                if not q:
                    continue
                q_low = q.lower()
                if any(q_low in full.lower() for full in dept_teachers_full):
                    continue
                q_sur = q_low.split()[0].rstrip(".,;")
                close = difflib.get_close_matches(q_sur, surnames, n=2, cutoff=0.55)
                if close:
                    sug = ", ".join(surname_to_full[c] for c in close)
                    warnings.append(
                        f"Преподаватель «{q}» ({label}) не найден в «{dept}» — возможно: {sug}?"
                    )
                else:
                    avail = ", ".join(list(surname_to_full.values())[:5])
                    warnings.append(
                        f"Преподаватель «{q}» ({label}) не найден в «{dept}» "
                        f"(доступны: {avail})."
                    )
    else:
        known_norm = [normalize_pe_department(d) for d in KNOWN_PE_DEPARTMENTS]
        if not any(norm_dept in k or k in norm_dept for k in known_norm):
            close = difflib.get_close_matches(norm_dept, known_norm, n=3, cutoff=0.5)
            suggestions = [
                d for d, kn in zip(KNOWN_PE_DEPARTMENTS, known_norm, strict=True) if kn in close
            ][:3]
            if suggestions:
                warnings.append(
                    f"Отделение «{dept}» похоже на опечатку — возможно: {', '.join(suggestions)}?"
                )

    return warnings


def _check_scheduled_tasks(root_dir: Path) -> DiagnosticItem:
    st = get_background_tasks_status(root_dir)
    if not st.available:
        return DiagnosticItem(
            key="tasks",
            label=st.label,
            status="disabled",
            detail=st.detail or "Недоступно",
        )
    if st.both_active:
        return DiagnosticItem(
            key="tasks",
            label=st.label,
            status="ok",
            detail=st.detail or "Активен (Monitor + Digest)",
        )
    return DiagnosticItem(
        key="tasks",
        label=st.label,
        status="warn",
        detail=st.detail or "Не активирован",
    )


def run_diagnostics(root_dir: Path) -> list[DiagnosticItem]:
    """Run live non-destructive health checks across all StudyHub subsystems."""
    items: list[DiagnosticItem] = []

    # 1. config.yaml validation
    try:
        bundle = load_settings(root_dir=root_dir)
        cfg = bundle.config
        pause_note = " · ПАУЗА" if cfg.monitor.paused else ""
        items.append(
            DiagnosticItem(
                key="config",
                label="config.yaml",
                status="warn" if cfg.monitor.paused else "ok",
                detail=f"OK ({cfg.timezone}{pause_note})",
            )
        )
    except Exception as exc:
        items.append(
            DiagnosticItem(
                key="config",
                label="config.yaml",
                status="error",
                detail=redact_text(str(exc))[:110],
            )
        )
        items.append(_check_scheduled_tasks(root_dir))
        return items

    # 2. Moodle API
    if bundle.secrets.moodle_token is None:
        items.append(
            DiagnosticItem(
                key="moodle",
                label="Moodle API",
                status="warn",
                detail="MOODLE_TOKEN не задан в .env",
            )
        )
    else:
        try:
            with MoodleClient(
                base_url=str(cfg.moodle.base_url),
                token=bundle.secrets.moodle_token.get_secret_value(),
                timeout_seconds=10.0,
                max_retries=0,
            ) as mc:
                info = mc.get_site_info()
            items.append(
                DiagnosticItem(
                    key="moodle",
                    label="Moodle API",
                    status="ok",
                    detail=f"OK ({info.fullname or info.username})",
                )
            )
        except Exception as exc:
            items.append(
                DiagnosticItem(
                    key="moodle",
                    label="Moodle API",
                    status="error",
                    detail=redact_text(str(exc))[:100],
                )
            )

    # 3. InTime API
    gid = cfg.schedule.group_id.strip()
    if not gid or gid.startswith("<"):
        items.append(
            DiagnosticItem(
                key="intime",
                label="InTime API",
                status="warn",
                detail="Не указан schedule.group_id",
            )
        )
    else:
        today_s = datetime.now(cfg.tzinfo).date().isoformat()
        try:
            resp = httpx.get(
                str(cfg.schedule.api_url),
                params={"id": gid, "dateFrom": today_s, "dateTo": today_s},
                timeout=10.0,
            )
            resp.raise_for_status()
            items.append(
                DiagnosticItem(
                    key="intime",
                    label="InTime API",
                    status="ok",
                    detail=f"OK (группа {gid[:8]}…)",
                )
            )
        except Exception as exc:
            items.append(
                DiagnosticItem(
                    key="intime",
                    label="InTime API",
                    status="error",
                    detail=redact_text(str(exc))[:100],
                )
            )

    # 4. PE source (VK / Feed)
    if not cfg.pe.enabled:
        items.append(
            DiagnosticItem(
                key="pe",
                label="Физра (VK / Feed)",
                status="disabled",
                detail="Отключена в настройках",
            )
        )
    else:
        has_vk = bundle.secrets.vk_access_token is not None
        use_vk = cfg.pe.source_mode == "vk" or (cfg.pe.source_mode == "auto" and has_vk)
        if use_vk:
            items.append(
                DiagnosticItem(
                    key="pe",
                    label="Физра (VK / Feed)",
                    status="ok" if has_vk else "error",
                    detail=(
                        f"VK API ({cfg.pe.department or 'все'})"
                        if has_vk
                        else "source_mode=vk, но VK_ACCESS_TOKEN не задан"
                    ),
                )
            )
        elif cfg.pe.feed_url or DEFAULT_PE_FEED_URL:
            target_feed = cfg.pe.feed_url or DEFAULT_PE_FEED_URL
            try:
                resp = httpx.head(target_feed, follow_redirects=True, timeout=10.0)
                ok = resp.status_code < 400
                items.append(
                    DiagnosticItem(
                        key="pe",
                        label="Физра (VK / Feed)",
                        status="ok" if ok else "warn",
                        detail=(
                            f"Общий фид OK ({cfg.pe.department or 'все'})"
                            if ok
                            else f"Фид HTTP {resp.status_code}"
                        ),
                    )
                )
            except Exception as exc:
                items.append(
                    DiagnosticItem(
                        key="pe",
                        label="Физра (VK / Feed)",
                        status="error",
                        detail=redact_text(str(exc))[:90],
                    )
                )
        else:
            items.append(
                DiagnosticItem(
                    key="pe",
                    label="Физра (VK / Feed)",
                    status="warn",
                    detail="Не задан ни VK_ACCESS_TOKEN, ни feed_url",
                )
            )

    # 5. Telegram
    if not cfg.notifiers.telegram.enabled:
        items.append(
            DiagnosticItem(
                key="telegram",
                label="Telegram",
                status="disabled",
                detail="Отключён в config.yaml",
            )
        )
    elif not (bundle.secrets.telegram_bot_token and bundle.secrets.telegram_chat_id):
        items.append(
            DiagnosticItem(
                key="telegram",
                label="Telegram",
                status="warn",
                detail="Не задан BOT_TOKEN или CHAT_ID в .env",
            )
        )
    else:
        tok = bundle.secrets.telegram_bot_token.get_secret_value()
        base = str(cfg.notifiers.telegram.api_base_url).rstrip("/")
        headers = (
            {"X-StudyHub-Secret": bundle.secrets.telegram_proxy_secret.get_secret_value()}
            if bundle.secrets.telegram_proxy_secret
            else None
        )
        last_err: Exception | None = None
        tg_ok = False
        uname = "bot"
        proxy_u = cfg.notifiers.telegram.proxy_url
        if proxy_u:
            register_secrets(extract_url_secrets(proxy_u))
        for _attempt in range(2):
            try:
                if proxy_u:
                    with httpx.Client(timeout=6.0, proxy=proxy_u) as hc:
                        resp = hc.get(f"{base}/bot{tok}/getMe", headers=headers, timeout=6.0)
                else:
                    resp = httpx.get(f"{base}/bot{tok}/getMe", headers=headers, timeout=6.0)
                resp.raise_for_status()
                uname = (resp.json().get("result") or {}).get("username") or "bot"
                tg_ok = True
                break
            except Exception as exc:
                last_err = exc
        if tg_ok:
            items.append(
                DiagnosticItem(
                    key="telegram",
                    label="Telegram",
                    status="ok",
                    detail=f"OK (@{uname})",
                )
            )
        else:
            items.append(
                DiagnosticItem(
                    key="telegram",
                    label="Telegram",
                    status="error",
                    detail=redact_text(str(last_err))[:100],
                )
            )

    # 6. LLM (agy.exe / CLI)
    if not cfg.llm.enabled:
        items.append(
            DiagnosticItem(
                key="llm",
                label="LLM (ИИ-агент)",
                status="disabled",
                detail="Отключён (режим 0 токенов)",
            )
        )
    elif cfg.llm.provider == "mock":
        items.append(
            DiagnosticItem(
                key="llm",
                label="LLM (ИИ-агент)",
                status="ok",
                detail="Mock (0 токенов)",
            )
        )
    else:
        adapter = CLIAdapter(command=cfg.llm.cli_command, timeout_seconds=cfg.llm.timeout_seconds)
        exe = adapter.resolve_executable()
        items.append(
            DiagnosticItem(
                key="llm",
                label="LLM (ИИ-агент)",
                status="ok" if exe else "warn",
                detail=f"Найден ({exe.name})" if exe else f"Не найден: {cfg.llm.cli_command}",
            )
        )

    # 7. Background scheduler (Windows Task Scheduler / Linux systemd / macOS launchd)
    items.append(_check_scheduled_tasks(root_dir))
    return items
