"""Offline replay of the event-role cap roster (#210) on persisted Pass 2 OCR readings.

The replay never calls a model. It re-parses every ``event_NNN_pass2.json`` ``ocr.rawResponse``
through the production cap-grid parser twice: once with the whole lineup as the roster (what the
recorded run used) and once with the roster :func:`role_allowed_caps` gives for the event. The
rows show which readings resolved to a role-invalid player before and no longer do, and how the
ranked candidates change.

The persisted response came from a prompt that listed the whole lineup, so the "after" column is
a floor, not a prediction: with a role-valid prompt the model may read the cap differently.
Events without an ``ocr.rawResponse`` (strict goalkeeper events skip OCR) are not part of it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from video_analyzer.eval.guardrail_replay import DEFAULT_MIN_CAP_CONFIDENCE
from video_analyzer.pass2.cap_resolver import CapResolutionResult, cap_result_from_raw_response
from video_analyzer.pass2.roster_filter import role_allowed_caps
from video_analyzer.schemas.request import EventDefinitionSnapshot, LineupEntry
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import SportProfile

_MAX_RANKED_CANDIDATES = 5
_OCR_KEY = "ocr"
_RAW_RESPONSE_KEY = "rawResponse"
_EVENT_NAME_KEY = "eventName"
_TIME_KEY = "videoTimeSec"


@dataclass(frozen=True, slots=True)
class RosterReading:
    """What one roster made of the persisted OCR response."""

    resolved_cap_number: int | None
    confidence: float
    ranking: tuple[tuple[int, float], ...]
    """Allowed candidate caps with their scores, best first."""

    @classmethod
    def from_result(cls, result: CapResolutionResult) -> RosterReading:
        """Summarize a parsed reading; ties keep the lower cap number first."""
        ranked = sorted(result.candidate_scores.items(), key=lambda item: (-item[1], item[0]))
        return cls(
            resolved_cap_number=result.resolved_cap_number,
            confidence=result.confidence,
            ranking=tuple((number, round(score, 4)) for number, score in ranked)[
                :_MAX_RANKED_CANDIDATES
            ],
        )

    def resolves(self, min_cap_confidence: float) -> bool:
        """True when the reading would resolve a lineup entry."""
        return self.resolved_cap_number is not None and self.confidence >= min_cap_confidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "resolvedCapNumber": self.resolved_cap_number,
            "confidence": round(self.confidence, 4),
            "ranking": [{"capNumber": number, "score": score} for number, score in self.ranking],
        }


@dataclass(frozen=True, slots=True)
class RosterReplayRow:
    """One OCR event read with the whole lineup and with its role-valid roster."""

    event_index: int
    event_name: str
    video_time_sec: float | None
    role: str
    """``goalkeeper``, ``field`` or ``unknown`` (the event name matches no definition)."""
    allowed_before: tuple[int, ...]
    allowed_after: tuple[int, ...]
    before: RosterReading
    after: RosterReading
    resolves_before: bool
    resolves_after: bool

    @property
    def resolution_changed(self) -> bool:
        """The roster changed which cap the reading resolves to."""
        return self.before.resolved_cap_number != self.after.resolved_cap_number

    @property
    def ranking_changed(self) -> bool:
        """The roster changed the ranked candidate caps."""
        return self.before.ranking != self.after.ranking

    @property
    def changed(self) -> bool:
        return self.resolution_changed or self.ranking_changed

    def render(self) -> str:
        """One line: the event, both resolved caps and the confident-resolution change."""
        time_text = "n/a" if self.video_time_sec is None else f"{self.video_time_sec:.1f}s"
        before, after = self.before, self.after
        return (
            f"e{self.event_index:03d} {self.event_name} {time_text} [{self.role}] "
            f"before {_cap_text(before)} -> after {_cap_text(after)}"
            f" | resolves: {self.resolves_before} -> {self.resolves_after}"
            f" | candidates {_ranking_text(before)} -> {_ranking_text(after)}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventIndex": self.event_index,
            "eventName": self.event_name,
            "videoTimeSec": self.video_time_sec,
            "role": self.role,
            "allowedBefore": list(self.allowed_before),
            "allowedAfter": list(self.allowed_after),
            "before": self.before.to_dict(),
            "after": self.after.to_dict(),
            "resolvesBefore": self.resolves_before,
            "resolvesAfter": self.resolves_after,
            "resolutionChanged": self.resolution_changed,
            "rankingChanged": self.ranking_changed,
        }


def _cap_text(reading: RosterReading) -> str:
    cap = "none" if reading.resolved_cap_number is None else f"#{reading.resolved_cap_number}"
    return f"{cap}@{reading.confidence:.2f}"


def _ranking_text(reading: RosterReading) -> str:
    return "[" + ", ".join(f"#{number}:{score:.2f}" for number, score in reading.ranking) + "]"


@dataclass(slots=True)
class RosterReplay:
    """Every OCR event of a debug directory read with and without the role filter."""

    min_cap_confidence: float = DEFAULT_MIN_CAP_CONFIDENCE
    rows: list[RosterReplayRow] = field(default_factory=list)
    skipped_event_indices: list[int] = field(default_factory=list)
    """Records with an ``ocr`` block whose ``rawResponse`` is missing or unparsable."""

    @property
    def changed_rows(self) -> list[RosterReplayRow]:
        return [row for row in self.rows if row.changed]

    @property
    def resolution_changed_rows(self) -> list[RosterReplayRow]:
        return [row for row in self.rows if row.resolution_changed]

    @property
    def rejected_rows(self) -> list[RosterReplayRow]:
        """Readings that resolved a cap before and resolve none after the filter."""
        return [
            row
            for row in self.resolution_changed_rows
            if row.before.resolved_cap_number is not None and row.after.resolved_cap_number is None
        ]

    @property
    def resolves_before(self) -> int:
        return sum(1 for row in self.rows if row.resolves_before)

    @property
    def resolves_after(self) -> int:
        return sum(1 for row in self.rows if row.resolves_after)

    def row_for(self, event_index: int) -> RosterReplayRow | None:
        """The row of ``event_index``, or ``None`` when it has no replayed OCR reading."""
        return next((row for row in self.rows if row.event_index == event_index), None)

    def render_lines(self) -> list[str]:
        """Human-readable summary followed by every changed row."""
        lines = [
            "Cap roster replay (event-role filter, #210)",
            f"OCR readings replayed: {len(self.rows)}",
            f"Readings whose resolved cap changed: {len(self.resolution_changed_rows)}",
            f"Readings whose ranked candidates changed: {len(self.changed_rows)}",
            f"Confident resolutions (>= {self.min_cap_confidence:.2f}): "
            f"{self.resolves_before} -> {self.resolves_after}",
        ]
        if self.skipped_event_indices:
            lines.append(f"Skipped (no usable rawResponse): {self.skipped_event_indices}")
        lines.extend(row.render() for row in self.changed_rows)
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "minCapConfidence": self.min_cap_confidence,
            "ocrReadings": len(self.rows),
            "resolutionChanged": len(self.resolution_changed_rows),
            "rankingChanged": len(self.changed_rows),
            "confidentResolutionsBefore": self.resolves_before,
            "confidentResolutionsAfter": self.resolves_after,
            "skippedEventIndices": list(self.skipped_event_indices),
            "rows": [row.to_dict() for row in self.rows],
        }


def event_definition_for_name(
    name: str, definitions: Sequence[EventDefinitionSnapshot], profile: SportProfile
) -> EventDefinitionId | None:
    """Definition id of a Pass 2 record's ``eventName``.

    A name shared by a positive and a negative definition (``Goal`` and the conceded goal)
    resolves to the one that runs OCR: strict goalkeeper events skip it, so a record with an
    ``ocr`` block never belongs to them.
    """
    named = [definition.id for definition in definitions if definition.name == name]
    ocr_capable = [item for item in named if not profile.is_strict_goalkeeper_event(item)]
    return (ocr_capable or named or [None])[0]


def _roster_reading(raw_response: Mapping[str, Any], allowed: Sequence[int]) -> RosterReading:
    return RosterReading.from_result(cap_result_from_raw_response(raw_response, allowed))


def _role_of(event_id: EventDefinitionId | None, profile: SportProfile) -> str:
    if event_id is None:
        return "unknown"
    return "goalkeeper" if profile.is_goalkeeper_event(event_id) else "field"


def _raw_response(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    ocr = record.get(_OCR_KEY)
    raw = ocr.get(_RAW_RESPONSE_KEY) if isinstance(ocr, Mapping) else None
    return raw if isinstance(raw, Mapping) else None


def _replay_row(
    event_index: int,
    record: Mapping[str, Any],
    raw_response: Mapping[str, Any],
    lineup: Sequence[LineupEntry],
    event_id: EventDefinitionId | None,
    profile: SportProfile,
    min_cap_confidence: float,
) -> RosterReplayRow:
    whole = sorted({entry.number for entry in lineup})
    role_valid = whole if event_id is None else role_allowed_caps(lineup, event_id, profile)
    before = _roster_reading(raw_response, whole)
    after = _roster_reading(raw_response, role_valid)
    time_sec = record.get(_TIME_KEY)
    return RosterReplayRow(
        event_index=event_index,
        event_name=str(record.get(_EVENT_NAME_KEY, "")),
        video_time_sec=float(time_sec) if isinstance(time_sec, int | float) else None,
        role=_role_of(event_id, profile),
        allowed_before=tuple(whole),
        allowed_after=tuple(role_valid),
        before=before,
        after=after,
        resolves_before=before.resolves(min_cap_confidence),
        resolves_after=after.resolves(min_cap_confidence),
    )


def replay_ocr_roster(
    records: Mapping[int, Mapping[str, Any]],
    lineup: Sequence[LineupEntry],
    definitions: Sequence[EventDefinitionSnapshot],
    profile: SportProfile,
    *,
    min_cap_confidence: float = DEFAULT_MIN_CAP_CONFIDENCE,
) -> RosterReplay:
    """Replay the persisted OCR readings of ``records`` with the event-role roster filter.

    Args:
        records: Pass 2 debug records keyed by event index (``load_pass2_records``).
        lineup: Tracked-team lineup of the match snapshot.
        definitions: Event definitions of the match snapshot, to map ``eventName`` to an id.
        profile: Sport profile that knows the goalkeeper roles and events.
        min_cap_confidence: Confidence a reading needs to count as a confident resolution.
    """
    replay = RosterReplay(min_cap_confidence=min_cap_confidence)
    for event_index in sorted(records):
        record = records[event_index]
        if not isinstance(record.get(_OCR_KEY), Mapping):
            continue
        raw_response = _raw_response(record)
        event_id = event_definition_for_name(
            str(record.get(_EVENT_NAME_KEY, "")), definitions, profile
        )
        try:
            if raw_response is None:
                raise ValueError("no rawResponse")
            replay.rows.append(
                _replay_row(
                    event_index, record, raw_response, lineup, event_id, profile, min_cap_confidence
                )
            )
        except ValueError:
            # pydantic.ValidationError is a ValueError: an unparsable response is skipped.
            replay.skipped_event_indices.append(event_index)
    return replay
