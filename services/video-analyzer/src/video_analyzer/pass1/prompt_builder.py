"""Prompt builder for Pass 1 VLM analysis (sport wording comes from the SportProfile)."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.chunk_context import Pass1ChunkContext, hinted_defended_sides
from video_analyzer.pass1.models import GoalSide
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import PromptRuleBlock, SportProfile


def _format_definition_line(definition: EventDefinition, profile: SportProfile) -> str:
    penalty = (
        f" ({definition.penalty_duration_seconds}s)" if definition.penalty_duration_seconds else ""
    )
    # The prompt times every shot at the ball release, which a save does not have (#285).
    is_shot = definition.is_shot and not profile.is_shot_stop_event(definition.event_definition_id)
    return (
        f"- `{definition.prompt_code}` | name={definition.name} | short={definition.short_name} "
        f"| polarity={'POSITIVE' if definition.is_positive else 'NEGATIVE'} "
        f"| isShot={str(is_shot).lower()} | score={definition.score} "
        f"| foulImpact={definition.foul_impact}{penalty}"
    )


def _polarity_example(catalog: Sequence[EventDefinition], profile: SportProfile) -> str:
    """Quote the profile's opposite-polarity example pair when both ids are in the catalog."""
    pair = profile.polarity_example_ids
    if pair is None:
        return ""
    by_id = {definition.event_definition_id: definition for definition in catalog}
    positive, negative = by_id.get(pair[0]), by_id.get(pair[1])
    if positive is None or negative is None:
        return ""
    return (
        f" (for example `{positive.prompt_code}` ({positive.name}, POSITIVE) vs "
        f"`{negative.prompt_code}` ({negative.name}, NEGATIVE))"
    )


_SIDES: tuple[GoalSide, GoalSide] = ("left", "right")


def _other_side(side: GoalSide) -> GoalSide:
    return _SIDES[1] if side == _SIDES[0] else _SIDES[0]


def _period_line(chunk: VideoChunk, chunk_context: Pass1ChunkContext | None) -> str:
    hint = chunk_context.period if chunk_context is not None else None
    if hint is None:
        return "- Period: unknown in advance; decide `period_number` from the clip itself."
    if hint.is_exact_for(chunk):
        return (
            f"- Period: this clip starts in period {hint.period_number} (from the time anchors "
            "of earlier clips); a new period may still start inside the clip."
        )
    return (
        f"- Period: earlier clips, analysed up to {hint.known_until_sec:.1f}s, were in period "
        f"{hint.period_number}; this clip starts in period {hint.period_number} or a later one."
    )


def _orientation_lines(
    context: AnalysisContext, chunk: VideoChunk, chunk_context: Pass1ChunkContext | None
) -> list[str]:
    sides = hinted_defended_sides(context)
    if sides is None:
        return [
            "- Match orientation: not resolved in advance; report `tracked_attack_direction` "
            "from what this clip shows."
        ]
    by_side = {
        side: ", ".join(str(number) for number, defended in sides.items() if defended == side)
        for side in _SIDES
    }
    summary = " and ".join(
        f"the {side.upper()} goal in period(s) {periods}"
        for side, periods in by_side.items()
        if periods
    )
    lines = [f"- Resolved match orientation (authoritative): the tracked team defends {summary}."]
    hint = chunk_context.period if chunk_context is not None else None
    defended = sides.get(hint.period_number) if hint is not None else None
    if hint is not None and defended is not None and hint.is_exact_for(chunk):
        lines.append(
            f"- In period {hint.period_number} the tracked team defends the "
            f"{defended.upper()} goal and attacks the {_other_side(defended).upper()} goal."
        )
    return lines


def _clip_context_block(
    context: AnalysisContext, chunk: VideoChunk, chunk_context: Pass1ChunkContext | None
) -> str:
    lines = [
        "### Clip Context",
        f"- Absolute position: this clip covers {chunk.start_sec:.1f}s to {chunk.end_sec:.1f}s "
        "of the full match video. Use it only to place the clip in the match; `time_sec` stays "
        "relative to the clip start.",
        _period_line(chunk, chunk_context),
        *_orientation_lines(context, chunk, chunk_context),
    ]
    return "\n".join(lines) + "\n\n"


def _format_rule_blocks(blocks: Sequence[PromptRuleBlock]) -> str:
    sections = [block.format() for block in blocks]
    return "\n\n".join(sections) + "\n\n" if sections else ""


def _sport_rule_blocks(profile: SportProfile) -> tuple[PromptRuleBlock, ...]:
    """The profile's Pass 1 rule blocks, then its stoppage clock rule blocks (#211)."""
    rule = profile.stoppage_clock_rule
    return (*profile.pass1_rules, *(rule.pass1_blocks() if rule is not None else ()))


class Pass1PromptBuilder:
    """Constructs deterministic Pass 1 prompts anchored to exact internal promptCodes.

    Only the event catalog, team names, runtime cap-color hints and scalar rule values are
    interpolated. Raw SVG (``playground`` / ``shotMap``) is deliberately never read here.
    """

    def build_chunk_prompt(
        self,
        context: AnalysisContext,
        chunk: VideoChunk,
        chunk_context: Pass1ChunkContext | None = None,
    ) -> str:
        """Build the Pass 1 instruction prompt for a single overlapping chunk.

        Args:
            context: Per-job analysis context.
            chunk: The chunk to analyse; its absolute time range is stated in the prompt.
            chunk_context: Expected period from earlier chunks (``None``: unknown).
        """
        snapshot = context.snapshot
        cfg = snapshot.sport_configuration
        text = context.profile.pass1_text
        tracked = context.tracked_team
        opponent = context.opponent_team

        tracked_caps = context.hints.tracked_cap_color_hint or "unknown"
        opponent_caps = context.hints.opponent_cap_color_hint or "unknown"
        chunk_duration = max(
            Decimal("0.0"),
            Decimal(str(chunk.end_sec)) - Decimal(str(chunk.start_sec)),
        )
        chunk_duration_str = f"{chunk_duration:f}"
        definitions_block = "\n".join(
            _format_definition_line(d, context.profile) for d in context.detectable_events
        )

        return (
            f"You are an expert {snapshot.sport.name} video and audio analyst.\n"
            "Analyze this video chunk and detect ONLY events attributable to the TRACKED TEAM "
            f"{text.conceded_events_clause}"
            "and match timeline anchors.\n\n"
            "### Match Configuration\n"
            f"- Sport: {snapshot.sport.name} ({snapshot.sport.short_name})\n"
            f"- Periods: {cfg.periods_count} periods x {cfg.period_duration_minutes} minutes "
            f"(usesCleanTime={str(cfg.uses_clean_time).lower()})\n"
            f"- {text.active_players_label}: {cfg.active_players_limit}\n"
            f"- Tracked Team ({context.tracked_side}): {tracked.name} "
            f"(cap color hint: {tracked_caps})\n"
            f"- Opponent Team ({context.opponent_side}): {opponent.name} "
            f"(cap color hint: {opponent_caps})\n"
            f"- Clip duration: {chunk_duration_str}s\n\n"
            "### Critical Rules\n"
            "1. ALWAYS return `time_sec` in seconds relative to the START of THIS clip "
            f"(0.0 is the first frame, valid range 0.0 to {chunk_duration_str}). NEVER use "
            "the time in the full match video.\n"
            "2. ALWAYS identify actions using the exact `promptCode` from the catalog below. "
            "NEVER invent codes or confuse positive vs negative definitions with the same name"
            f"{_polarity_example(context.detectable_events, context.profile)}.\n"
            f"3. Use BOTH visual action AND audio cues {text.audio_cues} to pinpoint "
            "timestamps.\n"
            "4. `actor_bbox_normalized` is REQUIRED for every event whenever the acting "
            "player is visible in the frame at the event moment: provide `[x1, y1, x2, y2]` as "
            "fractions of the frame width/height in `[0.0, 1.0]` (not pixels, not 0-1000) with "
            "x1 < x2 and y1 < y2, around the acting player. Use null only when the actor is "
            "truly not visible.\n"
            f"5. Detect `time_anchors` using types `PeriodStart` ({text.period_start_cue}), "
            f"`PeriodEnd` ({text.period_end_cue}), `StoppageStart` ({text.stoppage_start_cue}), "
            f"and `StoppageEnd` ({text.stoppage_end_cue}).\n"
            "6. Set `acting_team` for every event to `tracked`, `opponent` or `unknown`, and "
            "`tracked_attack_direction` once per clip (`left`, `right` or `unknown`).\n"
            "7. Set `goal_side` for every event to the absolute goal nearest the action "
            "(`left` or `right` as seen in the frame), or null when it is not near a goal.\n\n"
            f"{_clip_context_block(context, chunk, chunk_context)}"
            f"{_format_rule_blocks(_sport_rule_blocks(context.profile))}"
            "### Event Definition Catalog (`promptCode`)\n"
            f"{definitions_block}\n"
        )
