"""Tests for config loading, utilities, and airtight secret redaction in logs/tracebacks."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError
from typer.testing import CliRunner

from studyhub.cli import app
from studyhub.config import AppConfig, load_settings
from studyhub.logging_setup import REDACTED, SecretRedactor, setup_logging
from studyhub.utils import (
    atomic_write_json,
    atomic_write_text,
    sanitize_ntfs_filename,
    sanitize_ntfs_name,
    strip_ansi,
)


def test_load_settings_and_example_template_valid(
    repo_root: Path, isolated_workspace: Path
) -> None:
    bundle = load_settings(root_dir=isolated_workspace)
    assert bundle.config.timezone == "Asia/Tomsk"
    assert bundle.config.moodle.active_only is True
    assert bundle.config.moodle.file_poll_interval_minutes == 60
    assert bundle.config.schedule.subgroups.default == "а"
    assert bundle.config.schedule.pe_group is None

    summary = bundle.secrets.presence_summary()
    assert summary["MOODLE_TOKEN"] is True
    assert summary["TELEGRAM_BOT_TOKEN"] is True
    assert summary["VK_ACCESS_TOKEN"] is False

    # Ensure config.example.yaml itself always validates against AppConfig
    example_yaml = yaml.safe_load((repo_root / "config.example.yaml").read_text(encoding="utf-8"))
    example_cfg = AppConfig.model_validate(example_yaml)
    assert example_cfg.schedule.group_id == "<your-intime-group-uuid>"


def test_config_rejects_unknown_fields_and_bad_time(isolated_workspace: Path) -> None:
    bad_cfg = isolated_workspace / "bad.yaml"
    bad_cfg.write_text(
        """
timezone: "Asia/Tomsk"
unknown_root_key: 123
moodle:
  base_url: "https://lms.tsu.ru"
schedule:
  api_url: "https://intime.tsu.ru/api/web/v1/schedule/group"
  group_id: "abc"
""".strip(),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_settings(config_path=bad_cfg, root_dir=isolated_workspace)

    bad_time = isolated_workspace / "bad_time.yaml"
    bad_time.write_text(
        """
timezone: "Asia/Tomsk"
moodle:
  base_url: "https://lms.tsu.ru"
schedule:
  api_url: "https://intime.tsu.ru/api/web/v1/schedule/group"
  group_id: "abc"
monitor:
  morning_digest_time: "25:99"
""".strip(),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError):
        load_settings(config_path=bad_time, root_dir=isolated_workspace)


def test_secret_redaction_in_logs_urls_and_tracebacks(tmp_path: Path) -> None:
    moodle_tok = "moodle_top_secret_token_ABC123"
    tg_tok = "123456789:AAHfakeTelegramSecretToken99999"
    chat_id = "8877665544"
    redactor = SecretRedactor([moodle_tok, tg_tok, chat_id])

    log_file = tmp_path / "studyhub.log"
    logger = setup_logging(log_file, level=logging.DEBUG, redactor=redactor)

    logger.info(
        "Fetching https://lms.tsu.ru/webservice/pluginfile.php/123/mod_resource/f.pdf?token=%s",
        moodle_tok,
    )
    logger.warning(
        "Telegram request failed: https://api.telegram.org/bot%s/sendMessage chat=%s",
        tg_tok,
        chat_id,
    )

    try:
        raise RuntimeError(f"HTTP 500 for wstoken={moodle_tok}&chat_id={chat_id}")
    except RuntimeError:
        logger.exception("Unhandled upstream HTTP error")

    # Flush & close handlers so Windows releases the file handle cleanly
    for handler in list(logger.handlers):
        handler.flush()
        logger.removeHandler(handler)
        handler.close()

    content = log_file.read_text(encoding="utf-8")
    assert moodle_tok not in content
    assert tg_tok not in content
    assert chat_id not in content
    assert REDACTED in content
    assert "Unhandled upstream HTTP error" in content


def test_ntfs_sanitization_and_atomic_writes(tmp_path: Path) -> None:
    assert sanitize_ntfs_name('Диффуры: 2026/2027 * "весна"... ') == "Диффуры_ 2026_2027 _ _весна_"
    assert sanitize_ntfs_name("CON") == "_CON"
    assert sanitize_ntfs_filename("Лекция 1: <введение>?.pdf").endswith(".pdf")
    assert "<" not in sanitize_ntfs_filename("Лекция 1: <введение>?.pdf")
    assert strip_ansi("\x1b[32mOK\x1b[0m") == "OK"

    txt_path = tmp_path / "nested" / "hello.txt"
    atomic_write_text(txt_path, "Привет, ТГУ!")
    assert txt_path.read_text(encoding="utf-8") == "Привет, ТГУ!"

    json_path = tmp_path / "state" / "data.json"
    atomic_write_json(json_path, {"курс": "Диффуры", "ok": True})
    assert "Диффуры" in json_path.read_text(encoding="utf-8")
    assert list((tmp_path / "state").glob("*.tmp")) == []


def test_cli_config_check_never_prints_secrets(isolated_workspace: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "config",
            "check",
            "--config",
            str(isolated_workspace / "config.yaml"),
            "--env",
            str(isolated_workspace / ".env"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "config.yaml: OK" in result.output
    assert "MOODLE_TOKEN: SET" in result.output
    assert "fake_moodle_secret_987654321" not in result.output
    assert "ABCDEF_fake_telegram_token_xyz" not in result.output
    assert "999888777" not in result.output
