"""Cross-platform background scheduler (Windows Task Scheduler, Linux systemd, macOS launchd)."""

from __future__ import annotations

import contextlib
import logging
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel

from studyhub.logging_setup import redact_text
from studyhub.utils import atomic_write_text, windows_no_window_flags

logger = logging.getLogger("studyhub.scheduler")

MONITOR_TASK_NAME = "StudyHub-Monitor"
DIGEST_TASK_NAME = "StudyHub-MorningDigest"

SYSTEMD_MONITOR_SERVICE = "studyhub-monitor.service"
SYSTEMD_MONITOR_TIMER = "studyhub-monitor.timer"
SYSTEMD_DIGEST_SERVICE = "studyhub-digest.service"
SYSTEMD_DIGEST_TIMER = "studyhub-digest.timer"

LAUNCHD_MONITOR_LABEL = "dev.studyhub.monitor"
LAUNCHD_DIGEST_LABEL = "dev.studyhub.digest"
LAUNCHD_MONITOR_PLIST = f"{LAUNCHD_MONITOR_LABEL}.plist"
LAUNCHD_DIGEST_PLIST = f"{LAUNCHD_DIGEST_LABEL}.plist"

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

SchedulerBackend = Literal["windows_task_scheduler", "systemd", "launchd", "unsupported"]


class BackgroundTasksStatus(BaseModel):
    """Unified status of StudyHub background jobs across supported platforms."""

    backend: SchedulerBackend
    label: str
    available: bool = True
    monitor_active: bool = False
    digest_active: bool = False
    detail: str = ""

    @property
    def is_active(self) -> bool:
        return self.monitor_active or self.digest_active

    @property
    def both_active(self) -> bool:
        return self.monitor_active and self.digest_active


class SchedulerResult(BaseModel):
    """Result of installing or uninstalling StudyHub background tasks."""

    ok: bool
    backend: SchedulerBackend
    message: str


def get_scheduler_display_name(platform: str | None = None) -> str:
    """Return human-readable Russian name for the OS background scheduler."""
    plat = platform or sys.platform
    if plat == "win32":
        return "Планировщик Windows"
    if plat == "darwin":
        return "launchd (фон)"
    if plat.startswith("linux"):
        return "systemd (фон)"
    return "Фоновый планировщик"


def parse_digest_hhmm(digest_time: str) -> tuple[int, int]:
    """Validate and parse HH:MM 24-hour time string into (hour, minute)."""
    cleaned = digest_time.strip()
    if not _HHMM_RE.match(cleaned):
        raise ValueError(f"Invalid digest_time '{digest_time}': expected HH:MM (24-hour format).")
    hour_s, minute_s = cleaned.split(":")
    return int(hour_s), int(minute_s)


def _format_path(path: Path | PurePosixPath) -> str:
    if isinstance(path, Path):
        return str(path.resolve())
    return str(path)


def _join_path_like(base: Path | PurePosixPath, *parts: str) -> Path | PurePosixPath:
    result: Path | PurePosixPath = base
    for part in parts:
        result = result / part
    return result


def resolve_background_python(
    root_dir: Path | PurePosixPath,
    *,
    platform: str | None = None,
) -> Path | PurePosixPath:
    """Resolve the venv Python executable suitable for headless background execution."""
    plat = platform or sys.platform
    if plat == "win32":
        if isinstance(root_dir, Path):
            cand = root_dir.resolve() / ".venv" / "Scripts" / "pythonw.exe"
            if cand.is_file():
                return cand
            exe = Path(sys.executable)
            pyw = exe.with_name("pythonw.exe")
            return pyw if pyw.is_file() else exe
        return _join_path_like(root_dir, ".venv", "Scripts", "pythonw.exe")

    if isinstance(root_dir, PurePosixPath):
        return root_dir / ".venv" / "bin" / "python"

    resolved_root = root_dir.resolve()
    for name in ("python", "python3"):
        cand = resolved_root / ".venv" / "bin" / name
        if cand.is_file():
            return cand
    if platform is None and sys.platform != "win32":
        return Path(sys.executable)
    return resolved_root / ".venv" / "bin" / "python"


def _resolve_home_str(home_dir: Path | PurePosixPath | None) -> str:
    if home_dir is not None:
        return _format_path(home_dir).rstrip("/\\")
    return str(Path.home()).rstrip("/\\")


def _systemd_escape_value(value: str) -> str:
    """Escape systemd '%' specifiers inside plain unit directives like WorkingDirectory."""
    return value.replace("%", "%%")


def _systemd_quote_exec_arg(arg: str) -> str:
    """Quote an ExecStart argument for systemd so spaces, quotes, and '%' are safe."""
    escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def render_systemd_units(
    root_dir: Path | PurePosixPath,
    *,
    interval_minutes: int = 15,
    digest_time: str = "07:30",
    python_exe: Path | PurePosixPath | None = None,
    home_dir: Path | PurePosixPath | None = None,
) -> dict[str, str]:
    """Render Linux systemd --user .service and .timer unit files for StudyHub."""
    if interval_minutes < 1:
        raise ValueError("interval_minutes must be >= 1.")
    hour, minute = parse_digest_hhmm(digest_time)

    root_str = _format_path(root_dir)
    py_path = python_exe if python_exe is not None else resolve_background_python(
        root_dir, platform="linux"
    )
    py_str = _format_path(py_path)
    home_str = _resolve_home_str(home_dir)
    path_env = f"{home_str}/.local/bin:{home_str}/.npm-global/bin:/usr/local/bin:/usr/bin:/bin"

    wd_escaped = _systemd_escape_value(root_str)
    exec_py = _systemd_quote_exec_arg(py_str)
    env_path_escaped = _systemd_escape_value(path_env).replace('"', '\\"')
    pass_env = "DISPLAY WAYLAND_DISPLAY XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS"

    monitor_service = (
        "[Unit]\n"
        "Description=StudyHub Event-Driven Monitor (0 tokens when idle)\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={wd_escaped}\n"
        f"ExecStart={exec_py} -m studyhub monitor run\n"
        "Environment=PYTHONUTF8=1\n"
        f'Environment="PATH={env_path_escaped}"\n'
        f"PassEnvironment={pass_env}\n"
    )

    monitor_timer = (
        "[Unit]\n"
        f"Description=Run StudyHub Monitor every {interval_minutes} minutes\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=1min\n"
        f"OnUnitActiveSec={interval_minutes}min\n"
        "Persistent=true\n"
        f"Unit={SYSTEMD_MONITOR_SERVICE}\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )

    digest_service = (
        "[Unit]\n"
        "Description=StudyHub 0-Token Morning Digest\n"
        "After=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={wd_escaped}\n"
        f"ExecStart={exec_py} -m studyhub digest\n"
        "Environment=PYTHONUTF8=1\n"
        f'Environment="PATH={env_path_escaped}"\n'
        f"PassEnvironment={pass_env}\n"
    )

    digest_timer = (
        "[Unit]\n"
        f"Description=Run StudyHub Morning Digest daily at {hour:02d}:{minute:02d}\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00\n"
        "Persistent=true\n"
        f"Unit={SYSTEMD_DIGEST_SERVICE}\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )

    return {
        SYSTEMD_MONITOR_SERVICE: monitor_service,
        SYSTEMD_MONITOR_TIMER: monitor_timer,
        SYSTEMD_DIGEST_SERVICE: digest_service,
        SYSTEMD_DIGEST_TIMER: digest_timer,
    }


def render_crontab_snippet(
    root_dir: Path | PurePosixPath,
    *,
    interval_minutes: int = 15,
    digest_time: str = "07:30",
    python_exe: Path | PurePosixPath | None = None,
) -> str:
    """Render ready-to-paste `crontab -e` fallback lines when systemd --user is unavailable."""
    if interval_minutes < 1:
        raise ValueError("interval_minutes must be >= 1.")
    hour, minute = parse_digest_hhmm(digest_time)
    root_str = _format_path(root_dir).replace('"', '\\"')
    py_path = python_exe if python_exe is not None else resolve_background_python(
        root_dir, platform="linux"
    )
    py_str = _format_path(py_path).replace('"', '\\"')
    if interval_minutes < 60:
        mon_schedule = f"*/{interval_minutes} * * * *"
    else:
        hours = interval_minutes // 60
        if hours <= 1:
            mon_schedule = "0 * * * *"
        elif hours < 24:
            mon_schedule = f"0 */{hours} * * *"
        else:
            mon_schedule = "0 0 * * *"
    mon_line = (
        f'{mon_schedule} cd "{root_str}" && PYTHONUTF8=1 '
        f'"{py_str}" -m studyhub monitor run'
    )
    dig_line = (
        f'{minute} {hour} * * * cd "{root_str}" && PYTHONUTF8=1 '
        f'"{py_str}" -m studyhub digest'
    )
    return f"# StudyHub BEGIN\n{mon_line}\n{dig_line}\n# StudyHub END"


def build_launchd_plists(
    root_dir: Path | PurePosixPath,
    *,
    interval_minutes: int = 15,
    digest_time: str = "07:30",
    python_exe: Path | PurePosixPath | None = None,
    home_dir: Path | PurePosixPath | None = None,
) -> dict[str, bytes]:
    """Build macOS launchd LaunchAgent XML plists via stdlib plistlib."""
    if interval_minutes < 1:
        raise ValueError("interval_minutes must be >= 1.")
    hour, minute = parse_digest_hhmm(digest_time)

    root_str = _format_path(root_dir)
    py_path = python_exe if python_exe is not None else resolve_background_python(
        root_dir, platform="darwin"
    )
    py_str = _format_path(py_path)
    home_str = _resolve_home_str(home_dir)
    env_vars = {
        "PYTHONUTF8": "1",
        "PATH": f"/opt/homebrew/bin:/usr/local/bin:{home_str}/.local/bin:/usr/bin:/bin",
    }

    state_base = _join_path_like(root_dir, "state")
    monitor_out = _format_path(_join_path_like(state_base, "launchd_monitor.out.log"))
    monitor_err = _format_path(_join_path_like(state_base, "launchd_monitor.err.log"))
    digest_out = _format_path(_join_path_like(state_base, "launchd_digest.out.log"))
    digest_err = _format_path(_join_path_like(state_base, "launchd_digest.err.log"))

    monitor_dict = {
        "Label": LAUNCHD_MONITOR_LABEL,
        "ProgramArguments": [py_str, "-m", "studyhub", "monitor", "run"],
        "WorkingDirectory": root_str,
        "StartInterval": int(interval_minutes) * 60,
        "RunAtLoad": True,
        "EnvironmentVariables": env_vars,
        "StandardOutPath": monitor_out,
        "StandardErrorPath": monitor_err,
    }
    digest_dict = {
        "Label": LAUNCHD_DIGEST_LABEL,
        "ProgramArguments": [py_str, "-m", "studyhub", "digest"],
        "WorkingDirectory": root_str,
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "EnvironmentVariables": env_vars,
        "StandardOutPath": digest_out,
        "StandardErrorPath": digest_err,
    }

    return {
        LAUNCHD_MONITOR_PLIST: plistlib.dumps(monitor_dict, fmt=plistlib.FMT_XML),
        LAUNCHD_DIGEST_PLIST: plistlib.dumps(digest_dict, fmt=plistlib.FMT_XML),
    }


def _resolve_uid(uid: int | None = None) -> int:
    if uid is not None:
        return uid
    getuid_fn = getattr(os, "getuid", None)
    if callable(getuid_fn):
        return int(getuid_fn())
    raise RuntimeError("os.getuid() is unavailable on this platform; pass uid explicitly.")


def _find_powershell() -> str | None:
    return shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")


def _find_schtasks() -> str | None:
    return shutil.which("schtasks.exe") or shutil.which("schtasks")


def _find_systemctl() -> str | None:
    return shutil.which("systemctl")


def _find_launchctl() -> str | None:
    found = shutil.which("launchctl")
    if found:
        return found
    default_bin = Path("/bin/launchctl")
    return str(default_bin) if default_bin.is_file() else None


def _run_scheduler_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    timeout: int = 60,
) -> tuple[int, str]:
    """Run an OS scheduler command hidden on Windows, returning (returncode, redacted_output)."""
    startupinfo = None
    if sys.platform == "win32":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = 0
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
    combined = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
    return proc.returncode, redact_text(combined)


# ------------------------------------------------------------------------------
# Windows 10 / 11 backend (scripts/install_tasks.ps1 + schtasks.exe)
# ------------------------------------------------------------------------------


def _install_windows(
    root_dir: Path, *, interval_minutes: int, digest_time: str
) -> SchedulerResult:
    ps = _find_powershell()
    if not ps:
        return SchedulerResult(
            ok=False,
            backend="windows_task_scheduler",
            message="Не найден powershell.exe / pwsh для регистрации задач Планировщика Windows.",
        )
    script = root_dir.resolve() / "scripts" / "install_tasks.ps1"
    if not script.is_file():
        return SchedulerResult(
            ok=False,
            backend="windows_task_scheduler",
            message=f"Не найден скрипт {script}.",
        )
    code, out = _run_scheduler_cmd(
        [
            ps,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-MonitorIntervalMinutes",
            str(interval_minutes),
            "-DigestTime",
            digest_time,
        ],
        cwd=root_dir,
        timeout=60,
    )
    return SchedulerResult(
        ok=code == 0,
        backend="windows_task_scheduler",
        message=out or (
            "Задачи Планировщика Windows зарегистрированы."
            if code == 0
            else f"install_tasks.ps1 exit={code}"
        ),
    )


def _uninstall_windows(root_dir: Path) -> SchedulerResult:
    ps = _find_powershell()
    if not ps:
        return SchedulerResult(
            ok=False,
            backend="windows_task_scheduler",
            message="Не найден powershell.exe / pwsh для удаления задач Планировщика Windows.",
        )
    script = root_dir.resolve() / "scripts" / "install_tasks.ps1"
    if not script.is_file():
        return SchedulerResult(
            ok=False,
            backend="windows_task_scheduler",
            message=f"Не найден скрипт {script}.",
        )
    code, out = _run_scheduler_cmd(
        [
            ps,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-Uninstall",
        ],
        cwd=root_dir,
        timeout=60,
    )
    return SchedulerResult(
        ok=code == 0,
        backend="windows_task_scheduler",
        message=out or (
            "Задачи Планировщика Windows удалены."
            if code == 0
            else f"install_tasks.ps1 -Uninstall exit={code}"
        ),
    )


def _status_windows(root_dir: Path) -> BackgroundTasksStatus:
    label = get_scheduler_display_name("win32")
    schtasks = _find_schtasks()
    if not schtasks:
        return BackgroundTasksStatus(
            backend="windows_task_scheduler",
            label=label,
            available=False,
            detail="schtasks.exe не найден",
        )
    found: list[str] = []
    for task_name in (MONITOR_TASK_NAME, DIGEST_TASK_NAME):
        try:
            code, _ = _run_scheduler_cmd(
                [schtasks, "/query", "/tn", task_name], cwd=root_dir, timeout=10
            )
            if code == 0:
                found.append(task_name)
        except Exception:
            continue
    mon_on = MONITOR_TASK_NAME in found
    dig_on = DIGEST_TASK_NAME in found
    if mon_on and dig_on:
        detail = "Активен (Monitor + Digest)"
    elif found:
        detail = f"Частично ({found[0]})"
    else:
        detail = "Не активирован"
    return BackgroundTasksStatus(
        backend="windows_task_scheduler",
        label=label,
        available=True,
        monitor_active=mon_on,
        digest_active=dig_on,
        detail=detail,
    )


# ------------------------------------------------------------------------------
# Linux backend (systemd --user + crontab fallback guidance)
# ------------------------------------------------------------------------------


def _systemd_unavailable_message(
    root_dir: Path,
    *,
    interval_minutes: int,
    digest_time: str,
    python_exe: Path | PurePosixPath | None,
    reason: str,
) -> str:
    snippet = render_crontab_snippet(
        root_dir,
        interval_minutes=interval_minutes,
        digest_time=digest_time,
        python_exe=python_exe,
    )
    return (
        f"systemd --user недоступен ({reason}).\n"
        "Добавь эти строки вручную через `crontab -e`:\n\n"
        f"{snippet}"
    )


def _install_systemd(
    root_dir: Path,
    *,
    interval_minutes: int,
    digest_time: str,
    python_exe: Path | PurePosixPath | None = None,
    home_dir: Path | None = None,
    systemd_dir: Path | None = None,
) -> SchedulerResult:
    systemctl = _find_systemctl()
    if not systemctl:
        return SchedulerResult(
            ok=False,
            backend="systemd",
            message=_systemd_unavailable_message(
                root_dir,
                interval_minutes=interval_minutes,
                digest_time=digest_time,
                python_exe=python_exe,
                reason="команда systemctl не найдена",
            ),
        )

    probe_code, probe_out = _run_scheduler_cmd(
        [systemctl, "--user", "show-environment"], cwd=root_dir, timeout=15
    )
    if probe_code != 0:
        return SchedulerResult(
            ok=False,
            backend="systemd",
            message=_systemd_unavailable_message(
                root_dir,
                interval_minutes=interval_minutes,
                digest_time=digest_time,
                python_exe=python_exe,
                reason=probe_out or f"systemctl --user exit={probe_code}",
            ),
        )

    target_home = home_dir or Path.home()
    target_dir = systemd_dir or (target_home / ".config" / "systemd" / "user")
    target_dir.mkdir(parents=True, exist_ok=True)

    units = render_systemd_units(
        root_dir,
        interval_minutes=interval_minutes,
        digest_time=digest_time,
        python_exe=python_exe,
        home_dir=target_home,
    )
    for filename, content in units.items():
        atomic_write_text(target_dir / filename, content, encoding="utf-8")

    code_reload, out_reload = _run_scheduler_cmd(
        [systemctl, "--user", "daemon-reload"], cwd=root_dir, timeout=30
    )
    if code_reload != 0:
        return SchedulerResult(
            ok=False,
            backend="systemd",
            message=out_reload or f"systemctl --user daemon-reload exit={code_reload}",
        )

    code_en, out_en = _run_scheduler_cmd(
        [systemctl, "--user", "enable", "--now", SYSTEMD_MONITOR_TIMER, SYSTEMD_DIGEST_TIMER],
        cwd=root_dir,
        timeout=30,
    )
    if code_en != 0:
        return SchedulerResult(
            ok=False,
            backend="systemd",
            message=out_en or f"systemctl --user enable --now exit={code_en}",
        )

    # Restart active timers so updated intervals/OnCalendar schedules apply immediately.
    _run_scheduler_cmd(
        [systemctl, "--user", "restart", SYSTEMD_MONITOR_TIMER, SYSTEMD_DIGEST_TIMER],
        cwd=root_dir,
        timeout=30,
    )

    return SchedulerResult(
        ok=True,
        backend="systemd",
        message=(
            f"Таймеры systemd --user активированы ({target_dir}): "
            f"{SYSTEMD_MONITOR_TIMER} (каждые {interval_minutes} мин), "
            f"{SYSTEMD_DIGEST_TIMER} (ежедневно в {digest_time})."
        ),
    )


def _uninstall_systemd(
    root_dir: Path,
    *,
    home_dir: Path | None = None,
    systemd_dir: Path | None = None,
) -> SchedulerResult:
    systemctl = _find_systemctl()
    target_home = home_dir or Path.home()
    target_dir = systemd_dir or (target_home / ".config" / "systemd" / "user")

    if systemctl:
        with contextlib.suppress(Exception):
            _run_scheduler_cmd(
                [
                    systemctl,
                    "--user",
                    "disable",
                    "--now",
                    SYSTEMD_MONITOR_TIMER,
                    SYSTEMD_DIGEST_TIMER,
                ],
                cwd=root_dir,
                timeout=30,
            )

    removed: list[str] = []
    for filename in (
        SYSTEMD_MONITOR_SERVICE,
        SYSTEMD_MONITOR_TIMER,
        SYSTEMD_DIGEST_SERVICE,
        SYSTEMD_DIGEST_TIMER,
    ):
        unit_path = target_dir / filename
        if unit_path.exists():
            with contextlib.suppress(OSError):
                unit_path.unlink()
                removed.append(filename)

    if systemctl:
        with contextlib.suppress(Exception):
            _run_scheduler_cmd(
                [systemctl, "--user", "daemon-reload"], cwd=root_dir, timeout=30
            )

    detail = f"удалены юниты: {', '.join(removed)}" if removed else "юниты уже отсутствовали"
    return SchedulerResult(
        ok=True,
        backend="systemd",
        message=f"Фоновые таймеры systemd --user отключены ({detail}).",
    )


def _status_systemd(root_dir: Path) -> BackgroundTasksStatus:
    label = get_scheduler_display_name("linux")
    systemctl = _find_systemctl()
    if not systemctl:
        return BackgroundTasksStatus(
            backend="systemd",
            label=label,
            available=False,
            detail="systemd недоступен (используй crontab)",
        )

    probe_code, _ = _run_scheduler_cmd(
        [systemctl, "--user", "show-environment"], cwd=root_dir, timeout=10
    )
    if probe_code != 0:
        return BackgroundTasksStatus(
            backend="systemd",
            label=label,
            available=False,
            detail="systemd --user недоступен (используй crontab)",
        )

    def _is_unit_active(unit_name: str) -> bool:
        try:
            code, out = _run_scheduler_cmd(
                [systemctl, "--user", "is-active", unit_name], cwd=root_dir, timeout=10
            )
            return code == 0 and out.strip() == "active"
        except Exception:
            return False

    mon_on = _is_unit_active(SYSTEMD_MONITOR_TIMER)
    dig_on = _is_unit_active(SYSTEMD_DIGEST_TIMER)
    if mon_on and dig_on:
        detail = "Активен (Monitor + Digest)"
    elif mon_on:
        detail = f"Частично ({SYSTEMD_MONITOR_TIMER})"
    elif dig_on:
        detail = f"Частично ({SYSTEMD_DIGEST_TIMER})"
    else:
        detail = "Не активирован"

    return BackgroundTasksStatus(
        backend="systemd",
        label=label,
        available=True,
        monitor_active=mon_on,
        digest_active=dig_on,
        detail=detail,
    )


# ------------------------------------------------------------------------------
# macOS backend (launchd LaunchAgents via plistlib + launchctl bootstrap/bootout)
# ------------------------------------------------------------------------------


def _install_launchd(
    root_dir: Path,
    *,
    interval_minutes: int,
    digest_time: str,
    python_exe: Path | PurePosixPath | None = None,
    home_dir: Path | None = None,
    launch_agents_dir: Path | None = None,
    uid: int | None = None,
) -> SchedulerResult:
    launchctl = _find_launchctl()
    if not launchctl:
        return SchedulerResult(
            ok=False,
            backend="launchd",
            message="Команда launchctl не найдена — невозможно зарегистрировать LaunchAgents.",
        )

    resolved_uid = _resolve_uid(uid)
    target_home = home_dir or Path.home()
    agents_dir = launch_agents_dir or (target_home / "Library" / "LaunchAgents")
    agents_dir.mkdir(parents=True, exist_ok=True)
    (root_dir / "state").mkdir(parents=True, exist_ok=True)

    plists = build_launchd_plists(
        root_dir,
        interval_minutes=interval_minutes,
        digest_time=digest_time,
        python_exe=python_exe,
        home_dir=target_home,
    )

    domain = f"gui/{resolved_uid}"
    for label, filename in (
        (LAUNCHD_MONITOR_LABEL, LAUNCHD_MONITOR_PLIST),
        (LAUNCHD_DIGEST_LABEL, LAUNCHD_DIGEST_PLIST),
    ):
        plist_path = agents_dir / filename
        atomic_write_text(plist_path, plists[filename].decode("utf-8"), encoding="utf-8")

        # Always bootout before bootstrap (ignoring "not loaded" errors) so re-enabling
        # or updating interval/digest_time never fails on macOS.
        with contextlib.suppress(Exception):
            _run_scheduler_cmd(
                [launchctl, "bootout", f"{domain}/{label}"], cwd=root_dir, timeout=30
            )

        code, out = _run_scheduler_cmd(
            [launchctl, "bootstrap", domain, str(plist_path)], cwd=root_dir, timeout=30
        )
        if code != 0:
            return SchedulerResult(
                ok=False,
                backend="launchd",
                message=out or f"launchctl bootstrap {label} exit={code}",
            )

    return SchedulerResult(
        ok=True,
        backend="launchd",
        message=(
            f"Агенты launchd загружены ({agents_dir}): "
            f"{LAUNCHD_MONITOR_LABEL} (каждые {interval_minutes} мин), "
            f"{LAUNCHD_DIGEST_LABEL} (ежедневно в {digest_time})."
        ),
    )


def _uninstall_launchd(
    root_dir: Path,
    *,
    home_dir: Path | None = None,
    launch_agents_dir: Path | None = None,
    uid: int | None = None,
) -> SchedulerResult:
    launchctl = _find_launchctl()
    resolved_uid = _resolve_uid(uid)
    target_home = home_dir or Path.home()
    agents_dir = launch_agents_dir or (target_home / "Library" / "LaunchAgents")
    domain = f"gui/{resolved_uid}"

    removed: list[str] = []
    for label, filename in (
        (LAUNCHD_MONITOR_LABEL, LAUNCHD_MONITOR_PLIST),
        (LAUNCHD_DIGEST_LABEL, LAUNCHD_DIGEST_PLIST),
    ):
        if launchctl:
            with contextlib.suppress(Exception):
                _run_scheduler_cmd(
                    [launchctl, "bootout", f"{domain}/{label}"], cwd=root_dir, timeout=30
                )
        plist_path = agents_dir / filename
        if plist_path.exists():
            with contextlib.suppress(OSError):
                plist_path.unlink()
                removed.append(filename)

    detail = f"удалены plist: {', '.join(removed)}" if removed else "plist-файлы уже отсутствовали"
    return SchedulerResult(
        ok=True,
        backend="launchd",
        message=f"Агенты launchd отключены ({detail}).",
    )


def _status_launchd(root_dir: Path, *, uid: int | None = None) -> BackgroundTasksStatus:
    label = get_scheduler_display_name("darwin")
    launchctl = _find_launchctl()
    if not launchctl:
        return BackgroundTasksStatus(
            backend="launchd",
            label=label,
            available=False,
            detail="launchctl не найден",
        )
    try:
        resolved_uid = _resolve_uid(uid)
    except RuntimeError as exc:
        return BackgroundTasksStatus(
            backend="launchd",
            label=label,
            available=False,
            detail=str(exc),
        )

    domain = f"gui/{resolved_uid}"

    def _is_loaded(agent_label: str) -> bool:
        try:
            code, _ = _run_scheduler_cmd(
                [launchctl, "print", f"{domain}/{agent_label}"], cwd=root_dir, timeout=10
            )
            return code == 0
        except Exception:
            return False

    mon_on = _is_loaded(LAUNCHD_MONITOR_LABEL)
    dig_on = _is_loaded(LAUNCHD_DIGEST_LABEL)
    if mon_on and dig_on:
        detail = "Активен (Monitor + Digest)"
    elif mon_on:
        detail = f"Частично ({LAUNCHD_MONITOR_LABEL})"
    elif dig_on:
        detail = f"Частично ({LAUNCHD_DIGEST_LABEL})"
    else:
        detail = "Не активирован"

    return BackgroundTasksStatus(
        backend="launchd",
        label=label,
        available=True,
        monitor_active=mon_on,
        digest_active=dig_on,
        detail=detail,
    )


# ------------------------------------------------------------------------------
# Unified Public Entry Points
# ------------------------------------------------------------------------------


def install_background_tasks(
    root_dir: Path,
    *,
    interval_minutes: int = 15,
    digest_time: str = "07:30",
    platform: str | None = None,
    python_exe: Path | PurePosixPath | None = None,
    home_dir: Path | None = None,
    systemd_dir: Path | None = None,
    launch_agents_dir: Path | None = None,
    uid: int | None = None,
) -> SchedulerResult:
    """Register StudyHub background tasks on Windows 10/11, Linux (systemd), or macOS (launchd)."""
    parse_digest_hhmm(digest_time)
    if interval_minutes < 1:
        raise ValueError("interval_minutes must be >= 1.")

    plat = platform or sys.platform
    if plat == "win32":
        return _install_windows(
            root_dir, interval_minutes=interval_minutes, digest_time=digest_time
        )
    if plat.startswith("linux"):
        return _install_systemd(
            root_dir,
            interval_minutes=interval_minutes,
            digest_time=digest_time,
            python_exe=python_exe,
            home_dir=home_dir,
            systemd_dir=systemd_dir,
        )
    if plat == "darwin":
        return _install_launchd(
            root_dir,
            interval_minutes=interval_minutes,
            digest_time=digest_time,
            python_exe=python_exe,
            home_dir=home_dir,
            launch_agents_dir=launch_agents_dir,
            uid=uid,
        )
    return SchedulerResult(
        ok=False,
        backend="unsupported",
        message=f"Автонастройка фонового планировщика не поддерживается для ОС '{plat}'.",
    )


def uninstall_background_tasks(
    root_dir: Path,
    *,
    platform: str | None = None,
    home_dir: Path | None = None,
    systemd_dir: Path | None = None,
    launch_agents_dir: Path | None = None,
    uid: int | None = None,
) -> SchedulerResult:
    """Remove StudyHub background tasks on Windows 10/11, Linux (systemd), or macOS (launchd)."""
    plat = platform or sys.platform
    if plat == "win32":
        return _uninstall_windows(root_dir)
    if plat.startswith("linux"):
        return _uninstall_systemd(root_dir, home_dir=home_dir, systemd_dir=systemd_dir)
    if plat == "darwin":
        return _uninstall_launchd(
            root_dir, home_dir=home_dir, launch_agents_dir=launch_agents_dir, uid=uid
        )
    return SchedulerResult(
        ok=False,
        backend="unsupported",
        message=f"Автонастройка фонового планировщика не поддерживается для ОС '{plat}'.",
    )


def get_background_tasks_status(
    root_dir: Path,
    *,
    platform: str | None = None,
    uid: int | None = None,
) -> BackgroundTasksStatus:
    """Query status of StudyHub background tasks on the current (or specified) platform."""
    plat = platform or sys.platform
    if plat == "win32":
        return _status_windows(root_dir)
    if plat.startswith("linux"):
        return _status_systemd(root_dir)
    if plat == "darwin":
        return _status_launchd(root_dir, uid=uid)
    return BackgroundTasksStatus(
        backend="unsupported",
        label=get_scheduler_display_name(plat),
        available=False,
        detail=f"ОС '{plat}' не поддерживается",
    )
