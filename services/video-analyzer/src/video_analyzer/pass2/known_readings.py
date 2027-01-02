"""Lets Pass 2 read all caps of a match at once, after all players were tracked (#291)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.cap_resolver import BaseCapResolver, CapQuestion, CapResolutionResult
from video_analyzer.pass2.crop_selector import SelectedCrops, read_contact_sheet


@dataclass(frozen=True, slots=True)
class CapSheet:
    """The crops of one player that wait to be read.

    Attributes:
        crops: The crops; only their contact sheet is there.
        question: What to read from them.
        candidate: Event of the player.
    """

    crops: SelectedCrops
    question: CapQuestion
    candidate: Pass1EventCandidate


CapReading = CapResolutionResult | Exception
"""What a resolver would have returned or raised."""

CapSheetReader = Callable[[Sequence[CapSheet], bool], Sequence[CapReading]]
"""Reads many sheets at once and returns one reading per sheet.

The second argument tells whether the sheets show the players that are tried after the first ones
had caps of a wrong color.
"""


class KnownReadings(BaseCapResolver):
    """A resolver that only repeats what was read in advance."""

    def __init__(self) -> None:
        # The crops are kept as well, so no other object can get the same id.
        self._readings: dict[int, tuple[SelectedCrops, CapReading]] = {}

    def learn(self, sheets: Sequence[CapSheet], readings: Sequence[CapReading]) -> None:
        """Remember the readings of some sheets."""
        for sheet, reading in zip(sheets, readings, strict=True):
            self._readings[id(sheet.crops)] = (sheet.crops, reading)

    def result_of(self, crops: SelectedCrops | None) -> CapResolutionResult | None:
        """Return what was read from some crops, or ``None`` if nothing was."""
        reading = self._readings[id(crops)][1] if id(crops) in self._readings else None
        return reading if isinstance(reading, CapResolutionResult) else None

    def resolve(
        self, selected_crops: SelectedCrops, allowed_cap_numbers: list[int], *_: Any, **__: Any
    ) -> CapResolutionResult:
        """See :meth:`BaseCapResolver.resolve`.

        Raises:
            Exception: The error of the reading.
            RuntimeError: The crops were never read.
        """
        if id(selected_crops) not in self._readings:
            raise RuntimeError("The crops were not read.")
        reading = self._readings[id(selected_crops)][1]
        if isinstance(reading, Exception):
            raise reading
        return reading


def without_pictures(crops: SelectedCrops | None) -> SelectedCrops | None:
    """Drop the decoded pictures, which a whole match has no memory for; the JPEG stays."""
    if crops is None:
        return None
    return SelectedCrops(
        crops=[],
        contact_sheet_jpeg=crops.contact_sheet_jpeg,
        contact_sheet_bgr=np.empty((0, 0, 3), dtype=np.uint8),
        has_ambiguous_cap=crops.has_ambiguous_cap,
    )


def with_pictures(crops: SelectedCrops) -> SelectedCrops:
    """Undo :func:`without_pictures` for a resolver that looks at every crop."""
    if crops.crops:
        return crops
    return read_contact_sheet(crops.contact_sheet_jpeg) or crops
