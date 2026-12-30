"""Regression tests for the Stage 2 stabilization cross-audit fixes."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest
from typer.testing import CliRunner

from studyhub.bundler.manifest import CourseManifest, ManifestFileEntry, write_manifest
from studyhub.bundler.packer import BundleItemPlan, BundlePlan, pack_bundles
from studyhub.cli import app
from studyhub.config import (
    DEFAULT_URGENT_KEYWORDS,
    AppConfig,
    EnvSecrets,
    LLMConfig,
    MonitorConfig,
    MoodleConfig,
    NotifiersConfig,
    PEConfig,
    ScheduleConfig,
    SettingsBundle,
    StudyHubPaths,
    UpdatesConfig,
    load_settings,
)
from studyhub.deadlines import (
    build_deadlines_snapshot,
    build_plan_context,
    set_moodle_deadline_overrides,
)
from studyhub.llm import MockLLMAdapter
from studyhub.logging_setup import redact_text
from studyhub.monitor.digest import generate_morning_digest
from studyhub.monitor.runner import _diff_schedule_snapshots, run_monitor_tick
from studyhub.monitor.state import MonitorState, load_monitor_state, save_monitor_state
from studyhub.monitor.triage import check_layer1_keywords
from studyhub.moodle import MoodleClient, MoodleCourse
from studyhub.moodle.models import MoodleIncomingItem
from studyhub.notifiers import (
    BaseNotifier,
    NotificationMessage,
    TelegramNotifier,
    WinToastNotifier,
    is_in_any_quiet_window,
)
from studyhub.schedule import (
    BaseScheduleSource,
    FetchResult,
    InTimeScheduleSource,
    PEFeed,
    PERegularSlot,
    ScheduleFetchError,
    UpstreamEvent,
    sync_pe_from_source,
    sync_schedule,
)
from studyhub.ui.helpers import detect_telegram_chat_id
from studyhub.updater import UpdateError, apply_github_update, check_github_update
from studyhub.utils import atomic_write_json

TZ = ZoneInfo("Asia/Tomsk")


class _StaticSchedule(BaseScheduleSource):
    source_name = "uni_web"

    def __init__(self, events: list[UpstreamEvent]) -> None:
        self._events = events

    def fetch(self, date_from: date, date_to: date, *, offline: bool = False) -> FetchResult:
        return FetchResult(events=list(self._events), fetched_at=datetime.now(TZ))


class _RecNotifier(BaseNotifier):
    name = "rec"

    def __init__(self, *, ok: bool = True) -> None:
        self.sent: list[NotificationMessage] = []
        self._ok = ok

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        self.sent.append(message)
        return self._ok


def _make_bundle(
    tmp_path: Path,
    *,
    llm_enabled: bool = False,
    auto_vacation: bool = False,
    updates_enabled: bool = False,
    tracked_courses: list[int | str] | None = None,
    course_aliases: dict[str, str | int] | None = None,
) -> SettingsBundle:
    cfg = AppConfig(
        timezone="Asia/Tomsk",
        moodle=MoodleConfig(
            base_url="https://lms.tsu.ru",
            active_only=False,
            tracked_courses=tracked_courses if tracked_courses is not None else [5874],
            course_aliases=course_aliases or {},
        ),
        schedule=ScheduleConfig(
            api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
            group_id="test-group-uuid",
            horizon_days=14,
        ),
        monitor=MonitorConfig(auto_vacation=auto_vacation),
        updates=UpdatesConfig(enabled=updates_enabled, repo="ta1ren-dev/StudyHub", branch="main"),
        notifiers=NotifiersConfig(),
        llm=LLMConfig(enabled=llm_enabled, provider="mock"),
    )
    return SettingsBundle(
        config=cfg,
        secrets=EnvSecrets(_env_file=None, moodle_token=None),
        paths=StudyHubPaths.from_root(tmp_path),
    )


def test_diff_schedule_snapshots_no_midnight_horizon_spam() -> None:
    prev = {
        "ev:day1": {
            "start_iso": "2026-12-10T10:35:00+07:00",
            "end_iso": "2026-12-10T12:10:00+07:00",
            "subject": "Матан",
            "room": "302 (2)",
            "teacher": "Иванов",
        },
        "ev:day14": {
            "start_iso": "2026-12-23T14:45:00+07:00",
            "end_iso": "2026-12-23T16:20:00+07:00",
            "subject": "БД",
            "room": "204 (2)",
            "teacher": "Бабанов",
        },
    }
    curr = {
        **prev,
        # Brand-new T+14 rolling day beyond prev_max_date (2026-12-23) -> MUST NOT alert!
        "ev:day15_rolling": {
            "start_iso": "2026-12-24T08:45:00+07:00",
            "end_iso": "2026-12-24T10:20:00+07:00",
            "subject": "Вычмат",
            "room": "101 (2)",
            "teacher": "Петров",
        },
        # Real added class on an already-known day (<= 2026-12-23) -> MUST alert!
        "ev:day12_added": {
            "start_iso": "2026-12-21T12:25:00+07:00",
            "end_iso": "2026-12-21T14:00:00+07:00",
            "subject": "Консультация",
            "room": "305 (2)",
            "teacher": "Сидоров",
        },
    }
    diffs = _diff_schedule_snapshots(prev, curr, now_iso="2026-12-10T00:05:00+07:00")
    assert len(diffs) == 1
    assert "Консультация" in diffs[0][1]
    assert all("Вычмат" not in d for _, d in diffs)


def test_no_llm_mode_delivers_compact_summary_and_matches_updated_keywords(
    tmp_path: Path,
) -> None:
    # 1. Default LLMConfig.enabled is False, and updated keywords catch "перенесена"/"зачёт"/"каб."
    assert LLMConfig().enabled is False
    assert "перенес" in DEFAULT_URGENT_KEYWORDS
    assert "зачёт" in DEFAULT_URGENT_KEYWORDS
    assert "каб." in DEFAULT_URGENT_KEYWORDS
    assert "корп" in DEFAULT_URGENT_KEYWORDS

    items_kw = [
        MoodleIncomingItem(
            id="m:1",
            source_kind="forum",
            subject="Объявление",
            text="Пара перенесена в каб. 302, зачёт в пятницу.",
            timestamp=1700000001,
        ),
        MoodleIncomingItem(
            id="m:2",
            source_kind="forum",
            subject="Декабрь",
            text="План мероприятий в декабре опубликован на сайте.",
            timestamp=1700000002,
        ),
    ]
    hits = check_layer1_keywords(items_kw, list(DEFAULT_URGENT_KEYWORDS))
    assert [h.item.id for h in hits] == ["m:1"]
    assert {"перенес", "зачёт", "каб."}.issubset(set(hits[0].matched_keywords))

    # 2. With llm.enabled=False (or no_llm=True overriding llm_adapter), ordinary messages
    # are NOT swallowed — 1 compact grouped summary is delivered!
    bundle = _make_bundle(tmp_path, llm_enabled=False)
    save_monitor_state(
        bundle.paths.monitor_state_file,
        MonitorState(bootstrapped_at_iso="2026-12-01T00:00:00+07:00"),
    )

    class _StubMoodle:
        def get_courses(self, **kwargs: object) -> list[MoodleCourse]:
            return []

        def fetch_incoming_items(self, courses: list[MoodleCourse]) -> list[MoodleIncomingItem]:
            return [
                MoodleIncomingItem(
                    id="forum_post:10",
                    source_kind="forum",
                    course_id=5874,
                    course_name="Базы данных",
                    subject="Методичка к лабе 5",
                    text="Загрузил обновленные примеры SQL-запросов в раздел практик.",
                    timestamp=1700010000,
                    url="https://lms.tsu.ru/mod/forum/discuss.php?d=10",
                ),
                MoodleIncomingItem(
                    id="forum_post:11",
                    source_kind="forum",
                    course_id=5605,
                    course_name="Деканат",
                    subject="Перенесена встреча",
                    text="Встреча перенесена на четверг в корп. 2.",
                    timestamp=1700010001,
                ),
            ]

    llm = MockLLMAdapter()
    notifier = _RecNotifier()
    res = run_monitor_tick(
        bundle,
        no_llm=True,
        schedule_source=_StaticSchedule([]),
        moodle_client=_StubMoodle(),  # type: ignore[arg-type]
        notifiers=[notifier],
        llm_adapter=llm,
    )
    assert res.llm_invoked is False
    assert llm.prompts == []
    assert res.layer1_alerts_sent == 1  # forum_post:11 matched "перенес" + "корп"
    assert res.layer2_alerts_sent == 1  # compact no-LLM summary for forum_post:10
    sources = [m.source for m in notifier.sent]
    assert "moodle_layer1" in sources
    assert "moodle_no_llm_summary" in sources
    summary_msg = next(m for m in notifier.sent if m.source == "moodle_no_llm_summary")
    assert "Методичка к лабе 5" in summary_msg.body


def test_auto_vacation_sends_single_telegram_warning_on_entry(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path, auto_vacation=True)
    save_monitor_state(
        bundle.paths.monitor_state_file,
        MonitorState(bootstrapped_at_iso="2026-12-01T00:00:00+07:00"),
    )
    notifier = _RecNotifier()
    r1 = run_monitor_tick(
        bundle, no_llm=True, schedule_source=_StaticSchedule([]), notifiers=[notifier]
    )
    assert r1.auto_vacation_active is True
    assert len(notifier.sent) == 1
    assert notifier.sent[0].source == "auto_vacation"
    assert "14 дней" in notifier.sent[0].body

    # Next tick sleeps quietly without repeating the warning
    r2 = run_monitor_tick(
        bundle, no_llm=True, schedule_source=_StaticSchedule([]), notifiers=[notifier]
    )
    assert r2.skipped_due_to_pause is True
    assert len(notifier.sent) == 1


def test_bundler_packer_blocks_path_traversal_and_absolute_paths(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("MOODLE_TOKEN=TOP_SECRET_LEAK_999\n", encoding="utf-8")
    (tmp_path / "config.yaml").write_text("timezone: Asia/Tomsk\n", encoding="utf-8")
    course_dir = tmp_path / "courses" / "math"
    raw_dir = course_dir / "raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / "1_notes.md").write_text("Легитимный конспект лекции 1", encoding="utf-8")

    manifest = CourseManifest(
        generated_at_iso=datetime.now(TZ).isoformat(),
        course_id=1,
        course_name="Матан",
        course_dir_name="math",
        total_files=1,
        extractable_files=1,
        scanned_or_non_extractable_files=0,
        files=[
            ManifestFileEntry(
                id="1:1:1_notes.md",
                module_id=1,
                module_type="resource",
                filename="1_notes.md",
                raw_rel_path="raw/1_notes.md",
                extension=".md",
                size_bytes=50,
                extractable=True,
            )
        ],
    )
    plan = BundlePlan(
        course="math",
        bundles=[
            BundleItemPlan(
                name="study",
                files=[
                    "../../.env",
                    "../../config.yaml",
                    str((tmp_path / ".env").resolve()),
                    "1:1:1_notes.md",
                ],
            )
        ],
    )
    write_manifest(manifest, course_dir / "manifest.json")
    reports = pack_bundles(course_dir=course_dir, plan=plan)
    assert len(reports) == 1
    rep = reports[0]
    assert rep.included_sources == ["1_notes.md"]
    assert len(rep.skipped_sources) == 3
    bundle_text = rep.output_files[0].read_text(encoding="utf-8")
    assert "TOP_SECRET_LEAK_999" not in bundle_text
    assert "Легитимный конспект лекции 1" in bundle_text


def test_telegram_multichunk_400_fallback_no_duplicates_and_media_silent(tmp_path: Path) -> None:
    sent_payloads: list[dict[str, Any]] = []
    html_attempt = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sendMessage"):
            body = json.loads(request.content.decode("utf-8"))
            sent_payloads.append(body)
            if body.get("parse_mode") == "HTML":
                html_attempt["count"] += 1
                # Fail ONLY the 2nd HTML chunk with HTTP 400
                if html_attempt["count"] == 2:
                    return httpx.Response(400, json={"ok": False, "description": "Bad HTML"})
            return httpx.Response(200, json={"ok": True})
        if request.url.path.endswith("/sendPhoto"):
            raw = request.content.decode("utf-8", errors="ignore")
            sent_payloads.append({"media_body": raw})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404)

    tg = TelegramNotifier(
        bot_token="12345:SECRET_TOK",
        chat_id="999",
        silent_by_default=True,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    # Build a 3-chunk message (> 8000 chars)
    long_body = "\n".join(f"Строка {i:03d}: " + ("А" * 80) for i in range(110))
    ok = tg.send(NotificationMessage(title="Длинное", body=long_body))
    assert ok is True
    # 3 HTML attempts + 1 single plain retry for chunk #2 = 4 requests (chunk #1 NEVER duplicated!)
    assert len(sent_payloads) == 4
    assert sent_payloads[0].get("parse_mode") == "HTML" and "(1/3)" in sent_payloads[0]["text"]
    assert sent_payloads[1].get("parse_mode") == "HTML" and "(2/3)" in sent_payloads[1]["text"]
    assert "parse_mode" not in sent_payloads[2] and "(2/3)" in sent_payloads[2]["text"]
    assert sent_payloads[3].get("parse_mode") == "HTML" and "(3/3)" in sent_payloads[3]["text"]

    # sendPhoto during quiet hours passes disable_notification=true
    png_path = tmp_path / "grid.png"
    png_path.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")
    assert tg.send_photo(png_path, caption="Сетка") is True
    media_raw = sent_payloads[-1]["media_body"]
    assert 'name="disable_notification"' in media_raw
    assert "true" in media_raw


def test_wintoast_suppressed_does_not_mark_digest_delivered_when_telegram_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _make_bundle(tmp_path)
    monkeypatch.setattr(
        "studyhub.notifiers.win_toast.subprocess.run",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("Toast must stay silent")),
    )
    failed_tg = _RecNotifier(ok=False)
    suppressed_toast = WinToastNotifier(silent_by_default=True)

    res = generate_morning_digest(
        bundle,
        target_date=date(2026, 12, 30),
        schedule_source=_StaticSchedule([]),
        notifiers=[failed_tg, suppressed_toast],
    )
    assert res.delivered_count == 0
    state, _ = load_monitor_state(bundle.paths.monitor_state_file)
    assert state.last_digest_date is None


def test_quiet_hours_empty_windows_does_not_resurrect_default() -> None:
    explicit_empty = MonitorConfig(quiet_hours_windows=[])
    assert explicit_empty.effective_quiet_windows == []
    assert (
        is_in_any_quiet_window(
            datetime(2026, 12, 31, 2, 0, tzinfo=TZ),
            enabled=True,
            windows=explicit_empty.effective_quiet_windows,
        )
        is False
    )

    legacy = MonitorConfig(
        quiet_hours_windows=None, quiet_hours_start="23:00", quiet_hours_end="07:30"
    )
    assert legacy.effective_quiet_windows == [("23:00", "07:30")]


def test_cli_and_grid_renderer_import_without_pil() -> None:
    code = (
        "import sys; sys.modules['PIL'] = None; "
        "import studyhub.cli; import studyhub.schedule.grid_renderer; print('IMPORT_OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "IMPORT_OK" in proc.stdout


def test_cli_fetch_course_passes_active_only_not_all_courses(
    isolated_workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_active_flags: list[bool] = []

    class _FakeClient:
        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def resolve_course(
            self,
            selector: str,
            *,
            course_aliases: dict[str, str | int] | None = None,
            active_only: bool = False,
        ) -> MoodleCourse:
            seen_active_flags.append(active_only)
            return MoodleCourse(id=5874, fullname="Базы данных", shortname="БД")

    class _FakeSyncRes:
        course = MoodleCourse(id=5874, fullname="Базы данных", shortname="БД")
        error_count = 0
        new_count = 0
        updated_count = 0
        unchanged_count = 0
        downloaded_count = 0
        external_urls: list[object] = []
        manifest_path = None
        files: list[object] = []

    monkeypatch.setattr("studyhub.cli._build_moodle_client_or_exit", lambda _b: _FakeClient())
    monkeypatch.setattr("studyhub.cli.sync_course", lambda *a, **kw: _FakeSyncRes())

    runner = CliRunner()
    base = [
        "--config",
        str(isolated_workspace / "config.yaml"),
        "--env",
        str(isolated_workspace / ".env"),
    ]
    r1 = runner.invoke(app, ["fetch", "--course", "5874", *base])
    assert r1.exit_code == 0, r1.output
    r2 = runner.invoke(app, ["fetch", "--course", "5874", "--all-courses", *base])
    assert r2.exit_code == 0, r2.output
    assert seen_active_flags == [True, False]


def test_planner_resolves_course_name_not_raw_from_hashes(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path, course_aliases={"бд": 5874})
    now = datetime(2027, 1, 10, 12, 0, tzinfo=TZ)
    atomic_write_json(
        bundle.paths.moodle_hashes_file,
        {
            "5874:10:lecture.pdf": {
                "course_id": 5874,
                "module_id": 10,
                "module_type": "resource",
                "filename": "lecture.pdf",
                "local_rel_path": "raw/10_lecture.pdf",
                "sha256": "abc",
                "last_synced_iso": (now - timedelta(hours=3)).isoformat(),
            },
            "9999:20:other.pdf": {
                "course_id": 9999,
                "module_id": 20,
                "module_type": "resource",
                "filename": "other.pdf",
                "local_rel_path": "raw/20_other.pdf",
                "sha256": "def",
                "last_synced_iso": (now - timedelta(hours=2)).isoformat(),
            },
        },
    )
    ctx = build_plan_context(
        bundle, days=3, offline=True, schedule_source=_StaticSchedule([]), now=now
    )
    by_file = {f.filename: f.course for f in ctx.recent_course_files}
    assert by_file["lecture.pdf"] == "бд"
    assert by_file["other.pdf"] == "course_9999"
    assert all(c.lower() != "raw" for c in by_file.values())


def test_deadlines_override_no_numeric_id_collision_between_assign_and_quiz(
    tmp_path: Path,
) -> None:
    bundle = _make_bundle(tmp_path, tracked_courses=[5874])
    now = datetime(2027, 1, 10, 12, 0, tzinfo=TZ)
    due_in_3d = int((now + timedelta(days=3)).timestamp())

    # Ignore Moodle assignment ID 500
    set_moodle_deadline_overrides(bundle.paths.deadline_overrides_file, ids=[500], status="ignored")

    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        fn = form["wsfunction"][0]
        if fn == "core_webservice_get_site_info":
            return httpx.Response(200, json={"userid": 1, "sitename": "iDO", "functions": []})
        if fn == "core_enrol_get_users_courses":
            return httpx.Response(200, json=[{"id": 5874, "fullname": "Базы данных"}])
        if fn == "mod_assign_get_assignments":
            return httpx.Response(
                200,
                json={
                    "courses": [
                        {
                            "id": 5874,
                            "fullname": "Базы данных",
                            "assignments": [
                                {"id": 500, "cmid": 700, "name": "Лаба 1", "duedate": due_in_3d}
                            ],
                        }
                    ]
                },
            )
        if fn == "core_calendar_get_action_events_by_timesort":
            return httpx.Response(
                200,
                json={
                    "events": [
                        {
                            "id": 500,
                            "instance": 500,
                            "cmid": 888,
                            "name": "Тест по SQL",
                            "modulename": "quiz",
                            "timesort": due_in_3d,
                            "course": {"id": 5874, "fullname": "Базы данных"},
                        }
                    ]
                },
            )
        return httpx.Response(200, json={})

    moodle = MoodleClient(
        base_url="https://lms.tsu.ru",
        token="fake-tok",
        max_retries=0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    snap = build_deadlines_snapshot(bundle, moodle_client=moodle, now=now)
    # Assignment 500 is ignored, while Quiz with identical numeric ID 500 MUST remain visible!
    assert [d.title for d in snap.deadlines] == ["Тест по SQL"]


def test_sync_schedule_midweek_populates_monday_tuesday_in_grid_only(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    # Mon 2026-12-07 and Thu 2026-12-10; sync starts on Wed 2026-12-09
    mon_ev = UpstreamEvent(
        id="u:mon",
        start=datetime(2026, 12, 7, 10, 35, tzinfo=TZ),
        end=datetime(2026, 12, 7, 12, 10, tzinfo=TZ),
        subject="Понедельничный Матан",
        type="lecture",
        lesson_number=2,
    )
    thu_ev = UpstreamEvent(
        id="u:thu",
        start=datetime(2026, 12, 10, 14, 45, tzinfo=TZ),
        end=datetime(2026, 12, 10, 16, 20, tzinfo=TZ),
        subject="Четверговые БД",
        type="practice",
        lesson_number=4,
    )
    sync_schedule(
        bundle,
        days=7,
        start_date=date(2026, 12, 9),
        source=_StaticSchedule([mon_ev, thu_ev]),
    )
    agent_json = json.loads(bundle.paths.schedule_agent_file.read_text(encoding="utf-8"))
    grid_md = bundle.paths.schedule_grid_md_file.read_text(encoding="utf-8")
    # Agent JSON strictly starts from Wednesday (date_from=2026-12-09)
    assert [ev["subject"] for ev in agent_json["events"]] == ["Четверговые БД"]
    # Weekly grid MD includes Monday's class too!
    assert "Понедельничный Матан" in grid_md
    assert "Четверговые БД" in grid_md


def test_uni_web_corrupted_cache_raises_schedule_fetch_error(tmp_path: Path) -> None:
    cache_path = tmp_path / "state" / "schedule_upstream.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text("{broken json!!!", encoding="utf-8")
    src = InTimeScheduleSource(
        config=ScheduleConfig(
            api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
            group_id="g1",
        ),
        tz=TZ,
        cache_path=cache_path,
    )
    with pytest.raises(ScheduleFetchError, match="Corrupted schedule cache"):
        src.fetch(date(2026, 12, 7), date(2026, 12, 13), offline=True)


def test_pe_feed_first_sync_without_extra_does_not_flag_extra_updated(tmp_path: Path) -> None:
    feed = PEFeed(
        generated_at_iso=datetime.now(TZ).isoformat(),
        regular_sha256="sha-reg-1",
        extra_sha256=None,
        regular_slots=[
            PERegularSlot(
                department="ЛФК",
                weekday="monday",
                start_time="10:35",
                end_time="12:10",
                teacher="Соловьева А.Л.",
                location="зал №05",
            )
        ],
    )
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=feed.model_dump(mode="json"))
        )
    )
    report = sync_pe_from_source(
        pe_cfg=PEConfig(
            enabled=True,
            source_mode="feed",
            feed_url="https://example.test/pe.json",
            department="ЛФК",
        ),
        tracker_path=tmp_path / "state" / "pe_tracker.json",
        tz=TZ,
        http_client=client,
    )
    assert report.regular_updated is True
    assert report.extra_updated is False


def test_proxy_url_password_redacted_in_config_and_detect_chat_id(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        """
timezone: "Asia/Tomsk"
moodle:
  base_url: "https://lms.tsu.ru"
schedule:
  api_url: "https://intime.tsu.ru/api/web/v1/schedule/group"
  group_id: "g1"
notifiers:
  telegram:
    proxy_url: "socks5://alice:MyProxyPass%2199@127.0.0.1:1080"
""".strip()
        + "\n",
        encoding="utf-8",
    )
    load_settings(root_dir=tmp_path)
    redacted_cfg = redact_text("auth failed for MyProxyPass!99 / MyProxyPass%2199")
    assert "MyProxyPass!99" not in redacted_cfg
    assert "MyProxyPass%2199" not in redacted_cfg

    # detect_telegram_chat_id registers proxy password BEFORE making the network call
    def err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "Proxy failed for token=999:SUPER_BOT_TOK password=FreshProxySecret777"
        )

    with pytest.raises(ValueError) as exc_info:
        detect_telegram_chat_id(
            bot_token="999:SUPER_BOT_TOK",
            proxy_url="socks5://u:FreshProxySecret777@127.0.0.1:1080",
            client=httpx.Client(transport=httpx.MockTransport(err_handler)),
        )
    err_str = str(exc_info.value)
    assert "SUPER_BOT_TOK" not in err_str
    assert "FreshProxySecret777" not in err_str


def test_updater_fresh_zip_baselines_without_false_alert_and_ntfs_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Fresh ZIP workspace with NO state/installed_commit.txt -> baselines silently
    gh_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={
                    "sha": "1111aaaa2222bbbb",
                    "html_url": "https://github.com/ta1ren-dev/StudyHub/commit/1111",
                    "commit": {"message": "init", "committer": {"date": "2027-01-01T00:00:00Z"}},
                },
            )
        )
    )
    chk = check_github_update(
        tmp_path, repo="ta1ren-dev/StudyHub", branch="main", client=gh_client
    )
    assert chk.update_available is False
    assert chk.local_sha == "1111aaaa2222bbbb"
    assert (tmp_path / "state" / "installed_commit.txt").read_text(encoding="utf-8").strip() == (
        "1111aaaa2222bbbb"
    )

    # 2. Case-insensitive NTFS protection + config.local.yaml + updatable state/*.example.yaml
    (tmp_path / "config.yaml").write_text("keep: 1\n", encoding="utf-8")
    (tmp_path / "config.local.yaml").write_text("local: 1\n", encoding="utf-8")
    (tmp_path / "state" / "monitor_state.json").write_text('{"ok": true}', encoding="utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("StudyHub-main/CONFIG.YAML", "BAD")
        zf.writestr("StudyHub-main/Config.Local.YAML", "BAD")
        zf.writestr("StudyHub-main/STATE/monitor_state.json", "BAD")
        zf.writestr("StudyHub-main/state/schedule_overrides.example.yaml", "recurring_rules: []\n")

    res = apply_github_update(
        tmp_path,
        repo="ta1ren-dev/StudyHub",
        reinstall=False,
        remote_sha="2222cccc",
        zip_bytes=buf.getvalue(),
    )
    assert res.files_updated == 1
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == "keep: 1\n"
    assert (tmp_path / "config.local.yaml").read_text(encoding="utf-8") == "local: 1\n"
    assert (tmp_path / "state" / "monitor_state.json").read_text(encoding="utf-8") == '{"ok": true}'
    assert (tmp_path / "state" / "schedule_overrides.example.yaml").is_file()

    # 3. Locked-file WinError 32 during pip reinstall produces clear Russian guidance
    class _LockedProc:
        returncode = 1
        stdout = ""
        stderr = "ERROR: [WinError 32] The process cannot access the file because it is being used"

    monkeypatch.setattr("studyhub.updater._find_git_executable", lambda: None)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("studyhub.updater._run_hidden", lambda *a, **kw: _LockedProc())
    with pytest.raises(UpdateError, match=r"scripts\\setup\.bat"):
        apply_github_update(
            tmp_path,
            repo="ta1ren-dev/StudyHub",
            reinstall=True,
            remote_sha="2222cccc",
            zip_bytes=buf.getvalue(),
        )
