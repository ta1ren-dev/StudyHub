"""Telegram Bot API notifier using safe HTML formatting, chunking, and plain-text fallback."""

from __future__ import annotations

import html
import logging

import httpx

from studyhub.logging_setup import redact_text, register_secrets
from studyhub.notifiers.base import BaseNotifier, NotificationMessage

logger = logging.getLogger("studyhub.notifiers.telegram")

TELEGRAM_MAX_LEN = 4096
_SAFE_CHUNK_LIMIT = 3900

_SEVERITY_PREFIX = {
    "critical": "🚨 ",
    "action": "📌 ",
    "info": "ℹ️ ",
}


def split_telegram_chunks(text: str, *, limit: int = _SAFE_CHUNK_LIMIT) -> list[str]:
    """Split a long text cleanly into chunks <= limit, preferring newline boundaries."""
    cleaned = text.strip()
    if not cleaned:
        return [""]
    if len(cleaned) <= limit:
        return [cleaned]

    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > limit:
        cut = remaining.rfind("\n\n", 0, limit)
        if cut < limit // 3:
            cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 3:
            cut = remaining.rfind(" ", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _split_escaped_body(raw_body: str, *, max_escaped_len: int) -> list[str]:
    """Split text into HTML-escaped chunks <= max_escaped_len without cutting entities."""
    cleaned = raw_body.strip()
    if not cleaned:
        return [""]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0

    for raw_line in cleaned.splitlines():
        esc_line = html.escape(raw_line)
        # If a single line is still longer than max_escaped_len, split safely on raw chars
        if len(esc_line) > max_escaped_len:
            if current_lines:
                chunks.append("\n".join(current_lines))
                current_lines = []
                current_len = 0
            buf: list[str] = []
            buf_len = 0
            for ch in raw_line:
                esc_ch = html.escape(ch)
                if buf and buf_len + len(esc_ch) > max_escaped_len:
                    chunks.append("".join(buf))
                    buf = [esc_ch]
                    buf_len = len(esc_ch)
                else:
                    buf.append(esc_ch)
                    buf_len += len(esc_ch)
            if buf:
                current_lines.append("".join(buf))
                current_len = buf_len
            continue

        added_len = len(esc_line) + (1 if current_lines else 0)
        if current_lines and current_len + added_len > max_escaped_len:
            chunks.append("\n".join(current_lines))
            current_lines = [esc_line]
            current_len = len(esc_line)
        else:
            current_lines.append(esc_line)
            current_len += added_len

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


def format_telegram_html(message: NotificationMessage) -> list[str]:
    """Render NotificationMessage into Telegram HTML chunks strictly <= 4096 chars."""
    prefix = _SEVERITY_PREFIX.get(message.severity, "")
    base_title = prefix + message.title.strip()
    url_footer = ""
    if message.url and message.url.strip().startswith(("http://", "https://")):
        safe_href = html.escape(message.url.strip(), quote=True)
        url_footer = f'\n\n<a href="{safe_href}">Открыть ссылку</a>'

    # Reserve generous room for <b>title (99/99)</b>\n\n + url_footer
    header_budget = len(f"<b>{html.escape(base_title)} (99/99)</b>\n\n")
    body_limit = max(400, TELEGRAM_MAX_LEN - header_budget - len(url_footer) - 16)
    escaped_body_chunks = _split_escaped_body(message.body, max_escaped_len=body_limit)

    rendered: list[str] = []
    total = len(escaped_body_chunks)
    for idx, body_html in enumerate(escaped_body_chunks, start=1):
        part_tag = f" ({idx}/{total})" if total > 1 else ""
        header = f"<b>{html.escape(base_title + part_tag)}</b>"
        footer = url_footer if idx == total else ""
        rendered.append(f"{header}\n\n{body_html}{footer}")
    return rendered


def format_telegram_plain(message: NotificationMessage) -> list[str]:
    """Render plain-text fallback chunks (used if Telegram rejects HTML with HTTP 400)."""
    prefix = _SEVERITY_PREFIX.get(message.severity, "")
    footer = f"\n\n{message.url.strip()}" if message.url else ""
    full = f"{prefix}{message.title.strip()}\n\n{message.body.strip()}{footer}"
    return split_telegram_chunks(full, limit=TELEGRAM_MAX_LEN - 64)


class TelegramNotifier(BaseNotifier):
    """Sends alerts via Telegram Bot API with HTML escaping and automatic 400 plain fallback."""

    name = "telegram"

    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str,
        api_base_url: str = "https://api.telegram.org",
        proxy_secret: str | None = None,
        timeout_seconds: float = 15.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        self._chat_id = chat_id.strip()
        self._proxy_secret = proxy_secret.strip() if proxy_secret and proxy_secret.strip() else None
        secrets_to_mask = [self._bot_token, self._chat_id]
        if self._proxy_secret:
            secrets_to_mask.append(self._proxy_secret)
        register_secrets(secrets_to_mask)
        base = api_base_url.rstrip("/")
        self._api_url = f"{base}/bot{self._bot_token}/sendMessage"
        self._timeout = timeout_seconds
        self._external_client = client

    def _post_payload(
        self,
        client: httpx.Client,
        *,
        text: str,
        parse_mode: str | None,
    ) -> httpx.Response:
        payload: dict[str, object] = {
            "chat_id": self._chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        headers = {"X-StudyHub-Secret": self._proxy_secret} if self._proxy_secret else None
        return client.post(self._api_url, json=payload, headers=headers, timeout=self._timeout)

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        html_chunks = format_telegram_html(message)
        if dry_run:
            logger.info(
                "[DRY-RUN Telegram] %s (%d chunk(s), %d chars)",
                message.title,
                len(html_chunks),
                sum(len(c) for c in html_chunks),
            )
            return True

        owns_client = self._external_client is None
        client = self._external_client or httpx.Client(timeout=self._timeout)
        try:
            for chunk in html_chunks:
                try:
                    resp = self._post_payload(client, text=chunk, parse_mode="HTML")
                    if resp.status_code == 400:
                        logger.warning(
                            "Telegram returned HTTP 400 for HTML payload; retrying as plain text."
                        )
                        for plain_chunk in format_telegram_plain(message):
                            fallback_resp = self._post_payload(
                                client, text=plain_chunk, parse_mode=None
                            )
                            fallback_resp.raise_for_status()
                        return True
                    resp.raise_for_status()
                except httpx.HTTPError as exc:
                    logger.error("Telegram delivery failed: %s", redact_text(str(exc)))
                    return False
            return True
        finally:
            if owns_client:
                client.close()
