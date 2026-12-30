"""Offline cross-platform tests for Windows 10/11, Linux, and macOS support."""

from __future__ import annotations

import builtins
import io
import os
import plistlib
import sys
import types
import zipfile
from pathlib import Path, PurePosixPath

import pytest
from typer.testing import CliRunner

from studyhub.cli import app
from studyhub.config import (
    DEFAULT_URGENT_KEYWORDS,
    AppConfig,
    EnvSecrets,
    LLMConfig,
    MoodleConfig,
    NotifiersConfig,
    NotifierToggle,
    ScheduleConfig,
    SettingsBundle,
    StudyHubPaths,
)
from studyhub.llm.cli_adapter import CLIAdapter
from studyhub.monitor.state import MonitorState, _is_pid_alive, load_monitor_state
from studyhub.monitor.triage import check_layer1_keywords
from studyhub.moodle.models import MoodleIncomingItem
from studyhub.notifiers import (
    LinuxNotifyNotifier,
    MacOSNotifier,
    NotificationMessage,
    WinToastNotifier,
    build_notifiers,
)
from studyhub.notifiers.linux_notify import build_notify_send_command
from studyhub.notifiers.macos_notify import build_osascript_command
from studyhub.schedule.grid_renderer import (
    _candidate_font_paths,
    _clear_font_caches,
    _query_fc_match,
    _resolve_font_path,
)
from studyhub.scheduler import (
    LAUNCHD_DIGEST_LABEL,
    LAUNCHD_DIGEST_PLIST,
    LAUNCHD_MONITOR_LABEL,
    LAUNCHD_MONITOR_PLIST,
    SYSTEMD_DIGEST_SERVICE,
    SYSTEMD_DIGEST_TIMER,
    SYSTEMD_MONITOR_SERVICE,
    SYSTEMD_MONITOR_TIMER,
    _resolve_uid,
    build_launchd_plists,
    get_background_tasks_status,
    get_scheduler_display_name,
    install_background_tasks,
    render_crontab_snippet,
    render_systemd_units,
    uninstall_background_tasks,
)
from studyhub.ui.helpers import (
    _check_scheduled_tasks,
    format_missing_tkinter_message,
    is_background_tasks_active,
    resolve_clipboard_action,
)
from studyhub.updater import UpdateError, apply_github_update
from studyhub.utils import get_launcher_name, get_setup_script_hint

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_bundle(tmp_path: Path, *, os_notify_enabled: bool = True) -> SettingsBundle:
    cfg = AppConfig(
        timezone="Asia/Tomsk",
        moodle=MoodleConfig(base_url="https://lms.tsu.ru"),
        schedule=ScheduleConfig(
            api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
            group_id="g1",
        ),
        notifiers=NotifiersConfig(win_toast=NotifierToggle(enabled=os_notify_enabled)),
        llm=LLMConfig(enabled=False, provider="mock"),
    )
    return SettingsBundle(
        config=cfg,
        secrets=EnvSecrets(_env_file=None),
        paths=StudyHubPaths.from_root(tmp_path),
    )


# ------------------------------------------------------------------------------
# Block 1: Cross-platform background scheduler (systemd, launchd, Windows)
# ------------------------------------------------------------------------------


def test_systemd_unit_rendering_handles_spaces_intervals_and_desktop_env() -> None:
    root = PurePosixPath("/home/student/My StudyHub 2026")
    py_exe = root / ".venv" / "bin" / "python"
    home = PurePosixPath("/home/student")

    units = render_systemd_units(
        root,
        interval_minutes=20,
        digest_time="08:15",
        python_exe=py_exe,
        home_dir=home,
    )
    assert set(units.keys()) == {
        SYSTEMD_MONITOR_SERVICE,
        SYSTEMD_MONITOR_TIMER,
        SYSTEMD_DIGEST_SERVICE,
        SYSTEMD_DIGEST_TIMER,
    }

    mon_svc = units[SYSTEMD_MONITOR_SERVICE]
    assert "WorkingDirectory=/home/student/My StudyHub 2026\n" in mon_svc
    assert (
        'ExecStart="/home/student/My StudyHub 2026/.venv/bin/python" -m studyhub monitor run\n'
        in mon_svc
    )
    assert "Environment=PYTHONUTF8=1\n" in mon_svc
    assert (
        'Environment="PATH=/home/student/.local/bin:/home/student/.npm-global/bin:'
        '/usr/local/bin:/usr/bin:/bin"\n'
        in mon_svc
    )
    assert (
        "PassEnvironment=DISPLAY WAYLAND_DISPLAY XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS\n"
        in mon_svc
    )

    mon_tmr = units[SYSTEMD_MONITOR_TIMER]
    assert "OnBootSec=1min\n" in mon_tmr
    assert "OnUnitActiveSec=20min\n" in mon_tmr
    assert "Persistent=true\n" in mon_tmr

    dig_svc = units[SYSTEMD_DIGEST_SERVICE]
    assert (
        'ExecStart="/home/student/My StudyHub 2026/.venv/bin/python" -m studyhub digest\n'
        in dig_svc
    )
    dig_tmr = units[SYSTEMD_DIGEST_TIMER]
    assert "OnCalendar=*-*-* 08:15:00\n" in dig_tmr
    assert "Persistent=true\n" in dig_tmr

    cron = render_crontab_snippet(
        root, interval_minutes=20, digest_time="08:15", python_exe=py_exe
    )
    assert "# StudyHub BEGIN" in cron and "# StudyHub END" in cron
    assert "*/20 * * * *" in cron
    assert "15 8 * * *" in cron
    assert '"/home/student/My StudyHub 2026"' in cron


def test_systemd_install_status_uninstall_and_crontab_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    systemd_dir = tmp_path / "systemd_user"
    home_dir = tmp_path / "home"
    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], *, cwd: Path, timeout: int = 60) -> tuple[int, str]:
        recorded_cmds.append(cmd)
        if "is-active" in cmd:
            return 0, "active"
        return 0, ""

    monkeypatch.setattr("studyhub.scheduler._find_systemctl", lambda: "/usr/bin/systemctl")
    monkeypatch.setattr("studyhub.scheduler._run_scheduler_cmd", _fake_run)

    res = install_background_tasks(
        tmp_path,
        interval_minutes=15,
        digest_time="07:45",
        platform="linux",
        python_exe=PurePosixPath("/opt/studyhub/.venv/bin/python"),
        home_dir=home_dir,
        systemd_dir=systemd_dir,
    )
    assert res.ok is True
    assert res.backend == "systemd"
    assert (systemd_dir / SYSTEMD_MONITOR_SERVICE).is_file()
    assert (systemd_dir / SYSTEMD_MONITOR_TIMER).is_file()
    assert (systemd_dir / SYSTEMD_DIGEST_SERVICE).is_file()
    assert (systemd_dir / SYSTEMD_DIGEST_TIMER).is_file()
    assert any("daemon-reload" in c for c in recorded_cmds)
    assert any("enable" in c and "--now" in c for c in recorded_cmds)

    st = get_background_tasks_status(tmp_path, platform="linux")
    assert st.backend == "systemd"
    assert st.label == "systemd (фон)"
    assert st.monitor_active is True
    assert st.digest_active is True
    assert st.both_active is True

    un = uninstall_background_tasks(
        tmp_path, platform="linux", home_dir=home_dir, systemd_dir=systemd_dir
    )
    assert un.ok is True
    assert not (systemd_dir / SYSTEMD_MONITOR_SERVICE).exists()
    assert not (systemd_dir / SYSTEMD_DIGEST_TIMER).exists()
    assert any("disable" in c and "--now" in c for c in recorded_cmds)

    # Fallback when systemd --user is unavailable: returns clear crontab -e instructions
    monkeypatch.setattr("studyhub.scheduler._find_systemctl", lambda: None)
    fb = install_background_tasks(
        tmp_path, interval_minutes=15, digest_time="07:30", platform="linux"
    )
    assert fb.ok is False
    assert "crontab -e" in fb.message
    assert "# StudyHub BEGIN" in fb.message

    st_unavail = get_background_tasks_status(tmp_path, platform="linux")
    assert st_unavail.available is False
    assert "crontab" in st_unavail.detail


def test_launchd_plist_generation_validates_with_plistlib() -> None:
    root = PurePosixPath("/Users/alice/Documents/My StudyHub")
    py_exe = root / ".venv" / "bin" / "python"
    home = PurePosixPath("/Users/alice")

    plists = build_launchd_plists(
        root,
        interval_minutes=25,
        digest_time="06:40",
        python_exe=py_exe,
        home_dir=home,
    )
    assert set(plists.keys()) == {LAUNCHD_MONITOR_PLIST, LAUNCHD_DIGEST_PLIST}

    mon = plistlib.loads(plists[LAUNCHD_MONITOR_PLIST])
    assert mon["Label"] == LAUNCHD_MONITOR_LABEL
    assert mon["ProgramArguments"] == [str(py_exe), "-m", "studyhub", "monitor", "run"]
    assert mon["WorkingDirectory"] == str(root)
    assert mon["StartInterval"] == 25 * 60
    assert mon["RunAtLoad"] is True
    assert mon["EnvironmentVariables"]["PYTHONUTF8"] == "1"
    assert "/opt/homebrew/bin" in mon["EnvironmentVariables"]["PATH"]
    assert "/usr/local/bin" in mon["EnvironmentVariables"]["PATH"]
    assert "/Users/alice/.local/bin" in mon["EnvironmentVariables"]["PATH"]

    dig = plistlib.loads(plists[LAUNCHD_DIGEST_PLIST])
    assert dig["Label"] == LAUNCHD_DIGEST_LABEL
    assert dig["ProgramArguments"] == [str(py_exe), "-m", "studyhub", "digest"]
    assert dig["WorkingDirectory"] == str(root)
    assert dig["StartCalendarInterval"] == {"Hour": 6, "Minute": 40}
    assert dig["EnvironmentVariables"]["PYTHONUTF8"] == "1"


def test_launchd_install_bootouts_before_bootstrap_and_works_on_windows_via_uid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents_dir = tmp_path / "LaunchAgents"
    home_dir = tmp_path / "home"
    cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], *, cwd: Path, timeout: int = 60) -> tuple[int, str]:
        cmds.append(cmd)
        # Simulate bootout returning non-zero when service is not yet loaded: must NOT fail install!
        if "bootout" in cmd:
            return 3, "Boot-out failed: 3: No such process"
        return 0, ""

    monkeypatch.setattr("studyhub.scheduler._find_launchctl", lambda: "/bin/launchctl")
    monkeypatch.setattr("studyhub.scheduler._run_scheduler_cmd", _fake_run)

    res = install_background_tasks(
        tmp_path,
        interval_minutes=15,
        digest_time="07:30",
        platform="darwin",
        python_exe=PurePosixPath("/Users/alice/StudyHub/.venv/bin/python"),
        home_dir=home_dir,
        launch_agents_dir=agents_dir,
        uid=501,
    )
    assert res.ok is True
    assert res.backend == "launchd"
    assert (agents_dir / LAUNCHD_MONITOR_PLIST).is_file()
    assert (agents_dir / LAUNCHD_DIGEST_PLIST).is_file()

    # Verify parsed written plist is valid XML
    parsed = plistlib.loads((agents_dir / LAUNCHD_MONITOR_PLIST).read_bytes())
    assert parsed["Label"] == LAUNCHD_MONITOR_LABEL

    # Verify bootout ran strictly before bootstrap for both labels
    actions = [(c[1], c[2]) for c in cmds]
    assert actions == [
        ("bootout", f"gui/501/{LAUNCHD_MONITOR_LABEL}"),
        ("bootstrap", "gui/501"),
        ("bootout", f"gui/501/{LAUNCHD_DIGEST_LABEL}"),
        ("bootstrap", "gui/501"),
    ]

    st = get_background_tasks_status(tmp_path, platform="darwin", uid=501)
    assert st.backend == "launchd"
    assert st.label == "launchd (фон)"
    assert st.both_active is True

    un = uninstall_background_tasks(
        tmp_path, platform="darwin", home_dir=home_dir, launch_agents_dir=agents_dir, uid=501
    )
    assert un.ok is True
    assert not (agents_dir / LAUNCHD_MONITOR_PLIST).exists()
    assert not (agents_dir / LAUNCHD_DIGEST_PLIST).exists()

    # Explicit uid works even on Windows where os.getuid does not exist
    assert _resolve_uid(501) == 501


def test_scheduler_display_names_and_ui_diagnostics_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert get_scheduler_display_name("win32") == "Планировщик Windows"
    assert get_scheduler_display_name("linux") == "systemd (фон)"
    assert get_scheduler_display_name("darwin") == "launchd (фон)"

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("studyhub.scheduler._find_systemctl", lambda: "/usr/bin/systemctl")
    monkeypatch.setattr(
        "studyhub.scheduler._run_scheduler_cmd",
        lambda cmd, **kw: (0, "active") if "is-active" in cmd else (0, ""),
    )
    assert is_background_tasks_active(tmp_path) is True
    diag = _check_scheduled_tasks(tmp_path)
    assert diag.label == "systemd (фон)"
    assert diag.status == "ok"


# ------------------------------------------------------------------------------
# Block 2: Cross-platform OS notifiers (Linux notify-send, macOS osascript)
# ------------------------------------------------------------------------------


def test_linux_notify_command_quiet_hours_and_missing_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cmd = build_notify_send_command(
        title="-v Срочное сообщение",
        body="--not-a-flag Пара отменена",
        severity="critical",
        executable="/usr/bin/notify-send",
    )
    assert cmd == [
        "/usr/bin/notify-send",
        "--app-name=StudyHub",
        "--urgency=critical",
        "--",
        "-v Срочное сообщение",
        "--not-a-flag Пара отменена",
    ]
    act_cmd = build_notify_send_command(title="t", body="b", severity="action", executable="ns")
    assert act_cmd[2] == "--urgency=normal"
    info_cmd = build_notify_send_command(title="t", body="b", severity="info", executable="ns")
    assert info_cmd[2] == "--urgency=low"

    monkeypatch.setattr(sys, "platform", "linux")

    # Quiet hours suppress subprocess cleanly
    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("notify-send must NOT be called during quiet hours!")

    monkeypatch.setattr("studyhub.notifiers.linux_notify.subprocess.run", _boom)
    assert (
        LinuxNotifyNotifier(silent_by_default=True).send(
            NotificationMessage(title="Ночное", body="Тест")
        )
        is False
    )
    assert (
        LinuxNotifyNotifier().send(NotificationMessage(title="Тихое", body="Тест", silent=True))
        is False
    )
    assert (
        LinuxNotifyNotifier().send(NotificationMessage(title="Dry", body="Run"), dry_run=True)
        is True
    )

    # Missing notify-send in PATH returns False without crashing
    monkeypatch.setattr("studyhub.notifiers.linux_notify.shutil.which", lambda _name: None)
    assert LinuxNotifyNotifier().send(NotificationMessage(title="Нет", body="Утилиты")) is False

    # Successful delivery passes exact safe argv
    seen: list[list[str]] = []

    class _OkProc:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(
        "studyhub.notifiers.linux_notify.shutil.which", lambda _name: "/usr/bin/notify-send"
    )
    monkeypatch.setattr(
        "studyhub.notifiers.linux_notify.subprocess.run",
        lambda argv, **kw: (seen.append(list(argv)), _OkProc())[1],
    )
    assert (
        LinuxNotifyNotifier().send(
            NotificationMessage(title="-dash", body="--body текст", severity="action")
        )
        is True
    )
    assert seen[0][3] == "--"
    assert seen[0][4] == "StudyHub: -dash"
    assert seen[0][5] == "--body текст"


def test_macos_notify_safe_argv_injection_protection_and_quiet_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tricky_title = 'Срочно: "ауд. 302" & `rm -rf /`'
    tricky_body = "Препод сказал: 'перенос' \\ $(whoami) — на завтра"
    cmd = build_osascript_command(
        title=tricky_title,
        body=tricky_body,
        executable="/usr/bin/osascript",
    )
    assert cmd[0] == "/usr/bin/osascript"
    assert "--" in cmd
    sep_idx = cmd.index("--")
    script_part = " ".join(cmd[:sep_idx])
    # User payload MUST live strictly after `--`, never interpolated into AppleScript code!
    assert "rm -rf" not in script_part
    assert "whoami" not in script_part
    assert "on run argv" in script_part
    assert "item 2 of argv" in script_part
    assert cmd[sep_idx + 1] == tricky_title
    assert cmd[sep_idx + 2] == tricky_body

    monkeypatch.setattr(sys, "platform", "darwin")

    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("osascript must NOT be called during quiet hours!")

    monkeypatch.setattr("studyhub.notifiers.macos_notify.subprocess.run", _boom)
    assert (
        MacOSNotifier(silent_by_default=True).send(NotificationMessage(title="Сон", body="Тихо"))
        is False
    )
    assert (
        MacOSNotifier().send(NotificationMessage(title="Dry", body="Run"), dry_run=True) is True
    )

    seen: list[list[str]] = []

    class _OkProc:
        returncode = 0
        stderr = ""

    monkeypatch.setattr(
        "studyhub.notifiers.macos_notify._find_osascript", lambda: "/usr/bin/osascript"
    )
    monkeypatch.setattr(
        "studyhub.notifiers.macos_notify.subprocess.run",
        lambda argv, **kw: (seen.append(list(argv)), _OkProc())[1],
    )
    assert (
        MacOSNotifier().send(NotificationMessage(title=tricky_title, body=tricky_body)) is True
    )
    assert seen[0][-2] == f"StudyHub: {tricky_title}"
    assert seen[0][-1] == tricky_body


def test_build_notifiers_dispatches_native_os_backend_by_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _make_bundle(tmp_path, os_notify_enabled=True)

    monkeypatch.setattr(sys, "platform", "win32")
    n_win = build_notifiers(bundle, ignore_quiet_hours=True)
    assert len(n_win) == 1 and isinstance(n_win[0], WinToastNotifier)

    monkeypatch.setattr(sys, "platform", "linux")
    n_lin = build_notifiers(bundle, ignore_quiet_hours=True)
    assert len(n_lin) == 1 and isinstance(n_lin[0], LinuxNotifyNotifier)

    monkeypatch.setattr(sys, "platform", "darwin")
    n_mac = build_notifiers(bundle, ignore_quiet_hours=True)
    assert len(n_mac) == 1 and isinstance(n_mac[0], MacOSNotifier)

    bundle_off = _make_bundle(tmp_path, os_notify_enabled=False)
    assert build_notifiers(bundle_off, ignore_quiet_hours=True) == []


# ------------------------------------------------------------------------------
# Block 3: Cross-platform grid font resolution
# ------------------------------------------------------------------------------


def test_grid_font_candidates_and_resolution_across_platforms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_font_caches()

    # Verify static search path coverage for Windows, macOS, and major Linux distros
    win_reg_paths = _candidate_font_paths(bold=False, platform="win32", windir=r"C:\Windows")
    win_cands = [str(p).replace("\\", "/") for p in win_reg_paths]
    assert any(p.endswith("/Fonts/segoeui.ttf") for p in win_cands)
    win_bold_paths = _candidate_font_paths(bold=True, platform="win32", windir=r"C:\Windows")
    win_bold = [str(p).replace("\\", "/") for p in win_bold_paths]
    assert any(p.endswith("/Fonts/segoeuib.ttf") for p in win_bold)

    mac_reg = [p.as_posix() for p in _candidate_font_paths(bold=False, platform="darwin")]
    mac_bold = [p.as_posix() for p in _candidate_font_paths(bold=True, platform="darwin")]
    assert "/System/Library/Fonts/Supplemental/Arial.ttf" in mac_reg
    assert "/Library/Fonts/Arial.ttf" in mac_reg
    assert "/System/Library/Fonts/Helvetica.ttc" in mac_reg
    assert "/System/Library/Fonts/Supplemental/Arial Bold.ttf" in mac_bold

    lin_reg = [p.as_posix() for p in _candidate_font_paths(bold=False, platform="linux")]
    lin_bold = [p.as_posix() for p in _candidate_font_paths(bold=True, platform="linux")]
    assert "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf" in lin_reg  # Ubuntu/Debian
    assert "/usr/share/fonts/TTF/DejaVuSans.ttf" in lin_reg  # Arch
    assert "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf" in lin_reg  # Fedora
    assert "/usr/share/fonts/dejavu/DejaVuSans.ttf" in lin_reg  # Fedora/openSUSE
    assert "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf" in lin_reg
    assert "/usr/share/fonts/liberation/LiberationSans-Bold.ttf" in lin_bold

    # Mocked local TTF discovery (Windows + custom Linux dir + fc-match fallback)
    fake_win_fonts = tmp_path / "WinDir" / "Fonts"
    fake_win_fonts.mkdir(parents=True)
    fake_segoe = fake_win_fonts / "segoeui.ttf"
    fake_segoe.write_bytes(b"fake-ttf")
    resolved_win = _resolve_font_path(
        bold=False, platform="win32", windir=str(tmp_path / "WinDir")
    )
    assert resolved_win == fake_segoe

    fake_fc_font = tmp_path / "custom_font.ttf"
    fake_fc_font.write_bytes(b"fake-fc-ttf")
    resolved_fc = _resolve_font_path(
        bold=True,
        platform="linux",
        search_paths=[tmp_path / "nonexistent.ttf"],
        fc_match_fn=lambda pat: fake_fc_font if "bold" in pat else None,
    )
    assert resolved_fc == fake_fc_font

    # Verify _query_fc_match caches subprocess calls in memory
    calls = {"count": 0}

    class _FcProc:
        returncode = 0
        stdout = str(fake_fc_font) + "\n"

    monkeypatch.setattr(
        "studyhub.schedule.grid_renderer.shutil.which", lambda _n: "/usr/bin/fc-match"
    )
    monkeypatch.setattr(
        "studyhub.schedule.grid_renderer.subprocess.run",
        lambda *a, **kw: (calls.__setitem__("count", calls["count"] + 1), _FcProc())[1],
    )
    _clear_font_caches()
    assert _query_fc_match("DejaVu Sans") == fake_fc_font
    assert _query_fc_match("DejaVu Sans") == fake_fc_font
    assert calls["count"] == 1
    _clear_font_caches()


# ------------------------------------------------------------------------------
# Block 4: GUI clipboard key mapping & missing/legacy tkinter handling
# ------------------------------------------------------------------------------


def test_clipboard_hotkeys_en_and_ru_across_win_linux_macos() -> None:
    # EN layout v/c/x MUST return None on every OS so Tk native bindings do not double-fire!
    for plat, v_kc, c_kc, x_kc in (
        ("win32", 86, 67, 88),
        ("linux", 55, 54, 53),
        ("darwin", 9, 8, 7),
    ):
        assert resolve_clipboard_action(keycode=v_kc, keysym="v", platform=plat) is None
        assert resolve_clipboard_action(keycode=v_kc, keysym="V", platform=plat) is None
        assert resolve_clipboard_action(keycode=c_kc, keysym="c", platform=plat) is None
        assert resolve_clipboard_action(keycode=x_kc, keysym="x", platform=plat) is None
        # Ctrl+A / Cmd+A MUST still return select_all on EN layout (Tk X11/macOS needs it)
        assert resolve_clipboard_action(keycode=0, keysym="a", platform=plat) == "select_all"

    # Windows non-ASCII / RU layout (VK codes 86/67/88/65)
    assert resolve_clipboard_action(keycode=86, keysym="Cyrillic_em", platform="win32") == "paste"
    assert resolve_clipboard_action(keycode=67, keysym="??", platform="win32") == "copy"
    assert resolve_clipboard_action(keycode=88, keysym="??", platform="win32") == "cut"
    assert resolve_clipboard_action(keycode=65, keysym="??", platform="win32") == "select_all"

    # Linux non-ASCII / RU layout (X11 keycodes 55/54/53/38 + RU keysym fallback)
    assert resolve_clipboard_action(keycode=55, keysym="??", platform="linux") == "paste"
    assert resolve_clipboard_action(keycode=54, keysym="??", platform="linux") == "copy"
    assert resolve_clipboard_action(keycode=53, keysym="??", platform="linux") == "cut"
    assert resolve_clipboard_action(keycode=38, keysym="??", platform="linux") == "select_all"
    assert resolve_clipboard_action(keycode=0, keysym="Cyrillic_em", platform="linux") == "paste"
    assert resolve_clipboard_action(keycode=0, keysym="Cyrillic_es", platform="linux") == "copy"
    assert resolve_clipboard_action(keycode=0, keysym="Cyrillic_che", platform="linux") == "cut"
    assert (
        resolve_clipboard_action(keycode=0, keysym="Cyrillic_ef", platform="linux") == "select_all"
    )

    # macOS non-ASCII / RU layout (virtual keycodes 9/8/7/0, Tk Aqua high-byte, safe 0 guard)
    assert resolve_clipboard_action(keycode=9, keysym="??", platform="darwin") == "paste"
    assert (
        resolve_clipboard_action(keycode=(9 << 24) | 0x76, keysym="??", platform="darwin")
        == "paste"
    )
    assert resolve_clipboard_action(keycode=8, keysym="Cyrillic_es", platform="darwin") == "copy"
    assert resolve_clipboard_action(keycode=7, keysym="??", platform="darwin") == "cut"
    assert resolve_clipboard_action(keycode=0, keysym="a", platform="darwin") == "select_all"
    assert (
        resolve_clipboard_action(keycode=0, keysym="Cyrillic_ef", platform="darwin")
        == "select_all"
    )
    assert resolve_clipboard_action(keycode=0, keysym="", platform="darwin") == "select_all"
    # Synthetic keycode=0 for non-A keys on macOS MUST NOT trigger select_all!
    assert resolve_clipboard_action(keycode=0, keysym="Return", platform="darwin") is None
    assert resolve_clipboard_action(keycode=12, keysym="q", platform="darwin") is None


def test_cli_ui_graceful_error_for_missing_tkinter_and_old_macos_tk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lin_msg = format_missing_tkinter_message("linux")
    assert "sudo apt install python3-tk" in lin_msg
    assert "sudo pacman -S tk" in lin_msg
    assert "sudo dnf install python3-tkinter" in lin_msg

    mac_old_msg = format_missing_tkinter_message("darwin", tk_version=8.5)
    assert "8.5" in mac_old_msg and "8.6" in mac_old_msg and "brew install python-tk" in mac_old_msg

    runner = CliRunner()

    # 1. Missing tkinter on Linux -> clean exit code 1 + distro install commands
    real_import = builtins.__import__

    def _no_tk_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "tkinter" or name.startswith("tkinter."):
            raise ModuleNotFoundError("No module named '_tkinter'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(builtins, "__import__", _no_tk_import)
    res_lin = runner.invoke(app, ["ui"])
    assert res_lin.exit_code == 1
    assert "python3-tk" in res_lin.output

    # 2. Legacy Apple Tk 8.5 on macOS -> clean exit code 1 + Homebrew/python.org hint
    monkeypatch.setattr(builtins, "__import__", real_import)
    monkeypatch.setattr(sys, "platform", "darwin")
    fake_tk = types.ModuleType("tkinter")
    fake_tk.TkVersion = 8.5  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tkinter", fake_tk)
    res_mac = runner.invoke(app, ["ui"])
    assert res_mac.exit_code == 1
    assert "8.6" in res_mac.output
    assert "brew install python-tk" in res_mac.output


# ------------------------------------------------------------------------------
# Block 5: CLI executable resolution, updater permissions/protection, state.py
# ------------------------------------------------------------------------------


def test_cli_adapter_finds_posix_user_binaries_outside_minimal_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_bin_dir = tmp_path / "homebrew_bin"
    fake_bin_dir.mkdir()
    fake_claude = fake_bin_dir / "claude"
    fake_claude.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(fake_claude, 0o755)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("studyhub.llm.cli_adapter.shutil.which", lambda _name: None)
    monkeypatch.setattr(
        "studyhub.llm.cli_adapter._extra_posix_bin_dirs", lambda: (fake_bin_dir,)
    )

    adapter = CLIAdapter(command="claude -p")
    assert adapter.resolve_executable() == fake_claude.resolve()


def test_updater_protects_posix_launchers_chmods_scripts_and_uses_os_setup_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "StudyHub.command").write_text("keep-mac-launcher", encoding="utf-8")
    (tmp_path / "StudyHub.desktop").write_text("keep-linux-launcher", encoding="utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("StudyHub-main/StudyHub.command", "OVERWRITTEN")
        zf.writestr("StudyHub-main/StudyHub.desktop", "OVERWRITTEN")
        zf.writestr("StudyHub-main/scripts/setup.sh", "#!/usr/bin/env bash\necho hi\n")
        zf.writestr("StudyHub-main/scripts/setup.command", "#!/usr/bin/env bash\necho mac\n")
        zf.writestr("StudyHub-main/src/studyhub/demo.py", "X = 1\n")

    chmod_calls: list[tuple[Path, int]] = []
    real_chmod = os.chmod

    def _spy_chmod(path: os.PathLike[str] | str, mode: int) -> None:
        chmod_calls.append((Path(path), mode))
        real_chmod(path, mode)

    monkeypatch.setattr("studyhub.updater.os.chmod", _spy_chmod)

    res = apply_github_update(
        tmp_path,
        repo="ta1ren-dev/StudyHub",
        reinstall=False,
        remote_sha="deadbeef",
        zip_bytes=buf.getvalue(),
    )
    assert res.files_updated == 3
    assert (tmp_path / "StudyHub.command").read_text(encoding="utf-8") == "keep-mac-launcher"
    assert (tmp_path / "StudyHub.desktop").read_text(encoding="utf-8") == "keep-linux-launcher"

    chmod_targets = {p.name: mode for p, mode in chmod_calls}
    assert chmod_targets == {"setup.sh": 0o755, "setup.command": 0o755}

    # Platform-specific locked-file setup script hints
    class _LockedProc:
        returncode = 1
        stdout = ""
        stderr = "PermissionError: file is being used by another process"

    monkeypatch.setattr("studyhub.updater._find_git_executable", lambda: None)
    monkeypatch.setattr("studyhub.updater._run_hidden", lambda *a, **kw: _LockedProc())
    for plat, expected_hint in (
        ("win32", r"scripts\setup.bat"),
        ("linux", "scripts/setup.sh"),
        ("darwin", "scripts/setup.command"),
    ):
        monkeypatch.setattr(sys, "platform", plat)
        with pytest.raises(UpdateError) as exc_info:
            apply_github_update(
                tmp_path,
                repo="ta1ren-dev/StudyHub",
                reinstall=True,
                zip_bytes=buf.getvalue(),
            )
        assert expected_hint in str(exc_info.value)


def test_state_is_pid_alive_distinguishes_permission_and_process_lookup_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    def _raise_perm(_pid: int, _sig: int) -> None:
        raise PermissionError("Operation not permitted")

    def _raise_missing(_pid: int, _sig: int) -> None:
        raise ProcessLookupError("No such process")

    monkeypatch.setattr("studyhub.monitor.state.os.kill", _raise_perm)
    assert _is_pid_alive(12345) is True

    monkeypatch.setattr("studyhub.monitor.state.os.kill", _raise_missing)
    assert _is_pid_alive(12345) is False


def test_platform_launcher_helpers_and_script_hygiene() -> None:
    assert get_launcher_name("win32") == "StudyHub.lnk"
    assert get_launcher_name("linux") == "StudyHub.desktop"
    assert get_launcher_name("darwin") == "StudyHub.command"
    assert get_setup_script_hint("win32") == r"scripts\setup.bat"
    assert get_setup_script_hint("linux") == "scripts/setup.sh"
    assert get_setup_script_hint("darwin") == "scripts/setup.command"

    # Script line-ending and content invariants
    setup_sh = (REPO_ROOT / "scripts" / "setup.sh").read_bytes()
    setup_cmd = (REPO_ROOT / "scripts" / "setup.command").read_bytes()
    setup_bat = (REPO_ROOT / "scripts" / "setup.bat").read_bytes()

    assert b"\r" not in setup_sh
    assert b"\r" not in setup_cmd
    assert b"\r\n" in setup_bat
    assert setup_sh.startswith(b"#!/usr/bin/env bash\n")
    assert setup_cmd.startswith(b"#!/usr/bin/env bash\n")
    assert b"-m venv --clear" in setup_sh
    assert b"-m venv --clear" in setup_cmd
    assert b"TkVersion" in setup_cmd and b"8.6" in setup_cmd
    assert b"Microsoft\\WindowsApps" in setup_bat

    gitattributes = (REPO_ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "*.sh text eol=lf" in gitattributes
    assert "*.command text eol=lf" in gitattributes

    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "StudyHub.command" in gitignore
    assert "StudyHub.desktop" in gitignore


def test_corrupted_monitor_state_recovers_cleanly(tmp_path: Path) -> None:
    broken_json = tmp_path / "monitor_state_broken.json"
    broken_json.write_text("{not valid json!!!", encoding="utf-8")
    st1, existed1 = load_monitor_state(broken_json)
    assert isinstance(st1, MonitorState)
    assert existed1 is False
    assert st1.bootstrapped_at_iso is None

    bad_schema = tmp_path / "monitor_state_bad_schema.json"
    bad_schema.write_text('{"seen_message_ids": "should-be-a-list"}', encoding="utf-8")
    st2, existed2 = load_monitor_state(bad_schema)
    assert isinstance(st2, MonitorState)
    assert existed2 is False


def test_crontab_snippet_hourly_intervals_60_and_120_minutes() -> None:
    root = PurePosixPath("/home/student/StudyHub")
    py_exe = root / ".venv" / "bin" / "python"

    cron_60 = render_crontab_snippet(
        root, interval_minutes=60, digest_time="07:30", python_exe=py_exe
    )
    assert "\n0 * * * * cd " in cron_60
    assert "*/59" not in cron_60

    cron_120 = render_crontab_snippet(
        root, interval_minutes=120, digest_time="07:30", python_exe=py_exe
    )
    assert "\n0 */2 * * * cd " in cron_120


def test_default_urgent_keywords_match_both_perenos_and_perenes() -> None:
    assert "перенос" in DEFAULT_URGENT_KEYWORDS
    assert "перенес" in DEFAULT_URGENT_KEYWORDS

    items = [
        MoodleIncomingItem(
            id="m:perenos",
            source_kind="forum",
            subject="Объявление",
            text="Перенос пары по матану на пятницу.",
            timestamp=1700000001,
        ),
        MoodleIncomingItem(
            id="m:perenes",
            source_kind="forum",
            subject="Объявление",
            text="Завтра лекция перенесена на 4-ю пару.",
            timestamp=1700000002,
        ),
    ]
    hits = check_layer1_keywords(items, list(DEFAULT_URGENT_KEYWORDS))
    assert [h.item.id for h in hits] == ["m:perenos", "m:perenes"]
    assert "перенос" in hits[0].matched_keywords
    assert "перенес" in hits[1].matched_keywords
