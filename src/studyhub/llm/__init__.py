"""LLM adapters package: abstract interface, CLI subprocess adapter, and deterministic mock."""

from __future__ import annotations

from studyhub.config import LLMConfig
from studyhub.llm.base import (
    BaseLLMAdapter,
    LLMError,
    LLMOutputParseError,
    LLMTimeoutError,
    TriagePriority,
    TriageResult,
    extract_json_object,
)
from studyhub.llm.cli_adapter import CLIAdapter
from studyhub.llm.mock_adapter import MockLLMAdapter


def build_llm_adapter(config: LLMConfig, *, no_llm: bool = False) -> BaseLLMAdapter:
    """Build the configured LLM adapter, falling back to MockLLMAdapter when disabled."""
    if no_llm or not config.enabled or config.provider == "mock":
        return MockLLMAdapter()
    return CLIAdapter(command=config.cli_command, timeout_seconds=config.timeout_seconds)


__all__ = [
    "BaseLLMAdapter",
    "CLIAdapter",
    "LLMError",
    "LLMOutputParseError",
    "LLMTimeoutError",
    "MockLLMAdapter",
    "TriagePriority",
    "TriageResult",
    "build_llm_adapter",
    "extract_json_object",
]
