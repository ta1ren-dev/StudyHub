"""Moodle course file sync with collision-safe raw/, SHA-256 silent-edit detection, and diffs."""

from __future__ import annotations

import contextlib
import difflib
import gzip
import hashlib
import json
import logging
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from studyhub.bundler.extractors import (
    ExtractionResult,
    extract_text,
    html_to_markdown,
    make_preview_lines,
)
from studyhub.bundler.manifest import CourseManifest, ManifestFileEntry, write_manifest
from studyhub.moodle.client import MoodleAPIError, MoodleClient
from studyhub.moodle.models import (
    CourseSyncResult,
    ExternalUrlItem,
    FileSyncEvent,
    MoodleCourse,
    MoodleHashEntry,
    RemoteCourseFile,
    RemoteTextItem,
)
from studyhub.utils import (
    atomic_write_json,
    atomic_write_text,
    sanitize_ntfs_filename,
    sanitize_ntfs_name,
)

logger = logging.getLogger("studyhub.moodle.sync")

_MAX_DIFF_LINES = 40


def _atomic_write_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with tmp_path.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise
    return path


def load_moodle_hashes(path: Path) -> dict[str, MoodleHashEntry]:
    """Load persisted SHA-256 and metadata map from state/moodle_hashes.json."""
    if not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}
    entries: dict[str, MoodleHashEntry] = {}
    for key, val in raw.items():
        if isinstance(val, dict):
            entries[str(key)] = MoodleHashEntry.model_validate(val)
    return entries


def save_moodle_hashes(path: Path, hashes: dict[str, MoodleHashEntry]) -> Path:
    """Atomically persist state/moodle_hashes.json."""
    payload = {k: v.model_dump(mode="json") for k, v in sorted(hashes.items())}
    return atomic_write_json(path, payload)


def _snapshot_filename(state_key: str) -> str:
    digest = hashlib.sha1(state_key.encode("utf-8")).hexdigest()[:16]
    return f"{digest}.txt.gz"


def _save_text_snapshot(snapshots_dir: Path, state_key: str, text: str) -> str:
    fname = _snapshot_filename(state_key)
    compressed = gzip.compress(text.encode("utf-8"), compresslevel=6)
    _atomic_write_bytes(snapshots_dir / fname, compressed)
    return fname


def _load_text_snapshot(snapshots_dir: Path, snapshot_file: str | None) -> str | None:
    if not snapshot_file:
        return None
    target = snapshots_dir / snapshot_file
    if not target.is_file():
        return None
    try:
        return gzip.decompress(target.read_bytes()).decode("utf-8", errors="replace")
    except Exception:
        return None


def compute_unified_diff(
    old_text: str | None,
    new_text: str,
    *,
    filename: str,
    max_lines: int = _MAX_DIFF_LINES,
) -> str:
    """Compute a compact unified text diff between previous and updated file contents."""
    if old_text is None:
        return f"Файл {filename} обновлён (предыдущий текстовый снимок отсутствует)."
    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=f"{filename} (prev)",
            tofile=f"{filename} (new)",
            n=2,
            lineterm="",
        )
    )
    if not diff_lines:
        return f"Бинарное содержимое {filename} изменилось, но извлечённый текст не отличается."
    if len(diff_lines) > max_lines:
        omitted = len(diff_lines) - max_lines
        diff_lines = [*diff_lines[:max_lines], f"... (+{omitted} diff lines truncated)"]
    return "\n".join(diff_lines)


def _raw_filename_for_remote_file(rf: RemoteCourseFile) -> str:
    clean_sub = rf.filepath.strip("/")
    if clean_sub:
        sub_part = sanitize_ntfs_name(clean_sub.replace("/", "_"), max_length=40)
        prefix = f"{rf.module_id}_{sub_part}_"
    else:
        prefix = f"{rf.module_id}_"
    safe_file = sanitize_ntfs_filename(rf.filename, max_length=120)
    return f"{prefix}{safe_file}"


def _raw_filename_for_text_item(ti: RemoteTextItem) -> str:
    safe_file = sanitize_ntfs_filename(ti.filename, max_length=120)
    return f"{ti.module_id}_{safe_file}"


def _render_text_item_markdown(ti: RemoteTextItem, tz: ZoneInfo) -> str:
    body = html_to_markdown(ti.html_content)
    kind_label = (
        "Страница курса (page)" if ti.module_type == "page" else "Описание задания (assign)"
    )
    lines = [
        f"# {ti.module_name}",
        "",
        f"- **Тип:** {kind_label}",
    ]
    if ti.section_name:
        lines.append(f"- **Раздел:** {ti.section_name}")
    if ti.duedate > 0:
        due_str = datetime.fromtimestamp(ti.duedate, tz=tz).strftime("%d.%m.%Y %H:%M (%Z)")
        lines.append(f"- **Дедлайн:** {due_str}")
    lines.extend(["", body, ""])
    return "\n".join(lines)


def _collect_course_items(
    client: MoodleClient,
    course: MoodleCourse,
) -> tuple[list[RemoteCourseFile], list[RemoteTextItem], list[ExternalUrlItem]]:
    """Collect resource/folder/assign files, page & assign_intro text items, and external URLs."""
    sections = client.get_course_contents(course.id)
    cmid_to_section: dict[int, str] = {}
    remote_files: list[RemoteCourseFile] = []
    text_items: list[RemoteTextItem] = []
    external_urls: list[ExternalUrlItem] = []
    seen_file_keys: set[str] = set()

    for section in sections:
        sec_name = str(section.get("name") or "").strip()
        for mod in section.get("modules") or []:
            if not isinstance(mod, dict) or mod.get("id") is None:
                continue
            cmid = int(mod["id"])
            cmid_to_section[cmid] = sec_name
            modname = str(mod.get("modname") or "").strip().lower()
            mod_title = str(mod.get("name") or f"module_{cmid}").strip()

            if modname in ("resource", "folder"):
                for item in mod.get("contents") or []:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") != "file" or not item.get("fileurl"):
                        continue
                    rf = RemoteCourseFile(
                        course_id=course.id,
                        module_id=cmid,
                        module_type="folder" if modname == "folder" else "resource",
                        module_name=mod_title,
                        section_name=sec_name,
                        filename=str(item.get("filename") or "file").strip(),
                        filepath=str(item.get("filepath") or "/"),
                        fileurl=str(item["fileurl"]),
                        filesize=int(item.get("filesize") or 0),
                        timemodified=int(item.get("timemodified") or 0),
                        mimetype=str(item.get("mimetype") or ""),
                    )
                    if rf.state_key not in seen_file_keys:
                        seen_file_keys.add(rf.state_key)
                        remote_files.append(rf)

            elif modname == "url":
                url_value = ""
                for item in mod.get("contents") or []:
                    if isinstance(item, dict) and item.get("fileurl"):
                        url_value = str(item["fileurl"]).strip()
                        break
                if not url_value:
                    url_value = str(mod.get("url") or "").strip()
                if url_value:
                    desc = html_to_markdown(str(mod.get("description") or ""))
                    external_urls.append(
                        ExternalUrlItem(
                            module_id=cmid,
                            section_name=sec_name,
                            name=mod_title,
                            url=url_value,
                            description=desc[:300],
                        )
                    )

    # Fetch assignment descriptions + introattachments
    try:
        assignments = client.get_assignments([course.id])
    except MoodleAPIError as exc:
        logger.warning("Could not fetch assignments for course %s: %s", course.id, exc)
        assignments = []

    for assign in assignments:
        sec_name = cmid_to_section.get(assign.cmid, "")
        for att in assign.introattachments:
            att_with_sec = att.model_copy(update={"section_name": sec_name})
            if att_with_sec.state_key not in seen_file_keys:
                seen_file_keys.add(att_with_sec.state_key)
                remote_files.append(att_with_sec)

        cleaned_intro = html_to_markdown(assign.intro_html)
        if cleaned_intro:
            safe_slug = sanitize_ntfs_name(assign.name, max_length=70, fallback="assign")
            text_items.append(
                RemoteTextItem(
                    course_id=course.id,
                    module_id=assign.cmid,
                    module_type="assign_intro",
                    module_name=assign.name,
                    section_name=sec_name,
                    filename=f"assign_{safe_slug}.md",
                    html_content=assign.intro_html,
                    timemodified=assign.timemodified,
                    duedate=assign.duedate,
                )
            )

    # Fetch page modules
    try:
        pages = client.get_pages([course.id])
    except MoodleAPIError as exc:
        logger.warning("Could not fetch pages for course %s: %s", course.id, exc)
        pages = []

    for page in pages:
        if not isinstance(page, dict):
            continue
        html = str(page.get("content") or "")
        if not html_to_markdown(html):
            continue
        cmid = int(page.get("coursemodule") or page.get("id") or 0)
        pname = str(page.get("name") or f"page_{cmid}").strip()
        sec_name = cmid_to_section.get(cmid, "")
        safe_slug = sanitize_ntfs_name(pname, max_length=70, fallback="page")
        text_items.append(
            RemoteTextItem(
                course_id=course.id,
                module_id=cmid,
                module_type="page",
                module_name=pname,
                section_name=sec_name,
                filename=f"page_{safe_slug}.md",
                html_content=html,
                timemodified=int(page.get("timemodified") or 0),
            )
        )

    return remote_files, text_items, external_urls


def _load_previous_manifest_map(manifest_path: Path) -> dict[str, ManifestFileEntry]:
    if not manifest_path.exists():
        return {}
    try:
        manifest = CourseManifest.model_validate(
            json.loads(manifest_path.read_text(encoding="utf-8"))
        )
    except Exception:
        return {}
    return {entry.id: entry for entry in manifest.files}


def _manifest_entry_from_extraction(
    *,
    state_key: str,
    module_id: int,
    module_type: str,
    section_name: str,
    filename: str,
    raw_rel_path: str,
    size_bytes: int,
    is_new: bool,
    updated: bool,
    extraction: ExtractionResult,
    preview_lines: int,
    diff_summary: str | None = None,
) -> ManifestFileEntry:
    ext = Path(filename).suffix.lower()
    preview = (
        make_preview_lines(extraction.text, max_lines=preview_lines)
        if extraction.text
        else []
    )
    return ManifestFileEntry(
        id=state_key,
        module_id=module_id,
        module_type=module_type,
        section=section_name,
        filename=filename,
        raw_rel_path=raw_rel_path,
        extension=ext,
        size_bytes=size_bytes,
        updated=updated,
        is_new=is_new,
        extractable=extraction.extractable,
        is_scanned_or_empty=extraction.is_scanned_or_empty,
        page_count=extraction.page_count,
        char_count=extraction.char_count,
        skip_reason=extraction.skip_reason,
        preview=preview,
        diff_summary=diff_summary,
    )


def sync_course(
    client: MoodleClient,
    course: MoodleCourse,
    *,
    courses_dir: Path,
    hashes_path: Path,
    state_dir: Path,
    tz: ZoneInfo,
    preview_lines: int = 20,
    force: bool = False,
    dry_run: bool = False,
    metadata_only: bool = False,
    ensure_local_files: bool = True,
) -> CourseSyncResult:
    """Sync a single Moodle course into courses/<safe_name>/raw/ and update manifest.json.

    - `metadata_only=True` (used during `monitor run --bootstrap`): records remote file
      timemodified/filesize/fileurl watermarks in state/moodle_hashes.json with
      `downloaded=False` and performs ZERO binary downloads or disk writes in courses/.
    - `ensure_local_files=False` (used during background `monitor run`): skips files whose
      remote metadata matches the stored watermark even when `downloaded=False`, downloading
      only brand-new or modified files.
    - `ensure_local_files=True` (default, used by `studyhub fetch --course`): downloads any
      file that is missing on disk or marked `downloaded=False` so local bundles are complete.
    """
    now_iso = datetime.now(tz).isoformat()
    safe_course_name = sanitize_ntfs_name(
        course.fullname, max_length=90, fallback=f"course_{course.id}"
    )
    course_dir = courses_dir / safe_course_name
    raw_dir = course_dir / "raw"
    manifest_path = course_dir / "manifest.json"
    snapshots_dir = state_dir / "text_snapshots"

    hashes = load_moodle_hashes(hashes_path)
    prev_manifest_map = {} if metadata_only else _load_previous_manifest_map(manifest_path)

    remote_files, text_items, external_urls = _collect_course_items(client, course)

    events: list[FileSyncEvent] = []
    manifest_entries: list[ManifestFileEntry] = []
    downloaded_count = 0
    new_count = 0
    updated_count = 0
    unchanged_count = 0
    error_count = 0

    # 1. Sync binary / document files (resource, folder, assign introattachments)
    for rf in remote_files:
        raw_fname = _raw_filename_for_remote_file(rf)
        local_path = raw_dir / raw_fname
        raw_rel = f"raw/{raw_fname}"
        prev = hashes.get(rf.state_key)

        remote_meta_same = (
            prev is not None
            and rf.timemodified == prev.timemodified
            and (rf.filesize == 0 or rf.filesize == prev.filesize)
        )

        if metadata_only:
            if not force and remote_meta_same:
                unchanged_count += 1
                change_type = "unchanged"
                if not dry_run and prev is not None and not prev.fileurl:
                    hashes[rf.state_key] = prev.model_copy(
                        update={"fileurl": rf.fileurl, "last_synced_iso": now_iso}
                    )
            else:
                change_type = "new" if prev is None else "updated"
                if change_type == "new":
                    new_count += 1
                else:
                    updated_count += 1
                if not dry_run:
                    hashes[rf.state_key] = MoodleHashEntry(
                        course_id=course.id,
                        module_id=rf.module_id,
                        module_type=rf.module_type,
                        filename=rf.filename,
                        local_rel_path=raw_rel,
                        sha256="",
                        filesize=rf.filesize,
                        timemodified=rf.timemodified,
                        last_synced_iso=now_iso,
                        snapshot_file=None,
                        fileurl=rf.fileurl,
                        downloaded=False,
                    )
            events.append(
                FileSyncEvent(
                    state_key=rf.state_key,
                    course_id=course.id,
                    course_name=course.fullname,
                    module_id=rf.module_id,
                    module_type=rf.module_type,
                    section_name=rf.section_name,
                    filename=rf.filename,
                    local_path=local_path,
                    raw_rel_path=raw_rel,
                    change_type=change_type,
                    size_bytes=rf.filesize,
                    sha256=prev.sha256 if (change_type == "unchanged" and prev) else "",
                )
            )
            continue

        local_present = prev is not None and prev.downloaded and local_path.is_file()
        metadata_unchanged = remote_meta_same and (not ensure_local_files or local_present)

        if not force and metadata_unchanged:
            unchanged_count += 1
            size_bytes = (
                local_path.stat().st_size
                if local_path.is_file()
                else (prev.filesize if prev else rf.filesize)
            )
            events.append(
                FileSyncEvent(
                    state_key=rf.state_key,
                    course_id=course.id,
                    course_name=course.fullname,
                    module_id=rf.module_id,
                    module_type=rf.module_type,
                    section_name=rf.section_name,
                    filename=rf.filename,
                    local_path=local_path,
                    raw_rel_path=raw_rel,
                    change_type="unchanged",
                    size_bytes=size_bytes,
                    sha256=prev.sha256 if prev else "",
                )
            )
            cached_entry = prev_manifest_map.get(rf.state_key)
            if cached_entry is not None and cached_entry.raw_rel_path == raw_rel:
                manifest_entries.append(
                    cached_entry.model_copy(
                        update={"is_new": False, "updated": False, "diff_summary": None}
                    )
                )
            elif local_path.is_file():
                extraction = extract_text(local_path)
                manifest_entries.append(
                    _manifest_entry_from_extraction(
                        state_key=rf.state_key,
                        module_id=rf.module_id,
                        module_type=rf.module_type,
                        section_name=rf.section_name,
                        filename=rf.filename,
                        raw_rel_path=raw_rel,
                        size_bytes=size_bytes,
                        is_new=False,
                        updated=False,
                        extraction=extraction,
                        preview_lines=preview_lines,
                    )
                )
            continue

        if dry_run:
            if prev is None:
                change_type = "new"
                new_count += 1
            elif remote_meta_same and not local_present:
                change_type = "unchanged"
                unchanged_count += 1
            else:
                change_type = "updated"
                updated_count += 1
            events.append(
                FileSyncEvent(
                    state_key=rf.state_key,
                    course_id=course.id,
                    course_name=course.fullname,
                    module_id=rf.module_id,
                    module_type=rf.module_type,
                    section_name=rf.section_name,
                    filename=rf.filename,
                    local_path=local_path,
                    raw_rel_path=raw_rel,
                    change_type=change_type,
                    size_bytes=rf.filesize,
                )
            )
            continue

        try:
            content_bytes = client.download_file(rf.fileurl)
        except MoodleAPIError as exc:
            error_count += 1
            logger.error("Failed downloading %s (%s): %s", rf.filename, rf.state_key, exc)
            events.append(
                FileSyncEvent(
                    state_key=rf.state_key,
                    course_id=course.id,
                    course_name=course.fullname,
                    module_id=rf.module_id,
                    module_type=rf.module_type,
                    section_name=rf.section_name,
                    filename=rf.filename,
                    local_path=local_path,
                    raw_rel_path=raw_rel,
                    change_type="error",
                    error=str(exc),
                )
            )
            continue

        downloaded_count += 1
        new_sha = hashlib.sha256(content_bytes).hexdigest()
        _atomic_write_bytes(local_path, content_bytes)
        size_bytes = len(content_bytes)
        extraction = extract_text(local_path)

        diff_summary: str | None = None
        if prev is None:
            change_type = "new"
            new_count += 1
        elif prev.downloaded and prev.sha256 and new_sha == prev.sha256:
            change_type = "unchanged"
            unchanged_count += 1
        elif (not prev.downloaded) and remote_meta_same:
            # First local materialization of a file baselined via metadata_only=True
            change_type = "unchanged"
            unchanged_count += 1
        else:
            change_type = "updated"
            updated_count += 1
            old_text = _load_text_snapshot(snapshots_dir, prev.snapshot_file)
            if extraction.extractable and extraction.text:
                diff_summary = compute_unified_diff(
                    old_text, extraction.text, filename=rf.filename
                )
            elif prev.sha256:
                diff_summary = (
                    f"Бинарный файл {rf.filename} перезалит "
                    f"(SHA-256: {prev.sha256[:8]} -> {new_sha[:8]})."
                )
            else:
                diff_summary = f"Бинарный файл {rf.filename} обновлён (SHA-256: {new_sha[:8]})."

        snap_file = prev.snapshot_file if prev else None
        if extraction.extractable and extraction.text:
            snap_file = _save_text_snapshot(snapshots_dir, rf.state_key, extraction.text)

        hashes[rf.state_key] = MoodleHashEntry(
            course_id=course.id,
            module_id=rf.module_id,
            module_type=rf.module_type,
            filename=rf.filename,
            local_rel_path=raw_rel,
            sha256=new_sha,
            filesize=rf.filesize or size_bytes,
            timemodified=rf.timemodified,
            last_synced_iso=now_iso,
            snapshot_file=snap_file,
            fileurl=rf.fileurl,
            downloaded=True,
        )

        events.append(
            FileSyncEvent(
                state_key=rf.state_key,
                course_id=course.id,
                course_name=course.fullname,
                module_id=rf.module_id,
                module_type=rf.module_type,
                section_name=rf.section_name,
                filename=rf.filename,
                local_path=local_path,
                raw_rel_path=raw_rel,
                change_type=change_type,
                size_bytes=size_bytes,
                sha256=new_sha,
                diff_summary=diff_summary,
            )
        )
        manifest_entries.append(
            _manifest_entry_from_extraction(
                state_key=rf.state_key,
                module_id=rf.module_id,
                module_type=rf.module_type,
                section_name=rf.section_name,
                filename=rf.filename,
                raw_rel_path=raw_rel,
                size_bytes=size_bytes,
                is_new=(change_type == "new"),
                updated=(change_type == "updated"),
                extraction=extraction,
                preview_lines=preview_lines,
                diff_summary=diff_summary,
            )
        )

    # 2. Sync page modules and assignment intro descriptions as .md files in raw/
    for ti in text_items:
        raw_fname = _raw_filename_for_text_item(ti)
        local_path = raw_dir / raw_fname
        raw_rel = f"raw/{raw_fname}"
        rendered_md = _render_text_item_markdown(ti, tz)
        md_bytes = rendered_md.encode("utf-8")
        new_sha = hashlib.sha256(md_bytes).hexdigest()
        prev = hashes.get(ti.state_key)

        diff_summary = None
        if prev is None:
            change_type = "new"
            new_count += 1
        elif new_sha == prev.sha256:
            change_type = "unchanged"
            unchanged_count += 1
        else:
            change_type = "updated"
            updated_count += 1
            old_text = _load_text_snapshot(snapshots_dir, prev.snapshot_file)
            diff_summary = compute_unified_diff(old_text, rendered_md, filename=ti.filename)

        if metadata_only:
            if not dry_run and (change_type != "unchanged" or prev is None):
                hashes[ti.state_key] = MoodleHashEntry(
                    course_id=course.id,
                    module_id=ti.module_id,
                    module_type=ti.module_type,
                    filename=ti.filename,
                    local_rel_path=raw_rel,
                    sha256=new_sha,
                    filesize=len(md_bytes),
                    timemodified=ti.timemodified,
                    last_synced_iso=now_iso,
                    snapshot_file=None,
                    fileurl=None,
                    downloaded=False,
                )
            events.append(
                FileSyncEvent(
                    state_key=ti.state_key,
                    course_id=course.id,
                    course_name=course.fullname,
                    module_id=ti.module_id,
                    module_type=ti.module_type,
                    section_name=ti.section_name,
                    filename=ti.filename,
                    local_path=local_path,
                    raw_rel_path=raw_rel,
                    change_type=change_type,
                    size_bytes=len(md_bytes),
                    sha256=new_sha,
                    diff_summary=diff_summary,
                )
            )
            continue

        local_missing = (not local_path.is_file()) or (prev is not None and not prev.downloaded)
        need_write = (change_type != "unchanged") or force or (ensure_local_files and local_missing)
        if not dry_run and need_write:
            atomic_write_text(local_path, rendered_md)
            snap_file = _save_text_snapshot(snapshots_dir, ti.state_key, rendered_md)
            hashes[ti.state_key] = MoodleHashEntry(
                course_id=course.id,
                module_id=ti.module_id,
                module_type=ti.module_type,
                filename=ti.filename,
                local_rel_path=raw_rel,
                sha256=new_sha,
                filesize=len(md_bytes),
                timemodified=ti.timemodified,
                last_synced_iso=now_iso,
                snapshot_file=snap_file,
                fileurl=None,
                downloaded=True,
            )

        extraction = ExtractionResult(
            extractable=True,
            text=rendered_md,
            char_count=len(rendered_md),
        )
        events.append(
            FileSyncEvent(
                state_key=ti.state_key,
                course_id=course.id,
                course_name=course.fullname,
                module_id=ti.module_id,
                module_type=ti.module_type,
                section_name=ti.section_name,
                filename=ti.filename,
                local_path=local_path,
                raw_rel_path=raw_rel,
                change_type=change_type,
                size_bytes=len(md_bytes),
                sha256=new_sha,
                diff_summary=diff_summary,
            )
        )
        if ensure_local_files or local_path.is_file():
            manifest_entries.append(
                _manifest_entry_from_extraction(
                    state_key=ti.state_key,
                    module_id=ti.module_id,
                    module_type=ti.module_type,
                    section_name=ti.section_name,
                    filename=ti.filename,
                    raw_rel_path=raw_rel,
                    size_bytes=len(md_bytes),
                    is_new=(change_type == "new"),
                    updated=(change_type == "updated"),
                    extraction=extraction,
                    preview_lines=preview_lines,
                    diff_summary=diff_summary,
                )
            )

    written_manifest: Path | None = None
    if not dry_run:
        save_moodle_hashes(hashes_path, hashes)
        should_write_manifest = (
            not metadata_only
            and (ensure_local_files or manifest_path.is_file() or downloaded_count > 0)
        )
        if should_write_manifest:
            extractable_cnt = sum(1 for e in manifest_entries if e.extractable)
            manifest = CourseManifest(
                generated_at_iso=now_iso,
                course_id=course.id,
                course_name=course.fullname,
                course_dir_name=safe_course_name,
                total_files=len(manifest_entries),
                extractable_files=extractable_cnt,
                scanned_or_non_extractable_files=len(manifest_entries) - extractable_cnt,
                files=manifest_entries,
                external_urls=external_urls,
            )
            written_manifest = write_manifest(manifest, manifest_path)

    return CourseSyncResult(
        course=course,
        course_dir=course_dir,
        manifest_path=written_manifest,
        files=events,
        external_urls=external_urls,
        downloaded_count=downloaded_count,
        new_count=new_count,
        updated_count=updated_count,
        unchanged_count=unchanged_count,
        error_count=error_count,
    )


def resolve_local_course_dir(
    query: str,
    *,
    courses_dir: Path,
    course_aliases: dict[str, str | int] | None = None,
) -> Path:
    """Resolve a synced local course directory inside courses/ offline (0 HTTP calls)."""
    if not courses_dir.is_dir():
        raise FileNotFoundError(
            f"Courses directory {courses_dir} does not exist. "
            "Run `studyhub fetch --course ...` first."
        )

    aliases = course_aliases or {}
    resolved_query: str | int = query.strip()
    for a_key, a_val in aliases.items():
        if a_key.strip().lower() == query.strip().lower():
            resolved_query = a_val
            break

    candidates: list[tuple[Path, dict[str, Any]]] = []
    for child in sorted(courses_dir.iterdir()):
        if not child.is_dir():
            continue
        meta: dict[str, Any] = {}
        mpath = child / "manifest.json"
        if mpath.is_file():
            with contextlib.suppress(Exception):
                meta = json.loads(mpath.read_text(encoding="utf-8"))
        candidates.append((child, meta))

    if isinstance(resolved_query, int) or (
        isinstance(resolved_query, str) and resolved_query.isdigit()
    ):
        target_id = int(resolved_query)
        for path, meta in candidates:
            if meta.get("course_id") == target_id:
                return path

    q_str = str(resolved_query).strip()
    q_low = q_str.lower()
    sanitized_q = sanitize_ntfs_name(q_str, max_length=90).lower()

    for path, meta in candidates:
        cname = str(meta.get("course_name") or "").lower()
        if path.name.lower() in (q_low, sanitized_q) or (cname and cname == q_low):
            return path

    partial = [
        path
        for path, meta in candidates
        if q_low in path.name.lower()
        or q_low in str(meta.get("course_name") or "").lower()
    ]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(p.name for p in partial)
        raise ValueError(f"Ambiguous local course query {query!r}; matches: {names}")

    raise FileNotFoundError(
        f"Local course directory for {query!r} not found in {courses_dir}. "
        "Run `studyhub fetch --course ...` first."
    )
