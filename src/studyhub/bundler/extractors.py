"""Resilient document text extractors (.pdf, .docx, .pptx, .ipynb, code/text, HTML)."""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from pydantic import BaseModel

SCANNED_PDF_MIN_CHARS_PER_PAGE = 50.0

TEXT_CODE_EXTENSIONS: dict[str, str] = {
    ".txt": "",
    ".md": "",
    ".markdown": "",
    ".rst": "rst",
    ".py": "python",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".c": "c",
    ".h": "cpp",
    ".hpp": "cpp",
    ".java": "java",
    ".js": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".jsx": "jsx",
    ".sql": "sql",
    ".csv": "csv",
    ".tsv": "tsv",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".ini": "ini",
    ".cfg": "ini",
    ".xml": "xml",
    ".tex": "latex",
    ".r": "r",
    ".m": "matlab",
    ".sh": "bash",
    ".ps1": "powershell",
    ".bat": "bat",
}

_LEGACY_OFFICE_EXTS = frozenset({".doc", ".ppt", ".xls"})
_ARCHIVE_EXTS = frozenset({".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz"})
_MEDIA_EXTS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".tiff",
        ".ico",
        ".svg",
        ".mp4",
        ".mkv",
        ".avi",
        ".mov",
        ".wmv",
        ".webm",
        ".mp3",
        ".wav",
        ".ogg",
        ".m4a",
        ".flac",
    }
)

_BLANK_LINES_RE = re.compile(r"\n{3,}")
_BASE64_DATA_URI_RE = re.compile(r"data:image/[^;]+;base64,[A-Za-z0-9+/=\s]+", re.IGNORECASE)


class ExtractionResult(BaseModel):
    """Structured result of extracting text from any local file."""

    extractable: bool
    text: str = ""
    is_scanned_or_empty: bool = False
    page_count: int | None = None
    char_count: int = 0
    skip_reason: str | None = None


class _HTMLToMarkdownParser(HTMLParser):
    """Zero-dependency HTML -> clean Markdown converter for Moodle pages and assign intros."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0
        self._in_pre = False
        self._link_href: str | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t in ("h1", "h2", "h3", "h4", "h5", "h6"):
            level = int(t[1])
            self._parts.append(f"\n\n{'#' * level} ")
        elif t in ("p", "div", "section", "tr"):
            self._parts.append("\n\n")
        elif t == "br":
            self._parts.append("\n")
        elif t == "li":
            self._parts.append("\n- ")
        elif t in ("td", "th"):
            self._parts.append(" | ")
        elif t == "pre":
            self._in_pre = True
            self._parts.append("\n\n```\n")
        elif t == "code" and not self._in_pre:
            self._parts.append("`")
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href and not href.startswith("javascript:"):
                self._link_href = href
                self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return

        if t in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "ul", "ol"):
            self._parts.append("\n")
        elif t == "pre":
            self._in_pre = False
            self._parts.append("\n```\n\n")
        elif t == "code" and not self._in_pre:
            self._parts.append("`")
        elif t == "a" and self._link_href is not None:
            label = "".join(self._link_text).strip()
            href = self._link_href
            self._link_href = None
            self._link_text = []
            if label and label != href:
                self._parts.append(f"[{label}]({href})")
            else:
                self._parts.append(href)

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._link_href is not None:
            self._link_text.append(data)
            return
        if self._in_pre:
            self._parts.append(data)
        else:
            # Collapse internal HTML indentation whitespace while preserving single spaces
            cleaned = re.sub(r"[ \t\r\n]+", " ", data)
            self._parts.append(cleaned)

    def get_markdown(self) -> str:
        raw = "".join(self._parts)
        lines = [line.rstrip() for line in raw.splitlines()]
        joined = "\n".join(lines).strip()
        return _BLANK_LINES_RE.sub("\n\n", joined)


def html_to_markdown(html: str) -> str:
    """Convert Moodle HTML snippet to clean UTF-8 Markdown."""
    if not html or not html.strip():
        return ""
    parser = _HTMLToMarkdownParser()
    parser.feed(html)
    parser.close()
    return parser.get_markdown()


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_pdf(path: Path) -> ExtractionResult:
    import pymupdf

    with pymupdf.open(path) as doc:
        page_count = len(doc)
        pages: list[str] = []
        total_non_ws = 0
        for idx, page in enumerate(doc, start=1):
            page_text = (page.get_text("text") or "").strip()
            total_non_ws += len(re.sub(r"\s+", "", page_text))
            if page_text:
                pages.append(f"### Стр. {idx}\n\n{page_text}")

    joined = "\n\n".join(pages).strip()
    avg_chars = total_non_ws / max(page_count, 1)
    is_scanned = page_count == 0 or avg_chars < SCANNED_PDF_MIN_CHARS_PER_PAGE
    if is_scanned:
        return ExtractionResult(
            extractable=False,
            text=joined,
            is_scanned_or_empty=True,
            page_count=page_count,
            char_count=len(joined),
            skip_reason=(
                f"Scanned or empty PDF ({avg_chars:.1f} chars/page < "
                f"{int(SCANNED_PDF_MIN_CHARS_PER_PAGE)}) — upload original from raw/ directly"
            ),
        )
    return ExtractionResult(
        extractable=True,
        text=joined,
        is_scanned_or_empty=False,
        page_count=page_count,
        char_count=len(joined),
    )


def _extract_docx(path: Path) -> ExtractionResult:
    import docx

    document = docx.Document(str(path))
    blocks: list[str] = []
    for para in document.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        style_name = (para.style.name or "").lower() if para.style else ""
        if style_name.startswith("heading"):
            digits = "".join(ch for ch in style_name if ch.isdigit())
            level = min(max(int(digits), 1), 6) if digits else 2
            blocks.append(f"{'#' * level} {txt}")
        else:
            blocks.append(txt)

    for table in document.tables:
        rows_md: list[str] = []
        for r_idx, row in enumerate(table.rows):
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if not any(cells):
                continue
            rows_md.append("| " + " | ".join(cells) + " |")
            if r_idx == 0:
                rows_md.append("| " + " | ".join("---" for _ in cells) + " |")
        if rows_md:
            blocks.append("\n".join(rows_md))

    text = _BLANK_LINES_RE.sub("\n\n", "\n\n".join(blocks).strip())
    if not text:
        return ExtractionResult(
            extractable=False,
            is_scanned_or_empty=True,
            char_count=0,
            skip_reason="Empty DOCX document",
        )
    return ExtractionResult(extractable=True, text=text, char_count=len(text))


def _extract_pptx(path: Path) -> ExtractionResult:
    from pptx import Presentation

    prs = Presentation(str(path))
    slides_md: list[str] = []
    for idx, slide in enumerate(prs.slides, start=1):
        slide_lines: list[str] = [f"### Слайд {idx}"]
        for shape in slide.shapes:
            if shape.has_text_frame:
                for p in shape.text_frame.paragraphs:
                    txt = p.text.strip()
                    if txt:
                        slide_lines.append(txt)
            if shape.has_table:
                for row in shape.table.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    if any(cells):
                        slide_lines.append("| " + " | ".join(cells) + " |")
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                slide_lines.append(f"> Заметки: {notes}")
        if len(slide_lines) > 1:
            slides_md.append("\n".join(slide_lines))

    text = _BLANK_LINES_RE.sub("\n\n", "\n\n".join(slides_md).strip())
    if not text:
        return ExtractionResult(
            extractable=False,
            is_scanned_or_empty=True,
            page_count=len(prs.slides),
            char_count=0,
            skip_reason="PPTX contains no extractable text (possibly image slides)",
        )
    return ExtractionResult(
        extractable=True,
        text=text,
        page_count=len(prs.slides),
        char_count=len(text),
    )


def _extract_ipynb(path: Path) -> ExtractionResult:
    data: dict[str, Any] = json.loads(_read_text_with_fallback(path))
    metadata = data.get("metadata") or {}
    lang_info = metadata.get("language_info") or {}
    lang = str(lang_info.get("name") or "python").strip() or "python"

    parts: list[str] = []
    for cell in data.get("cells") or []:
        if not isinstance(cell, dict):
            continue
        cell_type = str(cell.get("cell_type") or "")
        src_raw = cell.get("source") or ""
        src = "".join(src_raw) if isinstance(src_raw, list) else str(src_raw)
        # Strip inline base64 images inside markdown cells
        src = _BASE64_DATA_URI_RE.sub("[inline-image-omitted]", src).strip()
        if not src:
            continue
        if cell_type == "markdown":
            parts.append(src)
        elif cell_type == "code":
            parts.append(f"```{lang}\n{src}\n```")

    text = _BLANK_LINES_RE.sub("\n\n", "\n\n".join(parts).strip())
    if not text:
        return ExtractionResult(
            extractable=False,
            is_scanned_or_empty=True,
            char_count=0,
            skip_reason="Empty Jupyter notebook",
        )
    return ExtractionResult(extractable=True, text=text, char_count=len(text))


def extract_text(path: Path) -> ExtractionResult:
    """Safely extract text from supported formats without crashing on binaries/corrupt files."""
    ext = path.suffix.lower()

    if ext in _LEGACY_OFFICE_EXTS:
        return ExtractionResult(
            extractable=False,
            skip_reason=f"Legacy binary Office format ({ext}) — upload original or convert",
        )
    if ext in _ARCHIVE_EXTS:
        return ExtractionResult(extractable=False, skip_reason=f"Archive format ({ext})")
    if ext in _MEDIA_EXTS:
        return ExtractionResult(extractable=False, skip_reason=f"Media/image format ({ext})")

    try:
        if ext == ".pdf":
            return _extract_pdf(path)
        if ext == ".docx":
            return _extract_docx(path)
        if ext == ".pptx":
            return _extract_pptx(path)
        if ext == ".ipynb":
            return _extract_ipynb(path)
        if ext in (".html", ".htm"):
            md = html_to_markdown(_read_text_with_fallback(path))
            if not md:
                return ExtractionResult(
                    extractable=False,
                    is_scanned_or_empty=True,
                    skip_reason="Empty HTML document",
                )
            return ExtractionResult(extractable=True, text=md, char_count=len(md))
        if ext in TEXT_CODE_EXTENSIONS:
            txt = _read_text_with_fallback(path).strip()
            if not txt:
                return ExtractionResult(
                    extractable=False,
                    is_scanned_or_empty=True,
                    skip_reason="Empty text/code file",
                )
            return ExtractionResult(extractable=True, text=txt, char_count=len(txt))
    except Exception as exc:
        return ExtractionResult(
            extractable=False,
            skip_reason=f"Extraction failed ({type(exc).__name__}): {exc}",
        )

    return ExtractionResult(
        extractable=False,
        skip_reason=f"Unsupported binary or unknown format ({ext or 'no-ext'})",
    )


def make_preview_lines(
    text: str,
    *,
    max_lines: int = 20,
    max_line_chars: int = 200,
) -> list[str]:
    """Return a compact preview (up to N non-empty lines) suitable for manifest.json."""
    lines: list[str] = []
    for raw_line in text.splitlines():
        cleaned = raw_line.strip()
        if not cleaned:
            continue
        if len(cleaned) > max_line_chars:
            cleaned = cleaned[: max_line_chars - 1].rstrip() + "…"
        lines.append(cleaned)
        if len(lines) >= max_lines:
            break
    return lines
