"""2-layer event-driven Moodle message triage: instant Layer 1 regex + batched Layer 2 LLM."""

from __future__ import annotations

import json
import logging
import re

from pydantic import BaseModel, Field

from studyhub.llm import BaseLLMAdapter, LLMError, TriagePriority
from studyhub.logging_setup import redact_text
from studyhub.moodle.models import MoodleIncomingItem

logger = logging.getLogger("studyhub.monitor.triage")

MAX_LLM_BATCH_SIZE = 15


class Layer1Match(BaseModel):
    """Instant 0-token regex/keyword match."""

    item: MoodleIncomingItem
    matched_keywords: list[str]


class BatchTriageItem(BaseModel):
    """Per-message semantic verdict returned by batched Layer 2 LLM call."""

    id: str = Field(min_length=1)
    priority: TriagePriority
    summary: str = Field(min_length=1)
    suggested_override_yaml: str | None = None


class BatchTriageResponse(BaseModel):
    """Strict JSON schema for a single batched Layer 2 LLM response."""

    items: list[BatchTriageItem] = Field(default_factory=list)


class TriageOutcome(BaseModel):
    """Combined outcome of Layer 1 and Layer 2 triage."""

    layer1_urgent: list[Layer1Match] = Field(default_factory=list)
    layer2_results: list[BatchTriageItem] = Field(default_factory=list)
    llm_invoked: bool = False
    llm_error: str | None = None
    circuit_breaker_tripped: bool = False


def check_layer1_keywords(
    items: list[MoodleIncomingItem],
    urgent_keywords: list[str],
) -> list[Layer1Match]:
    """Run instant 0-token case-insensitive keyword/regex detection on HTML-cleaned items."""
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for kw in urgent_keywords:
        cleaned = kw.strip()
        if not cleaned:
            continue
        try:
            compiled.append((cleaned, re.compile(cleaned, re.IGNORECASE)))
        except re.error:
            compiled.append((cleaned, re.compile(re.escape(cleaned), re.IGNORECASE)))

    matches: list[Layer1Match] = []
    for item in items:
        haystack = f"{item.subject}\n{item.text}"
        hits = [label for label, pat in compiled if pat.search(haystack)]
        if hits:
            matches.append(Layer1Match(item=item, matched_keywords=hits))
    return matches


def build_batch_triage_prompt(
    items: list[MoodleIncomingItem],
    *,
    today_iso: str,
) -> str:
    """Build ONE compact UTF-8 prompt triaging all newly arrived messages in a single LLM call."""
    compact_items = [
        {
            "id": it.id,
            "source": it.source_kind,
            "course": it.course_name,
            "author": it.author,
            "subject": it.subject[:180],
            "text": it.text[:1000],
        }
        for it in items
    ]
    payload_json = json.dumps(compact_items, ensure_ascii=False, indent=2)
    return (
        f"Сегодняшняя дата: {today_iso}.\n"
        "Ты — фильтр учебных уведомлений студента ТГУ (StudyHub). Проанализируй список новых "
        "сообщений из Moodle и верни ОДИН строго валидный JSON-объект между маркерами "
        "<<<JSON>>> и <<<END_JSON>>> без лишнего текста.\n\n"
        "Схема ответа:\n"
        "{\n"
        '  "items": [\n'
        "    {\n"
        '      "id": "<точный id из входа>",\n'
        '      "priority": "CRITICAL | ACTION | NOISE",\n'
        '      "summary": "<1-2 коротких предложения по-русски>",\n'
        '      "suggested_override_yaml": "<YAML-фрагмент для queue в schedule_overrides.yaml '
        'при отмене/переносе/смене аудитории, иначе null>"\n'
        "    }\n"
        "  ]\n"
        "}\n\n"
        "Критерии priority:\n"
        "- CRITICAL: отмена/перенос пары, смена аудитории, срочное изменение зачёта/экзамена, "
        "дедлайн < 48 часов.\n"
        "- ACTION: новое задание, опрос с дедлайном, организационное требование к студенту.\n"
        "- NOISE: поздравления, анкетирования без обязаловки, дубли обновлений страниц, спам.\n\n"
        f"BATCH_TRIAGE_INPUT:\n{payload_json}\n"
    )


def run_layer2_batch_triage(
    items: list[MoodleIncomingItem],
    *,
    today_iso: str,
    llm_adapter: BaseLLMAdapter | None,
    max_batch_size: int = MAX_LLM_BATCH_SIZE,
) -> tuple[list[BatchTriageItem], bool, str | None, bool]:
    """Run batched Layer 2 LLM triage (1 call for all items, circuit breaker > max_batch_size).

    Returns (results, llm_invoked, llm_error, circuit_breaker_tripped).
    """
    if not items or llm_adapter is None:
        return [], False, None, False

    if len(items) > max_batch_size:
        logger.warning(
            "Layer 2 circuit breaker tripped: %d new items > limit %d; skipping LLM call.",
            len(items),
            max_batch_size,
        )
        return [], False, None, True

    prompt = build_batch_triage_prompt(items, today_iso=today_iso)
    try:
        response = llm_adapter.complete_json(prompt, BatchTriageResponse)
        return response.items, True, None, False
    except LLMError as exc:
        err_msg = redact_text(str(exc))
        logger.error("Layer 2 LLM triage failed (graceful degradation): %s", err_msg)
        return [], True, err_msg, False


def triage_incoming_items(
    items: list[MoodleIncomingItem],
    *,
    urgent_keywords: list[str],
    today_iso: str,
    llm_adapter: BaseLLMAdapter | None = None,
    enable_layer2: bool = True,
    max_batch_size: int = MAX_LLM_BATCH_SIZE,
) -> TriageOutcome:
    """Run Layer 1 (instant, 0 tokens) and batched Layer 2 (1 LLM call + circuit breaker)."""
    layer1 = check_layer1_keywords(items, urgent_keywords)
    if not items or not enable_layer2 or llm_adapter is None:
        return TriageOutcome(layer1_urgent=layer1)

    l2_results, llm_invoked, llm_error, tripped = run_layer2_batch_triage(
        items,
        today_iso=today_iso,
        llm_adapter=llm_adapter,
        max_batch_size=max_batch_size,
    )
    return TriageOutcome(
        layer1_urgent=layer1,
        layer2_results=l2_results,
        llm_invoked=llm_invoked,
        llm_error=llm_error,
        circuit_breaker_tripped=tripped,
    )
