"""Compact manifest.json schema and atomic writer for the Study Collector workflow."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from studyhub.utils import atomic_write_json


class ManifestExternalUrl(BaseModel):
    """External link module (e.g. Moodle 'url') recorded in manifest without downloading."""

    module_id: int
    section_name: str = ""
    name: str
    url: str
    description: str = ""


class ManifestFileEntry(BaseModel):
    """Compact per-file descriptor read by the AI agent (never raw binaries)."""

    id: str
    module_id: int
    module_type: str
    section: str = ""
    filename: str
    raw_rel_path: str
    extension: str
    size_bytes: int
    updated: bool = False
    is_new: bool = False
    extractable: bool
    is_scanned_or_empty: bool = False
    page_count: int | None = None
    char_count: int = 0
    skip_reason: str | None = None
    preview: list[str] = Field(default_factory=list)
    diff_summary: str | None = None


class CourseManifest(BaseModel):
    """Compact course index written to courses/<safe_name>/manifest.json."""

    generated_at_iso: str
    course_id: int
    course_name: str
    course_dir_name: str
    total_files: int
    extractable_files: int
    scanned_or_non_extractable_files: int
    files: list[ManifestFileEntry] = Field(default_factory=list)
    external_urls: list[ManifestExternalUrl] = Field(default_factory=list)


def write_manifest(manifest: CourseManifest, path: Path) -> Path:
    """Atomically write courses/<safe_name>/manifest.json."""
    return atomic_write_json(path, manifest.model_dump(mode="json"))
