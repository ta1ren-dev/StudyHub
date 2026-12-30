"""Abstract LLM adapter interface, strict triage schema, and resilient JSON extraction."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field, ValidationError

from studyhub.utils import strip_ansi

TModel = TypeVar("TModel", bound=BaseModel)

TriagePriority = Literal["CRITICAL", "ACTION", "NOISE"]

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_MARKER_JSON_RE = re.compile(r"<<<JSON>>>\s*(\{.*?\})\s*<<<END_JSON>>>", re.DOTALL)


class LLMError(RuntimeError):
    """Base error raised when an LLM adapter invocation fails."""


class LLMTimeoutError(LLMError):
    """Raised when an LLM CLI subprocess exceeds its hard timeout."""


class LLMOutputParseError(LLMError):
    """Raised when LLM output cannot be parsed into the required JSON schema."""


class TriageResult(BaseModel):
    """Strict output schema for Layer 2 semantic triage of Moodle messages."""

    priority: TriagePriority
    summary: str = Field(min_length=1)
    suggested_override_yaml: str | None = None


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract a JSON object from noisy/ANSI-wrapped LLM text output."""
    cleaned = strip_ansi(raw_text).strip()
    if not cleaned:
        raise LLMOutputParseError("LLM returned empty output.")

    # 1. Explicit markers if prompted with <<<JSON>>> ... <<<END_JSON>>>
    marker_match = _MARKER_JSON_RE.search(cleaned)
    if marker_match:
        try:
            obj = json.loads(marker_match.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    # 2. Direct JSON object
    if cleaned.startswith("{"):
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    # 3. Markdown fenced code block
    for match in _FENCED_JSON_RE.finditer(cleaned):
        try:
            obj = json.loads(match.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    # 4. Scan for any balanced JSON object embedded in surrounding prose/banners
    decoder = json.JSONDecoder()
    idx = 0
    while True:
        brace = cleaned.find("{", idx)
        if brace == -1:
            break
        try:
            obj, _end = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = brace + 1

    preview = cleaned[:200].replace("\n", " ")
    raise LLMOutputParseError(f"Could not locate valid JSON object in LLM output: {preview!r}")


class BaseLLMAdapter(ABC):
    """Abstract adapter for local LLM CLIs or deterministic mocks."""

    @abstractmethod
    def complete(self, prompt: str, *, timeout_seconds: int | None = None) -> str:
        """Send a UTF-8 prompt and return the raw UTF-8 text response."""

    def complete_json(
        self,
        prompt: str,
        schema: type[TModel],
        *,
        timeout_seconds: int | None = None,
    ) -> TModel:
        """Invoke the LLM and validate the extracted JSON against a Pydantic schema."""
        raw = self.complete(prompt, timeout_seconds=timeout_seconds)
        data = extract_json_object(raw)
        try:
            return schema.model_validate(data)
        except ValidationError as exc:
            raise LLMOutputParseError(f"LLM JSON failed schema validation: {exc}") from exc
