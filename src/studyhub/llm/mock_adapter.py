"""Deterministic zero-token mock LLM adapter for unit tests and --no-llm mode."""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from studyhub.llm.base import BaseLLMAdapter

_CRITICAL_HINTS = ("отмен", "перенос", "срочно", "экзамен", "зачет", "зачёт", "аудитор")
_ACTION_HINTS = ("дедлайн", "сдать", "домашн", "лабораторн", "задани")
_BATCH_ID_RE = re.compile(r'"id"\s*:\s*"([^"]+)"')


def _classify_text(text: str) -> tuple[str, str]:
    lower = text.lower()
    if any(word in lower for word in _CRITICAL_HINTS):
        return "CRITICAL", "Mock triage: обнаружено срочное изменение (режим --no-llm/mock)."
    if any(word in lower for word in _ACTION_HINTS):
        return "ACTION", "Mock triage: требуется учебное действие (режим --no-llm/mock)."
    return "NOISE", "Mock triage: информационное сообщение без срочных действий."


class MockLLMAdapter(BaseLLMAdapter):
    """Deterministic local mock that never launches external processes or spends tokens."""

    def __init__(
        self,
        *,
        response_text: str | None = None,
        responder: Callable[[str], str] | None = None,
    ) -> None:
        self._response_text = response_text
        self._responder = responder
        self.prompts: list[str] = []

    def complete(self, prompt: str, *, timeout_seconds: int | None = None) -> str:
        self.prompts.append(prompt)
        if self._responder is not None:
            return self._responder(prompt)
        if self._response_text is not None:
            return self._response_text

        # Detect batched Layer 2 triage prompts containing an `items` schema
        if '"items"' in prompt and "BATCH_TRIAGE_INPUT:" in prompt:
            raw_json_part = prompt.split("BATCH_TRIAGE_INPUT:", 1)[1]
            try:
                decoder = json.JSONDecoder()
                start = raw_json_part.find("[")
                parsed_items, _ = decoder.raw_decode(raw_json_part, start)
                results = []
                for entry in parsed_items:
                    if not isinstance(entry, dict):
                        continue
                    item_id = str(entry.get("id") or "")
                    blob = f"{entry.get('subject', '')} {entry.get('text', '')}"
                    prio, summary = _classify_text(blob)
                    results.append(
                        {
                            "id": item_id,
                            "priority": prio,
                            "summary": summary,
                            "suggested_override_yaml": None,
                        }
                    )
                return json.dumps({"items": results}, ensure_ascii=False)
            except Exception:
                ids = _BATCH_ID_RE.findall(raw_json_part)
                return json.dumps(
                    {
                        "items": [
                            {
                                "id": item_id,
                                "priority": "NOISE",
                                "summary": "Mock batch triage fallback.",
                                "suggested_override_yaml": None,
                            }
                            for item_id in ids
                        ]
                    },
                    ensure_ascii=False,
                )

        prio, summary = _classify_text(prompt)
        return json.dumps(
            {
                "priority": prio,
                "summary": summary,
                "suggested_override_yaml": None,
            },
            ensure_ascii=False,
        )
