"""Gemini client of the neutral Pass 1: answer schema, request and secret-free errors."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field

from video_analyzer.config import Settings
from video_analyzer.gemini.resilience import GeminiResilience
from video_analyzer.logging_utils import redact_secrets
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.gemini_client import GeminiChunkAnalyzer
from video_analyzer.pass1.models import ATTACK_DIRECTION_UNKNOWN, AttackDirection, GoalSide
from video_analyzer.schemas.draft import GeminiTokenUsage, TimeAnchorType
from video_analyzer.sport.profile import StoppageReason
from video_analyzer.studio.errors import StudioVisionModelError
from video_analyzer.studio.physical_actions import PhysicalAction

ActingCapColor = Literal["white", "blue", "unknown"]
COLOR_UNKNOWN: ActingCapColor = "unknown"

_PASS1_SLOT = "pass1"


class PhysicalObservation(BaseModel):
    """One action as reported for a chunk; times count from the start of the chunk."""

    time_sec: float = Field(ge=0.0)
    action: str
    acting_cap_color: ActingCapColor = COLOR_UNKNOWN
    goal_side: GoalSide | None = None
    actor_bbox_normalized: list[float] | None = None
    secondary_actor_bbox_normalized: list[float] | None = None
    # Place in the pool in percent, from the view of the acting team.
    location_x: float | None = None
    location_y: float | None = None
    # Place in the goal: 0 to 1 from post to post and from the water to the crossbar.
    shot_target_x: float | None = None
    shot_target_y: float | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: str | None = None


class AnchorObservation(BaseModel):
    """One time anchor as reported for a chunk; times count from the start of the chunk."""

    time_sec: float = Field(ge=0.0)
    type: TimeAnchorType
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: str | None = None
    stoppage_reason: StoppageReason | None = None


class PhysicalChunkResult(BaseModel):
    """Everything the vision model reported for one chunk."""

    white_attack_direction: AttackDirection = ATTACK_DIRECTION_UNKNOWN
    physical_events: list[PhysicalObservation] = Field(default_factory=list)
    time_anchors: list[AnchorObservation] = Field(default_factory=list)
    token_usage: GeminiTokenUsage | None = Field(default=None, exclude=True)


class BaseDualPass1Analyzer(ABC):
    """Shows one chunk of the review video to a vision model."""

    @property
    def unavailable_reason(self) -> str | None:
        """Why the model cannot be used with the current settings; ``None`` if it can."""
        return None

    @property
    def identity(self) -> dict[str, str | None]:
        """What an answer depends on besides the clip and the prompt."""
        return {}

    @abstractmethod
    def analyze(self, chunk: VideoChunk, prompt: str) -> PhysicalChunkResult:
        """Return what the model saw in the chunk.

        Raises:
            StudioVisionModelError: The model gave no usable answer.
        """


class GeminiDualPass1Analyzer(GeminiChunkAnalyzer[PhysicalChunkResult], BaseDualPass1Analyzer):
    """Neutral Pass 1 with Gemini, over the same transport as the single-team Pass 1."""

    _result_model = PhysicalChunkResult
    _required_keys = frozenset({"physical_events", "time_anchors"})

    @classmethod
    def from_settings(cls, settings: Settings) -> GeminiDualPass1Analyzer:
        """Build the analyzer with the Pass 1 model of the service."""
        return cls(
            api_key=settings.gemini_api_key,
            model_name=settings.gemini_pass1_model,
            timeout_sec=settings.gemini_request_timeout_sec,
            thinking_level=settings.gemini_pass1_thinking_level,
            resilience=GeminiResilience.from_settings(settings, _PASS1_SLOT),
        )

    @property
    def unavailable_reason(self) -> str | None:
        """See :attr:`BaseDualPass1Analyzer.unavailable_reason`."""
        if self._api_key or self._client is not None:
            return None
        return "GEMINI_API_KEY is not configured; the dual-team analysis is unavailable."

    @property
    def identity(self) -> dict[str, str | None]:
        """See :attr:`BaseDualPass1Analyzer.identity`."""
        return {"model": self._model_name, "thinkingLevel": self._thinking_level}

    def analyze(self, chunk: VideoChunk, prompt: str) -> PhysicalChunkResult:
        """See :meth:`BaseDualPass1Analyzer.analyze`."""
        try:
            return self._request_chunk_analysis(chunk, prompt)
        except Exception as exc:
            message = redact_secrets(str(exc), self._secrets)
        # Raised outside the handler: the original error may quote the API key, and a logged
        # traceback would show it as the context of this one.
        raise StudioVisionModelError(message)

    def _build_response_schema(self, types_module: Any) -> Any:
        return build_dual_response_schema(types_module)


def build_dual_response_schema(types_module: Any) -> Any:
    """Build the Gemini response schema of :class:`PhysicalChunkResult`."""
    kinds = types_module.Type

    def choice(values: Sequence[str], *, nullable: bool = False) -> Any:
        return types_module.Schema(type=kinds.STRING, enum=list(values), nullable=nullable)

    def record(properties: dict[str, Any], required: list[str]) -> Any:
        return types_module.Schema(type=kinds.OBJECT, properties=properties, required=required)

    def listing(items: Any, *, nullable: bool = False) -> Any:
        return types_module.Schema(type=kinds.ARRAY, items=items, nullable=nullable)

    number = types_module.Schema(type=kinds.NUMBER)
    maybe_number = types_module.Schema(type=kinds.NUMBER, nullable=True)
    note = types_module.Schema(type=kinds.STRING, nullable=True)
    event = record(
        {
            "time_sec": number,
            "action": choice([action.value for action in PhysicalAction]),
            "acting_cap_color": choice(get_args(ActingCapColor)),
            "goal_side": choice(get_args(GoalSide), nullable=True),
            "actor_bbox_normalized": listing(number, nullable=True),
            "secondary_actor_bbox_normalized": listing(number, nullable=True),
            "location_x": maybe_number,
            "location_y": maybe_number,
            "shot_target_x": maybe_number,
            "shot_target_y": maybe_number,
            "confidence": number,
            "evidence": note,
        },
        required=["time_sec", "action", "acting_cap_color", "confidence"],
    )
    anchor = record(
        {
            "time_sec": number,
            "type": choice([kind.value for kind in TimeAnchorType]),
            "confidence": number,
            "evidence": note,
            "stoppage_reason": choice([reason.value for reason in StoppageReason], nullable=True),
        },
        required=["time_sec", "type", "confidence", "stoppage_reason"],
    )
    return record(
        {
            "white_attack_direction": choice(get_args(AttackDirection)),
            "physical_events": listing(event),
            "time_anchors": listing(anchor),
        },
        required=["white_attack_direction", "physical_events", "time_anchors"],
    )
