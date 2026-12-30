"""Zero-token GitHub update checker and safe updater (git pull --ff-only or ZIP overlay)."""

from __future__ import annotations

import contextlib
import io
import logging
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel

from studyhub.logging_setup import redact_text
from studyhub.utils import atomic_write_text, get_setup_script_hint, windows_no_window_flags

logger = logging.getLogger("studyhub.updater")

# Top-level files/directories that ZIP updates MUST NEVER touch, overwrite, or delete.
# Matched case-insensitively on Windows NTFS; state/*.example.yaml templates are still updatable.
PROTECTED_USER_PATHS: frozenset[str] = frozenset(
    {
        ".env",
        "config.yaml",
        "config.local.yaml",
        "state",
        "courses",
        "output",
        ".venv",
        "venv",
        ".git",
        "StudyHub.lnk",
        "StudyHub.command",
        "StudyHub.desktop",
    }
)
_PROTECTED_USER_PATHS_LOWER: frozenset[str] = frozenset(p.lower() for p in PROTECTED_USER_PATHS)

_LOCKED_FILE_MARKERS: tuple[str, ...] = (
    "winerror 5",
    "winerror 32",
    "permissionerror",
    "access is denied",
    "отказано в доступе",
    "being used by another process",
    "занят другим процессом",
)


class UpdateError(RuntimeError):
    """Raised when GitHub version check or update installation fails."""


class UpdateCheckResult(BaseModel):
    """Structured result of checking GitHub for a newer StudyHub commit."""

    repo: str
    branch: str
    install_mode: Literal["git", "zip"]
    local_sha: str | None = None
    remote_sha: str | None = None
    remote_date: str | None = None
    remote_message: str = ""
    update_available: bool = False
    html_url: str | None = None


class UpdateApplyResult(BaseModel):
    """Outcome of applying a StudyHub update (git pull or safe ZIP overlay + pip install)."""

    method: Literal["git", "zip"]
    updated: bool
    new_sha: str | None = None
    files_updated: int = 0
    reinstalled: bool = False
    message: str = ""


def _find_git_executable() -> str | None:
    found = shutil.which("git")
    if found:
        return found
    candidates = (
        (
            Path(r"C:\Program Files\Git\cmd\git.exe"),
            Path(r"C:\Program Files (x86)\Git\cmd\git.exe"),
        )
        if sys.platform == "win32"
        else (
            Path("/opt/homebrew/bin/git"),
            Path("/usr/local/bin/git"),
            Path("/usr/bin/git"),
        )
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def _run_hidden(
    cmd: list[str], *, cwd: Path, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    startupinfo = None
    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0
    return subprocess.run(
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


def get_local_install_info(root_dir: Path) -> tuple[str | None, Literal["git", "zip"]]:
    """Return (local_commit_sha_or_none, install_mode) for the current workspace."""
    git_exe = _find_git_executable()
    if (root_dir / ".git").exists() and git_exe:
        try:
            proc = _run_hidden([git_exe, "rev-parse", "HEAD"], cwd=root_dir, timeout=15)
            if proc.returncode == 0:
                sha = proc.stdout.strip()
                if sha:
                    return sha, "git"
        except Exception as exc:
            logger.debug("git rev-parse failed: %s", exc)

    marker = root_dir / "state" / "installed_commit.txt"
    if marker.is_file():
        sha = marker.read_text(encoding="utf-8").strip()
        if sha:
            return sha, "zip"
    return None, "zip"


def check_github_update(
    root_dir: Path,
    *,
    repo: str,
    branch: str = "main",
    timeout_seconds: float = 15.0,
    client: httpx.Client | None = None,
    baseline_missing_zip: bool = True,
) -> UpdateCheckResult:
    """Compare local StudyHub commit SHA with latest commit on GitHub (0 LLM tokens)."""
    clean_repo = repo.strip().strip("/")
    if not clean_repo or "/" not in clean_repo:
        raise UpdateError(f"Invalid GitHub repo '{repo}': expected 'owner/repo'.")

    local_sha, mode = get_local_install_info(root_dir)
    api_url = f"https://api.github.com/repos/{clean_repo}/commits/{branch}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "StudyHub-Updater",
    }

    owns = client is None
    req_timeout = httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds))
    hc = client or httpx.Client(follow_redirects=True, timeout=req_timeout)
    try:
        resp = hc.get(api_url, headers=headers, timeout=req_timeout)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        raise UpdateError(
            f"Failed checking GitHub updates ({clean_repo}): {redact_text(str(exc))}"
        ) from exc
    finally:
        if owns:
            hc.close()

    remote_sha = str(data.get("sha") or "").strip() or None
    commit_obj = data.get("commit") if isinstance(data.get("commit"), dict) else {}
    committer = commit_obj.get("committer") if isinstance(commit_obj.get("committer"), dict) else {}
    remote_date = str(committer.get("date") or "").strip() or None
    raw_msg = str(commit_obj.get("message") or "").strip()
    first_line = raw_msg.splitlines()[0] if raw_msg else ""
    html_url = str(data.get("html_url") or "").strip() or f"https://github.com/{clean_repo}"

    if mode == "zip" and local_sha is None and remote_sha and baseline_missing_zip:
        # Fresh ZIP download without state/installed_commit.txt: record remote SHA as baseline
        # so the very first check does not fire a false "update available" notification.
        atomic_write_text(root_dir / "state" / "installed_commit.txt", remote_sha + "\n")
        local_sha = remote_sha

    update_available = bool(remote_sha and (local_sha is None or local_sha != remote_sha))
    return UpdateCheckResult(
        repo=clean_repo,
        branch=branch,
        install_mode=mode,
        local_sha=local_sha,
        remote_sha=remote_sha,
        remote_date=remote_date,
        remote_message=first_line[:160],
        update_available=update_available,
        html_url=html_url,
    )


def _is_protected_rel_path(rel_path: Path) -> bool:
    if not rel_path.parts:
        return True
    if ".." in rel_path.parts:
        return True
    top_low = rel_path.parts[0].lower()
    # Allow updating committed example templates under state/ while protecting all runtime state.
    if top_low == "state":
        return not (len(rel_path.parts) == 2 and rel_path.name.lower().endswith(".example.yaml"))
    if top_low in _PROTECTED_USER_PATHS_LOWER:
        return True
    if top_low.startswith(".env") and top_low != ".env.example":
        return True
    return rel_path.name.lower().endswith(".plan.json")


def _reinstall_editable_package(root_dir: Path) -> None:
    pip_proc = _run_hidden(
        [sys.executable, "-m", "pip", "install", "-e", "."],
        cwd=root_dir,
        timeout=240,
    )
    if pip_proc.returncode != 0:
        combined = f"{pip_proc.stderr or ''}\n{pip_proc.stdout or ''}"
        low = combined.lower()
        if any(marker in low for marker in _LOCKED_FILE_MARKERS):
            setup_hint = get_setup_script_hint()
            raise UpdateError(
                "Код обновлён, но файлы зависимостей заняты работающим процессом: "
                f"закрой StudyHub и запусти {setup_hint}."
            )
        raise UpdateError(f"pip install -e . failed: {redact_text(combined.strip()[:400])}")


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Write bytes to a same-directory temporary file and atomically replace dest."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_name(f".{dest.name}.tmp")
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise


def _extract_safe_zip_overlay(zip_bytes: bytes, root_dir: Path) -> int:
    """Extract GitHub branch ZIP over root_dir while strictly skipping protected user files."""
    resolved_root = root_dir.resolve()
    updated_count = 0

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            raw_parts = Path(info.filename).parts
            # GitHub archive zips always wrap contents inside `<repo>-<branch>/...`
            if len(raw_parts) <= 1:
                continue
            rel_path = Path(*raw_parts[1:])
            if _is_protected_rel_path(rel_path):
                continue

            dest = (resolved_root / rel_path).resolve()
            try:
                dest.relative_to(resolved_root)
            except ValueError:
                continue

            _atomic_write_bytes(dest, zf.read(info.filename))
            if (
                rel_path.parts
                and rel_path.parts[0].lower() == "scripts"
                and rel_path.suffix.lower() in (".sh", ".command")
            ):
                with contextlib.suppress(OSError):
                    os.chmod(dest, 0o755)
            updated_count += 1

    return updated_count


def apply_github_update(
    root_dir: Path,
    *,
    repo: str,
    branch: str = "main",
    reinstall: bool = True,
    remote_sha: str | None = None,
    client: httpx.Client | None = None,
    zip_bytes: bytes | None = None,
) -> UpdateApplyResult:
    """Apply latest StudyHub code from GitHub via git pull --ff-only or safe ZIP overlay."""
    clean_repo = repo.strip().strip("/")
    _local_sha, mode = get_local_install_info(root_dir)
    git_exe = _find_git_executable()

    if mode == "git" and git_exe and zip_bytes is None:
        proc = _run_hidden(
            [git_exe, "pull", "--ff-only", "origin", branch],
            cwd=root_dir,
            timeout=120,
        )
        if proc.returncode != 0:
            err = redact_text((proc.stderr or proc.stdout or "").strip()[:400])
            raise UpdateError(f"git pull --ff-only failed: {err}")
        new_sha, _ = get_local_install_info(root_dir)
        out_low = proc.stdout.lower()
        changed = "already up to date" not in out_low and "уже обновлено" not in out_low
        reinstalled = False
        if reinstall:
            _reinstall_editable_package(root_dir)
            reinstalled = True
        return UpdateApplyResult(
            method="git",
            updated=changed,
            new_sha=new_sha,
            reinstalled=reinstalled,
            message=proc.stdout.strip()[:240] or "Git pull completed.",
        )

    # ZIP overlay fallback (for classmates who downloaded StudyHub without Git)
    archive_bytes = zip_bytes
    if archive_bytes is None:
        zip_url = f"https://github.com/{clean_repo}/archive/refs/heads/{branch}.zip"
        owns = client is None
        dl_timeout = httpx.Timeout(60.0, connect=10.0)
        hc = client or httpx.Client(follow_redirects=True, timeout=dl_timeout)
        try:
            resp = hc.get(zip_url, headers={"User-Agent": "StudyHub-Updater"}, timeout=dl_timeout)
            resp.raise_for_status()
            archive_bytes = resp.content
        except Exception as exc:
            raise UpdateError(
                f"Failed downloading GitHub ZIP ({clean_repo}): {redact_text(str(exc))}"
            ) from exc
        finally:
            if owns:
                hc.close()

    count = _extract_safe_zip_overlay(archive_bytes, root_dir)
    if remote_sha:
        atomic_write_text(root_dir / "state" / "installed_commit.txt", remote_sha + "\n")

    reinstalled = False
    if reinstall:
        _reinstall_editable_package(root_dir)
        reinstalled = True

    return UpdateApplyResult(
        method="zip",
        updated=count > 0,
        new_sha=remote_sha,
        files_updated=count,
        reinstalled=reinstalled,
        message=f"Updated {count} code file(s) from GitHub ZIP (user files preserved).",
    )
