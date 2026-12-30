"""Telegram Bot API notifier using safe HTML formatting, chunking, and plain-text fallback."""

from __future__ import annotations

import html
import logging
import re
import time
from pathlib import Path

import httpx

from studyhub.config import extract_url_secrets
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


def _html_chunk_to_plain(chunk: str) -> str:
    """Convert a single HTML chunk into plain text (preserving href URLs) for HTTP 400 retry."""
    with_urls = re.sub(
        r'<a\s+href="([^"]+)">[^<]*</a>',
        r"\1",
        chunk,
        flags=re.IGNORECASE,
    )
    plain = html.unescape(re.sub(r"<[^>]+>", "", with_urls))
    return plain[: TELEGRAM_MAX_LEN - 16]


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
        proxy_url: str | None = None,
        timeout_seconds: float = 15.0,
        max_retries: int = 2,
        silent_by_default: bool = False,
        client: httpx.Client | None = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        self._chat_id = chat_id.strip()
        self._proxy_secret = proxy_secret.strip() if proxy_secret and proxy_secret.strip() else None
        self._proxy_url = proxy_url.strip() if proxy_url and proxy_url.strip() else None
        secrets_to_mask = [self._bot_token, self._chat_id]
        if self._proxy_secret:
            secrets_to_mask.append(self._proxy_secret)
        secrets_to_mask.extend(extract_url_secrets(self._proxy_url))
        register_secrets(secrets_to_mask)
        base = api_base_url.rstrip("/")
        self._base_url = base
        self._api_url = f"{base}/bot{self._bot_token}/sendMessage"
        self._timeout = timeout_seconds
        self._max_retries = max(0, max_retries)
        self._silent_by_default = silent_by_default
        self._external_client = client

    def _new_client(self, *, timeout: float) -> httpx.Client:
        if self._proxy_url:
            return httpx.Client(timeout=timeout, proxy=self._proxy_url)
        return httpx.Client(timeout=timeout)

    def _headers(self) -> dict[str, str] | None:
        return {"X-StudyHub-Secret": self._proxy_secret} if self._proxy_secret else None

    def _method_url(self, method: str) -> str:
        return f"{self._base_url}/bot{self._bot_token}/{method}"

    def _post_with_retries(
        self,
        client: httpx.Client,
        url: str,
        *,
        timeout: float,
        json_body: dict[str, object] | None = None,
        data: dict[str, str] | None = None,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = client.post(
                    url,
                    json=json_body,
                    data=data,
                    files=files,
                    headers=self._headers(),
                    timeout=timeout,
                )
                if resp.status_code >= 500 and attempt < self._max_retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                return resp
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def _post_payload(
        self,
        client: httpx.Client,
        *,
        text: str,
        parse_mode: str | None,
        disable_notification: bool = False,
    ) -> httpx.Response:
        payload: dict[str, object] = {
            "chat_id": self._chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        if disable_notification:
            payload["disable_notification"] = True
        if parse_mode:
            payload["parse_mode"] = parse_mode
        return self._post_with_retries(
            client, self._api_url, timeout=self._timeout, json_body=payload
        )

    def send(self, message: NotificationMessage, *, dry_run: bool = False) -> bool:
        html_chunks = format_telegram_html(message)
        is_silent = bool(message.silent or self._silent_by_default)
        if dry_run:
            logger.info(
                "[DRY-RUN Telegram] %s (%d chunk(s), %d chars, silent=%s)",
                message.title,
                len(html_chunks),
                sum(len(c) for c in html_chunks),
                is_silent,
            )
            return True

        owns_client = self._external_client is None
        client = self._external_client or self._new_client(timeout=self._timeout)
        try:
            for chunk in html_chunks:
                try:
                    resp = self._post_payload(
                        client,
                        text=chunk,
                        parse_mode="HTML",
                        disable_notification=is_silent,
                    )
                    if resp.status_code == 400:
                        logger.warning(
                            "Telegram returned HTTP 400 for HTML chunk; retrying chunk as plain."
                        )
                        fallback_resp = self._post_payload(
                            client,
                            text=_html_chunk_to_plain(chunk),
                            parse_mode=None,
                            disable_notification=is_silent,
                        )
                        fallback_resp.raise_for_status()
                        continue
                    resp.raise_for_status()
                except httpx.HTTPError as exc:
                    logger.error("Telegram delivery failed: %s", redact_text(str(exc)))
                    return False
            return True
        finally:
            if owns_client:
                client.close()

    def _send_media(
        self,
        *,
        method: str,
        field_name: str,
        file_path: Path,
        mime_type: str,
        caption: str,
        dry_run: bool,
    ) -> bool:
        if not file_path.is_file():
            logger.error("Telegram %s file does not exist: %s", method, file_path)
            return False

        clean_caption = caption.strip()[:1000]
        if dry_run:
            logger.info(
                "[DRY-RUN Telegram %s] %s (caption=%d chars)",
                method,
                file_path.name,
                len(clean_caption),
            )
            return True

        file_bytes = file_path.read_bytes()
        url = self._method_url(method)
        owns_client = self._external_client is None
        client = self._external_client or self._new_client(timeout=max(self._timeout, 30.0))
        try:
            data: dict[str, str] = {"chat_id": self._chat_id}
            if self._silent_by_default:
                data["disable_notification"] = "true"
            if clean_caption:
                data["caption"] = html.escape(clean_caption)
                data["parse_mode"] = "HTML"
            resp = self._post_with_retries(
                client,
                url,
                timeout=max(self._timeout, 30.0),
                data=data,
                files={field_name: (file_path.name, file_bytes, mime_type)},
            )
            if resp.status_code == 400 and "parse_mode" in data:
                plain_data: dict[str, str] = {"chat_id": self._chat_id, "caption": clean_caption}
                if self._silent_by_default:
                    plain_data["disable_notification"] = "true"
                resp = self._post_with_retries(
                    client,
                    url,
                    timeout=max(self._timeout, 30.0),
                    data=plain_data,
                    files={field_name: (file_path.name, file_bytes, mime_type)},
                )
            resp.raise_for_status()
            return True
        except httpx.HTTPError as exc:
            logger.error("Telegram %s failed: %s", method, redact_text(str(exc)))
            return False
        finally:
            if owns_client:
                client.close()

    def send_photo(
        self,
        photo_path: Path,
        *,
        caption: str = "",
        dry_run: bool = False,
    ) -> bool:
        """Send an image (e.g. output/schedule_grid.png) via Telegram Bot API sendPhoto."""
        return self._send_media(
            method="sendPhoto",
            field_name="photo",
            file_path=photo_path,
            mime_type="image/png",
            caption=caption,
            dry_run=dry_run,
        )

    def send_document(
        self,
        doc_path: Path,
        *,
        caption: str = "",
        dry_run: bool = False,
    ) -> bool:
        """Send a file (e.g. schedule_human.md / schedule_grid.md) via Telegram sendDocument."""
        mime = (
            "text/markdown; charset=utf-8"
            if doc_path.suffix.lower() == ".md"
            else "application/octet-stream"
        )
        return self._send_media(
            method="sendDocument",
            field_name="document",
            file_path=doc_path,
            mime_type=mime,
            caption=caption,
            dry_run=dry_run,
        )
