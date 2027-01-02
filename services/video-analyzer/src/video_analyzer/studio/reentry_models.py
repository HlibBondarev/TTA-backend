"""Schemas of the re-entry zones and of the activity that was found in them."""

from __future__ import annotations

from typing import Annotated, Self
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator

from video_analyzer.schemas.draft import CamelCaseModel
from video_analyzer.studio.protocol_models import TeamSide

# A browser computes the box from pixels, so its edges may miss the border by a rounding error.
_EDGE_TOLERANCE = 1e-9


class StudioReentryZone(CamelCaseModel):
    """Where the substitutes of a team enter the water, as a part of the review frame."""

    team_side: TeamSide
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    w: float = Field(gt=0.0, le=1.0)
    h: float = Field(gt=0.0, le=1.0)
    # Periods in which the zone belongs to the team, because the teams change ends; all if omitted.
    period_numbers: Annotated[list[Annotated[int, Field(ge=1)]], Field(min_length=1)] | None = None

    @model_validator(mode="after")
    def _stay_inside_the_frame(self) -> Self:
        if max(self.x + self.w, self.y + self.h) > 1.0 + _EDGE_TOLERANCE:
            raise ValueError("The zone must lie inside the frame: x + w and y + h are at most 1.")
        return self

    def applies_to(self, period_number: int) -> bool:
        """Tell whether the zone belongs to the team in this period."""
        return self.period_numbers is None or period_number in self.period_numbers


class ReentryActivityHint(CamelCaseModel):
    """A moment at which somebody may have entered or left a re-entry zone."""

    team_side: TeamSide
    period_number: int = Field(ge=1)
    # Moment of the highest activity in the review video, and how long the activity lasted.
    video_time_sec: float = Field(ge=0.0)
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(ge=0.0)
    # 0.5 is just enough to be reported.
    score: float = Field(ge=0.0, le=1.0)
    # Play stood still by the time anchors of the draft.
    during_stoppage: bool = False


class DetectReentryRequest(CamelCaseModel):
    """Payload accepted by ``POST /v1/studio/projects/{project_id}/detect-reentry``."""

    model_config = ConfigDict(extra="forbid")

    zones: list[StudioReentryZone] = Field(min_length=1)
    sample_fps: float = Field(default=1.0, ge=0.5, le=4.0)
    # Hints of one team are at least this far apart.
    min_gap_sec: float = Field(default=10.0, ge=2.0, le=120.0)
    # 1 reports the faintest activity, 0 only the clearest one.
    sensitivity: float = Field(default=0.5, ge=0.0, le=1.0)
    save_to_project: bool = True


class DetectReentryResponse(CamelCaseModel):
    """What the scan of the review video has found."""

    project_id: UUID
    sample_fps: float
    elapsed_sec: float
    # Zones that belong to a team in at least one recorded period.
    zones_scanned: int
    reentry_activity_hints: list[ReentryActivityHint]
