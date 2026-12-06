"""Prompt and response schema of the goal back-tracking clips (#182, #213).

The prompt is null-first (#213): ``cause_prompt_code`` is null unless a clear, directly visible
eligible tracked-team action caused the goal. Each clip header lists the goal's full eligible
list plus the profile's visual criteria for those causes. The eligible causes share the goal's
polarity, so scored-goal criteria never reach a conceded goal and the reverse; the batch prompt
likewise only states the polarity rules of the goals it contains.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.events import EventDefinition
from video_analyzer.verifier.goal_backtrack import GoalBacktrackRequest

NULL_CAUSE_CASES: tuple[str, ...] = (
    "for a scored goal, a solo 1v1 drive or beat with no setup pass;",
    "a direct free-throw shot;",
    "a rebound off the post, the crossbar or the goalkeeper that is put back in;",
    "any goal where no eligible tracked-team action is clearly visible.",
)
"""Goals whose answer is always ``cause_prompt_code: null`` (#213)."""

SCORED_GOAL_RULE: str = (
    "For a POSITIVE goal (scored by the tracked team), the cause is a positive tracked-team "
    "action from the clip's eligible list that meets the clip's visual criteria."
)
CONCEDED_GOAL_RULE: str = (
    "For a NEGATIVE goal (conceded by the tracked team), the cause is a negative tracked-team "
    "action (a tracked-team mistake) from the clip's eligible list that meets the clip's visual "
    "criteria; an opponent action is never the cause."
)


def _polarity(definition: EventDefinition) -> str:
    return "POSITIVE" if definition.is_positive else "NEGATIVE"


def _describe(definition: EventDefinition) -> str:
    return f"`{definition.prompt_code}` ({definition.name}, {_polarity(definition)})"


def _goal_kind(request: GoalBacktrackRequest) -> str:
    return "scored goal" if request.goal.definition.is_positive else "conceded goal"


def _criteria_text(request: GoalBacktrackRequest) -> str:
    """The visual criteria of the clip's eligible causes, or an empty string without any."""
    if not request.cause_guidance:
        return ""
    criteria = " ".join(
        f"`{definition.prompt_code}` ({definition.name}): {text}"
        for definition, text in request.cause_guidance
    )
    return (
        f" Visual criteria for this {_goal_kind(request)} "
        f"({_polarity(request.goal.definition)}): {criteria} Any other eligible cause needs the "
        "same clear, directly visible evidence."
    )


def build_backtrack_clip_header(request: GoalBacktrackRequest) -> str:
    """Text placed right before a back-tracking clip's video part.

    Args:
        request: The clip's goal, eligible causes and their visual criteria.

    Returns:
        The goal, its moment in the clip, the full eligible list and the criteria of the causes
        of the goal's own polarity.
    """
    offset = request.goal_time_sec - request.clip_start_sec
    duration = request.clip_end_sec - request.clip_start_sec
    causes = ", ".join(_describe(definition) for definition in request.eligible)
    return (
        f"Clip {request.item_id} ({duration:.1f}s long): a verified goal "
        f"{_describe(request.goal.definition)} happens {offset:.1f}s into this clip. "
        f"Eligible causes: {causes}.{_criteria_text(request)}"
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
            "actor_bbox_normalized": types_module.Schema(
                type=types_module.Type.ARRAY,
                items=types_module.Schema(type=types_module.Type.NUMBER),
                nullable=True,
            ),
            "actor_time_sec": types_module.Schema(type=types_module.Type.NUMBER, nullable=True),
        },
        required=["item_id", "confidence", "actor_bbox_normalized", "actor_time_sec"],
    )
    return types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "verdicts": types_module.Schema(type=types_module.Type.ARRAY, items=answer_schema)
        },
        required=["verdicts"],
    )


def _polarity_rules(requests: Sequence[GoalBacktrackRequest]) -> str:
    """The polarity rule of every goal polarity present in ``requests``, one line each."""
    rules = []
    if any(request.goal.definition.is_positive for request in requests):
        rules.append(f"   - {SCORED_GOAL_RULE}\n")
    if any(not request.goal.definition.is_positive for request in requests):
        rules.append(f"   - {CONCEDED_GOAL_RULE}\n")
    return "".join(rules)


def build_backtrack_prompt(
    context: AnalysisContext, requests: Sequence[GoalBacktrackRequest]
) -> str:
    """Build the batch instruction prompt (clips are attached as separate video parts).

    Args:
        context: Match context (teams, cap color hints, sport profile).
        requests: The batch's clips; only the polarity rules of their goals are stated.

    Returns:
        The null-first instruction prompt of the batch.
    """
    hints = context.hints
    goalkeeper_color = context.profile.goalkeeper_cap_color
    goalkeeper_line = (
        f"- Goalkeepers wear {goalkeeper_color} caps regardless of their team.\n"
        if goalkeeper_color
        else ""
    )
    null_cases = "".join(f"   - {case}\n" for case in NULL_CAUSE_CASES)
    return (
        f"You are an expert {context.snapshot.sport.name} video and audio analyst. Each of the "
        f"{len(requests)} clip(s) ends just after a verified goal. Find the single TRACKED-TEAM "
        "action that caused that goal, if there is one.\n\n"
        "### Match Context\n"
        f"- Tracked team: {context.tracked_team.name} "
        f"(cap color hint: {hints.tracked_cap_color_hint or 'unknown'})\n"
        f"- Opponent team: {context.opponent_team.name} "
        f"(cap color hint: {hints.opponent_cap_color_hint or 'unknown'})\n"
        f"{goalkeeper_line}\n"
        "### Instructions\n"
        "1. Return exactly one answer per clip, using the clip's `item_id`.\n"
        "2. `cause_prompt_code: null` is the DEFAULT answer. Name a cause only when a clear, "
        "directly visible eligible tracked-team action caused the goal; do NOT guess or force a "
        "cause. Never name a code outside the clip's eligible list, an opponent action or the "
        "goal itself.\n"
        "3. Return `null` for:\n"
        f"{null_cases}"
        "4. Polarity: the cause has the polarity of its goal.\n"
        f"{_polarity_rules(requests)}"
        "5. `cause_offset_sec`: seconds from the START of the clip to the causing action; it "
        "must be before the goal moment. Null when there is no cause.\n"
        "6. `actor_bbox_normalized` and `actor_time_sec`: whenever `cause_prompt_code` is not "
        "null and the acting tracked player is visible, you MUST return "
        "`actor_bbox_normalized` as `[x1, y1, x2, y2]` fractions of the frame in [0.0, 1.0] "
        "with x1 < x2 and y1 < y2, drawn around that player, and `actor_time_sec` as the "
        "seconds from the START of the clip at which that player is inside the box. Both are "
        "null when `cause_prompt_code` is null or the actor is not visible.\n"
        "7. `confidence`: your certainty between 0.0 and 1.0; `reason`: one short sentence.\n"
        "8. Use BOTH the video and the audio (whistles) of each clip.\n"
    )
