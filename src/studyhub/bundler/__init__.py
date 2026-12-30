"""Text extractors, manifest generator, and NotebookLM Markdown bundle packer."""

from studyhub.bundler.extractors import (
    SCANNED_PDF_MIN_CHARS_PER_PAGE,
    ExtractionResult,
    extract_text,
    html_to_markdown,
    make_preview_lines,
)
from studyhub.bundler.manifest import CourseManifest, ManifestFileEntry, write_manifest
from studyhub.bundler.packer import (
    BundleItemPlan,
    BundlePlan,
    PackedBundleReport,
    load_bundle_plan,
    pack_bundles,
)

__all__ = [
    "BundleItemPlan",
    "BundlePlan",
    "CourseManifest",
    "ExtractionResult",
    "ManifestFileEntry",
    "PackedBundleReport",
    "SCANNED_PDF_MIN_CHARS_PER_PAGE",
    "extract_text",
    "html_to_markdown",
    "load_bundle_plan",
    "make_preview_lines",
    "pack_bundles",
    "write_manifest",
]
