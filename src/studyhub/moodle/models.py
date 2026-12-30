"""Pydantic models for Moodle courses, files, assignments, text modules, and SHA-256 state."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from studyhub.bundler.manifest import ManifestExternalUrl

ExternalUrlItem = ManifestExternalUrl


class MoodleSiteInfo(BaseModel):
    userid: int
    username: str = ""
    fullname: str = ""
    sitename: str = ""
    release: str = ""
    functions: list[str] = Field(default_factory=list)


class MoodleCourse(BaseModel):
    id: int
    fullname: str
    shortname: str = ""
    enddate: int = 0
    hidden: bool = False
    completed: bool | None = None


class RemoteCourseFile(BaseModel):
    """Downloadable file discovered in resource, folder, or assign.introattachments."""

    course_id: int
    module_id: int
    module_type: Literal["resource", "folder", "assign"]
    module_name: str
    section_name: str = ""
    filename: str
    filepath: str = "/"
    fileurl: str
    filesize: int = 0
    timemodified: int = 0
    mimetype: str = ""

    @property
    def state_key(self) -> str:
        clean_dir = self.filepath.strip("/")
        if clean_dir:
            return f"{self.course_id}:{self.module_id}:{clean_dir}/{self.filename}"
        return f"{self.course_id}:{self.module_id}:{self.filename}"


class RemoteTextItem(BaseModel):
    """HTML text content from a Moodle page module or assignment description."""

    course_id: int
    module_id: int
    module_type: Literal["page", "assign_intro"]
    module_name: str
    section_name: str = ""
    filename: str
    html_content: str
    timemodified: int = 0
    duedate: int = 0

    @property
    def state_key(self) -> str:
        return f"{self.course_id}:{self.module_id}:{self.filename}"


class MoodleAssignment(BaseModel):
    """Assignment metadata (deadlines, intro HTML, attachments)."""

    id: int
    cmid: int
    course_id: int
    course_name: str = ""
    name: str
    intro_html: str = ""
    duedate: int = 0
    cutoffdate: int = 0
    timemodified: int = 0
    introattachments: list[RemoteCourseFile] = Field(default_factory=list)


class MoodleHashEntry(BaseModel):
    """Persisted SHA-256 and metadata watermark for a single Moodle item."""

    course_id: int
    module_id: int
    module_type: str
    filename: str
    local_rel_path: str
    sha256: str = ""
    filesize: int = 0
    timemodified: int = 0
    last_synced_iso: str
    snapshot_file: str | None = None
    fileurl: str | None = None
    downloaded: bool = True


class FileSyncEvent(BaseModel):
    """Per-file outcome during a course sync run."""

    state_key: str
    course_id: int
    course_name: str
    module_id: int
    module_type: str
    section_name: str
    filename: str
    local_path: Path
    raw_rel_path: str
    change_type: Literal["new", "updated", "unchanged", "error"]
    size_bytes: int = 0
    sha256: str = ""
    diff_summary: str | None = None
    error: str | None = None


class CourseSyncResult(BaseModel):
    """Aggregate result of syncing a Moodle course into courses/<safe>/raw/."""

    course: MoodleCourse
    course_dir: Path
    manifest_path: Path | None = None
    files: list[FileSyncEvent] = Field(default_factory=list)
    external_urls: list[ExternalUrlItem] = Field(default_factory=list)
    downloaded_count: int = 0
    new_count: int = 0
    updated_count: int = 0
    unchanged_count: int = 0
    error_count: int = 0


class MoodleIncomingItem(BaseModel):
    """Normalized, HTML-cleaned message/forum post/notification for 2-layer triage."""

    id: str
    source_kind: Literal["forum", "dm", "notification"]
    course_id: int | None = None
    course_name: str = ""
    author: str = ""
    subject: str = ""
    text: str
    timestamp: int = 0
    url: str | None = None
    canonical_ref: str | None = None
    event_type: str = ""
    discussion_id: int | None = None


class MoodleDeadlineEvent(BaseModel):
    """Upcoming or overdue Moodle deadline from calendar action events."""

    id: int
    name: str
    course_id: int | None = None
    course_name: str = ""
    due_timestamp: int
    modulename: str = ""
    instance: int | None = None
    cmid: int | None = None
    overdue: bool = False
    url: str | None = None
