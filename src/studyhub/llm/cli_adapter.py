"""Cross-platform subprocess LLM adapter passing prompts strictly via UTF-8 stdin."""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from studyhub.llm.base import BaseLLMAdapter, LLMError, LLMTimeoutError
from studyhub.logging_setup import redact_text
from studyhub.utils import strip_ansi, windows_no_window_flags

logger = logging.getLogger("studyhub.llm.cli")


def _split_command(command: str) -> list[str]:
    """Split CLI command string while preserving Windows paths containing backslashes."""
    raw = command.strip()
    if not raw:
        raise LLMError("LLM cli_command is empty.")
    if sys.platform == "win32":
        parts = shlex.split(raw, posix=False)
        cleaned: list[str] = []
        for token in parts:
            if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
                cleaned.append(token[1:-1])
            else:
                cleaned.append(token)
        return cleaned
    return shlex.split(raw, posix=True)


def _normalize_argv(
    executable: str,
    args: list[str],
    *,
    timeout_seconds: int,
) -> list[str]:
    """Normalize known agent CLIs so prompts are always read reliably from UTF-8 stdin.

    Verified on Windows 10 for `agy.exe`:
    `-p` / `--print` expects an inline argument and ignores stdin (even `-p -`),
    whereas `--input-format text --output-format text --disable-slash-commands`
    reads the full UTF-8 prompt from stdin cleanly and exits with code 0.
    """
    stem = Path(executable.replace("\\", "/")).stem.lower()

    if stem == "agy":
        normalized: list[str] = []
        idx = 0
        while idx < len(args):
            tok = args[idx]
            # Strip bare `-p` / `--print` / `--prompt` when used as a stdin mode indicator.
            if tok in ("-p", "--print", "--prompt") and (
                idx + 1 >= len(args) or args[idx + 1].startswith("-")
            ):
                idx += 1
                continue
            normalized.append(tok)
            idx += 1

        if "--input-format" not in normalized:
            normalized.extend(["--input-format", "text"])
        if "--output-format" not in normalized:
            normalized.extend(["--output-format", "text"])
        if "--disable-slash-commands" not in normalized:
            normalized.append("--disable-slash-commands")
        if "--print-timeout" not in normalized:
            normalized.extend(["--print-timeout", f"{timeout_seconds}s"])
        return [executable, *normalized]

    if stem == "codex":
        normalized = list(args)
        if "exec" in normalized and "-" not in normalized:
            normalized.append("-")
        return [executable, *normalized]

    # `claude -p` and arbitrary custom executables read UTF-8 stdin directly.
    return [executable, *args]


def _extra_posix_bin_dirs(home_dir: Path | None = None) -> tuple[Path, ...]:
    """Common user/Homebrew CLI bin directories not always present in launchd/systemd PATH."""
    home = home_dir or Path.home()
    return (
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
        home / ".local" / "bin",
        home / ".npm-global" / "bin",
    )


class CLIAdapter(BaseLLMAdapter):
    """Runs an external LLM CLI (`agy -p`, `claude -p`, `codex exec`, etc.) via UTF-8 stdin."""

    def __init__(
        self,
        *,
        command: str,
        timeout_seconds: int = 120,
        cwd: Path | None = None,
    ) -> None:
        self.command = command
        self.timeout_seconds = timeout_seconds
        self.cwd = cwd

    def resolve_executable(self) -> Path | None:
        """Resolve the configured CLI executable via explicit path, PATH, or POSIX bin dirs."""
        tokens = _split_command(self.command)
        first = tokens[0]
        candidate = Path(first)
        if candidate.is_file():
            return candidate.resolve()
        found = shutil.which(first)
        if found:
            return Path(found).resolve()
        if sys.platform != "win32" and "/" not in first and "\\" not in first:
            for directory in _extra_posix_bin_dirs():
                probe = directory / first
                if probe.is_file() and os.access(probe, os.X_OK):
                    return probe.resolve()
        return None

    def build_argv(self, *, timeout_seconds: int | None = None) -> list[str]:
        """Resolve executable and build normalized argv list (never embedding the prompt)."""
        tokens = _split_command(self.command)
        resolved = self.resolve_executable()
        if resolved is None:
            raise LLMError(
                f"LLM CLI executable '{tokens[0]}' not found in PATH. "
                "Install it or set llm.provider='mock' / pass --no-llm."
            )
        effective_timeout = timeout_seconds or self.timeout_seconds
        return _normalize_argv(str(resolved), tokens[1:], timeout_seconds=effective_timeout)

    def complete(self, prompt: str, *, timeout_seconds: int | None = None) -> str:
        effective_timeout = timeout_seconds or self.timeout_seconds
        argv = self.build_argv(timeout_seconds=effective_timeout)

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        logger.debug("Invoking LLM CLI (%s) with %d-char UTF-8 stdin", argv[0], len(prompt))
        try:
            completed = subprocess.run(
                argv,
                input=prompt,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=effective_timeout,
                shell=False,
                cwd=str(self.cwd) if self.cwd else None,
                env=env,
                creationflags=windows_no_window_flags(),
            )
        except subprocess.TimeoutExpired as exc:
            raise LLMTimeoutError(
                f"LLM CLI timed out after {effective_timeout}s ({Path(argv[0]).name})."
            ) from exc
        except OSError as exc:
            raise LLMError(f"Failed to launch LLM CLI: {redact_text(str(exc))}") from exc

        stdout = strip_ansi(completed.stdout or "").strip()
        stderr = strip_ansi(completed.stderr or "").strip()

        if completed.returncode != 0:
            err_preview = redact_text(stderr or stdout)[:400]
            raise LLMError(
                f"LLM CLI exited with code {completed.returncode}: {err_preview}"
            )
        if not stdout:
            raise LLMError("LLM CLI succeeded but produced empty stdout.")
        return stdout
