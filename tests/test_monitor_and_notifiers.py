"""Tests for Telegram/WinToast notifiers, MonitorLock, bootstrap, 2-layer triage, and digest."""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest

from studyhub.config import load_settings
from studyhub.llm import BaseLLMAdapter, LLMTimeoutError, MockLLMAdapter
from studyhub.monitor import (
    CONTENT_HASH_TTL_SECONDS,
    MAX_LLM_BATCH_SIZE,
    MonitorLock,
    MonitorLockError,
    RecentFileChange,
    compute_item_content_hash,
    generate_morning_digest,
    load_monitor_state,
    run_monitor_tick,
    save_monitor_state,
)
from studyhub.moodle import MoodleClient, MoodleCourse, MoodleIncomingItem
from studyhub.notifiers import (
    BaseNotifier,
    NotificationMessage,
    TelegramNotifier,
    format_telegram_html,
    split_telegram_chunks,
)
from studyhub.notifiers.win_toast import build_toast_powershell_command
from studyhub.schedule import BaseScheduleSource, FetchResult, UpstreamEvent

TOMSK_TZ = ZoneInfo("Asia/Tomsk")
FAKE_TG_TOKEN = "987654321:AAH_super_secret_tg_token_123456"
FAKE_MOODLE_TOKEN = "moodle_secret_monitor_token_ABC"


class _MemoryNotifier(BaseNotifier):
    name = "memory"

    def __init__(self, log_events: list[str] | None = None) -> None:
        self.sent: list[NotificationMessage] = []
        self._log_events = log_events

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        self.sent.append(message)
        if self._log_events is not None:
            self._log_events.append(f"notify:{message.source}:{message.title}")
        return True


class _StaticScheduleSource(BaseScheduleSource):
    source_name = "uni_web"

    def __init__(self, events: list[UpstreamEvent]) -> None:
        self.events = events

    def fetch(self, date_from: date, date_to: date, *, offline: bool = False) -> FetchResult:
        return FetchResult(events=self.events, fetched_at=datetime.now(TOMSK_TZ))


def test_telegram_html_escaping_chunking_and_400_plain_fallback() -> None:
    msg = NotificationMessage(
        title='Срочно <перенос> & "аудитория"',
        body=("Строка с <тегом> & амперсандом.\n" * 200),
        severity="critical",
        url="https://lms.tsu.ru/mod/forum/discuss.php?d=1&x=2",
    )
    chunks = format_telegram_html(msg)
    assert len(chunks) >= 2
    assert all(len(c) <= 4096 for c in chunks)
    assert "&lt;перенос&gt; &amp; &quot;аудитория&quot;" in chunks[0]
    assert 'href="https://lms.tsu.ru/mod/forum/discuss.php?d=1&amp;x=2"' in chunks[-1]

    # Verify HTTP 400 triggers automatic fallback to plain text (no parse_mode)
    payloads_sent: list[dict[str, object]] = []
    seen_urls: list[str] = []
    seen_secrets: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_secrets.append(request.headers.get("X-StudyHub-Secret"))
        body = json.loads(request.content.decode("utf-8"))
        payloads_sent.append(body)
        if body.get("parse_mode") == "HTML":
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: parse"})
        return httpx.Response(200, json={"ok": True})

    notifier = TelegramNotifier(
        bot_token=FAKE_TG_TOKEN,
        chat_id="111222333",
        api_base_url="https://tg-relay.example.workers.dev/",
        proxy_secret="my_worker_secret_xyz",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    ok = notifier.send(NotificationMessage(title="Тест", body="Текст <ok>"))
    assert ok is True
    assert seen_urls[0].startswith("https://tg-relay.example.workers.dev/bot")
    assert seen_secrets == ["my_worker_secret_xyz", "my_worker_secret_xyz"]
    assert payloads_sent[0].get("parse_mode") == "HTML"
    assert "parse_mode" not in payloads_sent[1]

    # split_telegram_chunks sanity
    assert split_telegram_chunks("коротко") == ["коротко"]


def test_win_toast_builds_encoded_hidden_command() -> None:
    cmd = build_toast_powershell_command(
        title="StudyHub: Срочно $100 <тест>",
        body="Пара перенесена в ауд. 302 (2) ]]> без сбоев",
    )
    assert "-EncodedCommand" in cmd
    assert "-NoProfile" in cmd
    # Raw special chars never appear unencoded on command line
    joined = " ".join(cmd)
    assert "$100" not in joined
    assert "]]>" not in joined


def test_monitor_lock_blocks_overlap_and_recovers_stale_lock(tmp_path: Path) -> None:
    lock_path = tmp_path / "state" / "monitor.lock"

    # Active lock held by current PID blocks a second acquire
    with MonitorLock(lock_path, stale_seconds=900):
        assert lock_path.exists()
        with pytest.raises(MonitorLockError):
            MonitorLock(lock_path, stale_seconds=900).acquire()
    assert not lock_path.exists()

    # Stale lock (older than 15 minutes) is automatically removed and re-acquired
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(
        json.dumps({"pid": os.getpid(), "created_at": time.time() - 3600}),
        encoding="utf-8",
    )
    with MonitorLock(lock_path, stale_seconds=900):
        assert lock_path.exists()
    assert not lock_path.exists()


def _make_mock_moodle_for_monitor(
    *,
    forum_posts: list[dict[str, object]],
    dm_messages: list[dict[str, object]],
    notifications: list[dict[str, object]],
    deadlines: list[dict[str, object]] | None = None,
    file_state: dict[str, object] | None = None,
) -> MoodleClient:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if not url.endswith("/webservice/rest/server.php"):
            ver = (file_state or {}).get("version", 1)
            text = "Лаба v1\nДедлайн: 10 мая\n" if ver == 1 else "Лаба v2\nДедлайн: 12 мая\n"
            return httpx.Response(200, content=text.encode("utf-8"))

        form = parse_qs(request.content.decode("utf-8"))
        fn = form["wsfunction"][0]
        if fn == "core_webservice_get_site_info":
            return httpx.Response(200, json={"userid": 77, "sitename": "iDO", "functions": []})
        if fn == "core_course_get_enrolled_courses_by_timeline_classification":
            return httpx.Response(
                200,
                json={"courses": [{"id": 6634, "fullname": "Диффуры", "enddate": 0}]},
            )
        if fn == "mod_forum_get_forums_by_courses":
            return httpx.Response(
                200,
                json=[{"id": 100, "course": 6634, "type": "news", "name": "Объявления"}],
            )
        if fn == "mod_forum_get_forum_discussions":
            return httpx.Response(200, json={"discussions": forum_posts})
        if fn == "core_message_get_conversations":
            return httpx.Response(
                200,
                json={
                    "conversations": [
                        {
                            "id": 500,
                            "name": "",
                            "members": [{"id": 99, "fullname": "Поддубный В.В."}],
                            "messages": dm_messages,
                        }
                    ]
                },
            )
        if fn == "message_popup_get_popup_notifications":
            return httpx.Response(200, json={"notifications": notifications})
        if fn == "core_calendar_get_action_events_by_timesort":
            return httpx.Response(200, json={"events": deadlines or []})
        if fn == "core_course_get_contents":
            ver = (file_state or {}).get("version", 1)
            return httpx.Response(
                200,
                json=[
                    {
                        "name": "Раздел 1",
                        "modules": [
                            {
                                "id": 10,
                                "modname": "resource",
                                "name": "Задания",
                                "contents": [
                                    {
                                        "type": "file",
                                        "filename": "lab.txt",
                                        "filepath": "/",
                                        "fileurl": "https://lms.tsu.ru/webservice/pluginfile.php/10/lab.txt",
                                        "filesize": 32 if ver == 1 else 33,
                                        "timemodified": 1000 if ver == 1 else 2000,
                                    }
                                ],
                            }
                        ],
                    }
                ],
            )
        if fn in ("mod_assign_get_assignments", "mod_page_get_pages_by_courses"):
            return httpx.Response(200, json={"courses": [], "pages": []})
        return httpx.Response(200, json={})

    return MoodleClient(
        base_url="https://lms.tsu.ru",
        token=FAKE_MOODLE_TOKEN,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_first_run_bootstrap_prevents_old_notification_bomb_and_deduplicates(
    isolated_workspace: Path,
) -> None:
    bundle = load_settings(root_dir=isolated_workspace)
    notifier = _MemoryNotifier()
    llm = MockLLMAdapter()
    sched_src = _StaticScheduleSource([])

    forum_posts = [
        {
            "id": 452153,
            "discussion": 237088,
            "subject": "Старое объявление об экзамене",
            "message": "<p>Экзамен был в прошлом месяце</p>",
            "timemodified": 1700000000,
            "userfullname": "Деканат",
        }
    ]
    dm_messages = [
        {
            "id": 909376,
            "useridfrom": 99,
            "text": "<p>Старое сообщение про перенос</p>",
            "timecreated": 1700000100,
        }
    ]
    notifications = [
        # Duplicate of forum post 452153 / discussion 237088
        {
            "id": 40500001,
            "component": "mod_forum",
            "eventtype": "posts",
            "subject": "Старое объявление об экзамене",
            "fullmessagehtml": "<p>Экзамен был в прошлом месяце</p>",
            "contexturl": "https://lms.tsu.ru/mod/forum/discuss.php?d=237088#p452153",
            "timecreated": 1700000001,
        },
        # Duplicate of DM (instantmessage)
        {
            "id": 40500002,
            "component": "moodle",
            "eventtype": "instantmessage",
            "subject": "Новое личное сообщение",
            "fullmessage": "Старое сообщение про перенос",
            "timecreated": 1700000101,
        },
        # Rapid-fire duplicate coursecontentupdated bursts on same URL
        {
            "id": 40500003,
            "component": "moodle",
            "eventtype": "coursecontentupdated",
            "subject": "Обновление страницы",
            "smallmessage": "Обновлена страница курса",
            "contexturl": "https://lms.tsu.ru/mod/page/view.php?id=1015614",
            "timecreated": 1700000200,
        },
        {
            "id": 40500004,
            "component": "moodle",
            "eventtype": "coursecontentupdated",
            "subject": "Обновление страницы",
            "smallmessage": "Обновлена страница курса",
            "contexturl": "https://lms.tsu.ru/mod/page/view.php?id=1015614",
            "timecreated": 1700000210,
        },
    ]

    file_state = {"version": 1}
    moodle = _make_mock_moodle_for_monitor(
        forum_posts=forum_posts,
        dm_messages=dm_messages,
        notifications=notifications,
        file_state=file_state,
    )

    # First run (state/monitor_state.json does not exist) -> SILENT BOOTSTRAP (0 alerts, 0 LLM)
    r1 = run_monitor_tick(
        bundle,
        schedule_source=sched_src,
        moodle_client=moodle,
        notifiers=[notifier],
        llm_adapter=llm,
    )
    assert r1.bootstrapped is True
    assert r1.llm_invoked is False
    assert r1.layer1_alerts_sent == 0
    assert r1.layer2_alerts_sent == 0
    assert notifier.sent == []
    assert llm.prompts == []
    assert bundle.paths.monitor_state_file.exists()

    # Cross-source dedup verified: 1 forum + 1 dm + 1 collapsed content update = 3 items
    assert r1.new_messages_count == 3

    # Second run with same data -> 0 new messages, 0 LLM calls, file scan skipped (<60 min)
    r2 = run_monitor_tick(
        bundle,
        schedule_source=sched_src,
        moodle_client=moodle,
        notifiers=[notifier],
        llm_adapter=llm,
    )
    assert r2.bootstrapped is False
    assert r2.new_messages_count == 0
    assert r2.llm_invoked is False
    assert r2.files_scanned is False
    assert notifier.sent == []

    # Third run: 2 new messages arrive (1 urgent DM + 1 forum noise) -> 1 SINGLE batched LLM call!
    dm_messages.append(
        {
            "id": 909999,
            "useridfrom": 99,
            "text": "<p>Срочно! Завтра пара <b>переносится</b> в ауд. 302 (2).</p>",
            "timecreated": 1700009999,
        }
    )
    forum_posts.append(
        {
            "id": 459999,
            "discussion": 239999,
            "subject": "Поздравляем с наступающим!",
            "message": "<p>Хороших каникул!</p>",
            "timemodified": 1700009998,
            "userfullname": "Деканат",
        }
    )
    # Also simulate silent file replacement with force_files=True
    file_state["version"] = 2

    r3 = run_monitor_tick(
        bundle,
        force_files=True,
        schedule_source=sched_src,
        moodle_client=moodle,
        notifiers=[notifier],
        llm_adapter=llm,
    )
    assert r3.new_messages_count == 2
    assert r3.layer1_alerts_sent == 1  # urgent DM matched "срочно" + "перенос" + "аудитор"
    assert r3.llm_invoked is True
    assert len(llm.prompts) == 1  # ONE single batched call for BOTH messages!
    assert "<p>" not in llm.prompts[0]  # HTML cleaned before LLM!
    assert r3.files_scanned is True
    assert r3.file_changes_detected == 1
    assert any(m.source == "moodle_file_diff" for m in notifier.sent)


def test_layer1_fires_before_llm_failure_and_circuit_breaker_trips(
    isolated_workspace: Path,
) -> None:
    bundle = load_settings(root_dir=isolated_workspace)
    # Pre-create bootstrapped state so tick runs in normal mode
    save_monitor_state(
        bundle.paths.monitor_state_file,
        load_monitor_state(bundle.paths.monitor_state_file)[0].model_copy(
            update={"bootstrapped_at_iso": "2026-12-30T07:00:00+07:00"}
        ),
    )

    timeline: list[str] = []
    notifier = _MemoryNotifier(log_events=timeline)

    class _FailingTimeoutLLM(BaseLLMAdapter):
        def complete(self, prompt: str, *, timeout_seconds: int | None = None) -> str:
            timeline.append("llm:called")
            raise LLMTimeoutError("agy timed out after 120s")

    moodle = _make_mock_moodle_for_monitor(
        forum_posts=[],
        dm_messages=[
            {
                "id": 1001,
                "useridfrom": 99,
                "text": "<p>Отмена пары сегодня!</p>",
                "timecreated": 1700010000,
            },
            {
                "id": 1002,
                "useridfrom": 99,
                "text": "<p>Выложил новые слайды по теме 5.</p>",
                "timecreated": 1700010001,
            },
        ],
        notifications=[],
    )

    res = run_monitor_tick(
        bundle,
        schedule_source=_StaticScheduleSource([]),
        moodle_client=moodle,
        notifiers=[notifier],
        llm_adapter=_FailingTimeoutLLM(),
    )
    # Layer 1 fired BEFORE LLM was even called, AND fallback summary sent for remaining item!
    assert timeline[0].startswith("notify:moodle_layer1:")
    assert timeline[1] == "llm:called"
    assert timeline[2].startswith("notify:moodle_fallback:")
    assert res.layer1_alerts_sent == 1
    assert res.layer2_alerts_sent == 1

    # Circuit breaker test: >15 new messages skips LLM completely!
    burst_dms = [
        {
            "id": 2000 + i,
            "useridfrom": 99,
            "text": f"<p>Сообщение #{i}</p>",
            "timecreated": 1700020000 + i,
        }
        for i in range(MAX_LLM_BATCH_SIZE + 3)
    ]
    llm_mock = MockLLMAdapter()
    burst_moodle = _make_mock_moodle_for_monitor(
        forum_posts=[], dm_messages=burst_dms, notifications=[]
    )
    res_burst = run_monitor_tick(
        bundle,
        schedule_source=_StaticScheduleSource([]),
        moodle_client=burst_moodle,
        notifiers=[notifier],
        llm_adapter=llm_mock,
    )
    assert res_burst.circuit_breaker_tripped is True
    assert res_burst.llm_invoked is False
    assert llm_mock.prompts == []


def test_morning_digest_zero_tokens_and_sleep_catchup_dedup(isolated_workspace: Path) -> None:
    bundle = load_settings(root_dir=isolated_workspace)
    now = datetime.now(TOMSK_TZ)
    today = now.date()

    # Seed recent file change within last 24h
    state, _ = load_monitor_state(bundle.paths.monitor_state_file)
    state.recent_file_changes.append(
        RecentFileChange(
            course_id=6634,
            course_name="Диффуры",
            filename="lab2.pdf",
            change_type="updated",
            detected_at_iso=(now - timedelta(hours=2)).isoformat(),
        )
    )
    save_monitor_state(bundle.paths.monitor_state_file, state)

    ev = UpstreamEvent(
        id="intime:today-1",
        start=datetime(today.year, today.month, today.day, 10, 35, tzinfo=TOMSK_TZ),
        end=datetime(today.year, today.month, today.day, 12, 10, tzinfo=TOMSK_TZ),
        subject="Теория систем и системный анализ",
        type="other",
        room="Онлайн",
        teacher="Тарасенко В.Ф.",
    )
    moodle = _make_mock_moodle_for_monitor(
        forum_posts=[],
        dm_messages=[],
        notifications=[],
        deadlines=[
            {
                "id": 999,
                "name": "Лабораторная 3",
                "course": {"id": 6634, "fullname": "Диффуры"},
                "timesort": int((now + timedelta(days=2)).timestamp()),
                "modulename": "assign",
                "overdue": False,
            }
        ],
    )
    notifier = _MemoryNotifier()

    d1 = generate_morning_digest(
        bundle,
        target_date=today,
        schedule_source=_StaticScheduleSource([ev]),
        moodle_client=moodle,
        notifiers=[notifier],
    )
    assert d1.skipped_duplicate is False
    assert d1.classes_count == 1
    assert d1.deadlines_count == 1
    assert d1.file_changes_count == 1
    assert len(notifier.sent) == 1
    assert "Теория систем и системный анализ" in d1.body
    assert "Лабораторная 3" in d1.body
    assert "lab2.pdf" in d1.body

    # Second run same day -> deduplicated (sleep/CatchUp safety!)
    d2 = generate_morning_digest(
        bundle,
        target_date=today,
        schedule_source=_StaticScheduleSource([ev]),
        moodle_client=moodle,
        notifiers=[notifier],
    )
    assert d2.skipped_duplicate is True
    assert len(notifier.sent) == 1


def test_content_hash_dedup_long_cross_course_short_scoped_and_72h_ttl(
    isolated_workspace: Path,
) -> None:
    bundle = load_settings(root_dir=isolated_workspace)
    # Seed bootstrapped state with one expired (>72h) content hash to verify auto-pruning
    state, _ = load_monitor_state(bundle.paths.monitor_state_file)
    state.bootstrapped_at_iso = "2026-12-30T07:00:00+07:00"
    state.seen_content_hashes["expired_old_hash_00000000"] = int(time.time()) - (
        CONTENT_HASH_TTL_SECONDS + 600
    )
    save_monitor_state(bundle.paths.monitor_state_file, state)

    long_body = (
        "Уважаемые студенты! Просим срочно пройти ежегодное анкетирование по курсам "
        "в личном кабинете iDO до конца недели."
    )
    # 5 cross-posts of the exact same >50 char announcement across 5 different courses/IDs
    cross_posts = [
        MoodleIncomingItem(
            id=f"forum_post:{1000 + i}",
            source_kind="forum",
            course_id=100 + i,
            course_name=f"Курс #{i}",
            author="Деканат",
            subject="  Анкетирование   студентов  " if i % 2 == 0 else "АНКЕТИРОВАНИЕ студентов",
            text=f"<p>{long_body}</p>" if i % 2 == 0 else long_body.replace(" ", "  "),
            timestamp=1700030000 + i,
        )
        for i in range(5)
    ]
    # Short (<=50 chars) urgent alerts: two different courses/teachers + 1 duplicate of teacher A
    short_a1 = MoodleIncomingItem(
        id="forum_post:2001",
        source_kind="forum",
        course_id=101,
        course_name="Диффуры",
        author="Поддубный В.В.",
        subject="Отмена",
        text="Пара отменена",
        timestamp=1700030100,
    )
    short_a_dup = MoodleIncomingItem(
        id="forum_post:2002",
        source_kind="forum",
        course_id=101,
        course_name="Диффуры",
        author="Поддубный В.В.",
        subject="Отмена",
        text="  пара   отменена ",
        timestamp=1700030101,
    )
    short_b = MoodleIncomingItem(
        id="forum_post:2003",
        source_kind="forum",
        course_id=102,
        course_name="Базы данных",
        author="Бабанов А.М.",
        subject="Отмена",
        text="Пара отменена",
        timestamp=1700030102,
    )

    assert compute_item_content_hash(cross_posts[0]) == compute_item_content_hash(cross_posts[4])
    assert compute_item_content_hash(short_a1) == compute_item_content_hash(short_a_dup)
    assert compute_item_content_hash(short_a1) != compute_item_content_hash(short_b)

    class _StubMoodle:
        def __init__(self, batch: list[MoodleIncomingItem]) -> None:
            self.batch = batch

        def get_courses(self, **kwargs: object) -> list[MoodleCourse]:
            return []

        def fetch_incoming_items(self, courses: list[MoodleCourse]) -> list[MoodleIncomingItem]:
            return list(self.batch)

    notifier = _MemoryNotifier()
    llm = MockLLMAdapter()
    stub = _StubMoodle([*cross_posts, short_a1, short_a_dup, short_b])

    # Tick 1: 5 cross-posts -> 1; 2 short_a -> 1; 1 short_b -> 1. Total = 3 unique, 5 deduped!
    r1 = run_monitor_tick(
        bundle,
        schedule_source=_StaticScheduleSource([]),
        moodle_client=stub,  # type: ignore[arg-type]
        notifiers=[notifier],
        llm_adapter=llm,
    )
    assert r1.new_messages_count == 3
    assert r1.deduped_content_count == 5
    assert r1.layer1_alerts_sent == 3  # 1 dean ("срочно") + short_a1 ("отмен") + short_b ("отмен")
    assert len(llm.prompts) == 1

    # Expired >72h hash was pruned automatically
    saved_state, _ = load_monitor_state(bundle.paths.monitor_state_file)
    assert "expired_old_hash_00000000" not in saved_state.seen_content_hashes
    assert len(saved_state.seen_content_hashes) == 3

    # Tick 2: 6th copy of the same long announcement arrives under a brand-new ID -> 0 alerts, 0 LLM
    stub.batch.append(
        MoodleIncomingItem(
            id="forum_post:9999",
            source_kind="forum",
            course_id=999,
            course_name="Ещё один курс",
            author="Деканат",
            subject="Анкетирование студентов",
            text=long_body,
            timestamp=1700039999,
        )
    )
    r2 = run_monitor_tick(
        bundle,
        schedule_source=_StaticScheduleSource([]),
        moodle_client=stub,  # type: ignore[arg-type]
        notifiers=[notifier],
        llm_adapter=llm,
    )
    assert r2.new_messages_count == 0
    assert r2.deduped_content_count == 1
    assert r2.llm_invoked is False
    assert r2.layer1_alerts_sent == 0
    assert len(llm.prompts) == 1

