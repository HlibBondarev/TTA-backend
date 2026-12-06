"""Crop-label schema, ``--list-unlabelled`` and ``--init-labels`` helpers (#209)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.cap_ocr_support import write_debug_dir
from video_analyzer.eval.cap_ocr_labels import (
    UNREADABLE,
    CropLabel,
    CropLabelError,
    event_index_of,
    init_labels,
    list_sheet_names,
    list_unlabelled,
    load_crop_labels,
    parse_crop_labels,
)

SHEET = "event_001_crops.jpg"


def _labels_json(sheets: dict[str, Any], version: Any = 1) -> str:
    return json.dumps({"schemaVersion": version, "sheets": sheets})


def test_parse_crop_labels_accepts_number_unreadable_and_null() -> None:
    text = _labels_json(
        {
            "event_001_crops.jpg": {"visibleCap": 6, "capColor": "White"},
            "event_040_crops.jpg": {"visibleCap": UNREADABLE, "capColor": "white"},
            "event_041_crops.jpg": {"visibleCap": None, "capColor": None},
            "event_042_crops.jpg": {"visibleCap": 12},
        }
    )

    labels = parse_crop_labels(text)

    assert labels["event_001_crops.jpg"] == CropLabel(6, "white")
    assert labels["event_040_crops.jpg"].is_unreadable
    assert not labels["event_041_crops.jpg"].is_labelled
    assert labels["event_042_crops.jpg"].cap_color is None


@pytest.mark.parametrize(
    "visible_cap",
    [True, False, 0, -3, 6.0, "6", "Unreadable", "blurry", [], {}],
)
def test_parse_crop_labels_rejects_invalid_visible_cap(visible_cap: Any) -> None:
    text = _labels_json({SHEET: {"visibleCap": visible_cap}})

    with pytest.raises(CropLabelError, match="visibleCap"):
        parse_crop_labels(text)


@pytest.mark.parametrize("cap_color", ["", "  ", 5, True, ["white"]])
def test_parse_crop_labels_rejects_invalid_cap_color(cap_color: Any) -> None:
    text = _labels_json({SHEET: {"visibleCap": 3, "capColor": cap_color}})

    with pytest.raises(CropLabelError, match="capColor"):
        parse_crop_labels(text)


@pytest.mark.parametrize(
    "name",
    [
        "event_1_crops.jpg",
        "event_001_keyframe.jpg",
        "crops.jpg",
        "event_001_crops.png",
        "x/event_001_crops.jpg",
    ],
)
def test_parse_crop_labels_rejects_malformed_sheet_names(name: str) -> None:
    text = _labels_json({name: {"visibleCap": 1}})

    with pytest.raises(CropLabelError, match="event_NNN_crops.jpg"):
        parse_crop_labels(text)


@pytest.mark.parametrize("version", [None, 0, 2, True, "1"])
def test_parse_crop_labels_rejects_unsupported_schema_version(version: Any) -> None:
    text = _labels_json({}, version)

    with pytest.raises(CropLabelError, match="schemaVersion"):
        parse_crop_labels(text)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        json.dumps({"schemaVersion": 1}),
        json.dumps({"schemaVersion": 1, "sheets": []}),
    ],
)
def test_parse_crop_labels_rejects_malformed_documents(text: str) -> None:
    with pytest.raises(CropLabelError):
        parse_crop_labels(text)


def test_parse_crop_labels_rejects_unknown_entry_key_and_non_object_entry() -> None:
    unknown_key = _labels_json({SHEET: {"visible_cap": 3}})
    not_an_object = _labels_json({SHEET: 3})

    with pytest.raises(CropLabelError, match="unknown label key"):
        parse_crop_labels(unknown_key)
    with pytest.raises(CropLabelError, match="JSON object"):
        parse_crop_labels(not_an_object)


def test_load_crop_labels_reports_missing_file(tmp_path: Path) -> None:
    with pytest.raises(CropLabelError, match="cannot read"):
        load_crop_labels(tmp_path / "missing.json")


def test_event_index_of_parses_the_sheet_name() -> None:
    assert event_index_of("event_012_crops.jpg") == 12
    assert event_index_of("event_1234_crops.jpg") == 1234
    with pytest.raises(CropLabelError):
        event_index_of("event_12_crops.jpg")


def test_list_sheet_names_returns_only_crop_sheets_in_event_order(tmp_path: Path) -> None:
    write_debug_dir(tmp_path, {10: None, 2: None, 1: None})
    (tmp_path / "event_001_keyframe.jpg").write_bytes(b"x")
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")

    assert list_sheet_names(tmp_path) == [
        "event_001_crops.jpg",
        "event_002_crops.jpg",
        "event_010_crops.jpg",
    ]


def test_list_unlabelled_without_a_label_file_lists_every_sheet(tmp_path: Path) -> None:
    write_debug_dir(tmp_path, {1: None, 2: None})

    assert list_unlabelled(tmp_path, None) == ["event_001_crops.jpg", "event_002_crops.jpg"]


def test_list_unlabelled_skips_labelled_sheets_but_keeps_null_placeholders(tmp_path: Path) -> None:
    write_debug_dir(tmp_path, {1: None, 2: None, 3: None, 4: None})
    labels = {
        "event_001_crops.jpg": CropLabel(6),
        "event_002_crops.jpg": CropLabel(None),
        "event_003_crops.jpg": CropLabel(UNREADABLE),
    }

    assert list_unlabelled(tmp_path, labels) == ["event_002_crops.jpg", "event_004_crops.jpg"]


def test_init_labels_creates_a_placeholder_for_every_sheet(tmp_path: Path) -> None:
    debug_dir = write_debug_dir(tmp_path / "debug", {2: None, 1: None})
    path = tmp_path / "labels" / "crop_labels.json"

    result = init_labels(debug_dir, path)

    assert result.added == ("event_001_crops.jpg", "event_002_crops.jpg")
    assert result.kept == 0
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schemaVersion"] == 1
    assert payload["sheets"]["event_001_crops.jpg"] == {"visibleCap": None, "capColor": None}
    assert list(load_crop_labels(path)) == ["event_001_crops.jpg", "event_002_crops.jpg"]


def test_init_labels_merges_without_overwriting_existing_labels(tmp_path: Path) -> None:
    debug_dir = write_debug_dir(tmp_path / "debug", {1: None, 2: None, 3: None})
    path = tmp_path / "crop_labels.json"
    path.write_text(
        _labels_json(
            {
                "event_001_crops.jpg": {"visibleCap": 6, "capColor": "white"},
                "event_099_crops.jpg": {"visibleCap": UNREADABLE, "capColor": None},
            }
        ),
        encoding="utf-8",
    )

    result = init_labels(debug_dir, path)

    labels = load_crop_labels(path)
    assert result.added == ("event_002_crops.jpg", "event_003_crops.jpg")
    assert result.kept == 2
    assert labels["event_001_crops.jpg"] == CropLabel(6, "white")
    assert labels["event_099_crops.jpg"].is_unreadable
    assert not labels["event_002_crops.jpg"].is_labelled


def test_init_labels_leaves_a_malformed_file_untouched(tmp_path: Path) -> None:
    debug_dir = write_debug_dir(tmp_path / "debug", {1: None})
    path = tmp_path / "crop_labels.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(CropLabelError):
        init_labels(debug_dir, path)

    assert path.read_text(encoding="utf-8") == "{not json"


def test_init_labels_keeps_existing_labels_when_the_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    debug_dir = write_debug_dir(tmp_path / "debug", {1: None, 2: None})
    path = tmp_path / "crop_labels.json"
    path.write_text(_labels_json({SHEET: {"visibleCap": 6, "capColor": "white"}}), encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    real_write_text = Path.write_text

    def failing_write_text(self: Path, *args: Any, **kwargs: Any) -> int:
        if self.name.endswith(".tmp"):
            real_write_text(self, "partial", encoding="utf-8")
            raise OSError("disk full")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", failing_write_text)

    with pytest.raises(OSError, match="disk full"):
        init_labels(debug_dir, path)

    assert path.read_text(encoding="utf-8") == before
    assert list(tmp_path.glob("*.tmp")) == []
