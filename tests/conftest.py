"""Shared pytest fixtures for StudyHub."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest


@pytest.fixture(autouse=True)
def _block_live_network_in_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent accidental live HTTP requests in pytest (httpx.MockTransport still works)."""

    def _forbid_network(self: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        raise RuntimeError(
            f"Live network request blocked in pytest: {request.method} {request.url}. "
            "Use httpx.MockTransport or disable external polling in test config."
        )

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _forbid_network)


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


@pytest.fixture
def sample_schedule_path(repo_root: Path) -> Path:
    return repo_root / "docs" / "sample_schedule_response.json"


@pytest.fixture
def isolated_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create an isolated StudyHub workspace in tmp_path with clean env vars."""
    for env_key in (
        "MOODLE_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_PROXY_SECRET",
        "VK_ACCESS_TOKEN",
        "TICKTICK_API_TOKEN",
    ):
        monkeypatch.delenv(env_key, raising=False)

    (tmp_path / "config.yaml").write_text(
        """
timezone: "Asia/Tomsk"
moodle:
  base_url: "https://lms.tsu.ru"
  service: "moodle_mobile_app"
  poll_interval_minutes: 15
  file_poll_interval_minutes: 60
  active_only: true
  tracked_courses: []
  ignored_courses: []
schedule:
  source: "uni_web"
  api_url: "https://intime.tsu.ru/api/web/v1/schedule/group"
  group_id: "700fdf13-3b8c-11f0-9dca-6cb3110a6d8e"
  horizon_days: 14
  optional_blocks_time: false
  subgroups:
    default: "а"
    by_subject:
      "физической культуре": "none"
monitor:
  auto_vacation: false
updates:
  enabled: false
llm:
  enabled: true
  provider: "mock"
  cli_command: "agy -p"
  timeout_seconds: 60
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "MOODLE_TOKEN=fake_moodle_secret_987654321\n"
        "TELEGRAM_BOT_TOKEN=123456789:ABCDEF_fake_telegram_token_xyz\n"
        "TELEGRAM_CHAT_ID=999888777\n",
        encoding="utf-8",
    )
    return tmp_path
