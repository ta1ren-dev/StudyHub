"""Tests for POST-only Moodle REST client, course filtering, sync, collisions, and text diffs."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
import pytest

from studyhub.bundler.manifest import CourseManifest
from studyhub.moodle import (
    MoodleAPIError,
    MoodleClient,
    MoodleCourse,
    load_moodle_hashes,
    resolve_local_course_dir,
    sync_course,
)

TOMSK_TZ = ZoneInfo("Asia/Tomsk")
FAKE_TOKEN = "moodle_secret_test_token_XYZ987654"


def test_moodle_client_never_sends_wstoken_in_url_query() -> None:
    observed: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed.append((request.method, str(request.url), request.content))
        assert request.method == "POST"
        assert "wstoken" not in str(request.url)
        assert FAKE_TOKEN not in str(request.url)
        form = parse_qs(request.content.decode("utf-8"))
        assert form["wstoken"] == [FAKE_TOKEN]
        assert form["wsfunction"] == ["core_webservice_get_site_info"]
        return httpx.Response(
            200,
            json={
                "userid": 42,
                "username": "student",
                "fullname": "Студент Тестовый",
                "sitename": "iDO",
                "release": "4.5.6",
                "functions": [{"name": "core_course_get_contents"}],
            },
        )

    client = MoodleClient(
        base_url="https://lms.tsu.ru",
        token=FAKE_TOKEN,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    info = client.get_site_info()
    assert info.userid == 42
    assert len(observed) == 1


def test_download_file_post_primary_get_fallback_and_error_redaction() -> None:
    modes = {"reject_post": False, "fail_500": False}
    methods_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods_seen.append(request.method)
        if modes["fail_500"]:
            return httpx.Response(500, text=f"crash token={FAKE_TOKEN}")
        if request.method == "POST":
            if modes["reject_post"]:
                return httpx.Response(405)
            assert FAKE_TOKEN not in str(request.url)
            form = parse_qs(request.content.decode("utf-8"))
            assert form["token"] == [FAKE_TOKEN]
            return httpx.Response(200, content=b"PDF-BYTES-POST")
        # Fallback GET
        assert request.url.params.get("token") == FAKE_TOKEN
        return httpx.Response(200, content=b"PDF-BYTES-GET")

    client = MoodleClient(
        base_url="https://lms.tsu.ru",
        token=FAKE_TOKEN,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )

    # 1. Primary POST succeeds (token never in URL)
    data = client.download_file("https://lms.tsu.ru/webservice/pluginfile.php/1/f.pdf")
    assert data == b"PDF-BYTES-POST"
    assert methods_seen == ["POST"]

    # 2. Fallback GET when POST returns 405
    modes["reject_post"] = True
    data_get = client.download_file("https://lms.tsu.ru/webservice/pluginfile.php/1/f.pdf")
    assert data_get == b"PDF-BYTES-GET"
    assert methods_seen == ["POST", "POST", "GET"]

    # 3. Error messages redact token completely
    modes["fail_500"] = True
    with pytest.raises(MoodleAPIError) as exc_info:
        client.download_file("https://lms.tsu.ru/webservice/pluginfile.php/1/f.pdf")
    assert FAKE_TOKEN not in str(exc_info.value)


def test_course_filtering_active_tracked_ignored_and_aliases() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        form = parse_qs(request.content.decode("utf-8"))
        fn = form["wsfunction"][0]
        if fn == "core_course_get_enrolled_courses_by_timeline_classification":
            return httpx.Response(
                200,
                json={
                    "courses": [
                        {"id": 1, "fullname": "Дифференциальные уравнения", "enddate": 0},
                        {"id": 2, "fullname": "Базы данных", "enddate": 0},
                        {"id": 3, "fullname": "Анкетирование студентов", "enddate": 0},
                        {"id": 4, "fullname": "Скрытый курс", "hidden": True, "enddate": 0},
                    ]
                },
            )
        return httpx.Response(200, json=[])

    client = MoodleClient(
        base_url="https://lms.tsu.ru",
        token=FAKE_TOKEN,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    courses = client.get_courses(
        active_only=True,
        tracked_courses=["диффуры", 2, "Анкетирование"],
        ignored_courses=["Анкетирование"],
        course_aliases={"диффуры": 1},
    )
    assert [c.id for c in courses] == [2, 1]  # sorted alphabetically: Базы данных, Диффуры


def test_sync_course_all_module_types_collisions_economical_and_silent_diff(
    tmp_path: Path,
) -> None:
    file_version = {"v": 1}
    download_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str.endswith("/webservice/rest/server.php"):
            form = parse_qs(request.content.decode("utf-8"))
            fn = form["wsfunction"][0]
            if fn == "core_course_get_contents":
                tmod = 1000 if file_version["v"] == 1 else 2000
                fsize = 48 if file_version["v"] == 1 else 65
                return httpx.Response(
                    200,
                    json=[
                        {
                            "name": "Раздел 1: Введение",
                            "modules": [
                                {
                                    "id": 10,
                                    "modname": "resource",
                                    "name": "Лекция 1",
                                    "contents": [
                                        {
                                            "type": "file",
                                            "filename": "Лекция.txt",
                                            "filepath": "/",
                                            "fileurl": "https://lms.tsu.ru/webservice/pluginfile.php/10/Лекция.txt",
                                            "filesize": fsize,
                                            "timemodified": tmod,
                                        }
                                    ],
                                },
                                {
                                    "id": 20,
                                    "modname": "folder",
                                    "name": "Материалы",
                                    "contents": [
                                        {
                                            # Same filename "Лекция.txt" in another module!
                                            "type": "file",
                                            "filename": "Лекция.txt",
                                            "filepath": "/доп/",
                                            "fileurl": "https://lms.tsu.ru/webservice/pluginfile.php/20/Лекция.txt",
                                            "filesize": 32,
                                            "timemodified": 1000,
                                        }
                                    ],
                                },
                                {
                                    "id": 30,
                                    "modname": "url",
                                    "name": "Видеолекции на YouTube",
                                    "description": "<p>Плейлист семестра</p>",
                                    "contents": [
                                        {"type": "url", "fileurl": "https://example.com/playlist"}
                                    ],
                                },
                                {"id": 40, "modname": "assign", "name": "Лабораторная 1"},
                                {"id": 50, "modname": "page", "name": "Правила оценивания"},
                            ],
                        }
                    ],
                )
            if fn == "mod_assign_get_assignments":
                return httpx.Response(
                    200,
                    json={
                        "courses": [
                            {
                                "id": 6634,
                                "fullname": "Диффуры",
                                "assignments": [
                                    {
                                        "id": 400,
                                        "cmid": 40,
                                        "name": "Лабораторная 1",
                                        "intro": "<p>Решить <b>задачи 1-5</b> из методички.</p>",
                                        "duedate": 1798620000,
                                        "timemodified": 1000,
                                        "introattachments": [
                                            {
                                                "filename": "варианты.py",
                                                "filepath": "/",
                                                "fileurl": "https://lms.tsu.ru/webservice/pluginfile.php/40/variants.py",
                                                "filesize": 28,
                                                "timemodified": 1000,
                                            }
                                        ],
                                    }
                                ],
                            }
                        ]
                    },
                )
            if fn == "mod_page_get_pages_by_courses":
                return httpx.Response(
                    200,
                    json={
                        "pages": [
                            {
                                "id": 500,
                                "coursemodule": 50,
                                "name": "Правила оценивания",
                                "content": (
                                    "<h2>Баллы</h2>"
                                    "<ul><li>Лабы: 60</li><li>Экзамен: 40</li></ul>"
                                ),
                                "timemodified": 1000,
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={})

        # Pluginfile downloads
        download_calls.append(url_str)
        if "/10/" in url_str:
            if file_version["v"] == 1:
                return httpx.Response(
                    200, content="Строка 1: ОДУ первого порядка\nДедлайн: 10 мая\n".encode()
                )
            return httpx.Response(
                200,
                content="Строка 1: ОДУ первого порядка\nДедлайн: 15 мая (перенесено!)\n".encode(),
            )
        if "/20/" in url_str:
            return httpx.Response(200, content="Другой файл с тем же именем".encode())
        if "/40/" in url_str:
            return httpx.Response(200, content=b"def solve():\n    return 42\n")
        return httpx.Response(404)

    client = MoodleClient(
        base_url="https://lms.tsu.ru",
        token=FAKE_TOKEN,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    course = MoodleCourse(id=6634, fullname="Дифференциальные и разностные уравнения")
    courses_dir = tmp_path / "courses"
    state_dir = tmp_path / "state"
    hashes_path = state_dir / "moodle_hashes.json"

    # Run 1: initial sync
    r1 = sync_course(
        client,
        course,
        courses_dir=courses_dir,
        hashes_path=hashes_path,
        state_dir=state_dir,
        tz=TOMSK_TZ,
    )
    assert r1.downloaded_count == 3  # resource + folder + assign attachment (NOT url!)
    assert r1.new_count == 5  # 3 files + 1 assign_intro.md + 1 page.md
    assert r1.error_count == 0
    assert len(r1.external_urls) == 1
    assert r1.external_urls[0].url == "https://example.com/playlist"

    # Verify collision-free filenames in raw/ and separate keys in moodle_hashes.json
    raw_files = sorted(p.name for p in (r1.course_dir / "raw").iterdir())
    assert any(name.startswith("10_") for name in raw_files)
    assert any(name.startswith("20_") for name in raw_files)
    assert any(name.startswith("40_assign_") and name.endswith(".md") for name in raw_files)
    assert any(name.startswith("50_page_") and name.endswith(".md") for name in raw_files)

    hashes = load_moodle_hashes(hashes_path)
    assert "6634:10:Лекция.txt" in hashes
    assert "6634:20:доп/Лекция.txt" in hashes
    assert hashes["6634:10:Лекция.txt"].sha256 != hashes["6634:20:доп/Лекция.txt"].sha256

    # Run 2: economical re-sync with identical timemodified & filesize -> ZERO downloads!
    download_calls.clear()
    r2 = sync_course(
        client,
        course,
        courses_dir=courses_dir,
        hashes_path=hashes_path,
        state_dir=state_dir,
        tz=TOMSK_TZ,
    )
    assert download_calls == []
    assert r2.downloaded_count == 0
    assert r2.unchanged_count == 5

    # Run 3: silent replacement on module 10 -> downloads ONLY module 10 + computes unified diff!
    file_version["v"] = 2
    download_calls.clear()
    r3 = sync_course(
        client,
        course,
        courses_dir=courses_dir,
        hashes_path=hashes_path,
        state_dir=state_dir,
        tz=TOMSK_TZ,
    )
    assert len(download_calls) == 1
    assert r3.updated_count == 1
    assert r3.unchanged_count == 4

    updated_ev = [e for e in r3.files if e.change_type == "updated"][0]
    assert updated_ev.diff_summary is not None
    assert "-Дедлайн: 10 мая" in updated_ev.diff_summary
    assert "+Дедлайн: 15 мая (перенесено!)" in updated_ev.diff_summary

    # Verify manifest.json reflects updated flag, diff_summary, and external_urls
    assert r3.manifest_path is not None
    manifest = CourseManifest.model_validate(
        json.loads(r3.manifest_path.read_text(encoding="utf-8"))
    )
    assert len(manifest.external_urls) == 1
    m_entry = {e.id: e for e in manifest.files}["6634:10:Лекция.txt"]
    assert m_entry.updated is True
    assert m_entry.diff_summary is not None

    # Offline course directory resolution works by substring, alias, and course ID
    assert resolve_local_course_dir("Дифференциальные", courses_dir=courses_dir) == r1.course_dir
    assert (
        resolve_local_course_dir(
            "диффуры", courses_dir=courses_dir, course_aliases={"диффуры": 6634}
        )
        == r1.course_dir
    )
