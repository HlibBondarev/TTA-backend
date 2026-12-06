"""Crop-sheet labels for the offline cap-OCR benchmark (#209).

Pass 2 saves the contact sheet it sends to the cap OCR as ``event_NNN_crops.jpg``. Scoring the
OCR against the event's ground-truth cap would punish it whenever Pass 2 cropped the wrong
player, so the benchmark scores against the cap number actually *visible* on each sheet. That
label is typed in by hand into a local, gitignored JSON file::

    {
      "schemaVersion": 1,
      "sheets": {
        "event_001_crops.jpg": {"visibleCap": 6, "capColor": "white"},
        "event_040_crops.jpg": {"visibleCap": "unreadable", "capColor": "white"},
        "event_041_crops.jpg": {"visibleCap": null, "capColor": null}
      }
    }

``visibleCap`` is a positive integer, the literal ``"unreadable"``, or ``null`` (an unlabelled
placeholder). ``capColor`` is an optional color name. Everything here is offline: no API calls.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
UNREADABLE = "unreadable"
SHEET_NAME_PATTERN = re.compile(r"event_(\d{3,})_crops\.jpg")

_KEY_SCHEMA_VERSION = "schemaVersion"
_KEY_SHEETS = "sheets"
_KEY_VISIBLE_CAP = "visibleCap"
_KEY_CAP_COLOR = "capColor"
_ENTRY_KEYS = frozenset({_KEY_VISIBLE_CAP, _KEY_CAP_COLOR})

VisibleCap = int | str | None
"""A positive cap number, :data:`UNREADABLE`, or ``None`` for an unlabelled placeholder."""


class CropLabelError(ValueError):
    """Raised when a crop-label file is malformed."""


@dataclass(frozen=True, slots=True)
class CropLabel:
    """The hand-entered label of one crop sheet."""

    visible_cap: VisibleCap = None
    cap_color: str | None = None

    @property
    def is_labelled(self) -> bool:
        """True once ``visibleCap`` is a number or ``unreadable`` (not a ``null`` placeholder)."""
        return self.visible_cap is not None

    @property
    def is_unreadable(self) -> bool:
        """True when the labeller marked the sheet as unreadable."""
        return self.visible_cap == UNREADABLE

    def to_dict(self) -> dict[str, Any]:
        """JSON form of the label (the entry stored under its sheet name)."""
        return {_KEY_VISIBLE_CAP: self.visible_cap, _KEY_CAP_COLOR: self.cap_color}


@dataclass(frozen=True, slots=True)
class InitLabelsResult:
    """Outcome of :func:`init_labels`."""

    path: Path
    added: tuple[str, ...]
    kept: int
    """Number of sheets that already had an entry and were left untouched."""


def event_index_of(sheet_name: str) -> int:
    """Return the 1-based event index of an ``event_NNN_crops.jpg`` sheet name.

    Raises:
        CropLabelError: When ``sheet_name`` does not follow the pattern.
    """
    match = SHEET_NAME_PATTERN.fullmatch(sheet_name)
    if match is None:
        raise CropLabelError(f"'{sheet_name}' is not an event_NNN_crops.jpg sheet name.")
    return int(match.group(1))


def sheet_name_for_event(event_index: int) -> str:
    """Return the sheet file name of a 1-based event index."""
    return f"event_{event_index:03d}_crops.jpg"


def list_sheet_names(debug_dir: Path) -> list[str]:
    """Every ``event_NNN_crops.jpg`` in ``debug_dir``, ordered by event index."""
    names = (
        path.name
        for path in debug_dir.iterdir()
        if path.is_file() and SHEET_NAME_PATTERN.fullmatch(path.name)
    )
    return sorted(names, key=event_index_of)


def parse_crop_labels(text: str) -> dict[str, CropLabel]:
    """Parse and validate the contents of a crop-label file.

    Raises:
        CropLabelError: On invalid JSON, a wrong schema version, a malformed sheet name or an
            invalid ``visibleCap`` / ``capColor``.
    """
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CropLabelError(f"crop labels are not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise CropLabelError("crop labels must be a JSON object.")
    _check_schema_version(payload.get(_KEY_SCHEMA_VERSION))
    sheets = payload.get(_KEY_SHEETS)
    if not isinstance(sheets, dict):
        raise CropLabelError(f"crop labels need a '{_KEY_SHEETS}' object.")
    return {name: _parse_entry(name, entry) for name, entry in sheets.items()}


def load_crop_labels(path: Path) -> dict[str, CropLabel]:
    """Read and validate a crop-label file.

    Raises:
        CropLabelError: When the file cannot be read or is malformed.
    """
    try:
        # The path is the operator's own --crop-labels argument of a local CLI.
        text = path.read_text(encoding="utf-8")  # NOSONAR
    except (OSError, UnicodeDecodeError) as exc:
        raise CropLabelError(f"cannot read crop labels {path}: {exc}") from exc
    return parse_crop_labels(text)


def list_unlabelled(debug_dir: Path, labels: dict[str, CropLabel] | None) -> list[str]:
    """Sheets of ``debug_dir`` missing from ``labels`` or still carrying ``visibleCap: null``.

    ``labels=None`` (no label file yet) reports every sheet.
    """
    known = labels or {}
    return [
        name
        for name in list_sheet_names(debug_dir)
        if name not in known or not known[name].is_labelled
    ]


def init_labels(debug_dir: Path, path: Path) -> InitLabelsResult:
    """Create ``path`` (or merge into it) with a null placeholder for every sheet.

    Existing entries are never overwritten, so a half-filled file can be re-initialised after
    more sheets appear.

    Raises:
        CropLabelError: When an existing ``path`` is malformed (it is left untouched).
    """
    existing = load_crop_labels(path) if path.is_file() else {}
    added = [name for name in list_sheet_names(debug_dir) if name not in existing]
    merged = {**existing, **{name: CropLabel() for name in added}}
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_atomically(path, _serialize(merged))
    return InitLabelsResult(path=path, added=tuple(added), kept=len(existing))


def _write_atomically(path: Path, text: str) -> None:
    """Write ``text`` to a sibling file and replace ``path`` only once it is complete.

    A failed write leaves the existing hand-entered labels untouched.
    """
    temporary = path.with_name(f"{path.name}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")  # NOSONAR
        os.replace(temporary, path)  # NOSONAR
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


def _serialize(labels: dict[str, CropLabel]) -> str:
    ordered = sorted(labels, key=_sort_key)
    payload = {
        _KEY_SCHEMA_VERSION: SCHEMA_VERSION,
        _KEY_SHEETS: {name: labels[name].to_dict() for name in ordered},
    }
    return json.dumps(payload, indent=2) + "\n"


def _sort_key(sheet_name: str) -> tuple[int, str]:
    match = SHEET_NAME_PATTERN.fullmatch(sheet_name)
    return (int(match.group(1)) if match else 0, sheet_name)


def _check_schema_version(version: Any) -> None:
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise CropLabelError(
            f"unsupported crop labels '{_KEY_SCHEMA_VERSION}': {version!r} "
            f"(expected {SCHEMA_VERSION})."
        )


def _parse_entry(name: str, entry: Any) -> CropLabel:
    if SHEET_NAME_PATTERN.fullmatch(name) is None:
        raise CropLabelError(f"'{name}' is not an event_NNN_crops.jpg sheet name.")
    if not isinstance(entry, dict):
        raise CropLabelError(f"{name}: the label must be a JSON object.")
    unknown = sorted(set(entry) - _ENTRY_KEYS)
    if unknown:
        raise CropLabelError(f"{name}: unknown label key(s) {unknown}.")
    return CropLabel(
        visible_cap=_parse_visible_cap(name, entry.get(_KEY_VISIBLE_CAP)),
        cap_color=_parse_cap_color(name, entry.get(_KEY_CAP_COLOR)),
    )


def _parse_visible_cap(name: str, value: Any) -> VisibleCap:
    if value is None or value == UNREADABLE:
        return value
    if isinstance(value, bool) or not isinstance(value, int):
        raise CropLabelError(
            f"{name}: '{_KEY_VISIBLE_CAP}' must be a positive integer, "
            f"'{UNREADABLE}' or null, got {value!r}."
        )
    if value < 1:
        raise CropLabelError(f"{name}: '{_KEY_VISIBLE_CAP}' must be >= 1, got {value}.")
    return value


def _parse_cap_color(name: str, value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise CropLabelError(f"{name}: '{_KEY_CAP_COLOR}' must be a non-empty string or null.")
    return value.strip().lower()
