"""Moodle REST client, file sync, SHA-256 silent-replacement detector, and text diffing."""

from studyhub.moodle.client import MoodleAPIError, MoodleClient
from studyhub.moodle.models import (
    CourseSyncResult,
    ExternalUrlItem,
    FileSyncEvent,
    MoodleAssignment,
    MoodleCourse,
    MoodleDeadlineEvent,
    MoodleHashEntry,
    MoodleIncomingItem,
    MoodleSiteInfo,
    RemoteCourseFile,
    RemoteTextItem,
)
from studyhub.moodle.sync import (
    compute_unified_diff,
    load_moodle_hashes,
    resolve_local_course_dir,
    save_moodle_hashes,
    sync_course,
)

__all__ = [
    "CourseSyncResult",
    "ExternalUrlItem",
    "FileSyncEvent",
    "MoodleAPIError",
    "MoodleAssignment",
    "MoodleClient",
    "MoodleCourse",
    "MoodleDeadlineEvent",
    "MoodleHashEntry",
    "MoodleIncomingItem",
    "MoodleSiteInfo",
    "RemoteCourseFile",
    "RemoteTextItem",
    "compute_unified_diff",
    "load_moodle_hashes",
    "resolve_local_course_dir",
    "save_moodle_hashes",
    "sync_course",
]
