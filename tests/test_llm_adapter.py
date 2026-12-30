"""Tests for MockLLMAdapter, CLIAdapter UTF-8 stdin handling, ANSI stripping, and timeouts."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from studyhub.cli import app
from studyhub.llm import (
    CLIAdapter,
    LLMError,
    LLMOutputParseError,
    LLMTimeoutError,
    MockLLMAdapter,
    TriageResult,
    extract_json_object,
)
from studyhub.llm.cli_adapter import _normalize_argv


def test_extract_json_object_strips_ansi_and_prose() -> None:
    noisy = (
        "\x1b[36m[info] starting...\x1b[0m\n"
        "Вот результат анализа:\n"
        "```json\n"
        '{"priority": "CRITICAL", "summary": "Пара отменена", "suggested_override_yaml": null}\n'
        "```\n"
        "Готово."
    )
    parsed = extract_json_object(noisy)
    result = TriageResult.model_validate(parsed)
    assert result.priority == "CRITICAL"
    assert result.summary == "Пара отменена"


def test_extract_json_object_with_markers_and_invalid_output() -> None:
    marked = (
        'Прелюдия <<<JSON>>>{"priority":"ACTION","summary":"Сдать лабу №3",'
        '"suggested_override_yaml":null}<<<END_JSON>>> хвост'
    )
    assert extract_json_object(marked)["priority"] == "ACTION"

    with pytest.raises(LLMOutputParseError):
        extract_json_object("no json at all")


def test_mock_adapter_deterministic() -> None:
    adapter = MockLLMAdapter()
    critical = adapter.complete_json("Срочно: перенос пары в ауд. 302", TriageResult)
    assert critical.priority == "CRITICAL"

    action = adapter.complete_json("Напоминание: сдать лабораторную №2", TriageResult)
    assert action.priority == "ACTION"

    noise = adapter.complete_json("Добро пожаловать на курс!", TriageResult)
    assert noise.priority == "NOISE"
    assert len(adapter.prompts) == 3


def test_normalize_argv_for_agy_claude_codex() -> None:
    agy_argv = _normalize_argv(r"C:\bin\agy.EXE", ["-p"], timeout_seconds=90)
    assert "-p" not in agy_argv
    assert "--input-format" in agy_argv
    assert "--output-format" in agy_argv
    assert "--disable-slash-commands" in agy_argv
    assert "90s" in agy_argv

    claude_argv = _normalize_argv(r"C:\bin\claude.cmd", ["-p"], timeout_seconds=60)
    assert claude_argv == [r"C:\bin\claude.cmd", "-p"]

    codex_argv = _normalize_argv(r"C:\bin\codex.exe", ["exec"], timeout_seconds=60)
    assert codex_argv == [r"C:\bin\codex.exe", "exec", "-"]

    # POSIX paths (macOS Homebrew / Linux) normalize identically
    mac_agy = _normalize_argv("/opt/homebrew/bin/agy", ["-p"], timeout_seconds=45)
    assert "-p" not in mac_agy
    assert "--input-format" in mac_agy and "45s" in mac_agy
    lin_codex = _normalize_argv("/usr/local/bin/codex", ["exec"], timeout_seconds=60)
    assert lin_codex == ["/usr/local/bin/codex", "exec", "-"]


def test_cli_adapter_passes_long_cyrillic_via_utf8_stdin(tmp_path: Path) -> None:
    helper = tmp_path / "echo_llm.py"
    helper.write_text(
        """
import json, sys
text = sys.stdin.read()
assert len(text) > 10000, f"Expected long stdin prompt, got {len(text)}"
assert "Дифференциальные уравнения" in text
print("\\x1b[32mBanner\\x1b[0m")
print(json.dumps({
    "priority": "CRITICAL",
    "summary": f"Прочитано {len(text)} символов из stdin",
    "suggested_override_yaml": None,
}, ensure_ascii=False))
""".strip(),
        encoding="utf-8",
    )

    # Exceeds Windows cmd 8191-char command line limit by design to prove stdin works.
    long_prompt = "Дифференциальные уравнения — перенос пары! " * 300
    adapter = CLIAdapter(command=f'"{sys.executable}" "{helper}"', timeout_seconds=30)
    result = adapter.complete_json(long_prompt, TriageResult)
    assert result.priority == "CRITICAL"
    assert str(len(long_prompt)) in result.summary


def test_cli_adapter_handles_timeout_and_nonzero_exit(tmp_path: Path) -> None:
    sleeper = tmp_path / "slow.py"
    sleeper.write_text("import time; time.sleep(5)\n", encoding="utf-8")
    slow_adapter = CLIAdapter(command=f'"{sys.executable}" "{sleeper}"', timeout_seconds=1)
    with pytest.raises(LLMTimeoutError):
        slow_adapter.complete("test", timeout_seconds=1)

    failer = tmp_path / "fail.py"
    failer.write_text(
        'import sys; sys.stderr.write("boom wstoken=super_secret_val\\n"); sys.exit(2)\n',
        encoding="utf-8",
    )
    fail_adapter = CLIAdapter(command=f'"{sys.executable}" "{failer}"', timeout_seconds=10)
    with pytest.raises(LLMError) as exc_info:
        fail_adapter.complete("test")
    assert "super_secret_val" not in str(exc_info.value)


def test_cli_llm_test_no_llm_mode(isolated_workspace: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        app,
        [
            "llm",
            "test",
            "--no-llm",
            "--config",
            str(isolated_workspace / "config.yaml"),
            "--env",
            str(isolated_workspace / ".env"),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "MockLLMAdapter" in result.output
    payload = json.loads(result.output.split("LLM JSON response OK:\n", 1)[1])
    assert payload["priority"] == "CRITICAL"
