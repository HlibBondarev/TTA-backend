"""Shared fixtures for the cap-OCR benchmark tests (#209): synthetic sheets and a fake Gemini."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np

from video_analyzer.eval.cap_ocr_labels import CropLabel, sheet_name_for_event
from video_analyzer.pass2.crop_selector import CropCandidate, CropSelector

SEED = 1234
TILE = 256


def sharp_crop(width: int, height: int, seed: int = SEED) -> np.ndarray:
    """A high-frequency crop (large Laplacian variance) with no pixel near the padding color."""
    rng = np.random.default_rng(seed)
    return rng.integers(60, 255, size=(height, width, 3), dtype=np.uint8)


def blurry_crop(width: int, height: int) -> np.ndarray:
    """A smooth horizontal gradient (almost zero Laplacian variance)."""
    ramp = np.linspace(80, 200, width, dtype=np.uint8)
    return np.repeat(np.tile(ramp, (height, 1))[:, :, None], 3, axis=2)


def build_sheet(crops: list[np.ndarray]) -> np.ndarray:
    """Compose a contact sheet exactly like the live selector does."""
    candidates = [
        CropCandidate(frame_index=index, video_time_sec=0.0, crop_bgr=crop, sharpness_score=0.0)
        for index, crop in enumerate(crops)
    ]
    return CropSelector(tile_size=TILE).build_contact_sheet(candidates)


def jpeg_roundtrip(sheet: np.ndarray) -> tuple[bytes, np.ndarray]:
    """Encode like the debug artifact writer and decode again."""
    ok, encoded = cv2.imencode(".jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, 95])
    assert ok
    data = encoded.tobytes()
    return data, cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)


def default_sheet_bytes(seed: int = SEED) -> bytes:
    """A sheet with three sharp tiles of different aspect ratios."""
    crops = [
        sharp_crop(100, 80, seed),
        sharp_crop(100, 80, seed + 1),
        sharp_crop(100, 80, seed + 2),
    ]
    return jpeg_roundtrip(build_sheet(crops))[0]


def pass2_record(
    event_index: int,
    *,
    cap: int | None = None,
    confidence: float = 0.9,
    color: str | None = "white",
    expected: str | None = "white",
    opponent: str | None = "blue",
    with_ocr: bool = True,
) -> dict[str, Any]:
    """A minimal ``event_NNN_pass2.json`` payload."""
    ocr = {
        "resolvedCapNumber": cap,
        "confidence": confidence,
        "observedCapColor": color,
        "expectedCapColor": expected,
        "opponentCapColor": opponent,
    }
    return {"eventIndex": event_index, "ocr": ocr if with_ocr else None}


def write_debug_dir(
    debug_dir: Path,
    events: dict[int, dict[str, Any] | None],
    sheet_bytes: bytes | None = None,
) -> Path:
    """Write ``event_NNN_crops.jpg`` for every event plus its pass2 record when not ``None``."""
    debug_dir.mkdir(parents=True, exist_ok=True)
    data = sheet_bytes if sheet_bytes is not None else default_sheet_bytes()
    for index, record in events.items():
        (debug_dir / sheet_name_for_event(index)).write_bytes(data)
        if record is not None:
            (debug_dir / f"event_{index:03d}_pass2.json").write_text(
                json.dumps(record), encoding="utf-8"
            )
    return debug_dir


def write_labels(path: Path, labels: dict[int, CropLabel]) -> Path:
    """Write a crop-label file for the given event indices."""
    sheets = {sheet_name_for_event(i): label.to_dict() for i, label in labels.items()}
    path.write_text(json.dumps({"schemaVersion": 1, "sheets": sheets}), encoding="utf-8")
    return path


def gemini_reply(
    cap: int | None,
    confidence: float = 0.9,
    color: str | None = "white",
) -> dict[str, Any]:
    """The JSON body of a cap-grid response reading ``cap`` (``None`` abstains)."""
    candidates = [] if cap is None else [{"cap_number": cap, "score": confidence}]
    return {
        "tile_readings": [{"tile_index": 1, "cap_number": cap, "confidence": confidence}],
        "consensus_cap_number": cap,
        "confidence": confidence,
        "candidate_numbers": candidates,
        "observed_cap_color": color,
        "reasoning": "fake",
    }


@dataclass(slots=True)
class FakeCall:
    """One ``generate_content`` request."""

    model: str
    image_bytes: bytes
    prompt: str
    config: Any


@dataclass
class FakeGeminiClient:
    """Stands in for ``google.genai.Client``; makes no network call.

    ``responder(call_index, call)`` returns the reply dict, or raises to simulate a failure.
    Token counts are fixed per call so the cost of every call is known.
    """

    responder: Callable[[int, FakeCall], dict[str, Any]]
    prompt_tokens: int | None = 1000
    candidates_tokens: int | None = 1000
    thoughts_tokens: int | None = None
    calls: list[FakeCall] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.models = self

    def generate_content(self, *, model: str, contents: list[Any], config: Any) -> Any:
        call = FakeCall(
            model=model,
            image_bytes=contents[0].inline_data.data,
            prompt=contents[1],
            config=config,
        )
        index = len(self.calls)
        self.calls.append(call)
        reply = self.responder(index, call)
        return SimpleNamespace(
            text=json.dumps(reply), parsed=None, usage_metadata=self._usage_metadata()
        )

    def _usage_metadata(self) -> Any:
        if self.prompt_tokens is None:
            return None
        return SimpleNamespace(
            prompt_token_count=self.prompt_tokens,
            candidates_token_count=self.candidates_tokens,
            thoughts_token_count=self.thoughts_tokens,
            cached_content_token_count=None,
            total_token_count=(self.prompt_tokens or 0)
            + (self.candidates_tokens or 0)
            + (self.thoughts_tokens or 0),
        )


def constant_reply(cap: int | None, confidence: float = 0.9) -> Callable[[int, FakeCall], Any]:
    """A responder that always reads the same cap."""

    def respond(_index: int, _call: FakeCall) -> dict[str, Any]:
        return gemini_reply(cap, confidence)

    return respond


def no_sleep(_seconds: float) -> None:
    """Replace ``time.sleep`` so retry back-offs never wait in tests."""
    return None
