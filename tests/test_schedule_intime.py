"""Tests for TSU InTime parser, UTC->Tomsk times, subgroups, auto-chunking, and stale cache."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from studyhub.config import ScheduleConfig, SubgroupConfig
from studyhub.schedule import (
    InTimeScheduleSource,
    parse_intime_payload,
)
from studyhub.schedule.uni_web import STALE_CACHE_WARNING

GROUP_ID = "700fdf13-3b8c-11f0-9dca-6cb3110a6d8e"
TOMSK_TZ = ZoneInfo("Asia/Tomsk")


def test_parse_real_sample_utc_to_tomsk_and_fields(sample_schedule_path: Path) -> None:
    payload = json.loads(sample_schedule_path.read_text(encoding="utf-8"))
    events, warnings = parse_intime_payload(
        payload,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        subgroups=SubgroupConfig(
            default="а",
            by_subject={"физической культуре": "Ф"},
        ),
    )
    assert warnings == []

    # Check exact TSU bell schedule conversion (UTC seconds -> Asia/Tomsk +07:00)
    by_id = {ev.id: ev for ev in events}

    # Mon lesson 2: English (а) 12900..18600 UTC -> 10:35..12:10+07:00, SEMINAR -> practice
    mon_eng_a = by_id["intime:8d433398-4cae-4852-a0a4-ad11990ef6d7"]
    assert mon_eng_a.start.isoformat() == "2026-12-07T10:35:00+07:00"
    assert mon_eng_a.end.isoformat() == "2026-12-07T12:10:00+07:00"
    assert mon_eng_a.type == "practice"
    assert mon_eng_a.raw_type == "SEMINAR"
    assert mon_eng_a.room == "116 (2)"
    assert mon_eng_a.subgroup == "а"

    # Mon English (б4) and OOP (б) must be dropped for default="а"
    assert "intime:cbb73713-3b34-403c-b1bd-0e1055135868" not in by_id
    assert "intime:f9f9f64e-9620-47ac-8e68-fb955ebbba38" not in by_id

    # Tue lesson 1: DB lecture 6300..12000 UTC -> 08:45..10:20+07:00 (whole group)
    tue_db = by_id["intime:149a9597-d117-402c-be1a-516c826921f5"]
    assert tue_db.start.isoformat() == "2026-12-08T08:45:00+07:00"
    assert tue_db.end.isoformat() == "2026-12-08T10:20:00+07:00"
    assert tue_db.type == "lecture"
    assert tue_db.subgroup is None
    assert tue_db.is_subgroup is False

    # Tue lesson 2: PE (Ф) has shortName=null -> falls back to audience.name
    tue_pe = by_id["intime:f6e0dc85-82e6-4db5-a14f-d5ad688c0586"]
    assert tue_pe.start.isoformat() == "2026-12-08T10:35:00+07:00"
    assert tue_pe.room == "Спортивный зал 93 (14)"
    assert tue_pe.subgroup == "Ф"

    # Tue lesson 5: Online class (id=null, building=null, shortName=null) -> room="Онлайн"
    tue_diff = by_id["intime:9981b014-a2a8-4393-9594-d63d9aa30078"]
    assert tue_diff.start.isoformat() == "2026-12-08T16:35:00+07:00"
    assert tue_diff.end.isoformat() == "2026-12-08T18:10:00+07:00"
    assert tue_diff.room == "Онлайн"

    # Thu lesson 6: Online lecture -> 18:25..20:00+07:00
    thu_sys = by_id["intime:e3b0960a-3898-4ae2-a400-95e375a0c420"]
    assert thu_sys.start.isoformat() == "2026-12-10T18:25:00+07:00"
    assert thu_sys.end.isoformat() == "2026-12-10T20:00:00+07:00"

    # Fri lesson 3: DB lab (а) kept, (б) dropped
    assert "intime:6af97c86-a596-4063-9d91-df517ab08965" in by_id
    assert "intime:e18d6376-ab0a-4e63-ba0d-63324f2c43a4" not in by_id


def test_subgroup_unmatched_safety_net_and_overrides(sample_schedule_path: Path) -> None:
    payload = json.loads(sample_schedule_path.read_text(encoding="utf-8"))

    # Case 1: default="а" WITHOUT PE override -> PE (Ф) is KEPT with warning (no silent drop!)
    events_a, warnings_a = parse_intime_payload(
        payload,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        subgroups=SubgroupConfig(default="а", unmatched_policy="keep_and_warn"),
    )
    assert any("физической культуре" in ev.subject.lower() for ev in events_a)
    assert len(warnings_a) == 1
    assert "Ф" in warnings_a[0]

    # Case 2: default="б" WITHOUT English override -> English has (а)/(б4), neither is "б"
    events_b, warnings_b = parse_intime_payload(
        payload,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        subgroups=SubgroupConfig(default="б", unmatched_policy="keep_and_warn"),
    )
    assert any("Иностранный язык" in ev.subject for ev in events_b)
    assert len(warnings_b) == 2  # English + PE

    # Case 3: default="б" WITH explicit by_subject for English="б4" and PE="none"
    events_b_cfg, warnings_b_cfg = parse_intime_payload(
        payload,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        subgroups=SubgroupConfig(
            default="б",
            by_subject={
                "Иностранный язык": "б4",
                "физической культуре": "none",
            },
        ),
    )
    assert warnings_b_cfg == []
    english_lessons = [ev for ev in events_b_cfg if "Иностранный язык" in ev.subject]
    assert len(english_lessons) == 2
    assert all(ev.subgroup == "б4" for ev in english_lessons)
    assert not any("физической культуре" in ev.subject.lower() for ev in events_b_cfg)

    # Case 4: Latin "a" typo folds cleanly to Cyrillic "а"
    events_latin, _ = parse_intime_payload(
        payload,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        subgroups=SubgroupConfig(default="a", by_subject={"физической культуре": "Ф"}),
    )
    assert any(ev.id == "intime:6af97c86-a596-4063-9d91-df517ab08965" for ev in events_latin)


def test_session_lesson_types_and_nullable_fields() -> None:
    payload = {
        "grid": [
            {
                "date": "2026-12-30",
                "lessons": [
                    {
                        "type": "LESSON",
                        "id": "exam-1",
                        "title": "  Теория систем  ",
                        "lessonType": "CREDIT",
                        "groups": [{"id": GROUP_ID, "name": "932501", "isSubgroup": False}],
                        "professor": None,
                        "audience": None,
                        "lessonNumber": 1,
                        "starts": 6300,
                        "ends": 12000,
                    },
                    {
                        "type": "LESSON",
                        "id": "exam-2",
                        "title": "ООП",
                        "lessonType": "DIFFERENTIAL_CREDIT",
                        "groups": [{"id": GROUP_ID, "name": "932501", "isSubgroup": False}],
                        "professor": {"fullName": "  Пахомова Е.Г.  "},
                        "audience": {"name": "302 (2) Учебная аудитория ", "shortName": None},
                        "lessonNumber": 2,
                        "starts": 12900,
                        "ends": 18600,
                    },
                ],
            }
        ]
    }
    events, warnings = parse_intime_payload(
        payload,
        group_id=GROUP_ID,
        tz=TOMSK_TZ,
        subgroups=SubgroupConfig(),
    )
    assert warnings == []
    assert len(events) == 2
    assert events[0].type == "other"
    assert events[0].raw_type == "CREDIT"
    assert events[0].subject == "Теория систем"
    assert events[0].room == ""
    assert events[0].teacher == ""
    assert events[1].type == "other"
    assert events[1].raw_type == "DIFFERENTIAL_CREDIT"
    assert events[1].room == "302 (2) Учебная аудитория"
    assert events[1].teacher == "Пахомова Е.Г."


def test_intime_auto_chunks_truncated_window_and_deduplicates(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        df = date.fromisoformat(request.url.params["dateFrom"])
        dt = date.fromisoformat(request.url.params["dateTo"])
        calls.append((df.isoformat(), dt.isoformat()))
        # Simulate API truncating any >7-day request to only 7 days
        effective_end = min(dt, df + timedelta(days=6))
        grid = []
        cur = df
        while cur <= effective_end:
            grid.append(
                {
                    "date": cur.isoformat(),
                    "lessons": [
                        {
                            "type": "LESSON",
                            "id": f"lesson-{cur.isoformat()}",
                            "title": "Математический анализ",
                            "lessonType": "LECTURE",
                            "groups": [{"id": GROUP_ID, "name": "932501", "isSubgroup": False}],
                            "professor": {"fullName": "Даммер Д.Д."},
                            "audience": {"shortName": "402 (2)"},
                            "lessonNumber": 1,
                            "starts": 6300,
                            "ends": 12000,
                        }
                    ],
                }
            )
            cur += timedelta(days=1)
        return httpx.Response(200, json={"grid": grid, "hash": "abc"})

    cfg = ScheduleConfig(
        api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
        group_id=GROUP_ID,
        horizon_days=14,
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = InTimeScheduleSource(
        config=cfg,
        tz=TOMSK_TZ,
        cache_path=tmp_path / "state" / "schedule_upstream.json",
        client=client,
    )
    result = source.fetch(date(2026, 12, 7), date(2026, 12, 20))
    client.close()

    # Initial 14-day request returned 7 days, so chunking fetched the remaining week
    assert len(calls) == 2
    assert len(result.events) == 14
    assert len({ev.id for ev in result.events}) == 14
    assert result.is_stale is False


def test_intime_graceful_degradation_to_stale_cache(
    tmp_path: Path, sample_schedule_path: Path
) -> None:
    sample_payload = json.loads(sample_schedule_path.read_text(encoding="utf-8"))
    fail_mode = {"down": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_mode["down"]:
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(200, json=sample_payload)

    cfg = ScheduleConfig(
        api_url="https://intime.tsu.ru/api/web/v1/schedule/group",
        group_id=GROUP_ID,
        horizon_days=7,
        subgroups=SubgroupConfig(default="а", by_subject={"физической культуре": "Ф"}),
    )
    cache_path = tmp_path / "state" / "schedule_upstream.json"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    source = InTimeScheduleSource(config=cfg, tz=TOMSK_TZ, cache_path=cache_path, client=client)

    fresh = source.fetch(date(2026, 12, 7), date(2026, 12, 12))
    assert fresh.is_stale is False
    assert cache_path.exists()

    fail_mode["down"] = True
    degraded = source.fetch(date(2026, 12, 7), date(2026, 12, 12))
    client.close()

    assert degraded.is_stale is True
    assert degraded.stale_warning == STALE_CACHE_WARNING
    assert [ev.id for ev in degraded.events] == [ev.id for ev in fresh.events]
