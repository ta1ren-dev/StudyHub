"""Cross-cutting utilities: atomic file writes, NTFS sanitization, platform helpers."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import yaml

_NTFS_INVALID_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_ANSI_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def windows_no_window_flags() -> int:
    """Return CREATE_NO_WINDOW on Windows so subprocesses never flash a console window."""
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


def get_launcher_name(platform: str | None = None) -> str:
    """Return the generated desktop launcher filename for the current (or given) OS."""
    plat = platform or sys.platform
    if plat == "win32":
        return "StudyHub.lnk"
    if plat == "darwin":
        return "StudyHub.command"
    if plat.startswith("linux"):
        return "StudyHub.desktop"
    return "studyhub ui"


def get_setup_script_hint(platform: str | None = None) -> str:
    """Return the platform-appropriate 1-click setup script path for user guidance."""
    plat = platform or sys.platform
    if plat == "win32":
        return r"scripts\setup.bat"
    if plat == "darwin":
        return "scripts/setup.command"
    if plat.startswith("linux"):
        return "scripts/setup.sh"
    return "pip install -e ."


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI/OSC escape sequences from CLI output."""
    return _ANSI_RE.sub("", text)


def sanitize_ntfs_name(
    name: str,
    *,
    max_length: int = 120,
    fallback: str = "unnamed",
) -> str:
    """Sanitize a directory or course name for Windows NTFS filesystems."""
    cleaned = _NTFS_INVALID_RE.sub("_", name)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback

    stem_upper = cleaned.split(".")[0].upper()
    if stem_upper in _WINDOWS_RESERVED_NAMES:
        cleaned = f"_{cleaned}"

    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length].rstrip(" .")
    return cleaned or fallback


def sanitize_ntfs_filename(
    filename: str,
    *,
    max_length: int = 150,
    fallback: str = "file",
) -> str:
    """Sanitize a filename for Windows NTFS while preserving its file extension."""
    raw = filename.strip()
    if not raw:
        return fallback

    p = Path(raw)
    suffix = _NTFS_INVALID_RE.sub("", p.suffix).strip(" ")
    if suffix == ".":
        suffix = ""
    stem_raw = p.stem if suffix else raw
    max_stem = max(16, max_length - len(suffix))
    stem = sanitize_ntfs_name(stem_raw, max_length=max_stem, fallback=fallback)
    return f"{stem}{suffix}"


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> Path:
    """Atomically write UTF-8 text via a sibling temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp_path.open("w", encoding=encoding, newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise
    return path


def atomic_write_json(path: Path, data: Any, *, indent: int = 2) -> Path:
    """Atomically serialize JSON with UTF-8 encoding and trailing newline."""
    payload = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    return atomic_write_text(path, payload, encoding="utf-8")


def atomic_write_yaml(path: Path, data: Any) -> Path:
    """Atomically serialize YAML with UTF-8 encoding and preserved key order."""
    payload = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    return atomic_write_text(path, payload, encoding="utf-8")
