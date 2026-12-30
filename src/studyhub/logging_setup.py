"""Rotating file logger with airtight secret redaction across logs and tracebacks."""

from __future__ import annotations

import contextlib
import logging
import re
import threading
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import quote

REDACTED = "[REDACTED]"

_QUERY_TOKEN_RE = re.compile(r"([?&](?:ws|access_)?token=)([^&\s'\"<>]+)", re.IGNORECASE)
_TELEGRAM_BOT_URL_RE = re.compile(r"(bot)(\d{6,}:[A-Za-z0-9_-]{20,})")
_KEY_VALUE_SECRET_RE = re.compile(
    r"((?:wstoken|access_token|moodle_token|telegram_bot_token|telegram_proxy_secret"
    r"|vk_access_token|ticktick_api_token)\s*[=:]\s*['\"]?)([^'\"&\s,;]+)",
    re.IGNORECASE,
)


class SecretRedactor:
    """Thread-safe secret redactor masking explicit secret values and common token URLs."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        self._lock = threading.RLock()
        self._secrets: set[str] = set()
        self.register(secrets)

    def register(self, secrets: Iterable[str]) -> None:
        with self._lock:
            for raw in secrets:
                if not raw:
                    continue
                val = raw.strip()
                if len(val) < 4:
                    continue
                self._secrets.add(val)
                encoded = quote(val, safe="")
                if encoded != val and len(encoded) >= 4:
                    self._secrets.add(encoded)

    def clear(self) -> None:
        with self._lock:
            self._secrets.clear()

    def redact(self, text: str) -> str:
        if not text:
            return text
        result = text
        with self._lock:
            # Longest first so substring tokens cannot leave partial fragments.
            ordered = sorted(self._secrets, key=len, reverse=True)
        for secret in ordered:
            if secret in result:
                result = result.replace(secret, REDACTED)
        result = _QUERY_TOKEN_RE.sub(rf"\1{REDACTED}", result)
        result = _TELEGRAM_BOT_URL_RE.sub(rf"\1{REDACTED}", result)
        result = _KEY_VALUE_SECRET_RE.sub(rf"\1{REDACTED}", result)
        return result


_GLOBAL_REDACTOR = SecretRedactor()


def register_secrets(secrets: Iterable[str]) -> None:
    """Register secret values with the process-wide redactor."""
    _GLOBAL_REDACTOR.register(secrets)


def redact_text(text: str) -> str:
    """Redact any registered secrets or token patterns from an arbitrary string."""
    return _GLOBAL_REDACTOR.redact(text)


class SecretRedactionFilter(logging.Filter):
    """Logging filter that scrubs secrets from record message and arguments."""

    def __init__(self, redactor: SecretRedactor | None = None) -> None:
        super().__init__()
        self._redactor = redactor or _GLOBAL_REDACTOR

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = self._redactor.redact(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: self._redactor.redact(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self._redactor.redact(a) if isinstance(a, str) else a
                    for a in record.args
                )
            elif isinstance(record.args, str):
                record.args = self._redactor.redact(record.args)
        return True


class RedactingFormatter(logging.Formatter):
    """Formatter that guarantees final output (including exception tracebacks) is redacted."""

    def __init__(
        self,
        fmt: str = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt: str = "%Y-%m-%d %H:%M:%S",
        redactor: SecretRedactor | None = None,
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._redactor = redactor or _GLOBAL_REDACTOR

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return self._redactor.redact(rendered)


def setup_logging(
    log_file: Path = Path("state/studyhub.log"),
    *,
    level: int = logging.INFO,
    secrets: Iterable[str] = (),
    console: bool = False,
    redactor: SecretRedactor | None = None,
) -> logging.Logger:
    """Configure rotating UTF-8 file logging (and optional console logging) with redaction."""
    active_redactor = redactor or _GLOBAL_REDACTOR
    active_redactor.register(secrets)

    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("studyhub")
    logger.setLevel(level)
    logger.propagate = False

    # Close and clear existing handlers cleanly on re-initialization (important on Windows).
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        with contextlib.suppress(Exception):
            existing.close()

    formatter = RedactingFormatter(redactor=active_redactor)
    redaction_filter = SecretRedactionFilter(redactor=active_redactor)

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redaction_filter)
    logger.addHandler(file_handler)

    if console:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(redaction_filter)
        logger.addHandler(stream_handler)

    # Prevent httpx/httpcore from emitting unredacted request URLs at INFO level.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    return logger
