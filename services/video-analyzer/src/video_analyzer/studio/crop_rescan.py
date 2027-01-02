"""Reads saved crop sheets again, with only the players in mind who were in the water.

Nothing here touches a video: the sheets were cut when the project was analysed.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cached_property
from uuid import UUID

from video_analyzer.config import Settings, normalize_gemini_model_name
from video_analyzer.gemini.resilience import GeminiJobScope, job_scope
from video_analyzer.pass2.cap_resolver import BaseCapResolver, raw_response_of
from video_analyzer.pass2.crop_selector import read_contact_sheet
from video_analyzer.pass2.event_attribution import read_cap
from video_analyzer.pass2.roster_filter import role_allowed_caps
from video_analyzer.pipeline.factory import build_cap_resolvers
from video_analyzer.pipeline.model_metadata import cap_ocr_model_name
from video_analyzer.pipeline.parallel import ordered_parallel_map
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.schemas.request import LineupEntry
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.attribution import MIN_CAP_CONFIDENCE, read_caps
from video_analyzer.studio.draft_entry import DraftEntry, candidate_of, index_catalog
from video_analyzer.studio.draft_models import StudioCapReading, StudioEventEvidence
from video_analyzer.studio.errors import StudioCropSheetNotFoundError
from video_analyzer.studio.project_models import StudioProject
from video_analyzer.studio.protocol_models import TeamSide
from video_analyzer.studio.provider_errors import redact_provider_keys


def build_cap_resolver(settings: Settings) -> BaseCapResolver:
    """Return the configured cap resolver without its fallback."""
    resolver = build_cap_resolvers(settings)[0]
    assert resolver is not None
    return resolver


@dataclass(slots=True)
class RescanReport:
    """What came out of reading the sheets again."""

    # Sheets with a new reading, which is now part of the evidence.
    read_count: int = 0
    usages: list[GeminiTokenUsage | None] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Reading:
    """The answer for one sheet: a reading, or the reason why there is none."""

    result: StudioCapReading | None = None
    usage: GeminiTokenUsage | None = None
    error: str | None = None


class CropSheetRescan:
    """Asks the cap resolver about the events that the stored readings leave open."""

    def __init__(
        self,
        settings: Settings,
        analyses: StudioAnalysisStore,
        create_resolver: Callable[[Settings], BaseCapResolver] = build_cap_resolver,
    ) -> None:
        """Create the rescan; the resolver is only created when it is needed.

        Args:
            settings: Service settings.
            analyses: Holds the crop sheets.
            create_resolver: Creates the cap resolver.
        """
        self._settings = settings
        self._analyses = analyses
        self._create_resolver = create_resolver

    @cached_property
    def _resolver(self) -> BaseCapResolver:
        return self._create_resolver(self._settings)

    def run(
        self,
        project: StudioProject,
        entries: Sequence[DraftEntry],
        possible_actors: Mapping[UUID, Sequence[LineupEntry]],
        contexts: Mapping[TeamSide, AnalysisContext],
    ) -> RescanReport:
        """Read the sheets of the events that are still open and store the new readings.

        An event whose stored reading already names one of its possible players with confidence
        is left out. If it still needs a review, that has another reason than the cap. An event
        that the same model has already read for the same players is left out as well, because
        asking again costs money and changes nothing.

        Args:
            project: Project that the draft belongs to.
            entries: Events of the draft; the new readings are written into their evidence.
            possible_actors: Players in the water at every event whose player the cap can tell.
            contexts: View of every team of the draft.
        """

        def read(entry: DraftEntry) -> _Reading:
            players = possible_actors[entry.event.id]
            return self._read(project, entry, players, contexts[entry.event.team_side])

        wanted = [
            entry
            for entry in entries
            if self._is_open(
                entry, possible_actors.get(entry.event.id, ()), contexts[entry.event.team_side]
            )
        ]
        scope = GeminiJobScope(
            max_calls=self._settings.gemini_max_calls_per_job,
            max_cost_usd=self._settings.gemini_max_estimated_cost_usd,
        )
        with job_scope(scope):
            readings = ordered_parallel_map(
                read, wanted, self._settings.pass2_phase_b_max_concurrency
            )
        return _summarize(wanted, readings)

    def _is_open(
        self, entry: DraftEntry, players: Sequence[LineupEntry], context: AnalysisContext
    ) -> bool:
        """Tell whether another look at the crops can still name one of the players."""
        event, evidence = entry.event, entry.evidence
        allowed = role_allowed_caps(players, event.event_definition_id, context.profile)
        has_sheet = event.has_retry_crop_sheet if evidence.is_color_retry else event.has_crop_sheet
        if not has_sheet or not allowed or self._was_asked(evidence, allowed):
            return False
        stored = read_caps(evidence, allowed)
        return (
            stored is None
            or stored.resolved_cap_number is None
            or stored.confidence < MIN_CAP_CONFIDENCE
        )

    def _was_asked(self, evidence: StudioEventEvidence, allowed: Sequence[int]) -> bool:
        """Tell whether the configured model has already answered for all of these caps.

        An older reading does not tell its model, so its sheet is read once more.
        """
        rescan = evidence.rescan
        if rescan is None or rescan.model_name is None:
            return False
        configured = normalize_gemini_model_name(cap_ocr_model_name(self._settings))
        is_same_model = normalize_gemini_model_name(rescan.model_name) == configured
        return is_same_model and set(allowed) <= set(rescan.allowed_caps)

    def _read(
        self,
        project: StudioProject,
        entry: DraftEntry,
        players: Sequence[LineupEntry],
        context: AnalysisContext,
    ) -> _Reading:
        event = entry.event
        allowed = role_allowed_caps(players, event.event_definition_id, context.profile)
        try:
            # After a color retry the reading belongs to the player on the second sheet.
            sheet = self._analyses.crop_sheet(
                project.project_id, event.id, is_retry=entry.evidence.is_color_retry
            )
            crops = read_contact_sheet(sheet.read_bytes())
            if crops is None:
                raise StudioCropSheetNotFoundError("The saved image is damaged.")
            result = read_cap(
                self._resolver,
                crops,
                candidate_of(entry, index_catalog(context.event_catalog)),
                context,
                allowed,
            )
        except Exception as exc:  # The SDKs of the providers have their own error classes.
            return _Reading(
                usage=getattr(exc, "token_usage", None),
                error=redact_provider_keys(str(exc) or type(exc).__name__, self._settings),
            )
        reading = StudioCapReading(
            allowed_caps=allowed,
            observed_cap_color=result.observed_cap_color,
            raw_response=raw_response_of(result),
            model_name=cap_ocr_model_name(self._settings),
        )
        return _Reading(result=reading, usage=result.token_usage)


def _summarize(entries: Sequence[DraftEntry], readings: Sequence[_Reading]) -> RescanReport:
    """Store the new readings; an event without one keeps what it had."""
    for entry, reading in zip(entries, readings, strict=True):
        if reading.result is not None:
            entry.evidence.rescan = reading.result
    errors = Counter(reading.error for reading in readings if reading.error is not None)
    return RescanReport(
        read_count=sum(reading.result is not None for reading in readings),
        usages=[reading.usage for reading in readings],
        warnings=[
            f"Crop sheets that could not be read again: {count} ({error})"
            for error, count in errors.items()
        ],
    )
