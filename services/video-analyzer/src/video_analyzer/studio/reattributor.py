"""Attributes the events of a stored draft again, without the video.

Everything that the decisions need was stored by the analysis. So a change of the presences, the
goalkeepers or the captains shows its effect at once.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import UUID

from video_analyzer.config import Settings
from video_analyzer.schemas.draft import GeminiUsageDiagnostics
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.attribution import AttributionReport, StudioAttributor
from video_analyzer.studio.crop_rescan import CropSheetRescan, RescanReport
from video_analyzer.studio.draft_entry import DraftEntry
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioReattributeRequest,
)
from video_analyzer.studio.errors import StudioDraftOutdatedError, StudioProjectBusyError
from video_analyzer.studio.match_clock import clocks_of_draft
from video_analyzer.studio.pass1_dual import analysed_sides
from video_analyzer.studio.project_models import StudioProject
from video_analyzer.studio.protocol_models import TeamSide
from video_analyzer.studio.team_context import team_context
from video_analyzer.usage import build_gemini_usage_diagnostics


class StudioReattributor:
    """Updates the draft of a project after a change of its players in the water."""

    def __init__(
        self,
        settings: Settings,
        analyses: StudioAnalysisStore,
        rescan: CropSheetRescan,
    ) -> None:
        """Create the reattributor.

        Args:
            settings: Supplies the names and the prices of the models.
            analyses: Holds the projects, their drafts and the evidence.
            rescan: Reads saved crop sheets again.
        """
        self._settings = settings
        self._projects = analyses.projects
        self._analyses = analyses
        self._rescan = rescan

    def reattribute(
        self, project_id: UUID, request: StudioReattributeRequest
    ) -> StudioAnalysisDraft:
        """Save the changes of the request and attribute all events of the draft again.

        Args:
            project_id: Analysed project.
            request: New presences, goalkeepers and captains, and whether to read the crop sheets
                of the open events again.

        Returns:
            The next revision of the draft.

        Raises:
            pydantic.ValidationError: The changes do not fit the project.
            StudioDraftNotFoundError: The project has not been analysed yet.
            StudioDraftOutdatedError: The teams or events of the match changed after the analysis.
            StudioProjectBusyError: The project is being analysed, or its draft was changed in the
                meantime.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: A file of the project cannot be read or written.
        """
        project = self._projects.get(project_id)
        if project.analysis_state.is_active:
            raise StudioProjectBusyError("The project is being analysed; wait or cancel that.")
        draft, evidence = self._analyses.draft_with_evidence(project_id)
        # Nothing is saved for a draft that cannot be updated.
        contexts = _contexts_of(project, draft)
        patch = request.project_patch()
        if patch is not None:
            project = self._projects.patch(project_id, patch)
        entries = [
            DraftEntry(event, known)
            for event, known in zip(draft.events, evidence.events, strict=True)
        ]
        attributor = StudioAttributor(project, contexts, clocks_of_draft(draft.time_anchors))
        report, rescan = attributor.attribute(entries), RescanReport()
        if request.rescan_unresolved_crops:
            rescan = self._rescan.run(project, entries, report.possible_actors, contexts)
        if rescan.read_count:
            report = attributor.attribute(entries)
        return self._analyses.save_revision(
            self._updated(draft, report, rescan), evidence if rescan.read_count else None
        )

    def _updated(
        self, draft: StudioAnalysisDraft, report: AttributionReport, rescan: RescanReport
    ) -> StudioAnalysisDraft:
        diagnostics = draft.diagnostics.with_attribution(
            draft.events, [*report.warnings, *rescan.warnings]
        )
        diagnostics.gemini_usage = self._total_usage(diagnostics.gemini_usage, rescan)
        return draft.model_copy(
            update={
                "updated_at": datetime.now(UTC),
                "off_camera_substitution_warnings": report.substitution_warnings,
                "diagnostics": diagnostics,
            }
        )

    def _total_usage(
        self, usage: GeminiUsageDiagnostics, rescan: RescanReport
    ) -> GeminiUsageDiagnostics:
        """Add the calls of a rescan to those that the draft has cost already."""
        if not any(rescan.usages):
            return usage
        # The configured model may have changed since the analysis.
        earlier = usage.pass2.usage.model_copy(update={"model_name": usage.pass2.model})
        return build_gemini_usage_diagnostics(
            pass1_model=usage.pass1.model or self._settings.gemini_pass1_model,
            pass1_usages=[usage.pass1.usage],
            pass2_model=self._settings.gemini_pass2_model,
            pass2_usages=[earlier, *rescan.usages],
            pricing_table=self._settings.resolved_gemini_model_pricing,
        )


def _contexts_of(
    project: StudioProject, draft: StudioAnalysisDraft
) -> Mapping[TeamSide, AnalysisContext]:
    """Return the views of the teams of a draft, as long as the project still has them."""
    contexts = {
        side: team_context(project.studio_snapshot, side, draft.cap_colors)
        for side in analysed_sides(project)
    }
    known = {
        definition.event_definition_id
        for context in contexts.values()
        for definition in context.event_catalog
    }
    if (project.mode, project.single_team_side) != (draft.mode, draft.single_team_side) or any(
        event.event_definition_id not in known for event in draft.events
    ):
        raise StudioDraftOutdatedError(
            "The teams or the events of the match changed after the analysis; analyze the project "
            "again."
        )
    return contexts
