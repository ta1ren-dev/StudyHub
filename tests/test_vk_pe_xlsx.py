"""Milestone 6 tests: PE .xlsx parser (all 5 real fixtures), PEFeed, VK/feed, tracker, monitor."""

from __future__ import annotations

import io
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import openpyxl
import pytest
from typer.testing import CliRunner

from studyhub.cli import app
from studyhub.config import (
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
)
from studyhub.llm.base import BaseLLMAdapter
from studyhub.monitor.runner import run_monitor_tick
from studyhub.notifiers.base import BaseNotifier, NotificationMessage
from studyhub.schedule.base import BaseScheduleSource
from studyhub.schedule.exporter import sync_schedule
from studyhub.schedule.models import FetchResult, UpstreamEvent
from studyhub.schedule.vk_pe_xlsx import (
    PEError,
    PEFeed,
    VKWallClient,
    build_pe_feed_from_vk,
    build_pe_schedule_events,
    count_semester_visits,
    count_weekly_visits,
    filter_extra_slots,
    filter_regular_slots,
    filter_relevant_text_posts,
    import_pe_xlsx_into_tracker,
    load_pe_tracker,
    log_pe_visit,
    merge_pe_windows_into_schedule,
    parse_pe_xlsx_bytes,
    set_pe_semester_offset,
    sync_pe_from_source,
)

TZ = ZoneInfo("Asia/Tomsk")
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SERVICE_TABS = {
    "спорт. корпус",
    '"Атлет"',
    "6 зал",
    "бассейн",
    "Расписание врачей",
    "медицинский кабинет",
    "Кураторский час",
}


class _RecordingNotifier(BaseNotifier):
    name = "recording"

    def __init__(self) -> None:
        self.messages: list[NotificationMessage] = []

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        self.messages.append(message)
        return True


class _StaticScheduleSource(BaseScheduleSource):
    source_name = "uni_web"

    def __init__(self, events: list[UpstreamEvent]) -> None:
        self._events = events

    def fetch(self, date_from: date, date_to: date, *, offline: bool = False) -> FetchResult:
        return FetchResult(events=list(self._events), fetched_at=datetime.now(TZ))


class _FakeFallbackLLM(BaseLLMAdapter):
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls = 0

    def complete(self, prompt: str, *, timeout_seconds: int | None = None) -> str:
        self.calls += 1
        return json.dumps(self.payload, ensure_ascii=False)


def _make_bundle(
    tmp_path: Path, *, pe_cfg: PEConfig, vk_token: str | None = None
) -> SettingsBundle:
    cfg = AppConfig(
        timezone="Asia/Tomsk",
        moodle=MoodleConfig(base_url="https://lms.tsu.ru"),
        schedule=ScheduleConfig(
            api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
            group_id="test-group-id",
            horizon_days=14,
        ),
        pe=pe_cfg,
        monitor=MonitorConfig(auto_vacation=False),
        updates=UpdatesConfig(enabled=False),
        notifiers=NotifiersConfig(),
        llm=LLMConfig(enabled=False, provider="mock"),
    )
    secrets = EnvSecrets(_env_file=None, vk_access_token=vk_token)
    paths = StudyHubPaths.from_root(tmp_path)
    return SettingsBundle(config=cfg, secrets=secrets, paths=paths)


# ------------------------------------------------------------------------------
# 1. Real Fixture Tests (all 5 docs/*.xlsx workbooks)
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filename",
    [
        "sample_pe_regular_1.xlsx",
        "sample_pe_regular_2.xlsx",
        "sample_pe_regular_3.xlsx",
    ],
)
def test_real_regular_fixtures_parse_and_skip_service_tabs(filename: str) -> None:
    path = FIXTURES_DIR / filename
    assert path.is_file(), f"Missing real fixture: {path}"

    kind, reg_slots, ext_slots, ann, d_from, d_to, used_llm = parse_pe_xlsx_bytes(
        path.read_bytes(), fallback_year=2026
    )

    assert kind == "regular"
    assert not used_llm
    assert ext_slots == []
    assert ann is None and d_from is None and d_to is None
    assert len(reg_slots) > 150

    parsed_sheets = {s.sheet_name for s in reg_slots}
    assert parsed_sheets.isdisjoint(SERVICE_TABS)

    # LFK works across renamed sheets ("ЛФК Лим..." in v1/v2, "расписание ЛФК" in v3)
    lfk = filter_regular_slots(reg_slots, PEConfig(enabled=True, department="ЛФК"))
    assert len(lfk) >= 15
    assert any("соловьева" in s.teacher.lower() for s in lfk)

    # Powertraining/bodybuilding synonym works across v1/v2 ("бодибилдинг") and v3 ("пауэртренинг")
    pt = filter_regular_slots(reg_slots, PEConfig(enabled=True, department="пауэртренинг"))
    assert len(pt) >= 10

    # Reshuffled OFP sheets all resolve under "ОФП"
    ofp = filter_regular_slots(reg_slots, PEConfig(enabled=True, department="ОФП"))
    assert len(ofp) >= 40


def test_real_regular_v3_edge_cases_r32_3row_multisport_and_filters() -> None:
    raw = (FIXTURES_DIR / "sample_pe_regular_3.xlsx").read_bytes()
    kind, reg, _, _, _, _, used_llm = parse_pe_xlsx_bytes(raw, fallback_year=2026)
    assert kind == "regular" and not used_llm

    # 1) Thursday LFK R32 mixed time + class row (Безбородова 09:00, Соловьева 14:45 роща)
    lfk = filter_regular_slots(reg, PEConfig(enabled=True, department="ЛФК"))
    thu_lfk = [s for s in lfk if s.weekday == "thursday"]
    assert any(
        s.start_time == "09:00" and s.end_time == "10:20" and "безбородова" in s.teacher.lower()
        for s in thu_lfk
    )
    assert any(
        s.start_time == "14:45"
        and s.end_time == "16:20"
        and "соловьева" in s.teacher.lower()
        and "роща" in s.location.lower()
        for s in thu_lfk
    )

    # 2) Wednesday LFK overriding time row (08:45-10:20 for Соловьева vs 09:00-10:20 for Шевченко)
    wed_lfk = [s for s in lfk if s.weekday == "wednesday"]
    assert any(
        s.start_time == "08:45" and s.end_time == "10:20" and "соловьева" in s.teacher.lower()
        for s in wed_lfk
    )
    assert any(
        s.start_time == "09:00" and s.end_time == "10:20" and "шевченко" in s.teacher.lower()
        for s in wed_lfk
    )

    # 3) 3-row volleyball/basketball layout + strict multi-sport separation
    vb = filter_regular_slots(reg, PEConfig(enabled=True, department="волейбол"))
    bb = filter_regular_slots(reg, PEConfig(enabled=True, department="баскетбол"))
    assert len(vb) == 12
    assert len(bb) == 12
    assert all(s.sport == "волейбол" for s in vb)
    assert all(s.sport == "баскетбол" for s in bb)
    bb_m1 = filter_regular_slots(
        reg,
        PEConfig(enabled=True, department="баскетбол", gender_filter="юноши", course_filter=1),
    )
    assert bb_m1
    assert all(s.gender in (None, "юноши") for s in bb_m1)
    assert any(s.course_min == 1 and s.course_max == 1 for s in bb_m1)

    # 4) Ushu vs Karate teacher->sport header mapping & stray dot after surname ("Ли. А.А.")
    wushu = filter_regular_slots(reg, PEConfig(enabled=True, department="ушу"))
    karate = filter_regular_slots(reg, PEConfig(enabled=True, department="каратэ"))
    assert len(wushu) > 0 and all("конькова" in s.teacher.lower() for s in wushu)
    assert len(karate) > 0 and all("ли а.а" in s.teacher.lower() for s in karate)

    # 5) Single-teacher header on Освобожденные ("ПРЕПОДАВАТЕЛЬ: ст.преп. ГАЛАЙЧУК Т.В.")
    osv = filter_regular_slots(reg, PEConfig(enabled=True, department="освобожден"))
    assert len(osv) == 12
    assert all("галайчук" in s.teacher.lower() for s in osv)

    # 6) SMG gender separation & powertraining course_filter
    smg_m = filter_regular_slots(
        reg, PEConfig(enabled=True, department="СМГ", gender_filter="юноши")
    )
    smg_f = filter_regular_slots(
        reg, PEConfig(enabled=True, department="СМГ", gender_filter="девушки")
    )
    assert smg_m and all(s.gender == "юноши" for s in smg_m)
    assert smg_f and all(s.gender == "девушки" for s in smg_f)

    pt1 = filter_regular_slots(
        reg, PEConfig(enabled=True, department="пауэртренинг", course_filter=1)
    )
    pt2 = filter_regular_slots(
        reg, PEConfig(enabled=True, department="пауэртренинг", course_filter=2)
    )
    assert pt1 and pt2 and len(pt1) != len(pt2)


def test_real_extra_v1_3_blocks_exceptions_and_duty_enrichment() -> None:
    raw = (FIXTURES_DIR / "sample_pe_extra_1.xlsx").read_bytes()
    kind, reg, ext, ann, d_from, d_to, used_llm = parse_pe_xlsx_bytes(raw, fallback_year=2026)

    assert kind == "extra" and not used_llm
    assert reg == []
    assert ann is not None and "прием преподавателей" in ann.lower()
    assert d_from == date(2026, 12, 21)
    assert d_to == date(2027, 1, 22)
    assert len(ext) == 130

    # Time exception 1: 2026-12-22 "10.30, кроме фитнеса - 12.30"
    dec22_fit = [
        s
        for s in filter_extra_slots(ext, PEConfig(enabled=True, department="фитнес"))
        if s.date == date(2026, 12, 22)
    ]
    assert any(s.start_time == "12:30" and "крупицкая" in s.teacher.lower() for s in dec22_fit)

    # Time exception 2: 2026-12-24 "10.30, кроме ГФП - 8.45"
    dec24_gfp = [
        s
        for s in filter_extra_slots(ext, PEConfig(enabled=True, department="ГФП"))
        if s.date == date(2026, 12, 24)
    ]
    assert any(s.start_time == "08:45" for s in dec24_gfp)

    # allowed_teachers must NOT drop extra makeup slots (different duty teachers rotate)
    lfk_extra = filter_extra_slots(
        ext,
        PEConfig(enabled=True, department="ЛФК", allowed_teachers=["Соловьева"]),
    )
    assert len(lfk_extra) == 19
    assert any("соловьева" in s.teacher.lower() for s in lfk_extra)
    assert any("шевченко" in s.teacher.lower() for s in lfk_extra)


def test_real_extra_v2_2_blocks_no_stale_december_and_typos() -> None:
    raw = (FIXTURES_DIR / "sample_pe_extra_2.xlsx").read_bytes()
    kind, _, ext, ann, d_from, d_to, used_llm = parse_pe_xlsx_bytes(raw, fallback_year=2026)

    assert kind == "extra" and not used_llm
    assert ann is not None and "02 ауд" in ann.lower()
    assert d_from == date(2027, 1, 11)
    assert d_to == date(2027, 1, 22)
    # Critical: Sheet 4 still holds stale December 2026 dates, which MUST NOT leak from Sheet 2!
    assert all(s.date.year == 2027 and s.date.month == 1 for s in ext)
    assert all(s.start_time == "09:00" for s in ext)

    # Duty teachers still enriched onto Jan 2027 slots
    lfk = filter_extra_slots(ext, PEConfig(enabled=True, department="ЛФК"))
    assert len(lfk) == 10
    assert any(s.date == date(2027, 1, 11) and "соловьева" in s.teacher.lower() for s in lfk)

    # Typo "СМГ (юн. и две.)" matches BOTH male & female gender_filter
    smg_m = filter_extra_slots(ext, PEConfig(enabled=True, department="СМГ", gender_filter="юноши"))
    smg_f = filter_extra_slots(
        ext, PEConfig(enabled=True, department="СМГ", gender_filter="девушки")
    )
    assert len(smg_m) == 10 and len(smg_f) == 10

    # Typo "баксетбол" in extra matches "баскетбол"
    bb = filter_extra_slots(ext, PEConfig(enabled=True, department="баскетбол"))
    assert len(bb) == 10


# ------------------------------------------------------------------------------
# 2. LLM Fallback on Unrecognized Non-Empty Workbook
# ------------------------------------------------------------------------------


def test_parse_pe_xlsx_llm_fallback_when_zero_slots_on_nonempty_workbook() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "StrangeLayout"
    for r in range(1, 6):
        ws.cell(r, 1, f"Row {r}")
        ws.cell(r, 2, f"Unstructured text {r}")
    buf = io.BytesIO()
    wb.save(buf)

    fake_llm = _FakeFallbackLLM(
        {
            "slots": [
                {
                    "weekday": "tuesday",
                    "start_time": "10:35",
                    "end_time": "12:10",
                    "department": "ЛФК",
                    "teacher": "Соловьева А.Л.",
                    "location": "зал №05",
                }
            ]
        }
    )

    # Without adapter -> 0 slots, no LLM
    _, reg0, _, _, _, _, used0 = parse_pe_xlsx_bytes(buf.getvalue(), llm_adapter=None)
    assert reg0 == [] and not used0

    # With adapter -> fallback recovers slot
    _, reg1, _, _, _, _, used1 = parse_pe_xlsx_bytes(buf.getvalue(), llm_adapter=fake_llm)
    assert used1 is True
    assert fake_llm.calls == 1
    assert len(reg1) == 1 and reg1[0].teacher == "Соловьева А.Л."


# ------------------------------------------------------------------------------
# 3. VK Client (POST-only token, redaction, Branch A/B/C) & source_mode
# ------------------------------------------------------------------------------


def test_vk_client_sends_token_in_post_body_only_and_classifies_branches() -> None:
    secret_tok = "vk1.a.SUPER_SECRET_TOKEN_XYZ987"
    reg_bytes = (FIXTURES_DIR / "sample_pe_regular_3.xlsx").read_bytes()
    ext_bytes = (FIXTURES_DIR / "sample_pe_extra_2.xlsx").read_bytes()
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if "api.vk.com/method/wall.get" in str(request.url):
            # Token MUST NEVER appear in URL query string!
            assert "access_token" not in str(request.url)
            assert secret_tok not in str(request.url)
            assert request.method == "POST"
            body = request.content.decode("utf-8")
            assert f"access_token={secret_tok}" in body
            return httpx.Response(
                200,
                json={
                    "response": {
                        "items": [
                            {
                                "id": 101,
                                "owner_id": -12345,
                                "date": 1760000300,
                                "text": (
                                    "Внимание! Занятие ЛФК у Соловьевой завтра в зале №05 "
                                    "переносится на 12:25"
                                ),
                                "attachments": [{"type": "photo", "photo": {"id": 1}}],
                            },
                            {
                                "id": 102,
                                "owner_id": -12345,
                                "date": 1760000200,
                                "text": "Поздравляем сборную с победой на Спартакиаде ТГУ!",
                                "attachments": [],
                            },
                            {
                                "id": 103,
                                "owner_id": -12345,
                                "date": 1760000100,
                                "text": "Расписание дополнительных занятий на сессию",
                                "attachments": [
                                    {
                                        "type": "doc",
                                        "doc": {
                                            "ext": "xlsx",
                                            "title": "доп_занятия.xlsx",
                                            "url": "https://vk.com/doc_extra.xlsx",
                                        },
                                    }
                                ],
                            },
                            {
                                "id": 104,
                                "owner_id": -12345,
                                "date": 1760000000,
                                "text": "Актуальное расписание занятий на семестр",
                                "attachments": [
                                    {
                                        "type": "doc",
                                        "doc": {
                                            "ext": "xlsx",
                                            "title": "raspisanie_2026.xlsx",
                                            "url": "https://vk.com/doc_regular.xlsx",
                                        },
                                    }
                                ],
                            },
                        ]
                    }
                },
            )
        if str(request.url) == "https://vk.com/doc_regular.xlsx":
            return httpx.Response(200, content=reg_bytes)
        if str(request.url) == "https://vk.com/doc_extra.xlsx":
            return httpx.Response(200, content=ext_bytes)
        return httpx.Response(404)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    vk_client = VKWallClient(access_token=secret_tok, client=http_client)
    feed, reg_upd, ext_upd, used_llm = build_pe_feed_from_vk(
        vk_token=secret_tok, domain="sportclubtsu", vk_client=vk_client, llm_adapter=None
    )

    assert reg_upd is True and ext_upd is True and used_llm is False
    assert len(feed.regular_slots) > 300
    assert len(feed.extra_slots) == 40
    # Spartakiad noise post #102 dropped; relevant post #101 kept
    assert [p.post_id for p in feed.text_posts] == [101]
    assert feed.text_posts[0].has_photo is True

    # Relevant text post filter matches LFK student, ignores Swimming student
    lfk_hits = filter_relevant_text_posts(
        feed.text_posts, PEConfig(enabled=True, department="ЛФК")
    )
    swim_hits = filter_relevant_text_posts(
        feed.text_posts, PEConfig(enabled=True, department="плавание")
    )
    assert len(lfk_hits) == 1
    assert swim_hits == []


def test_vk_client_redacts_token_on_api_error() -> None:
    secret_tok = "vk1.a.DO_NOT_LEAK_ME_55555"

    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"error": {"error_code": 5, "error_msg": f"Invalid token {secret_tok}"}},
        )

    vk = VKWallClient(
        access_token=secret_tok,
        client=httpx.Client(transport=httpx.MockTransport(err_handler)),
    )
    with pytest.raises(PEError) as exc_info:
        vk.get_wall_posts("sportclubtsu")
    assert secret_tok not in str(exc_info.value)


def test_source_mode_auto_falls_back_to_feed_url_without_vk_token(tmp_path: Path) -> None:
    raw_reg = (FIXTURES_DIR / "sample_pe_regular_3.xlsx").read_bytes()
    _, reg_slots, _, _, _, _, _ = parse_pe_xlsx_bytes(raw_reg, fallback_year=2026)
    feed = PEFeed(
        generated_at_iso=datetime.now(TZ).isoformat(),
        regular_sha256="sha-feed-1",
        regular_source_name="feed_regular.xlsx",
        regular_slots=reg_slots,
    )

    def feed_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://example.test/pe_feed.json"
        return httpx.Response(200, json=feed.model_dump(mode="json"))

    pe_cfg = PEConfig(
        enabled=True,
        source_mode="auto",
        feed_url="https://example.test/pe_feed.json",
        department="ЛФК",
        preferred_teachers=["Соловьева"],
    )
    tracker_path = tmp_path / "state" / "pe_tracker.json"
    report = sync_pe_from_source(
        pe_cfg=pe_cfg,
        tracker_path=tracker_path,
        tz=TZ,
        vk_token=None,
        http_client=httpx.Client(transport=httpx.MockTransport(feed_handler)),
    )
    assert report.source_used == "feed"
    assert report.regular_updated is True
    assert report.matching_regular_slots == 53


# ------------------------------------------------------------------------------
# 4. Attendance Tracker, Quota Auto-Hide, Extra Priority, InTime Merge & Buffer
# ------------------------------------------------------------------------------


def test_tracker_offset_quota_extra_priority_and_intime_buffer_merge(tmp_path: Path) -> None:
    pe_cfg = PEConfig(
        enabled=True,
        department="ЛФК",
        preferred_teachers=["Соловьева"],
        weekly_quota=2,
        semester_target=30,
        travel_buffer_minutes=15,
    )
    bundle = _make_bundle(tmp_path, pe_cfg=pe_cfg)
    tracker_path = bundle.paths.pe_tracker_file

    # Import BOTH regular_3 and extra_2
    import_pe_xlsx_into_tracker(
        FIXTURES_DIR / "sample_pe_regular_3.xlsx",
        tracker_path=tracker_path,
        pe_cfg=pe_cfg,
        tz=TZ,
    )
    import_pe_xlsx_into_tracker(
        FIXTURES_DIR / "sample_pe_extra_2.xlsx",
        tracker_path=tracker_path,
        pe_cfg=pe_cfg,
        tz=TZ,
    )

    # Set initial semester offset = 12, then log 1 visit on Mon 2026-10-05
    set_pe_semester_offset(tracker_path, 12)
    tracker, _ = log_pe_visit(tracker_path, visit_date=date(2026, 10, 5), note="зал №05", tz=TZ)
    assert count_semester_visits(tracker) == 13
    assert count_weekly_visits(tracker, date(2026, 10, 7)) == 1

    # Sync schedule on Wed 2026-10-07 with InTime class 10:35-12:10 (blocks 10:35 PE + ±15m)
    wed = date(2026, 10, 7)
    busy_class = UpstreamEvent(
        id="intime:math:1",
        start=datetime(2026, 10, 7, 10, 35, tzinfo=TZ),
        end=datetime(2026, 10, 7, 12, 10, tzinfo=TZ),
        subject="Математический анализ",
        type="lecture",
        room="302 (2)",
        teacher="Иванов",
        lesson_number=2,
    )
    res = sync_schedule(
        bundle,
        days=1,
        start_date=wed,
        source=_StaticScheduleSource([busy_class]),
    )
    pe_events = [ev for ev in res.agent_schedule.events if ev.source == "vk_pe_xlsx"]
    assert pe_events, "Expected non-overlapping PE slots on Wed"
    # 10:35-12:10 overlaps busy class; 08:45-10:20 ends 15m before 10:35 (boundary:
    # strictly `end_dt > b_start - buf` is False so 08:45-10:20 fits with exact 15m travel buffer!)
    assert all("T10:35" not in ev.start_iso for ev in pe_events)
    assert any(
        "T08:45" in ev.start_iso and ev.pe_meta and ev.pe_meta.is_preferred_teacher
        for ev in pe_events
    )
    assert all(
        ev.status == "optional"
        and ev.blocks_time is False
        and ev.pe_meta is not None
        and ev.pe_meta.mode == "regular"
        and ev.pe_meta.weekly_done == 1
        and ev.pe_meta.semester_done == 13
        for ev in pe_events
    )

    # Log 2nd visit in same week -> quota reached (2/2) -> ALL PE windows hidden for that week!
    log_pe_visit(tracker_path, visit_date=date(2026, 10, 6), note="2nd", tz=TZ)
    res_full = sync_schedule(
        bundle,
        days=1,
        start_date=wed,
        source=_StaticScheduleSource([busy_class]),
    )
    assert [ev for ev in res_full.agent_schedule.events if ev.source == "vk_pe_xlsx"] == []

    # Priority of EXTRA over REGULAR on session date 2027-01-11 (Monday in extra_2 range)
    tracker_now = load_pe_tracker(tracker_path)
    assert tracker_now.feed is not None
    jan_events = build_pe_schedule_events(
        feed=tracker_now.feed,
        pe_cfg=pe_cfg,
        tracker=tracker_now,
        date_from=date(2027, 1, 11),
        date_to=date(2027, 1, 11),
        tz=TZ,
    )
    assert len(jan_events) == 1
    assert jan_events[0].pe_meta is not None and jan_events[0].pe_meta.mode == "extra"
    assert "T09:00" in jan_events[0].start_iso
    assert jan_events[0].pe_meta.is_preferred_teacher is True  # Соловьева А.Л on Jan 11!


# ------------------------------------------------------------------------------
# 5. Monitor Integration (Bootstrap, 24h Throttle, Branch C Alerts, No Diff Spam)
# ------------------------------------------------------------------------------


def test_monitor_pe_bootstrap_throttle_and_branch_c_alerts(tmp_path: Path) -> None:
    reg_bytes = (FIXTURES_DIR / "sample_pe_regular_3.xlsx").read_bytes()
    posts_state: list[dict[str, Any]] = [
        {
            "id": 500,
            "owner_id": -999,
            "date": 1760000000,
            "text": "Старое объявление про ЛФК до запуска бота",
            "attachments": [],
        },
        {
            "id": 501,
            "owner_id": -999,
            "date": 1759999000,
            "text": "Расписание занятий на семестр",
            "attachments": [
                {
                    "type": "doc",
                    "doc": {
                        "ext": "xlsx",
                        "title": "raspisanie.xlsx",
                        "url": "https://vk.com/reg.xlsx",
                    },
                }
            ],
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if "wall.get" in str(request.url):
            return httpx.Response(200, json={"response": {"items": list(posts_state)}})
        if str(request.url) == "https://vk.com/reg.xlsx":
            return httpx.Response(200, content=reg_bytes)
        return httpx.Response(404)

    vk_client = VKWallClient(
        access_token="vk-test-token-12345",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    pe_cfg = PEConfig(
        enabled=True,
        source_mode="vk",
        poll_interval_hours=24,
        department="ЛФК",
        preferred_teachers=["Соловьева"],
    )
    bundle = _make_bundle(tmp_path, pe_cfg=pe_cfg, vk_token="vk-test-token-12345")
    notifier = _RecordingNotifier()
    sched_src = _StaticScheduleSource([])

    # Tick 1: automatic bootstrap (no monitor_state.json) -> seeds PE feed & post #500 (0 alerts!)
    r1 = run_monitor_tick(
        bundle,
        no_llm=True,
        schedule_source=sched_src,
        notifiers=[notifier],
        pe_vk_client=vk_client,
    )
    assert r1.bootstrapped is True
    assert r1.pe_synced is True
    assert r1.pe_alerts_sent == 0
    assert notifier.messages == []

    # Tick 2 (immediately after): throttled by poll_interval_hours=24 -> pe_synced=False
    r2 = run_monitor_tick(
        bundle,
        no_llm=True,
        schedule_source=sched_src,
        notifiers=[notifier],
        pe_vk_client=vk_client,
    )
    assert r2.bootstrapped is False
    assert r2.pe_synced is False
    assert notifier.messages == []

    # Tick 3 (force_pe=True) with a new relevant Branch C post #502 -> fires 1 Telegram/Toast alert!
    posts_state.insert(
        0,
        {
            "id": 502,
            "owner_id": -999,
            "date": 1760099999,
            "text": "Внимание! Занятие у Соловьевой в пятницу перенесено в зал №05.",
            "attachments": [],
        },
    )
    r3 = run_monitor_tick(
        bundle,
        no_llm=True,
        force_pe=True,
        schedule_source=sched_src,
        notifiers=[notifier],
        pe_vk_client=vk_client,
    )
    assert r3.pe_synced is True
    assert r3.pe_alerts_sent == 1
    assert r3.schedule_diffs_sent == 0
    assert len(notifier.messages) == 1
    assert notifier.messages[0].source == "vk_pe_post"
    assert notifier.messages[0].url and "wall-999_502" in notifier.messages[0].url

    # Tick 4 (force_pe=True again with same posts) -> deduplicated, 0 alerts!
    r4 = run_monitor_tick(
        bundle,
        no_llm=True,
        force_pe=True,
        schedule_source=sched_src,
        notifiers=[notifier],
        pe_vk_client=vk_client,
    )
    assert r4.pe_synced is True
    assert r4.pe_alerts_sent == 0
    assert len(notifier.messages) == 1


# ------------------------------------------------------------------------------
# 6. Headless CI CLI Command: `studyhub pe build-feed` WITHOUT config.yaml
# ------------------------------------------------------------------------------


def test_cli_pe_build_feed_runs_without_config_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg_bytes = (FIXTURES_DIR / "sample_pe_regular_3.xlsx").read_bytes()

    def fake_build_pe_feed_from_vk(**kwargs: Any) -> tuple[PEFeed, bool, bool, bool]:
        assert kwargs.get("llm_adapter") is None
        _, reg, _, _, _, _, _ = parse_pe_xlsx_bytes(reg_bytes, fallback_year=2026)
        return (
            PEFeed(
                generated_at_iso=datetime.now(TZ).isoformat(),
                vk_group_domain=str(kwargs.get("domain", "sportclubtsu")),
                regular_sha256="ci-sha",
                regular_source_name="regular.xlsx",
                regular_slots=reg,
            ),
            True,
            False,
            False,
        )

    monkeypatch.chdir(tmp_path)  # No config.yaml exists here!
    monkeypatch.setenv("VK_ACCESS_TOKEN", "vk-ci-token-secret-999")
    monkeypatch.setattr("studyhub.cli.build_pe_feed_from_vk", fake_build_pe_feed_from_vk)

    out_path = tmp_path / "pe_feed.json"
    runner = CliRunner()
    res = runner.invoke(app, ["pe", "build-feed", "--output", str(out_path)])
    assert res.exit_code == 0, res.output
    assert out_path.is_file()
    loaded = PEFeed.model_validate(json.loads(out_path.read_text(encoding="utf-8")))
    assert len(loaded.regular_slots) > 300
    assert "vk-ci-token-secret-999" not in res.output


def test_merge_pe_windows_noop_when_disabled(tmp_path: Path) -> None:
    enabled_cfg = PEConfig(enabled=True, department="ЛФК", preferred_teachers=["Соловьева"])
    disabled_cfg = enabled_cfg.model_copy(update={"enabled": False})
    bundle = _make_bundle(tmp_path, pe_cfg=disabled_cfg)
    # Seed a REAL populated PE feed in tracker so the test proves enabled=False suppresses it
    import_pe_xlsx_into_tracker(
        FIXTURES_DIR / "sample_pe_regular_3.xlsx",
        tracker_path=bundle.paths.pe_tracker_file,
        pe_cfg=enabled_cfg,
        tz=TZ,
    )
    sched = sync_schedule(
        bundle, days=1, start_date=date(2026, 10, 7), source=_StaticScheduleSource([])
    )
    merged_disabled = merge_pe_windows_into_schedule(
        sched.agent_schedule,
        pe_cfg=disabled_cfg,
        tracker_path=bundle.paths.pe_tracker_file,
        tz=TZ,
        date_from=date(2026, 10, 7),
        date_to=date(2026, 10, 7),
    )
    assert merged_disabled.events == []

    # Sanity check: with the same populated tracker and enabled=True, PE windows DO appear
    merged_enabled = merge_pe_windows_into_schedule(
        sched.agent_schedule,
        pe_cfg=enabled_cfg,
        tracker_path=bundle.paths.pe_tracker_file,
        tz=TZ,
        date_from=date(2026, 10, 7),
        date_to=date(2026, 10, 7),
    )
    assert len(merged_enabled.events) > 0
