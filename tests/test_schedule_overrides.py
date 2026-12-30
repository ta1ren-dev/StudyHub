"""Tests for schedule overrides, PE Trap detection, queue precedence, export, and CLI."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from typer.testing import CliRunner

from studyhub.cli import app
from studyhub.config import SubgroupConfig
from studyhub.schedule import (
    AgentSchedule,
    CustomEvent,
    DateOverride,
    FetchResult,
    RecurringRule,
    ScheduleOverrides,
    UpstreamEvent,
    apply_overrides,
    export_schedule,
    load_overrides,
    parse_intime_payload,
    prune_overrides,
    save_overrides,
)

GROUP_ID = "700fdf13-3b8c-11f0-9dca-6cb3110a6d8e"
TOMSK_TZ = ZoneInfo("Asia/Tomsk")


def _make_event(
    event_id: str,
    day: date,
    start_hm: tuple[int, int],
    end_hm: tuple[int, int],
    subject: str,
    event_type: str = "practice",
    room: str = "104 (2)",
) -> UpstreamEvent:
    return UpstreamEvent(
        id=event_id,
        start=datetime(day.year, day.month, day.day, start_hm[0], start_hm[1], tzinfo=TOMSK_TZ),
        end=datetime(day.year, day.month, day.day, end_hm[0], end_hm[1], tzinfo=TOMSK_TZ),
        subject=subject,
        type=event_type,  # type: ignore[arg-type]
        raw_type=event_type.upper(),
        room=room,
        teacher="Преподаватель",
        source="uni_web",
        lesson_number=2,
    )


def test_example_overrides_template_is_valid(repo_root: Path) -> None:
    overrides = load_overrides(repo_root / "state" / "schedule_overrides.example.yaml")
    assert len(overrides.recurring_rules) == 1
    assert overrides.recurring_rules[0].start_time == "10:35"
    assert len(overrides.queue) == 1


def test_recurring_rule_and_queue_precedence(sample_schedule_path: Path) -> None:
    payload = json.loads(sample_schedule_path.read_text(encoding="utf-8"))
    events, warnings = parse_intime_payload(
        payload,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        subgroups=SubgroupConfig(default="а", by_subject={"физической культуре": "Ф"}),
    )
    fetch_res = FetchResult(
        events=events,
        fetched_at=datetime(2026, 12, 7, 8, 0, tzinfo=TOMSK_TZ),
        warnings=warnings,
    )

    overrides = ScheduleOverrides(
        recurring_rules=[
            RecurringRule(
                id="pe-tue-skip",
                weekday="tuesday",
                start_time="10:35",
                match_subject="физической культуре",
                status="skip",
                note="Секция вечером",
            ),
            RecurringRule(
                id="pe-thu-opt",
                weekday="thursday",
                start_time="10:35",
                match_subject="физической культуре",
                status="optional",
                note="По настроению",
            ),
        ],
        queue=[
            # Override Tuesday PE back to mandatory on 2026-12-08 (queue wins over recurring!)
            DateOverride(
                date=date(2026, 12, 8),
                match_subject="физической культуре",
                status="mandatory",
                room_override="Манеж ТГУ",
                note="Сдача нормативов",
            ),
            # Expired override (< today) must be auto-ignored
            DateOverride(
                date=date(2026, 12, 1),
                match_subject="Базы данных",
                status="skip",
                note="Просрочено",
            ),
        ],
        custom_events=[
            CustomEvent(
                date=date(2026, 12, 9),
                start_time="16:35",
                end_time="18:10",
                subject="Консультация по матанализу",
                type="other",
                room="302 (2)",
                status="mandatory",
                note="Доп. занятие",
            )
        ],
    )

    built = apply_overrides(
        fetch_res,
        overrides,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        horizon_days=7,
        optional_blocks_time=False,
        today=date(2026, 12, 7),
        date_from=date(2026, 12, 7),
        date_to=date(2026, 12, 13),
    )

    assert built.trap_alerts == []
    by_id = {ev.id: ev for ev in built.agent_schedule.events}

    # Tue PE: queue won over recurring skip
    tue_pe = by_id["intime:f6e0dc85-82e6-4db5-a14f-d5ad688c0586"]
    assert tue_pe.status == "mandatory"
    assert tue_pe.blocks_time is True
    assert tue_pe.room == "Манеж ТГУ"
    assert tue_pe.override_note == "Сдача нормативов"

    # Thu PE: recurring optional -> blocks_time=False when optional_blocks_time=False
    thu_pe = by_id["intime:2d9ce169-5095-479e-b08b-28951ea92480"]
    assert thu_pe.status == "optional"
    assert thu_pe.blocks_time is False

    # Custom event included with deterministic ID
    custom_events = [ev for ev in built.agent_schedule.events if ev.source == "custom"]
    assert len(custom_events) == 1
    assert custom_events[0].subject == "Консультация по матанализу"
    assert custom_events[0].blocks_time is True

    # Re-running produces identical deterministic IDs
    built_again = apply_overrides(
        fetch_res,
        overrides,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        horizon_days=7,
        optional_blocks_time=True,
        today=date(2026, 12, 7),
        date_from=date(2026, 12, 7),
        date_to=date(2026, 12, 13),
    )
    assert [e.id for e in built.agent_schedule.events] == [
        e.id for e in built_again.agent_schedule.events
    ]
    # And with optional_blocks_time=True, Thu PE now blocks time
    thu_pe_2 = {e.id: e for e in built_again.agent_schedule.events}[thu_pe.id]
    assert thu_pe_2.blocks_time is True


def test_pe_trap_triggers_on_subject_swap_and_never_mutates_yaml(tmp_path: Path) -> None:
    overrides_path = tmp_path / "schedule_overrides.yaml"
    overrides = ScheduleOverrides(
        recurring_rules=[
            RecurringRule(
                id="pe-tue-skip",
                weekday="tuesday",
                start_time="10:35",
                match_subject="физической культуре",
                status="skip",
                note="Пропуск физры",
            )
        ]
    )
    save_overrides(overrides_path, overrides)
    yaml_before = overrides_path.read_text(encoding="utf-8")

    # Upstream replaced Tuesday 10:35 PE with Calculus!
    swapped_event = _make_event(
        "intime:swap-1",
        date(2026, 12, 8),  # Tuesday
        (10, 35),
        (12, 10),
        "Математический анализ",
        "lecture",
    )
    fetch_res = FetchResult(
        events=[swapped_event],
        fetched_at=datetime(2026, 12, 7, 8, 0, tzinfo=TOMSK_TZ),
    )

    built = apply_overrides(
        fetch_res,
        load_overrides(overrides_path),
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        horizon_days=7,
        optional_blocks_time=False,
        today=date(2026, 12, 7),
        date_from=date(2026, 12, 7),
        date_to=date(2026, 12, 13),
    )

    # Rule MUST be ignored -> Calculus remains visible & blocks_time=True
    ev = built.agent_schedule.events[0]
    assert ev.subject == "Математический анализ"
    assert ev.status == "normal"
    assert ev.blocks_time is True
    assert ev.override_note is None

    # High-priority TrapAlert emitted with deterministic dedup key
    assert len(built.trap_alerts) == 1
    alert = built.trap_alerts[0]
    assert alert.rule_id == "pe-tue-skip"
    assert alert.date == date(2026, 12, 8)
    assert alert.actual_subject == "Математический анализ"
    assert alert.dedup_key == "pe_trap:pe-tue-skip:2026-12-08:математический анализ"
    assert any("PE Trap" in w for w in built.agent_schedule.warnings)

    # Overrides YAML on disk MUST NOT be mutated
    assert overrides_path.read_text(encoding="utf-8") == yaml_before


def test_empty_slot_does_not_trigger_pe_trap() -> None:
    # Tuesday 2026-12-08 has NO class at 10:35 (only a class at 08:45)
    other_slot = _make_event(
        "intime:db-1",
        date(2026, 12, 8),
        (8, 45),
        (10, 20),
        "Базы данных",
        "lecture",
    )
    fetch_res = FetchResult(
        events=[other_slot],
        fetched_at=datetime(2026, 12, 7, 8, 0, tzinfo=TOMSK_TZ),
    )
    overrides = ScheduleOverrides(
        recurring_rules=[
            RecurringRule(
                id="pe-tue-skip",
                weekday="tuesday",
                start_time="10:35",
                match_subject="физической культуре",
                status="skip",
            )
        ]
    )
    built = apply_overrides(
        fetch_res,
        overrides,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        horizon_days=7,
        optional_blocks_time=False,
        today=date(2026, 12, 7),
        date_from=date(2026, 12, 7),
        date_to=date(2026, 12, 13),
    )
    assert built.trap_alerts == []
    assert built.agent_schedule.warnings == []


def test_foreign_subgroup_in_same_slot_does_not_trigger_pe_trap() -> None:
    # Pipeline order: upstream -> subgroup filter -> PE Trap check.
    # At Mon 10:35, subgroup (а) has English and subgroup (б) has a DIFFERENT subject (ООП).
    payload = {
        "grid": [
            {
                "date": "2026-12-07",  # Monday
                "lessons": [
                    {
                        "type": "LESSON",
                        "id": "eng-a",
                        "title": "Иностранный язык (Английский язык)",
                        "lessonType": "SEMINAR",
                        "groups": [{"id": GROUP_ID, "name": "932501 (а)", "isSubgroup": True}],
                        "professor": {"fullName": "Кока А.О."},
                        "audience": {"shortName": "116 (2)"},
                        "lessonNumber": 2,
                        "starts": 12900,
                        "ends": 18600,
                    },
                    {
                        "type": "LESSON",
                        "id": "oop-b",
                        "title": "Объектно-ориентированное программирование",
                        "lessonType": "LABORATORY",
                        "groups": [{"id": GROUP_ID, "name": "932501 (б)", "isSubgroup": True}],
                        "professor": {"fullName": "Пестов Е.В."},
                        "audience": {"shortName": "210 (2)"},
                        "lessonNumber": 2,
                        "starts": 12900,
                        "ends": 18600,
                    },
                ],
            }
        ]
    }
    filtered, warnings = parse_intime_payload(
        payload,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        subgroups=SubgroupConfig(default="а"),
    )
    assert len(filtered) == 1
    assert filtered[0].id == "intime:eng-a"

    overrides = ScheduleOverrides(
        recurring_rules=[
            RecurringRule(
                id="eng-mon-opt",
                weekday="monday",
                start_time="10:35",
                match_subject="Иностранный язык",
                status="optional",
            )
        ]
    )
    built = apply_overrides(
        FetchResult(
            events=filtered,
            fetched_at=datetime(2026, 12, 7, 8, 0, tzinfo=TOMSK_TZ),
            warnings=warnings,
        ),
        overrides,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        horizon_days=7,
        optional_blocks_time=False,
        today=date(2026, 12, 7),
        date_from=date(2026, 12, 7),
        date_to=date(2026, 12, 13),
    )
    assert built.trap_alerts == []
    assert built.agent_schedule.events[0].status == "optional"


def test_export_prune_and_cli_override_commands(
    isolated_workspace: Path, sample_schedule_path: Path
) -> None:
    # Seed upstream cache so `schedule sync --offline` works with zero network
    cache_path = isolated_workspace / "state" / "schedule_upstream.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(sample_schedule_path.read_text(encoding="utf-8"), encoding="utf-8")

    runner = CliRunner()
    base_args = [
        "--config",
        str(isolated_workspace / "config.yaml"),
        "--env",
        str(isolated_workspace / ".env"),
    ]

    # Add a rule, a future dated override, an expired dated override, and a custom event
    r1 = runner.invoke(
        app,
        [
            "schedule",
            "override",
            "add-rule",
            "--id",
            "pe-skip",
            "--weekday",
            "tuesday",
            "--time",
            "10:35",
            "--subject",
            "физической культуре",
            "--status",
            "skip",
            "--note",
            "Секция",
            *base_args,
        ],
    )
    assert r1.exit_code == 0, r1.output

    r2 = runner.invoke(
        app,
        [
            "schedule",
            "override",
            "add-date",
            "--date",
            "2020-01-01",
            "--subject",
            "Старая пара",
            "--status",
            "skip",
            *base_args,
        ],
    )
    assert r2.exit_code == 0, r2.output

    r3 = runner.invoke(app, ["schedule", "override", "list", *base_args])
    assert r3.exit_code == 0, r3.output
    assert "pe-skip" in r3.output
    assert "EXPIRED" in r3.output

    r4 = runner.invoke(app, ["schedule", "override", "prune", *base_args])
    assert r4.exit_code == 0, r4.output
    assert "Pruned 1" in r4.output

    # Offline sync exports both schedule_human.md and schedule_agent.json
    r5 = runner.invoke(
        app,
        [
            "schedule",
            "sync",
            "--offline",
            "--start-date",
            "2026-12-07",
            "--days",
            "7",
            *base_args,
        ],
    )
    assert r5.exit_code == 0, r5.output
    human_path = isolated_workspace / "output" / "schedule_human.md"
    agent_path = isolated_workspace / "output" / "schedule_agent.json"
    assert human_path.exists()
    assert agent_path.exists()

    parsed_agent = AgentSchedule.model_validate(json.loads(agent_path.read_text(encoding="utf-8")))
    assert parsed_agent.is_stale is True
    assert len(parsed_agent.events) > 0
    assert "Расписание занятий" in human_path.read_text(encoding="utf-8")

    # Show reads output/schedule_agent.json cleanly
    r6 = runner.invoke(app, ["schedule", "show", "--date", "2026-12-08", *base_args])
    assert r6.exit_code == 0, r6.output
    assert "Базы данных" in r6.output

    # Direct prune_overrides unit check
    pruned, count = prune_overrides(
        ScheduleOverrides(
            queue=[
                DateOverride(date=date(2026, 12, 1), match_subject="A", status="skip"),
                DateOverride(date=date(2026, 12, 20), match_subject="B", status="optional"),
            ]
        ),
        today=date(2026, 12, 10),
    )
    assert count == 1
    assert len(pruned.queue) == 1
    assert export_schedule is not None
