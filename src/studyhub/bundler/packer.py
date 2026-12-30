"""Smart Markdown bundle packer for NotebookLM with file-boundary splitting."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from studyhub.bundler.extractors import TEXT_CODE_EXTENSIONS, extract_text
from studyhub.bundler.manifest import CourseManifest, ManifestFileEntry
from studyhub.utils import atomic_write_text, sanitize_ntfs_name


class BundleItemPlan(BaseModel):
    """Single target NotebookLM bundle specified by the AI agent in plan.json."""

    name: str = Field(min_length=1)
    title: str | None = None
    files: list[str] = Field(min_length=1)


class BundlePlan(BaseModel):
    """JSON plan passed to `studyhub bundle --course <name> --plan <plan.json>`."""

    course: str | None = None
    bundles: list[BundleItemPlan] = Field(min_length=1)


class PackedBundleReport(BaseModel):
    """Outcome summary for a packed bundle (1 or more split parts)."""

    name: str
    output_files: list[Path] = Field(default_factory=list)
    included_sources: list[str] = Field(default_factory=list)
    skipped_sources: list[tuple[str, str]] = Field(default_factory=list)
    total_chars: int = 0


def load_bundle_plan(plan_path: Path) -> BundlePlan:
    """Load and validate a JSON bundle plan."""
    raw = json.loads(plan_path.read_text(encoding="utf-8"))
    return BundlePlan.model_validate(raw)


def _safe_path_inside_course(course_root: Path, candidate: Path) -> Path | None:
    """Resolve candidate and ensure it strictly stays inside course_root (anti path-traversal)."""
    try:
        resolved = candidate.resolve()
        resolved.relative_to(course_root)
    except (OSError, ValueError):
        return None
    return resolved if resolved.is_file() else None


def _resolve_manifest_entry(
    ref: str,
    manifest: CourseManifest | None,
    course_dir: Path,
) -> tuple[Path | None, ManifestFileEntry | None]:
    course_root = course_dir.resolve()
    ref_norm = ref.strip().replace("\\", "/")
    if not ref_norm:
        return None, None

    if manifest is not None:
        for entry in manifest.files:
            if ref_norm in (entry.id, entry.raw_rel_path, entry.filename):
                safe = _safe_path_inside_course(course_root, course_dir / entry.raw_rel_path)
                if safe is not None:
                    return safe, entry
        # Case-insensitive fallback on filename / raw_rel_path
        ref_low = ref_norm.lower()
        for entry in manifest.files:
            if ref_low in (entry.raw_rel_path.lower(), entry.filename.lower()):
                safe = _safe_path_inside_course(course_root, course_dir / entry.raw_rel_path)
                if safe is not None:
                    return safe, entry

    # Direct relative path fallback strictly constrained within course_dir
    if Path(ref_norm).is_absolute():
        return None, None
    safe_direct = _safe_path_inside_course(course_root, course_dir / ref_norm)
    if safe_direct is not None:
        return safe_direct, None
    safe_raw = _safe_path_inside_course(course_root, course_dir / "raw" / ref_norm)
    if safe_raw is not None:
        return safe_raw, None
    return None, None


def _render_source_block(
    path: Path,
    entry: ManifestFileEntry | None,
    extracted_text: str,
) -> str:
    ext = path.suffix.lower()
    fence_lang = TEXT_CODE_EXTENSIONS.get(ext, "")
    body = f"```{fence_lang}\n{extracted_text}\n```" if fence_lang else extracted_text

    display_name = entry.filename if entry else path.name
    section = entry.section if entry and entry.section else "—"
    raw_rel = entry.raw_rel_path if entry else f"raw/{path.name}"
    mod_meta = (
        f"{entry.module_type} (ID {entry.module_id})" if entry else "local"
    )
    return (
        f"---\n\n"
        f"## Источник: {display_name}\n\n"
        f"- **Раздел:** {section}\n"
        f"- **Файл:** `{raw_rel}`\n"
        f"- **Модуль Moodle:** `{mod_meta}`\n\n"
        f"{body}\n"
    )


def _split_blocks_at_file_boundaries(
    blocks: list[tuple[str, str]],
    *,
    max_bundle_chars: int,
    header_overhead: int = 400,
) -> list[list[tuple[str, str]]]:
    """Group (source_label, rendered_block) pairs into parts without ever truncating a file."""
    parts: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    current_chars = header_overhead

    for label, block in blocks:
        block_len = len(block) + 2
        if current and (current_chars + block_len) > max_bundle_chars:
            parts.append(current)
            current = [(label, block)]
            current_chars = header_overhead + block_len
        else:
            current.append((label, block))
            current_chars += block_len

    if current:
        parts.append(current)
    return parts


def pack_bundles(
    *,
    course_dir: Path,
    plan: BundlePlan,
    max_bundle_chars: int = 400_000,
    dry_run: bool = False,
) -> list[PackedBundleReport]:
    """Execute a BundlePlan, merging selected files into clean NotebookLM Markdown bundles."""
    manifest_path = course_dir / "manifest.json"
    manifest: CourseManifest | None = None
    if manifest_path.exists():
        manifest = CourseManifest.model_validate(
            json.loads(manifest_path.read_text(encoding="utf-8"))
        )

    bundles_dir = course_dir / "bundles"
    reports: list[PackedBundleReport] = []

    for item in plan.bundles:
        safe_base = sanitize_ntfs_name(item.name, max_length=80)
        if safe_base.lower().endswith(".md"):
            safe_base = safe_base[:-3]
        bundle_title = item.title or item.name

        blocks: list[tuple[str, str]] = []
        included: list[str] = []
        skipped: list[tuple[str, str]] = []

        for ref in item.files:
            resolved_path, entry = _resolve_manifest_entry(ref, manifest, course_dir)
            if resolved_path is None or not resolved_path.is_file():
                skipped.append((ref, "File not found in course raw/ or manifest.json"))
                continue

            extraction = extract_text(resolved_path)
            if not extraction.extractable or not extraction.text.strip():
                reason = extraction.skip_reason or "No extractable text"
                skipped.append((entry.filename if entry else resolved_path.name, reason))
                continue

            label = entry.filename if entry else resolved_path.name
            block = _render_source_block(resolved_path, entry, extraction.text)
            blocks.append((label, block))
            included.append(label)

        parts = _split_blocks_at_file_boundaries(blocks, max_bundle_chars=max_bundle_chars)
        output_files: list[Path] = []
        total_chars = 0

        for idx, part_blocks in enumerate(parts, start=1):
            filename = f"{safe_base}.md" if len(parts) == 1 else f"{safe_base}_part{idx}.md"
            out_path = bundles_dir / filename
            part_suffix = f" (Часть {idx}/{len(parts)})" if len(parts) > 1 else ""
            toc = "\n".join(f"- {lbl}" for lbl, _ in part_blocks)
            course_line = (
                f"- **Курс:** {manifest.course_name}\n" if manifest is not None else ""
            )
            header = (
                f"# {bundle_title}{part_suffix}\n\n"
                f"{course_line}"
                f"- **Включённые источники ({len(part_blocks)}):**\n"
                f"{toc}\n\n"
            )
            content = header + "\n".join(blk for _, blk in part_blocks)
            total_chars += len(content)
            output_files.append(out_path)
            if not dry_run:
                atomic_write_text(out_path, content)

        reports.append(
            PackedBundleReport(
                name=safe_base,
                output_files=output_files,
                included_sources=included,
                skipped_sources=skipped,
                total_chars=total_chars,
            )
        )

    return reports
