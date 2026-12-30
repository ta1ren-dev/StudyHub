"""Milestone 9 tests: onboarding, merge .env, Base64 decoder, quiet hours, pause, reset, updater."""

from __future__ import annotations

import base64
import io
import json
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml

from studyhub.config import (
    DEFAULT_PE_FEED_URL,
    AppConfig,
    EnvSecrets,
    LLMConfig,
    MonitorConfig,
    MoodleConfig,
    NotifiersConfig,
    QuietWindow,
    ScheduleConfig,
    SettingsBundle,
    StudyHubPaths,
    TelegramNotifierConfig,
    UpdatesConfig,
)
from studyhub.monitor.digest import generate_morning_digest
from studyhub.monitor.runner import run_monitor_tick
from studyhub.monitor.state import MonitorState, load_monitor_state, save_monitor_state
from studyhub.notifiers import (
    BaseNotifier,
    NotificationMessage,
    TelegramNotifier,
    WinToastNotifier,
    is_in_any_quiet_window,
    is_in_quiet_hours,
)
from studyhub.schedule import (
    BaseScheduleSource,
    FetchResult,
    PEFeed,
    PERegularSlot,
    PETrackerState,
    UpstreamEvent,
    save_pe_tracker,
)
from studyhub.ui.helpers import (
    decode_moodle_launch_token,
    detect_telegram_chat_id,
    ensure_onboarding_files,
    match_llm_preset,
    merge_write_env_file,
    read_env_file,
    reset_for_new_semester,
    save_app_config,
    search_intime_group,
    validate_pe_settings,
)
from studyhub.updater import apply_github_update, check_github_update

TZ = ZoneInfo("Asia/Tomsk")
REPO_ROOT = Path(__file__).resolve().parent.parent


class _EmptySchedule(BaseScheduleSource):
    source_name = "uni_web"

    def fetch(self, date_from: date, date_to: date, *, offline: bool = False) -> FetchResult:
        return FetchResult(events=[], fetched_at=datetime.now(TZ))


class _RecNotifier(BaseNotifier):
    name = "rec"

    def __init__(self) -> None:
        self.sent: list[NotificationMessage] = []

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        self.sent.append(message)
        return True


def test_onboarding_copies_missing_templates_without_overwriting_existing(tmp_path: Path) -> None:
    (tmp_path / "state").mkdir()
    (tmp_path / "config.example.yaml").write_text("timezone: Asia/Tomsk\n", encoding="utf-8")
    (tmp_path / ".env.example").write_text("MOODLE_TOKEN=\n", encoding="utf-8")
    (tmp_path / "state" / "schedule_overrides.example.yaml").write_text(
        "recurring_rules: []\n", encoding="utf-8"
    )
    (tmp_path / "state" / "deadline_overrides.example.yaml").write_text(
        "custom_deadlines: []\n", encoding="utf-8"
    )
    # Pre-existing .env MUST NOT be overwritten
    (tmp_path / ".env").write_text("MOODLE_TOKEN=keep-my-secret\n", encoding="utf-8")

    created = ensure_onboarding_files(tmp_path)
    assert ".env" not in created
    assert set(created) == {
        "config.yaml",
        "state/schedule_overrides.yaml",
        "state/deadline_overrides.yaml",
    }
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "MOODLE_TOKEN=keep-my-secret\n"


def test_merge_write_env_preserves_comments_proxy_secret_and_unknown_keys(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# StudyHub secrets\n"
        "MOODLE_TOKEN=old_moodle\n"
        "TELEGRAM_BOT_TOKEN=111:OLD\n"
        "TELEGRAM_CHAT_ID=12345\n"
        "# Proxy secret comment\n"
        "TELEGRAM_PROXY_SECRET=keep_this_worker_secret\n"
        "# VK_ACCESS_TOKEN=\n"
        "CUSTOM_EXTRA_KEY=must_survive_123\n",
        encoding="utf-8",
    )

    merge_write_env_file(
        env_file,
        {
            "MOODLE_TOKEN": "new_moodle_tok",
            "VK_ACCESS_TOKEN": "vk_new_tok_999",
        },
    )
    raw_after = env_file.read_text(encoding="utf-8")
    parsed = read_env_file(env_file)

    assert "# StudyHub secrets" in raw_after
    assert "# Proxy secret comment" in raw_after
    assert parsed["MOODLE_TOKEN"] == "new_moodle_tok"
    assert parsed["TELEGRAM_BOT_TOKEN"] == "111:OLD"
    assert parsed["TELEGRAM_PROXY_SECRET"] == "keep_this_worker_secret"
    assert parsed["VK_ACCESS_TOKEN"] == "vk_new_tok_999"
    assert parsed["CUSTOM_EXTRA_KEY"] == "must_survive_123"


def test_decode_moodle_launch_token_handles_url_unpadded_b64_and_raw_hex() -> None:
    fake_tok = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    payload = f"deadbeef:::{fake_tok}:::privatetoken123"
    b64_unpadded = base64.b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")

    assert decode_moodle_launch_token(f"moodlemobile://token={b64_unpadded}") == fake_tok
    assert decode_moodle_launch_token(b64_unpadded) == fake_tok
    assert decode_moodle_launch_token(fake_tok) == fake_tok

    with pytest.raises(ValueError):
        decode_moodle_launch_token("   ")
    with pytest.raises(ValueError):
        decode_moodle_launch_token("not-valid-base64-or-token!!!")


def test_quiet_hours_midnight_wrap_telegram_silent_and_toast_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Midnight wrap: 23:00 -> 07:30
    assert is_in_quiet_hours(
        datetime(2026, 12, 30, 23, 0, tzinfo=TZ),
        enabled=True,
        start_hhmm="23:00",
        end_hhmm="07:30",
    )
    assert is_in_quiet_hours(
        datetime(2026, 12, 31, 3, 15, tzinfo=TZ),
        enabled=True,
        start_hhmm="23:00",
        end_hhmm="07:30",
    )
    assert is_in_quiet_hours(
        datetime(2026, 12, 31, 7, 29, tzinfo=TZ),
        enabled=True,
        start_hhmm="23:00",
        end_hhmm="07:30",
    )
    assert not is_in_quiet_hours(
        datetime(2026, 12, 31, 7, 30, tzinfo=TZ),
        enabled=True,
        start_hhmm="23:00",
        end_hhmm="07:30",
    )
    assert not is_in_quiet_hours(
        datetime(2026, 12, 30, 22, 59, tzinfo=TZ),
        enabled=True,
        start_hhmm="23:00",
        end_hhmm="07:30",
    )
    assert not is_in_quiet_hours(
        datetime(2026, 12, 31, 2, 0, tzinfo=TZ),
        enabled=False,
        start_hhmm="23:00",
        end_hhmm="07:30",
    )
    # Same-day quiet window: 13:00 -> 15:00
    assert is_in_quiet_hours(
        datetime(2026, 12, 30, 14, 0, tzinfo=TZ),
        enabled=True,
        start_hhmm="13:00",
        end_hhmm="15:00",
    )

    # TelegramNotifier sets disable_notification=True during quiet hours
    sent_bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    tg = TelegramNotifier(
        bot_token="123456:AAH_quiet_test_secret_token",
        chat_id="999",
        silent_by_default=True,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert tg.send(NotificationMessage(title="Ночное", body="Тест")) is True
    assert sent_bodies[0].get("disable_notification") is True

    # WinToastNotifier suppresses popup during quiet hours (never spawns subprocess!)
    def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("subprocess.run must NOT be called during quiet hours!")

    monkeypatch.setattr("studyhub.notifiers.win_toast.subprocess.run", _boom)
    toast = WinToastNotifier(silent_by_default=True)
    assert toast.send(NotificationMessage(title="Ночное", body="Тест")) is False


def test_monitor_and_digest_respect_paused_flag(tmp_path: Path) -> None:
    cfg = AppConfig(
        timezone="Asia/Tomsk",
        moodle=MoodleConfig(base_url="https://lms.tsu.ru"),
        schedule=ScheduleConfig(
            api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
            group_id="g1",
        ),
        monitor=MonitorConfig(paused=True),
        notifiers=NotifiersConfig(),
        llm=LLMConfig(enabled=False, provider="mock"),
    )
    bundle = SettingsBundle(
        config=cfg,
        secrets=EnvSecrets(_env_file=None),
        paths=StudyHubPaths.from_root(tmp_path),
    )
    notifier = _RecNotifier()

    mon_res = run_monitor_tick(
        bundle, schedule_source=_EmptySchedule(), notifiers=[notifier], no_llm=True
    )
    assert mon_res.skipped_due_to_pause is True
    assert notifier.sent == []

    dig_res = generate_morning_digest(
        bundle, schedule_source=_EmptySchedule(), notifiers=[notifier]
    )
    assert dig_res.skipped_due_to_pause is True
    assert notifier.sent == []


def test_new_semester_archives_and_resets_without_touching_env_or_config(tmp_path: Path) -> None:
    paths = StudyHubPaths.from_root(tmp_path)
    paths.state_dir.mkdir(parents=True)
    paths.courses_dir.mkdir(parents=True)

    (tmp_path / ".env").write_text("MOODLE_TOKEN=untouched_secret\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text("timezone: Asia/Tomsk\n", encoding="utf-8")
    (paths.courses_dir / "keep.txt").write_text("keep", encoding="utf-8")

    paths.overrides_file.write_text(
        "recurring_rules:\n  - id: old-rule\n    weekday: monday\n"
        "    match_subject: тест\n    status: skip\n",
        encoding="utf-8",
    )
    paths.deadline_overrides_file.write_text(
        "custom_deadlines:\n  - id: c-01\n    course: БД\n    title: Лаба\n"
        "    due_iso: '2026-12-01T23:59:00+07:00'\n",
        encoding="utf-8",
    )
    save_pe_tracker(paths.pe_tracker_file, PETrackerState(initial_semester_offset=18))
    paths.moodle_deadlines_cache_file.write_text("{}", encoding="utf-8")

    report = reset_for_new_semester(tmp_path, today=date(2027, 2, 1))
    assert report.archive_dir.is_dir()
    assert set(report.archived_files) == {
        "schedule_overrides.yaml",
        "deadline_overrides.yaml",
        "pe_tracker.json",
    }
    assert (report.archive_dir / "pe_tracker.json").is_file()
    assert not paths.moodle_deadlines_cache_file.exists()

    # Reset cleanly
    assert json.loads(paths.pe_tracker_file.read_text(encoding="utf-8"))[
        "initial_semester_offset"
    ] == 0
    assert yaml.safe_load(paths.overrides_file.read_text(encoding="utf-8"))["recurring_rules"] == []
    assert (
        yaml.safe_load(paths.deadline_overrides_file.read_text(encoding="utf-8"))[
            "custom_deadlines"
        ]
        == []
    )

    # .env, config.yaml, and courses/ are 100% untouched!
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "MOODLE_TOKEN=untouched_secret\n"
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == "timezone: Asia/Tomsk\n"
    assert (paths.courses_dir / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_github_zip_updater_preserves_user_files_and_monitor_dedups_update_alert(
    tmp_path: Path,
) -> None:
    # Seed user-owned files that MUST NEVER be overwritten by ZIP update
    (tmp_path / ".env").write_text("MOODLE_TOKEN=my_real_secret\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text("timezone: Asia/Tomsk\n", encoding="utf-8")
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "monitor_state.json").write_text('{"keep": true}', encoding="utf-8")
    (tmp_path / "courses").mkdir()
    (tmp_path / "courses" / "notes.md").write_text("my notes", encoding="utf-8")
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "schedule_agent.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "marker.txt").write_text("venv", encoding="utf-8")
    (tmp_path / "StudyHub.lnk").write_text("shortcut", encoding="utf-8")

    # Build a synthetic GitHub archive ZIP attempting to overwrite both code & protected user files
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("StudyHub-main/README.md", "# Updated README v2\n")
        zf.writestr("StudyHub-main/src/studyhub/updated_flag.txt", "v2")
        zf.writestr("StudyHub-main/.env.example", "MOODLE_TOKEN=\n")
        # Protected entries that MUST be skipped!
        zf.writestr("StudyHub-main/.env", "OVERWRITTEN=BAD")
        zf.writestr("StudyHub-main/config.yaml", "OVERWRITTEN: BAD")
        zf.writestr("StudyHub-main/state/monitor_state.json", "OVERWRITTEN")
        zf.writestr("StudyHub-main/courses/notes.md", "OVERWRITTEN")
        zf.writestr("StudyHub-main/output/schedule_agent.json", "OVERWRITTEN")
        zf.writestr("StudyHub-main/.venv/marker.txt", "OVERWRITTEN")
        zf.writestr("StudyHub-main/StudyHub.lnk", "OVERWRITTEN")
        zf.writestr("StudyHub-main/../escape.txt", "TRAVERSAL")

    applied = apply_github_update(
        tmp_path,
        repo="ta1ren-dev/StudyHub",
        branch="main",
        reinstall=False,
        remote_sha="abcdef1234567890",
        zip_bytes=buf.getvalue(),
    )
    assert applied.method == "zip"
    assert applied.files_updated == 3
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "# Updated README v2\n"
    assert (tmp_path / "src" / "studyhub" / "updated_flag.txt").read_text(encoding="utf-8") == "v2"
    assert (tmp_path / ".env.example").is_file()
    # Every protected user path stayed 100% untouched!
    assert (tmp_path / ".env").read_text(encoding="utf-8") == "MOODLE_TOKEN=my_real_secret\n"
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == "timezone: Asia/Tomsk\n"
    mon_txt = (tmp_path / "state" / "monitor_state.json").read_text(encoding="utf-8")
    assert mon_txt == '{"keep": true}'
    assert (tmp_path / "courses" / "notes.md").read_text(encoding="utf-8") == "my notes"
    assert (tmp_path / "output" / "schedule_agent.json").read_text(encoding="utf-8") == "{}"
    assert (tmp_path / ".venv" / "marker.txt").read_text(encoding="utf-8") == "venv"
    assert (tmp_path / "StudyHub.lnk").read_text(encoding="utf-8") == "shortcut"
    assert not (tmp_path.parent / "escape.txt").exists()

    # Check GitHub API comparison & monitor 1-shot dedup alert
    remote_sha_holder = {"sha": "abcdef1234567890"}

    def gh_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "sha": remote_sha_holder["sha"],
                "html_url": "https://github.com/ta1ren-dev/StudyHub/commit/new",
                "commit": {
                    "message": "feat: new version\nmore details",
                    "committer": {"date": "2027-01-15T10:00:00Z"},
                },
            },
        )

    gh_client = httpx.Client(transport=httpx.MockTransport(gh_handler))
    chk_same = check_github_update(
        tmp_path, repo="ta1ren-dev/StudyHub", branch="main", client=gh_client
    )
    assert chk_same.update_available is False

    # Now remote advances to a newer SHA -> monitor notifies ONCE and deduplicates
    remote_sha_holder["sha"] = "9999999999999999"
    cfg = AppConfig(
        timezone="Asia/Tomsk",
        moodle=MoodleConfig(base_url="https://lms.tsu.ru"),
        schedule=ScheduleConfig(
            api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
            group_id="g1",
        ),
        monitor=MonitorConfig(auto_vacation=False),
        updates=UpdatesConfig(
            enabled=True, repo="ta1ren-dev/StudyHub", branch="main", check_interval_hours=1
        ),
        llm=LLMConfig(enabled=False, provider="mock"),
    )
    bundle = SettingsBundle(
        config=cfg,
        secrets=EnvSecrets(_env_file=None),
        paths=StudyHubPaths.from_root(tmp_path),
    )
    save_monitor_state(
        bundle.paths.monitor_state_file,
        MonitorState(bootstrapped_at_iso="2027-01-01T00:00:00+07:00"),
    )
    notifier = _RecNotifier()

    r1 = run_monitor_tick(
        bundle,
        no_llm=True,
        schedule_source=_EmptySchedule(),
        notifiers=[notifier],
        update_http_client=gh_client,
    )
    assert r1.update_checked is True
    assert r1.update_alert_sent is True
    assert len(notifier.sent) == 1
    assert notifier.sent[0].source == "studyhub_update"

    # Second tick immediately -> throttled (no duplicate alert!)
    r2 = run_monitor_tick(
        bundle,
        no_llm=True,
        schedule_source=_EmptySchedule(),
        notifiers=[notifier],
        update_http_client=gh_client,
    )
    assert r2.update_checked is False
    assert r2.update_alert_sent is False
    assert len(notifier.sent) == 1


def test_gui_module_imports_and_config_example_validates(tmp_path: Path) -> None:
    import studyhub.ui.app as ui_app

    assert callable(ui_app.launch_ui)
    assert hasattr(ui_app, "StudyHubApp")

    raw_ex = yaml.safe_load((REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    saved = save_app_config(tmp_path / "config.yaml", raw_ex)
    assert saved.monitor.quiet_hours_start == "23:00"
    assert saved.monitor.quiet_hours_end == "07:30"
    assert saved.monitor.paused is False
    assert saved.llm.enabled is False
    assert saved.pe.feed_url == DEFAULT_PE_FEED_URL
    assert saved.updates.repo == "ta1ren-dev/StudyHub"


def test_multi_window_quiet_hours_and_telegram_proxy_validation() -> None:
    windows = [("23:00", "07:30"), ("14:00", "16:00")]
    assert is_in_any_quiet_window(
        datetime(2026, 12, 30, 14, 30, tzinfo=TZ), enabled=True, windows=windows
    )
    assert is_in_any_quiet_window(
        datetime(2026, 12, 31, 2, 0, tzinfo=TZ), enabled=True, windows=windows
    )
    assert not is_in_any_quiet_window(
        datetime(2026, 12, 30, 12, 0, tzinfo=TZ), enabled=True, windows=windows
    )
    mcfg = MonitorConfig(
        quiet_hours_windows=[
            QuietWindow(start="23:00", end="07:30"),
            QuietWindow(start="14:00", end="16:00"),
        ]
    )
    assert mcfg.effective_quiet_windows == [("23:00", "07:30"), ("14:00", "16:00")]

    tg_cfg = TelegramNotifierConfig(proxy_url="socks5://user:pass@127.0.0.1:1080")
    assert tg_cfg.proxy_url == "socks5://user:pass@127.0.0.1:1080"
    with pytest.raises(ValueError):
        TelegramNotifierConfig(proxy_url="ftp://bad-proxy:21")


def test_auto_vacation_14d_sleep_and_7d_wakeup(tmp_path: Path) -> None:
    class _ToggleSchedule(BaseScheduleSource):
        source_name = "uni_web"

        def __init__(self) -> None:
            self.events: list[UpstreamEvent] = []

        def fetch(self, date_from: date, date_to: date, *, offline: bool = False) -> FetchResult:
            return FetchResult(events=list(self.events), fetched_at=datetime.now(TZ))

    cfg = AppConfig(
        timezone="Asia/Tomsk",
        moodle=MoodleConfig(base_url="https://lms.tsu.ru"),
        schedule=ScheduleConfig(
            api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
            group_id="g1",
            horizon_days=14,
        ),
        monitor=MonitorConfig(paused=False, paused_by_user=False, auto_vacation=True),
        updates=UpdatesConfig(enabled=False),
        llm=LLMConfig(enabled=False, provider="mock"),
    )
    bundle = SettingsBundle(
        config=cfg,
        secrets=EnvSecrets(_env_file=None),
        paths=StudyHubPaths.from_root(tmp_path),
    )
    save_monitor_state(
        bundle.paths.monitor_state_file,
        MonitorState(bootstrapped_at_iso="2026-12-01T00:00:00+07:00"),
    )
    sched = _ToggleSchedule()
    notifier = _RecNotifier()

    # Tick 1: 0 active classes across 14 days -> enables auto_vacation_active!
    r1 = run_monitor_tick(bundle, no_llm=True, schedule_source=sched, notifiers=[notifier])
    assert r1.auto_vacation_active is True

    # Tick 2 immediately -> sleeps quietly without waking up
    r2 = run_monitor_tick(bundle, no_llm=True, schedule_source=sched, notifiers=[notifier])
    assert r2.skipped_due_to_pause is True
    assert r2.auto_vacation_active is True

    # Digest also sleeps quietly during auto-vacation
    d_res = generate_morning_digest(bundle, schedule_source=sched, notifiers=[notifier])
    assert d_res.skipped_due_to_pause is True

    # Fast-forward last_vacation_check_iso by 25h and add a class 5 days from now -> wakes up!
    st, _ = load_monitor_state(bundle.paths.monitor_state_file)
    st.last_vacation_check_iso = (datetime.now(TZ) - timedelta(hours=25)).isoformat()
    save_monitor_state(bundle.paths.monitor_state_file, st)

    future_day = datetime.now(TZ).date() + timedelta(days=5)
    sched.events = [
        UpstreamEvent(
            id="intime:wakeup",
            start=datetime(future_day.year, future_day.month, future_day.day, 10, 35, tzinfo=TZ),
            end=datetime(future_day.year, future_day.month, future_day.day, 12, 10, tzinfo=TZ),
            subject="Математический анализ",
            type="lecture",
        )
    ]
    r3 = run_monitor_tick(bundle, no_llm=True, schedule_source=sched, notifiers=[notifier])
    assert r3.skipped_due_to_pause is False
    assert r3.auto_vacation_active is False


def test_group_search_chat_id_detector_llm_presets_and_pe_validator() -> None:
    # 1. InTime group search by human number
    def intime_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/faculties"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "fac-1",
                        "name": "Институт прикладной математики и компьютерных наук",
                    }
                ],
            )
        if str(request.url).endswith("/faculties/fac-1/groups"):
            return httpx.Response(
                200,
                json=[
                    {"id": "uuid-932501", "name": "932501", "isSubgroup": False},
                    {"id": "uuid-sub", "name": "932501 (а)", "isSubgroup": True},
                ],
            )
        return httpx.Response(404)

    matches = search_intime_group(
        "932501", client=httpx.Client(transport=httpx.MockTransport(intime_handler))
    )
    assert len(matches) == 1
    assert matches[0].id == "uuid-932501"
    assert matches[0].name == "932501"

    # 2. Telegram auto Chat ID detection via getUpdates
    def tg_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-StudyHub-Secret") == "sec123"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "update_id": 1,
                        "message": {
                            "chat": {
                                "id": 555666777,
                                "username": "student_tsu",
                                "first_name": "Влад",
                            }
                        },
                    }
                ],
            },
        )

    cid, label = detect_telegram_chat_id(
        bot_token="123:TOK",
        api_base_url="https://tg.example.workers.dev",
        proxy_secret="sec123",
        client=httpx.Client(transport=httpx.MockTransport(tg_handler)),
    )
    assert cid == "555666777"
    assert "@student_tsu" in label

    # 3. LLM preset matching
    assert match_llm_preset("agy -p") == "Antigravity"
    assert match_llm_preset("claude -p") == "Claude Code"
    assert match_llm_preset("codex exec") == "Codex"
    assert match_llm_preset("gemini -p") == "Gemini CLI"
    assert match_llm_preset("my-custom-cli --stdin") == "Другое"

    # 4. PE typo validator
    feed = PEFeed(
        generated_at_iso=datetime.now(TZ).isoformat(),
        regular_slots=[
            PERegularSlot(
                weekday="wednesday",
                start_time="08:45",
                end_time="10:20",
                department="ЛФК",
                teacher="Соловьева А.Л",
                location="зал №05",
            ),
            PERegularSlot(
                weekday="wednesday",
                start_time="10:35",
                end_time="12:10",
                department="ЛФК",
                teacher="Дробышева С.А",
                location="зал №05",
            ),
        ],
    )
    assert (
        validate_pe_settings(
            department="ЛФК",
            allowed_teachers=[],
            preferred_teachers=["Соловьева"],
            feed=feed,
        )
        == []
    )
    typo_warns = validate_pe_settings(
        department="ЛФК",
        allowed_teachers=[],
        preferred_teachers=["Соловёва"],
        feed=feed,
    )
    assert len(typo_warns) == 1
    assert "Соловьева" in typo_warns[0]

    bad_dept = validate_pe_settings(
        department="ЛФКК", allowed_teachers=[], preferred_teachers=[], feed=feed
    )
    assert bad_dept and "ЛФК" in bad_dept[0]
