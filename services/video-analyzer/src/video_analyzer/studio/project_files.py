"""Names of the files and folders that the service creates inside a project folder."""

from __future__ import annotations

import re
from pathlib import PurePath
from uuid import UUID, uuid4

PROJECT_FILENAME = "studio_project.json"
DRAFT_FILENAME = "studio_draft.json"
BATCH_STATE_FILENAME = "batch_state.json"
_REVIEW_VIDEO_STEM = "match_review_1080p"
REVIEW_VIDEO_FILENAME = f"{_REVIEW_VIDEO_STEM}.mp4"
STITCH_TMP_DIRNAME = "_stitch_tmp"
ANALYSIS_TMP_DIRNAME = "_analysis_tmp"
ANALYSIS_CROPS_DIRNAME = "analysis_crops"
PASS1_CACHE_DIRNAME = "_pass1_cache"
_EVIDENCE_STEM = "analysis_evidence"

_OWN_NAMES = frozenset(
    {
        PROJECT_FILENAME,
        DRAFT_FILENAME,
        BATCH_STATE_FILENAME,
        REVIEW_VIDEO_FILENAME,
        STITCH_TMP_DIRNAME,
        ANALYSIS_TMP_DIRNAME,
        ANALYSIS_CROPS_DIRNAME,
        PASS1_CACHE_DIRNAME,
    }
)
_UNIQUE_PART = "[0-9a-f]{32}"
_UUID_PART = "[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_TEMP_PROJECT_FILE_PATTERN = re.compile(
    rf"\.(?:{'|'.join(map(re.escape, (PROJECT_FILENAME, DRAFT_FILENAME, BATCH_STATE_FILENAME)))})"
    rf"\.{_UNIQUE_PART}\.tmp"
)
_EVIDENCE_PATTERN = re.compile(rf"{_EVIDENCE_STEM}\.{_UUID_PART}\.r[1-9][0-9]*\.json")
_TEMP_EVIDENCE_PATTERN = re.compile(rf"\.{_EVIDENCE_STEM}\.json\.{_UNIQUE_PART}\.tmp")
_FINGERPRINT_CHARS = 32
_FINGERPRINT_PART = f"[0-9a-f]{{{_FINGERPRINT_CHARS}}}"
_CACHED_CHUNK_PATTERN = re.compile(rf"{_FINGERPRINT_PART}\.[0-9]{{4,}}\.json")
_TEMP_CACHED_CHUNK_PATTERN = re.compile(rf"\.{_FINGERPRINT_PART}\.json\.{_UNIQUE_PART}\.tmp")
_CROP_SHEET_PATTERN = re.compile(rf"{_UUID_PART}(?:_retry)?\.jpg")
# The name of a new review video until it has replaced the old one.
_UNIQUE_REVIEW_PATTERN = re.compile(rf"{_REVIEW_VIDEO_STEM}\.{_UNIQUE_PART}\.mp4")


def unique_review_name() -> str:
    """Return a name for a new review video that no other video has."""
    return f"{_REVIEW_VIDEO_STEM}.{uuid4().hex}.mp4"


def is_unique_review_name(name: str) -> bool:
    """Return whether ``name`` comes from :func:`unique_review_name`."""
    return _UNIQUE_REVIEW_PATTERN.fullmatch(name) is not None


def temp_name(name: str) -> str:
    """Return a unique name for the temp file that will replace the file ``name``.

    It leaves out the middle of a long name, because Windows limits the length of a whole path.
    """
    stem, suffix = name.partition(".")[0], PurePath(name).suffix
    return f".{stem}{suffix}.{uuid4().hex}.tmp"


def crop_sheet_name(event_id: UUID, *, is_retry: bool = False) -> str:
    """Return the name of the crop sheet of an event, or of the sheet of its second attempt."""
    return f"{UUID(str(event_id))}{'_retry' if is_retry else ''}.jpg"


def evidence_name(draft_id: UUID, revision: int) -> str:
    """Return the name of the evidence behind one revision of a draft."""
    return f"{_EVIDENCE_STEM}.{UUID(str(draft_id))}.r{revision:d}.json"


def cached_chunk_name(fingerprint: str, chunk_index: int) -> str:
    """Return the name of the stored Pass 1 answer for a chunk.

    Args:
        fingerprint: Hex digest of everything that all answers of one analysis depend on.
        chunk_index: Number of the chunk.
    """
    return f"{fingerprint[:_FINGERPRINT_CHARS]}.{chunk_index:04d}.json"


def is_own_name(name: str) -> bool:
    """Return whether the service creates files or folders of this name in a project folder."""
    return (
        name in _OWN_NAMES
        or _TEMP_PROJECT_FILE_PATTERN.fullmatch(name) is not None
        or is_unique_review_name(name)
    )


def is_crop_sheet_name(name: str) -> bool:
    """Return whether ``name`` comes from :func:`crop_sheet_name`."""
    return _CROP_SHEET_PATTERN.fullmatch(name) is not None


def is_own_crops_name(name: str) -> bool:
    """Return whether the service creates files of this name in the crops folder."""
    return (
        is_crop_sheet_name(name)
        or _EVIDENCE_PATTERN.fullmatch(name) is not None
        or _TEMP_EVIDENCE_PATTERN.fullmatch(name) is not None
    )


def is_own_cache_name(name: str) -> bool:
    """Return whether the service creates files of this name in the Pass 1 cache folder."""
    return (
        _CACHED_CHUNK_PATTERN.fullmatch(name) is not None
        or _TEMP_CACHED_CHUNK_PATTERN.fullmatch(name) is not None
    )
