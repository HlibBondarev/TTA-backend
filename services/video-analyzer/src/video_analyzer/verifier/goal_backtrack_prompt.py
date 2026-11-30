"""Prompt and response schema of the goal back-tracking clips (#182)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.events import EventDefinition
from video_analyzer.verifier.goal_backtrack import GoalBacktrackRequest


def _describe(definition: EventDefinition) -> str:
    polarity = "POSITIVE" if definition.is_positive else "NEGATIVE"
    return f"`{definition.prompt_code}` ({definition.name}, {polarity})"


def build_backtrack_clip_header(request: GoalBacktrackRequest) -> str:
    """Text placed right before a back-tracking clip's video part."""
    offset = request.goal_time_sec - request.clip_start_sec
    duration = request.clip_end_sec - request.clip_start_sec
    causes = ", ".join(_describe(definition) for definition in request.eligible)
    return (
        f"Clip {request.item_id} ({duration:.1f}s long): a verified goal "
        f"{_describe(request.goal.definition)} happens {offset:.1f}s into this clip. "
        f"Eligible causes: {causes}."
    )


def build_backtrack_response_schema(types_module: Any) -> Any:
    """Build a default-free Gemini response schema for one back-tracking batch."""
    answer_schema = types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "item_id": types_module.Schema(type=types_module.Type.INTEGER),
            "cause_prompt_code": types_module.Schema(type=types_module.Type.STRING, nullable=True),
            "cause_offset_sec": types_module.Schema(type=types_module.Type.NUMBER, nullable=True),
            "confidence": types_module.Schema(type=types_module.Type.NUMBER),
            "reason": types_module.Schema(type=types_module.Type.STRING, nullable=True),
        },
        required=["item_id", "confidence"],
    )
    return types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "verdicts": types_module.Schema(type=types_module.Type.ARRAY, items=answer_schema)
        },
        required=["verdicts"],
    )


def build_backtrack_prompt(
    context: AnalysisContext, requests: Sequence[GoalBacktrackRequest]
) -> str:
    """Build the batch instruction prompt (clips are attached as separate video parts)."""
    hints = context.hints
    goalkeeper_color = context.profile.goalkeeper_cap_color
    goalkeeper_line = (
        f"- Goalkeepers wear {goalkeeper_color} caps regardless of their team.\n"
        if goalkeeper_color
        else ""
    )
    return (
        f"You are an expert {context.snapshot.sport.name} video and audio analyst. Each of the "
        f"{len(requests)} clip(s) ends just after a verified goal. Find the single TRACKED-TEAM "
        "action that caused that goal.\n\n"
        "### Match Context\n"
        f"- Tracked team: {context.tracked_team.name} "
        f"(cap color hint: {hints.tracked_cap_color_hint or 'unknown'})\n"
        f"- Opponent team: {context.opponent_team.name} "
        f"(cap color hint: {hints.opponent_cap_color_hint or 'unknown'})\n"
        f"{goalkeeper_line}\n"
        "### Instructions\n"
        "1. Return exactly one answer per clip, using the clip's `item_id`.\n"
        "2. `cause_prompt_code`: the clip's eligible cause that led to the goal, or null when "
        "no eligible tracked-team action caused it. Never name a code outside the clip's "
        "eligible list, an opponent action or the goal itself.\n"
        "3. For a POSITIVE goal (scored by the tracked team) the cause is a positive tracked-team "
        "action such as an assist, a steal or an earned exclusion; for a NEGATIVE goal "
        "(conceded) it is a negative tracked-team action such as a player beaten, a turnover or "
        "an exclusion.\n"
        "4. `cause_offset_sec`: seconds from the START of the clip to the causing action; it "
        "must be before the goal moment. Null when there is no cause.\n"
        "5. `confidence`: your certainty between 0.0 and 1.0; `reason`: one short sentence.\n"
        "6. Use BOTH the video and the audio (whistles) of each clip.\n"
    )
