"""Milestone 8 tests: TSU bell gaps, PE overlap matching, MD/PNG grids, Telegram media, digest."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import yaml
from PIL import Image
from typer.testing import CliRunner

from studyhub.cli import app
from studyhub.config import (
    AppConfig,
    EnvSecrets,
    LLMConfig,
    MoodleConfig,
    NotifiersConfig,
    PEConfig,
    ScheduleConfig,
    SettingsBundle,
    StudyHubPaths,
    SubgroupConfig,
)
from studyhub.deadlines import add_custom_deadline
from studyhub.monitor.digest import generate_morning_digest
from studyhub.notifiers import BaseNotifier, NotificationMessage, TelegramNotifier
from studyhub.schedule import (
    AgentSchedule,
    AgentScheduleEvent,
    BaseScheduleSource,
    FetchResult,
    PEMeta,
    UpstreamEvent,
    build_day_timeline,
    import_pe_xlsx_into_tracker,
    log_pe_visit,
    match_event_to_bell_slot,
    parse_intime_payload,
    render_schedule_grid_markdown,
    render_schedule_grid_png,
    render_schedule_markdown,
    set_pe_semester_offset,
    sync_schedule,
)

TZ = ZoneInfo("Asia/Tomsk")
DOCS_DIR = Path(__file__).resolve().parent.parent / "docs"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
FAKE_TG_TOKEN = "123456789:AAH_super_secret_m8_token_xyz"


class _StaticSource(BaseScheduleSource):
    source_name = "uni_web"

    def __init__(self, events: list[UpstreamEvent]) -> None:
        self._events = events

    def fetch(self, date_from: date, date_to: date, *, offline: bool = False) -> FetchResult:
        return FetchResult(events=list(self._events), fetched_at=datetime.now(TZ))


class _RecordingNotifier(BaseNotifier):
    name = "rec"

    def __init__(self) -> None:
        self.sent: list[NotificationMessage] = []

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        self.sent.append(message)
        return True


def _make_ev(
    ev_id: str,
    day: date,
    start_hm: tuple[int, int],
    end_hm: tuple[int, int],
    subject: str,
    *,
    status: str = "normal",
    source: str = "uni_web",
    lesson_number: int | None = None,
    room: str = "302 (2)",
    teacher: str = "Иванов И.И.",
    pe_meta: PEMeta | None = None,
) -> AgentScheduleEvent:
    st = datetime(day.year, day.month, day.day, start_hm[0], start_hm[1], tzinfo=TZ)
    en = datetime(day.year, day.month, day.day, end_hm[0], end_hm[1], tzinfo=TZ)
    return AgentScheduleEvent(
        id=ev_id,
        start_iso=st.isoformat(),
        end_iso=en.isoformat(),
        subject=subject,
        type="practice",
        room=room,
        teacher=teacher,
        status=status,  # type: ignore[arg-type]
        blocks_time=(status != "skip" and source != "vk_pe_xlsx"),
        source=source,
        lesson_number=lesson_number,
        pe_meta=pe_meta,
    )


def _make_bundle(tmp_path: Path, *, pe_enabled: bool = True) -> SettingsBundle:
    cfg = AppConfig(
        timezone="Asia/Tomsk",
        moodle=MoodleConfig(base_url="https://lms.tsu.ru"),
        schedule=ScheduleConfig(
            api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
            group_id="bd5913a0-49f1-11f0-b3d9-b79d669f7333",
            horizon_days=14,
            subgroups=SubgroupConfig(default="а", by_subject={"физической культуре": "none"}),
        ),
        pe=PEConfig(
            enabled=pe_enabled,
            department="ЛФК",
            preferred_teachers=["Соловьева"],
            weekly_quota=2,
            semester_target=30,
        ),
        notifiers=NotifiersConfig(),
        llm=LLMConfig(enabled=False, provider="mock"),
    )
    secrets = EnvSecrets(_env_file=None)
    paths = StudyHubPaths.from_root(tmp_path)
    return SettingsBundle(config=cfg, secrets=secrets, paths=paths)


def test_gaps_logic_active_span_skip_preserved_and_shifted_pe_overlap() -> None:
    day = date(2026, 10, 7)

    # Shifted PE slots match TSU bell slots via >=30m overlap (09:00 -> pair 1, 15:00 -> pair 4)
    pe_slot1 = _make_ev(
        "pe:1",
        day,
        (9, 0),
        (10, 20),
        "Физкультура (ЛФК)",
        status="optional",
        source="vk_pe_xlsx",
        room="МАЯК",
        teacher="Шевченко В.В.",
        pe_meta=PEMeta(mode="regular", department="ЛФК"),
    )
    pe_slot3 = _make_ev(
        "pe:3",
        day,
        (12, 30),
        (14, 0),
        "Физкультура (ЛФК)",
        status="optional",
        source="vk_pe_xlsx",
        room="зал №05",
        teacher="Соловьева А.Л.",
        pe_meta=PEMeta(is_preferred_teacher=True, mode="regular", department="ЛФК"),
    )
    pe_slot4 = _make_ev(
        "pe:4",
        day,
        (15, 0),
        (16, 20),
        "Физкультура (ЛФК)",
        status="optional",
        source="vk_pe_xlsx",
        room="РОЩА ТГУ",
        teacher="Лим М.С.",
        pe_meta=PEMeta(mode="regular", department="ЛФК"),
    )
    assert match_event_to_bell_slot(pe_slot1) == 1
    assert match_event_to_bell_slot(pe_slot3) == 3
    assert match_event_to_bell_slot(pe_slot4) == 4

    # Case A: Active pairs 2 and 5, skip class at pair 4, empty at pair 3 (with PE!)
    c2 = _make_ev("c2", day, (10, 35), (12, 10), "Матан", lesson_number=2)
    c4_skip = _make_ev("c4", day, (14, 45), (16, 20), "Экономика", status="skip", lesson_number=4)
    c5 = _make_ev("c5", day, (16, 35), (18, 10), "Базы данных", lesson_number=5)

    timeline = build_day_timeline(
        [c2, c4_skip, c5, pe_slot1, pe_slot3], include_standalone_pe=False
    )
    assert [(r.lesson_number, r.kind) for r in timeline] == [
        (2, "events"),
        (3, "gap"),
        (4, "events"),  # skipped class preserved!
        (5, "events"),
    ]
    # Gap at pair 3 received shifted PE option (12:30-14:00)
    gap_row = timeline[1]
    assert len(gap_row.pe_options) == 1
    assert "Соловьева" in gap_row.pe_options[0].teacher

    # Case B: Only 1 active class (+ 1 skipped class) -> ZERO synthetic gaps!
    tl_single = build_day_timeline([c2, c4_skip], include_standalone_pe=False)
    assert [r.kind for r in tl_single] == ["events", "events"]
    assert all(r.kind != "gap" for r in tl_single)

    # Case C: Zero active classes -> ZERO synthetic gaps!
    assert build_day_timeline([], include_standalone_pe=False) == []


def test_real_sample_week_renders_grid_md_png_and_keeps_agent_json_clean(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path, pe_enabled=True)
    import_pe_xlsx_into_tracker(
        FIXTURES_DIR / "sample_pe_regular_3.xlsx",
        tracker_path=bundle.paths.pe_tracker_file,
        pe_cfg=bundle.config.pe,
        tz=TZ,
    )
    set_pe_semester_offset(bundle.paths.pe_tracker_file, 12)

    raw_sample = json.loads(
        (DOCS_DIR / "sample_schedule_response.json").read_text(encoding="utf-8")
    )
    events, _ = parse_intime_payload(
        raw_sample,
        group_id=bundle.config.schedule.group_id,
        tz=TZ,
        subgroups=bundle.config.schedule.subgroups,
    )
    # Add a stacked 2nd event in an existing slot to stress-test dynamic row height!
    first_day = min(ev.start.date() for ev in events)
    week_monday = first_day - timedelta(days=first_day.weekday())
    stacked_ev = UpstreamEvent(
        id="custom:long-stacked",
        start=datetime(first_day.year, first_day.month, first_day.day, 10, 35, tzinfo=TZ),
        end=datetime(first_day.year, first_day.month, first_day.day, 12, 10, tzinfo=TZ),
        subject="Дополнительный спецкурс по алгоритмам и структурам данных повышенной сложности",
        type="lecture",
        raw_type="EXAM",
        room="ауд. 302 (2 корп.)",
        teacher="Преподаватель Имя Отчество",
        lesson_number=2,
    )

    sync_schedule(
        bundle,
        days=7,
        start_date=week_monday,
        source=_StaticSource([*events, stacked_ev]),
    )

    # 1. Agent JSON contract strictly has ZERO synthetic 'Окно' events!
    agent_data = json.loads(bundle.paths.schedule_agent_file.read_text(encoding="utf-8"))
    assert all("Окно" not in ev["subject"] for ev in agent_data["events"])
    assert all(ev["source"] != "gap" for ev in agent_data["events"])

    # 2. Human MD & Grid MD contain explicit gaps and PE hints
    human_md = bundle.paths.schedule_human_file.read_text(encoding="utf-8")
    grid_md = bundle.paths.schedule_grid_md_file.read_text(encoding="utf-8")
    assert "⬜ **Окно**" in human_md and "⬜ Окно" in grid_md
    assert "Пн " in grid_md and "Сб " in grid_md

    # 3. Grid PNG is valid, width == 1560, dynamic height > 600
    assert bundle.paths.schedule_grid_png_file.is_file()
    with Image.open(bundle.paths.schedule_grid_png_file) as im:
        assert im.format == "PNG"
        assert im.width == 1560
        assert im.height > 600

    # 4. Empty vacation week renders gracefully without errors
    empty_sched = AgentSchedule(
        generated_at_iso=datetime.now(TZ).isoformat(),
        timezone="Asia/Tomsk",
        group_id="g",
        horizon_days=7,
        events=[],
    )
    empty_md = render_schedule_grid_markdown(empty_sched, week_start=date(2027, 7, 5))
    assert "На этой неделе пар нет" in empty_md
    empty_png = render_schedule_grid_png(
        empty_sched, tmp_path / "empty_grid.png", week_start=date(2027, 7, 5)
    )
    with Image.open(empty_png) as im_empty:
        assert im_empty.width == 1560 and im_empty.height == 340
    assert render_schedule_markdown(empty_sched)


def test_telegram_send_photo_and_document_proxy_header_and_redaction(tmp_path: Path) -> None:
    png_file = tmp_path / "grid.png"
    Image.new("RGB", (40, 40), "#111827").save(png_file)
    md_file = tmp_path / "grid.md"
    md_file.write_text("# Расписание\n", encoding="utf-8")

    seen_calls: list[tuple[str, str | None, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_calls.append(
            (str(request.url), request.headers.get("X-StudyHub-Secret"), request.content)
        )
        return httpx.Response(200, json={"ok": True})

    tg = TelegramNotifier(
        bot_token=FAKE_TG_TOKEN,
        chat_id="999888",
        api_base_url="https://tg-relay.example.workers.dev/",
        proxy_secret="worker-secret-777",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    assert tg.send_photo(png_file, caption="Неделя <12.01–17.01>") is True
    assert tg.send_document(md_file, caption="grid.md") is True

    assert seen_calls[0][0].endswith("/sendPhoto")
    assert seen_calls[0][0].startswith("https://tg-relay.example.workers.dev/bot")
    assert seen_calls[0][1] == "worker-secret-777"
    assert b"&lt;12.01" in seen_calls[0][2]

    assert seen_calls[1][0].endswith("/sendDocument")
    assert seen_calls[1][1] == "worker-secret-777"


def test_digest_compact_phone_screen_gaps_pe_line_and_max5_deadlines(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path, pe_enabled=True)
    import_pe_xlsx_into_tracker(
        FIXTURES_DIR / "sample_pe_regular_3.xlsx",
        tracker_path=bundle.paths.pe_tracker_file,
        pe_cfg=bundle.config.pe,
        tz=TZ,
    )
    set_pe_semester_offset(bundle.paths.pe_tracker_file, 13)
    log_pe_visit(bundle.paths.pe_tracker_file, visit_date=date(2026, 10, 5), tz=TZ)

    # Wed 2026-10-07: active pairs 2 and 4 -> gap at pair 3 (where Соловьева LFK 12:25-14:00 fits!)
    wed = date(2026, 10, 7)
    classes = [
        UpstreamEvent(
            id="u:2",
            start=datetime(2026, 10, 7, 10, 35, tzinfo=TZ),
            end=datetime(2026, 10, 7, 12, 10, tzinfo=TZ),
            subject="Математический анализ",
            type="lecture",
            room="302 (2)",
            lesson_number=2,
        ),
        UpstreamEvent(
            id="u:4",
            start=datetime(2026, 10, 7, 14, 45, tzinfo=TZ),
            end=datetime(2026, 10, 7, 16, 20, tzinfo=TZ),
            subject="Базы данных",
            type="practice",
            room="204 (2)",
            lesson_number=4,
        ),
    ]

    # Add 7 custom deadlines within next 7 days -> digest must display max 5 + "… и ещё 2"
    for i in range(1, 8):
        add_custom_deadline(
            bundle.paths.deadline_overrides_file,
            course="Курс",
            title=f"Задача {i}",
            due_str=(wed + timedelta(days=min(i, 6))).isoformat(),
            tz=TZ,
        )

    notifier = _RecordingNotifier()
    res = generate_morning_digest(
        bundle,
        target_date=wed,
        schedule_source=_StaticSource(classes),
        notifiers=[notifier],
    )
    assert res.classes_count == 2  # PE options do not inflate classes_count!
    assert res.deadlines_count == 7
    assert "⬜ Окно · 🏃 можно на ЛФК" in res.body
    assert "🏃 Физра (ЛФК): 1/2 на неделе (14/30) · сегодня свободно:" in res.body
    assert "Задача 5" in res.body
    assert "Задача 6" not in res.body
    assert "… и ещё 2" in res.body


def test_cli_schedule_send_dry_run_preserves_existing_agent_json(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path, pe_enabled=False)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(bundle.config.model_dump(mode="json"), allow_unicode=True),
        encoding="utf-8",
    )
    # Copy real sample schedule as local upstream cache
    bundle.paths.upstream_schedule_file.parent.mkdir(parents=True, exist_ok=True)
    bundle.paths.upstream_schedule_file.write_text(
        (DOCS_DIR / "sample_schedule_response.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    # Pre-seed a sentinel 14-day schedule_agent.json to verify `schedule send` does not clobber it
    bundle.paths.schedule_agent_file.parent.mkdir(parents=True, exist_ok=True)
    bundle.paths.schedule_agent_file.write_text('{"sentinel": "14d-intact"}', encoding="utf-8")

    runner = CliRunner()
    r = runner.invoke(
        app,
        [
            "schedule",
            "send",
            "--week",
            "--with-md",
            "--offline",
            "--dry-run",
            "--config",
            str(cfg_path),
        ],
    )
    assert r.exit_code == 0, r.output
    assert bundle.paths.schedule_grid_png_file.is_file()
    assert bundle.paths.schedule_grid_md_file.is_file()
    assert bundle.paths.schedule_human_file.is_file()
    assert json.loads(bundle.paths.schedule_agent_file.read_text(encoding="utf-8")) == {
        "sentinel": "14d-intact"
    }
