"""Milestone 7 tests: deadlines, Moodle overrides/dedup, audit, offline cache, plan context."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import yaml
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
)
from studyhub.deadlines import (
    DeadlineOverrides,
    PlanContext,
    add_custom_deadline,
    build_deadlines_snapshot,
    build_plan_context,
    load_deadline_overrides,
    mark_deadline_done,
    parse_moodle_id_list,
    set_moodle_deadline_overrides,
)
from studyhub.monitor.digest import generate_morning_digest
from studyhub.monitor.state import RecentFileChange, load_monitor_state, save_monitor_state
from studyhub.moodle import MoodleClient
from studyhub.notifiers.base import BaseNotifier, NotificationMessage
from studyhub.schedule import BaseScheduleSource, FetchResult, UpstreamEvent
from studyhub.utils import atomic_write_json

TZ = ZoneInfo("Asia/Tomsk")
REPO_ROOT = Path(__file__).resolve().parent.parent


class _SilentNotifier(BaseNotifier):
    name = "silent"

    def __init__(self) -> None:
        self.sent: list[NotificationMessage] = []

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        self.sent.append(message)
        return True


class _StaticSchedule(BaseScheduleSource):
    source_name = "uni_web"

    def __init__(self, events: list[UpstreamEvent]) -> None:
        self._events = events

    def fetch(self, date_from: date, date_to: date, *, offline: bool = False) -> FetchResult:
        return FetchResult(events=list(self._events), fetched_at=datetime.now(TZ))


def _make_bundle(
    tmp_path: Path,
    *,
    tracked: list[int] | None = None,
    moodle_token: str | None = "fake-token-m7-secret",
) -> SettingsBundle:
    cfg = AppConfig(
        timezone="Asia/Tomsk",
        moodle=MoodleConfig(
            base_url="https://lms.tsu.ru",
            active_only=False,
            tracked_courses=tracked if tracked is not None else [5874, 6342],
        ),
        schedule=ScheduleConfig(
            api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
            group_id="test-group-uuid",
            horizon_days=14,
        ),
        pe=PEConfig(enabled=True, department="ЛФК", weekly_quota=2, semester_target=30),
        notifiers=NotifiersConfig(),
        llm=LLMConfig(enabled=False, provider="mock"),
    )
    secrets = EnvSecrets(_env_file=None, moodle_token=moodle_token)
    paths = StudyHubPaths.from_root(tmp_path)
    return SettingsBundle(config=cfg, secrets=secrets, paths=paths)


def _make_moodle_mock(
    *,
    courses: list[dict[str, object]],
    assignments_by_course: list[dict[str, object]],
    calendar_events: list[dict[str, object]],
    fail_all: bool = False,
) -> MoodleClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if fail_all:
            return httpx.Response(503, text="Service Unavailable")
        form = parse_qs(request.content.decode("utf-8"))
        fn = form["wsfunction"][0]
        if fn == "core_webservice_get_site_info":
            return httpx.Response(200, json={"userid": 42, "sitename": "iDO", "functions": []})
        if fn == "core_enrol_get_users_courses":
            return httpx.Response(200, json=courses)
        if fn == "mod_assign_get_assignments":
            return httpx.Response(200, json={"courses": assignments_by_course})
        if fn == "core_calendar_get_action_events_by_timesort":
            return httpx.Response(200, json={"events": calendar_events})
        return httpx.Response(200, json={})

    return MoodleClient(
        base_url="https://lms.tsu.ru",
        token="fake-token-m7-secret",
        max_retries=0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_deadline_overrides_example_yaml_validates() -> None:
    ex_path = REPO_ROOT / "state" / "deadline_overrides.example.yaml"
    assert ex_path.is_file()
    raw = yaml.safe_load(ex_path.read_text(encoding="utf-8"))
    model = DeadlineOverrides.model_validate(raw)
    assert len(model.custom_deadlines) >= 1
    assert len(model.moodle_overrides) >= 1


def test_custom_deadlines_short_ids_batch_overrides_and_done(tmp_path: Path) -> None:
    ov_path = tmp_path / "state" / "deadline_overrides.yaml"

    c1 = add_custom_deadline(
        ov_path,
        course="Базы данных",
        title="Лаба 4",
        due_str="2027-01-20",
        note="Устно на практике",
        tz=TZ,
    )
    c2 = add_custom_deadline(
        ov_path,
        course="Вычмат",
        title="Отчёт 2",
        due_str="2027-01-22",
        due_time="18:00",
        tz=TZ,
    )
    assert c1.id == "c-01" and "T23:59:00" in c1.due_iso
    assert c2.id == "c-02" and "T18:00:00" in c2.due_iso

    # Batch parse & upsert (--ids 101,102,103)
    parsed_ids = parse_moodle_id_list(single_id=101, ids_csv="102, assign:103, 101")
    assert parsed_ids == [101, 102, 103]

    updated = set_moodle_deadline_overrides(
        ov_path,
        ids=parsed_ids,
        status="ignored",
        note="Прошлогодние хвосты",
    )
    assert len(updated) == 3

    # Update single ID's due date while preserving its note
    set_moodle_deadline_overrides(
        ov_path,
        ids=[102],
        due_override_iso="2027-02-01T23:59:00+07:00",
        status="active",
    )
    loaded = load_deadline_overrides(ov_path)
    ov102 = next(o for o in loaded.moodle_overrides if o.assignment_id == 102)
    assert ov102.status == "active"
    assert ov102.note == "Прошлогодние хвосты"
    assert ov102.due_override_iso == "2027-02-01T23:59:00+07:00"

    # Mark custom c-01 and Moodle assign:103 as done
    kind1, id1 = mark_deadline_done(ov_path, "c-01")
    kind2, id2 = mark_deadline_done(ov_path, "assign:103")
    assert (kind1, id1) == ("custom", "c-01")
    assert (kind2, id2) == ("moodle", "103")

    final = load_deadline_overrides(ov_path)
    assert next(c for c in final.custom_deadlines if c.id == "c-01").status == "done"
    assert next(o for o in final.moodle_overrides if o.assignment_id == 103).status == "done"


def test_moodle_dedup_assign_vs_calendar_suspicious_audit_and_offline_cache(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path, tracked=[5874, 6342])
    now = datetime(2027, 1, 10, 12, 0, tzinfo=TZ)

    due_in_3d = int((now + timedelta(days=3)).timestamp())
    due_in_5d = int((now + timedelta(days=5)).timestamp())
    due_recent_overdue = int((now - timedelta(days=2)).timestamp())
    due_ancient = int((now - timedelta(days=90)).timestamp())

    courses = [
        {"id": 5874, "fullname": "Базы данных"},
        {"id": 6342, "fullname": "Вычислительная математика"},
    ]
    assignments = [
        {
            "id": 5874,
            "fullname": "Базы данных",
            "assignments": [
                # Active assignment due in 3d (also mirrored in calendar with cmid=9001!)
                {
                    "id": 501,
                    "cmid": 9001,
                    "name": "Практика по SQL &amp; JOIN",
                    "intro": "<p>Сделать <b>запросы</b></p>",
                    "duedate": due_in_3d,
                },
                # Suspicious #1: duedate == 0
                {
                    "id": 502,
                    "cmid": 9002,
                    "name": "Контрольная точка 1",
                    "intro": "",
                    "duedate": 0,
                },
                # Suspicious #2: overdue > 30 days (90d ago)
                {
                    "id": 503,
                    "cmid": 9003,
                    "name": "Прошлогодний экзамен",
                    "intro": "",
                    "duedate": due_ancient,
                },
                # Recently overdue (2d ago) -> NOT suspicious, stays in active list!
                {
                    "id": 504,
                    "cmid": 9004,
                    "name": "Лабораторная 2",
                    "intro": "",
                    "duedate": due_recent_overdue,
                },
            ],
        }
    ]
    calendar_events = [
        # Duplicate of assign 501 via instance == cmid == 9001 (just like live TSU Moodle 4.5!)
        {
            "id": 7001,
            "name": "Практика по SQL &amp; JOIN - срок сдачи",
            "modulename": "assign",
            "instance": 9001,
            "course": {"id": 5874, "fullname": "Базы данных"},
            "timesort": due_in_3d,
            "url": "https://lms.tsu.ru/mod/assign/view.php?id=9001",
            "overdue": False,
        },
        # Non-assign calendar event (quiz!) -> MUST be preserved!
        {
            "id": 7002,
            "name": "Тест по численным методам",
            "modulename": "quiz",
            "instance": 333,
            "course": {"id": 6342, "fullname": "Вычислительная математика"},
            "timesort": due_in_5d,
            "url": "https://lms.tsu.ru/mod/quiz/view.php?id=9555",
            "overdue": False,
        },
    ]

    # Add 1 custom deadline
    add_custom_deadline(
        bundle.paths.deadline_overrides_file,
        course="Базы данных",
        title="Показать ER-диаграмму",
        due_str="2027-01-14",
        tz=TZ,
    )

    moodle_ok = _make_moodle_mock(
        courses=courses,
        assignments_by_course=assignments,
        calendar_events=calendar_events,
    )
    snap = build_deadlines_snapshot(
        bundle, days_ahead=14, moodle_client=moodle_ok, now=now
    )

    assert snap.is_stale is False
    # Offline cache written automatically!
    assert bundle.paths.moodle_deadlines_cache_file.is_file()

    # Deduplication verified: assign:501 appears ONCE (cal:7001 dropped), quiz cal:7002 KEPT!
    ids = [d.id for d in snap.deadlines]
    assert "assign:501" in ids
    assert "cal:7001" not in ids
    assert "cal:7002" in ids
    assert "assign:504" in ids
    assert "c-01" in ids
    # Suspicious items 502 (no_due_date) and 503 (90d overdue) excluded from active list
    assert "assign:502" not in ids
    assert "assign:503" not in ids
    # HTML entity unescaped cleanly
    a501 = next(d for d in snap.deadlines if d.id == "assign:501")
    assert a501.title == "Практика по SQL & JOIN"

    # Suspicious audit contains exactly 502 and 503
    susp_map = {s.assignment_id: s for s in snap.suspicious_deadlines}
    assert set(susp_map) == {502, 503}
    assert susp_map[502].reason == "no_due_date"
    assert susp_map[503].reason == "overdue_over_30_days"
    assert susp_map[503].days_overdue == 90

    # Batch-resolve 502 (with real date) and 503 (ignored) -> suspicious list becomes empty!
    set_moodle_deadline_overrides(
        bundle.paths.deadline_overrides_file,
        ids=[502],
        due_override_iso="2027-01-16T23:59:00+07:00",
        status="active",
        note="Препод назвал дату",
    )
    set_moodle_deadline_overrides(
        bundle.paths.deadline_overrides_file,
        ids=[503],
        status="ignored",
        note="Прошлый год",
    )

    # Simulate lms.tsu.ru DOWN (HTTP 503) -> graceful degradation via state/moodle_deadlines.json!
    moodle_down = _make_moodle_mock(
        courses=[], assignments_by_course=[], calendar_events=[], fail_all=True
    )
    snap_stale = build_deadlines_snapshot(
        bundle, days_ahead=14, moodle_client=moodle_down, now=now
    )
    assert snap_stale.is_stale is True
    assert snap_stale.stale_warning is not None
    assert snap_stale.suspicious_deadlines == []
    stale_ids = [d.id for d in snap_stale.deadlines]
    assert "assign:502" in stale_ids  # Promoted into active list via override!
    assert "assign:503" not in stale_ids  # Ignored!
    assert "cal:7002" in stale_ids  # Cached quiz still present!
    assert "c-01" in stale_ids


def test_digest_includes_custom_deadlines_and_offline_cache_when_moodle_down(
    tmp_path: Path,
) -> None:
    bundle = _make_bundle(tmp_path, moodle_token=None)
    today = date(2027, 1, 10)
    add_custom_deadline(
        bundle.paths.deadline_overrides_file,
        course="Базы данных",
        title="Сдать лабу 4",
        due_str="2027-01-12",
        note="Каб. 204",
        tz=TZ,
    )
    notifier = _SilentNotifier()
    res = generate_morning_digest(
        bundle,
        target_date=today,
        schedule_source=_StaticSchedule([]),
        notifiers=[notifier],
    )
    assert res.deadlines_count == 1
    assert "Сдать лабу 4" in res.body
    assert "[ручной]" in res.body


def test_plan_context_compact_zero_html_and_cli_commands(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path, tracked=[5874])
    now = datetime(2027, 1, 10, 10, 0, tzinfo=TZ)
    today = now.date()

    # Seed recent file change (<7d) + old file change (>7d) + moodle_hashes entry
    mon_state, _ = load_monitor_state(bundle.paths.monitor_state_file)
    mon_state.recent_file_changes.extend(
        [
            RecentFileChange(
                course_id=5874,
                course_name="Базы данных",
                filename="lab4_spec.pdf",
                change_type="new",
                detected_at_iso=(now - timedelta(days=2)).isoformat(),
            ),
            RecentFileChange(
                course_id=5874,
                course_name="Базы данных",
                filename="ancient_lecture.pdf",
                change_type="new",
                detected_at_iso=(now - timedelta(days=20)).isoformat(),
            ),
        ]
    )
    save_monitor_state(bundle.paths.monitor_state_file, mon_state)
    atomic_write_json(
        bundle.paths.moodle_hashes_file,
        {
            "5874:10:sql_cheatsheet.md": {
                "course_id": 5874,
                "module_id": 10,
                "module_type": "resource",
                "filename": "sql_cheatsheet.md",
                "local_rel_path": "raw/10_sql_cheatsheet.md",
                "sha256": "abc",
                "last_synced_iso": (now - timedelta(days=1)).isoformat(),
            }
        },
    )

    add_custom_deadline(
        bundle.paths.deadline_overrides_file,
        course="Базы данных",
        title="Сдать лабу 4",
        due_str="2027-01-15",
        tz=TZ,
    )
    moodle = _make_moodle_mock(
        courses=[{"id": 5874, "fullname": "Базы данных"}],
        assignments_by_course=[
            {
                "id": 5874,
                "fullname": "Базы данных",
                "assignments": [
                    {
                        "id": 888,
                        "cmid": 9888,
                        "name": "Контрольная без даты",
                        "intro": "<div><p>RAW HTML SHOULD NEVER APPEAR</p></div>",
                        "duedate": 0,
                    }
                ],
            }
        ],
        calendar_events=[],
    )
    ev = UpstreamEvent(
        id="intime:bd:1",
        start=datetime(today.year, today.month, today.day, 14, 45, tzinfo=TZ),
        end=datetime(today.year, today.month, today.day, 16, 20, tzinfo=TZ),
        subject="Базы данных",
        type="practice",
        room="204 (2)",
    )

    ctx = build_plan_context(
        bundle,
        days=7,
        deadline_days=14,
        schedule_source=_StaticSchedule([ev]),
        moodle_client=moodle,
        now=now,
    )
    raw_json = ctx.model_dump_json()
    assert "<div>" not in raw_json and "RAW HTML" not in raw_json
    assert len(ctx.schedule) == 1
    assert ctx.pe_status.weekly_quota == 2 and ctx.pe_status.remaining_this_week == 2
    assert any(d.id == "c-01" for d in ctx.deadlines)
    assert [s.assignment_id for s in ctx.suspicious_deadlines] == [888]
    recent_names = {f.filename for f in ctx.recent_course_files}
    assert "lab4_spec.pdf" in recent_names
    assert "sql_cheatsheet.md" in recent_names
    assert "ancient_lecture.pdf" not in recent_names

    # Verify CLI end-to-end: deadline add, set-moodle --ids, done, audit --offline, plan context
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        yaml.safe_dump(bundle.config.model_dump(mode="json"), allow_unicode=True),
        encoding="utf-8",
    )
    runner = CliRunner()

    r_add = runner.invoke(
        app,
        [
            "deadline",
            "add",
            "--course",
            "Матан",
            "--title",
            "РГР 3",
            "--due",
            "2027-01-18",
            "--time",
            "12:00",
            "--config",
            str(cfg_path),
        ],
    )
    assert r_add.exit_code == 0, r_add.output
    assert "c-02" in r_add.output

    r_audit = runner.invoke(
        app, ["deadline", "audit", "--offline", "--json", "--config", str(cfg_path)]
    )
    assert r_audit.exit_code == 0, r_audit.output
    audit_data = json.loads(r_audit.output)
    assert audit_data["count"] == 1
    assert audit_data["suspicious_deadlines"][0]["assignment_id"] == 888

    r_batch = runner.invoke(
        app,
        [
            "deadline",
            "set-moodle",
            "--ids",
            "888,999",
            "--status",
            "ignored",
            "--note",
            "Старое",
            "--config",
            str(cfg_path),
        ],
    )
    assert r_batch.exit_code == 0, r_batch.output

    r_done = runner.invoke(app, ["deadline", "done", "c-02", "--config", str(cfg_path)])
    assert r_done.exit_code == 0, r_done.output

    r_plan = runner.invoke(
        app, ["plan", "context", "--days", "7", "--offline", "--config", str(cfg_path)]
    )
    assert r_plan.exit_code == 0, r_plan.output
    parsed_ctx = PlanContext.model_validate(json.loads(r_plan.output))
    assert parsed_ctx.suspicious_deadlines == []
    assert all(d.id != "c-02" for d in parsed_ctx.deadlines)
