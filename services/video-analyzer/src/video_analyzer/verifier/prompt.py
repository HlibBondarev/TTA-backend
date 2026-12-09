"""Prompt and response schema for the clip-based Pass 1 verifier."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, get_args

from video_analyzer.pass1.models import ActingTeam, GoalSide
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import GoalCue, StoppageReason
from video_analyzer.verifier.models import VerdictKind


@dataclass(frozen=True, slots=True)
class ClipDescriptor:
    """Everything the prompt says about one clip of a verification batch."""

    item_id: int
    is_anchor: bool
    label: str
    period_number: int
    candidate_offset_sec: float
    clip_duration_sec: float
    alternatives: tuple[EventDefinition, ...] = ()
    competing_labels: tuple[str, ...] = ()
    # Goal the tracked team defends in ``period_number`` per the resolved match orientation.
    resolved_defended_side: GoalSide | None = None
    # Largest forward ``retime`` offset of an anchor (``None``: the anchor cannot be re-timed).
    max_retime_offset_sec: float | None = None
    # A StoppageStart clip under a stoppage clock rule asks for ``stoppage_reason`` (#211).
    asks_stoppage_reason: bool = False
    # Reason Pass 1 claimed for the StoppageStart (``None``: not reported).
    claimed_stoppage_reason: StoppageReason | None = None
    # A goal clip asks for the post-goal ``goal_cues`` that confirm or reject the goal (#212).
    asks_goal_cues: bool = False


def build_verifier_response_schema(types_module: Any) -> Any:
    """Build a default-free Gemini response schema for one verification batch."""
    verdict_schema = types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "item_id": types_module.Schema(type=types_module.Type.INTEGER),
            "verdict": types_module.Schema(
                type=types_module.Type.STRING,
                enum=[kind.value for kind in VerdictKind],
            ),
            "relabel_prompt_code": types_module.Schema(
                type=types_module.Type.STRING,
                nullable=True,
            ),
            "retime_offset_sec": types_module.Schema(
                type=types_module.Type.NUMBER,
                nullable=True,
            ),
            "acting_team": types_module.Schema(
                type=types_module.Type.STRING,
                enum=list(get_args(ActingTeam)),
            ),
            "is_live_play": types_module.Schema(type=types_module.Type.BOOLEAN),
            "actor_cap_color": types_module.Schema(
                type=types_module.Type.STRING,
                nullable=True,
            ),
            "confidence": types_module.Schema(type=types_module.Type.NUMBER),
            "reason": types_module.Schema(type=types_module.Type.STRING, nullable=True),
            "stoppage_reason": types_module.Schema(
                type=types_module.Type.STRING,
                enum=[reason.value for reason in StoppageReason],
                nullable=True,
            ),
            "goal_cues": types_module.Schema(
                type=types_module.Type.ARRAY,
                items=types_module.Schema(
                    type=types_module.Type.STRING,
                    enum=[cue.value for cue in GoalCue],
                ),
                nullable=True,
            ),
            "actor_bbox_normalized": types_module.Schema(
                type=types_module.Type.ARRAY,
                items=types_module.Schema(type=types_module.Type.NUMBER),
                nullable=True,
            ),
            "actor_time_sec": types_module.Schema(type=types_module.Type.NUMBER, nullable=True),
        },
        required=[
            "item_id",
            "verdict",
            "acting_team",
            "is_live_play",
            "confidence",
            "stoppage_reason",
            "goal_cues",
            "actor_bbox_normalized",
            "actor_time_sec",
        ],
    )
    return types_module.Schema(
        type=types_module.Type.OBJECT,
        properties={
            "verdicts": types_module.Schema(
                type=types_module.Type.ARRAY,
                items=verdict_schema,
            )
        },
        required=["verdicts"],
    )


def build_clip_header(clip: ClipDescriptor) -> str:
    """Text placed right before a clip's video part so the model can match verdicts to clips."""
    kind = "TIME ANCHOR" if clip.is_anchor else "EVENT"
    lines = [
        f"Clip {clip.item_id} ({clip.clip_duration_sec:.1f}s long): candidate {kind} "
        f"{clip.label}, period {clip.period_number}, claimed at "
        f"{clip.candidate_offset_sec:.1f}s into this clip."
    ]
    lines.extend(_verdict_lines(clip))
    lines.extend(_stoppage_reason_lines(clip))
    lines.extend(_goal_cue_lines(clip))
    side_line = _side_line(clip)
    if side_line:
        lines.append(side_line)
    if clip.competing_labels:
        lines.append(
            "Another analysis window reported a competing label for the same moment: "
            + ", ".join(clip.competing_labels)
            + ". Decide which label (if any) is correct."
        )
    return " ".join(lines)


def _verdict_lines(clip: ClipDescriptor) -> list[str]:
    """The verdicts (and relabel targets) allowed for one clip."""
    if clip.is_anchor:
        if clip.max_retime_offset_sec is None:
            return ["Allowed verdicts: keep or drop."]
        return [
            "Allowed verdicts: keep, drop or retime (forward only, at most "
            f"{clip.max_retime_offset_sec:.1f}s after the claimed moment)."
        ]
    if not clip.alternatives:
        return ["No relabel targets are allowed for this clip (use keep or drop)."]
    options = ", ".join(
        f"`{alt.prompt_code}` ({alt.name}, {'POSITIVE' if alt.is_positive else 'NEGATIVE'})"
        for alt in clip.alternatives
    )
    return [
        f"Allowed relabel targets: {options}.",
        "Prefer `relabel` over `drop` when one of these targets matches the clip.",
    ]


def _stoppage_reason_lines(clip: ClipDescriptor) -> list[str]:
    """For a StoppageStart clip: the reason Pass 1 claimed and the request to report one."""
    if not clip.asks_stoppage_reason:
        return []
    lines = []
    if clip.claimed_stoppage_reason is not None:
        lines.append(
            f"Pass 1 claimed stoppage reason `{clip.claimed_stoppage_reason.value}` for this "
            "whistle."
        )
    lines.append(
        "Report `stoppage_reason` from the enum for what the whistle really was; a whistle that "
        "never stops the clock is not a stoppage."
    )
    return lines


def _goal_cue_lines(clip: ClipDescriptor) -> list[str]:
    """For a goal clip: the request to report the observed post-goal cues (#212)."""
    if not clip.asks_goal_cues:
        return []
    return [
        "This is a goal clip: set `goal_cues` to every post-goal cue you observe, from the "
        "enum (" + ", ".join(f"`{cue.value}`" for cue in GoalCue) + ")."
    ]


def _side_line(clip: ClipDescriptor) -> str | None:
    """The resolved match orientation of the clip's period (never a per-chunk Pass 1 guess)."""
    if clip.resolved_defended_side is None:
        return None
    defend = clip.resolved_defended_side
    attack = "right" if defend == "left" else "left"
    return (
        f"Resolved match orientation: in period {clip.period_number} the tracked team "
        f"defends the {defend.upper()} goal and attacks the {attack.upper()} goal."
    )


def _format_sport_rules(context: AnalysisContext) -> str:
    rule = context.profile.stoppage_clock_rule
    stoppage_blocks = rule.verifier_blocks() if rule is not None else ()
    blocks = (*context.profile.verifier_rules, *stoppage_blocks)
    return "\n\n".join(block.format() for block in blocks) + "\n" if blocks else ""


def build_verifier_prompt(context: AnalysisContext, clips: Sequence[ClipDescriptor]) -> str:
    """Build the batch instruction prompt (clips are attached as separate video parts)."""
    snapshot = context.snapshot
    hints = context.hints
    goalkeeper_color = context.profile.goalkeeper_cap_color
    goalkeeper_line = (
        f"- Goalkeepers wear {goalkeeper_color} caps regardless of their team.\n"
        if goalkeeper_color
        else ""
    )
    return (
        f"You are an expert {snapshot.sport.name} video and audio referee verifying "
        f"{len(clips)} short clip(s) cut around candidate detections.\n\n"
        "### Match Context\n"
        f"- Tracked team: {context.tracked_team.name} "
        f"(cap color hint: {hints.tracked_cap_color_hint or 'unknown'})\n"
        f"- Opponent team: {context.opponent_team.name} "
        f"(cap color hint: {hints.opponent_cap_color_hint or 'unknown'})\n"
        f"{goalkeeper_line}\n"
        "### Instructions\n"
        "1. Judge every clip independently and return exactly one verdict per clip, using the "
        "clip's `item_id`.\n"
        "2. `keep`: the candidate happened at the claimed moment, attributed to the tracked "
        "team (or a conceded event). `drop`: it did not happen, belongs to the opponent, or is "
        "a duplicate. `relabel`: the action happened but the label is wrong; set "
        "`relabel_prompt_code` to one of the clip's allowed relabel targets.\n"
        "3. Prefer `relabel` over `drop`: whenever one of the clip's allowed relabel targets "
        "describes what the clip shows, answer `relabel` with that target. Use `drop` only when "
        "no allowed label fits.\n"
        "4. Time anchors can be `keep` or `drop`; an anchor whose clip allows it can also be "
        "`retime`. Answer `retime` when the anchor really happens LATER in the clip than the "
        "claimed moment (for example the restart whistle comes after it) and set "
        "`retime_offset_sec` to the seconds between the claimed moment and the real one "
        "(positive, within the clip and the stated maximum). Never retime backwards.\n"
        "5. `acting_team`: `tracked`, `opponent` or `unknown` for the player credited with the "
        "final label (after any relabel).\n"
        "6. `is_live_play`: false when play is stopped at the claimed moment (timeout, goal "
        "restart, injury, review, between periods).\n"
        "7. `actor_cap_color`: the cap color of the acting player when visible, otherwise null.\n"
        "8. `confidence`: your certainty in the verdict between 0.0 and 1.0.\n"
        "9. Use BOTH the video and the audio (whistles, horns) of each clip.\n"
        "10. `goal_cues`: an array of the post-goal cues observed in a goal clip whose header "
        "asks for them; null for every other clip.\n"
        "11. `actor_bbox_normalized` and `actor_time_sec`: on every `relabel` (especially one "
        "that changes the acting player, such as a save that really was a steal or a conceded "
        "goal that really was a goal of the tracked team), and whenever you locate the acting "
        "player of the final label, give `actor_bbox_normalized` as `[x1, y1, x2, y2]` "
        "fractions of the frame in [0.0, 1.0] with x1 < x2 and y1 < y2, drawn around the acting "
        "player of the FINAL label, and `actor_time_sec` as the seconds from the START of the "
        "clip at which that player is inside the box. Return null for both when you are not "
        "relabeling and do not locate the actor, or when the actor is not visible.\n\n"
        f"{_format_sport_rules(context)}"
    )
