"""Reads the cap numbers that an analysis has stored, for whichever players are possible now."""

from __future__ import annotations

from collections.abc import Collection

from pydantic import ValidationError

from video_analyzer.pass2.cap_resolver import CapResolutionResult, cap_result_from_raw_response
from video_analyzer.studio.draft_models import StudioEventEvidence


def read_caps(
    evidence: StudioEventEvidence, allowed_caps: Collection[int]
) -> CapResolutionResult | None:
    """Score the stored cap reading of an event against the caps that are possible.

    A later reading replaces the one of the analysis only as long as its resolver could choose
    each of these caps. After a correction of the presences the first reading counts again.

    Returns:
        The reading, or ``None`` if there is none or it cannot be used.
    """
    rescan, raw_response = evidence.rescan, evidence.raw_response
    if rescan is not None and set(allowed_caps) <= set(rescan.allowed_caps):
        raw_response = rescan.raw_response
    if raw_response is None:
        return None
    try:
        return cap_result_from_raw_response(raw_response, allowed_caps)
    except ValidationError:
        return None
