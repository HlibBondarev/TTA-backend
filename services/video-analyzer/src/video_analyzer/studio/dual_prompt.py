"""Neutral Pass 1 prompt of Match Studio: cap colors and goals instead of "our team"."""

from __future__ import annotations

from collections.abc import Sequence

from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.schemas.request import MatchStudioSnapshot
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import PromptRuleBlock, SportProfile
from video_analyzer.studio.match_clock import MatchPeriods
from video_analyzer.studio.physical_actions import ACTION_RULES, PhysicalAction

_RULES: tuple[PromptRuleBlock, ...] = (
    PromptRuleBlock(
        title="Teams And Goals",
        rules=(
            "One team wears WHITE caps, the other one BLUE (dark) caps. Describe what you see. "
            "Never call a team home, guest, ours or theirs.",
            "The goalkeepers of BOTH teams wear RED caps. For an action of a goalkeeper set "
            "`acting_cap_color` to the color of the field players of that goalkeeper's team.",
            "Report once per clip in `white_attack_direction` which goal the WHITE team attacks: "
            "`left`, `right` or `unknown`. The BLUE team attacks the other one.",
            "Set `goal_side` to the goal nearest to the action as seen in the frame, `left` or "
            "`right`, or to null when the action is not near a goal.",
        ),
    ),
    PromptRuleBlock(
        title="One Action, One Event",
        rules=(
            "Report every action ONCE, from the view of the acting player named in the catalog. "
            "Never add a second event for the other team: no conceded goal, no save, no block, "
            "no lost sprint and no earned penalty.",
            "A shot has exactly one outcome. A ball that crosses the goal line is a `GOAL`, also "
            "after touching the goalpost, the crossbar or a player.",
            "Without a goal, the first thing that stopped the ball decides: a field player "
            "(`SHOT_BLOCKED`), the goalkeeper (`SHOT_SAVED`), the goalpost or crossbar "
            "(`SHOT_POST`) or nothing (`SHOT_MISSED`).",
            "`SHOT_SAVED` needs a visible touch of the goalkeeper. A rebound from the goalpost or "
            "crossbar without such a touch is a `SHOT_POST`.",
            "A `GOAL` needs proof that the ball crossed the line: the ball lies in the net, the "
            "referee signals a goal, or both teams swim back to their own halves. When play goes "
            "on after the shot, it was no goal.",
        ),
    ),
    PromptRuleBlock(
        title="Timestamps",
        rules=(
            "Timestamp every shot, goal and penalty throw at BALL RELEASE: the moment the hand "
            "of the shooter lets go of the ball. Never use the later save, block, rebound, net "
            "impact or whistle.",
            "Timestamp exclusions, penalty fouls, red cards and timeouts at the referee whistle.",
            "Timestamp a sprint when the winner touches the ball, and every other action when "
            "the acting player performs it.",
        ),
    ),
    PromptRuleBlock(
        title="Fouls",
        rules=(
            "An exclusion is a LONG referee whistle with an arm pointing to the re-entry corner; "
            "the excluded player swims to the re-entry area beside the goal line of their own "
            "team. `acting_cap_color` is the color of that player.",
            "An ordinary foul with a free throw is not an exclusion: do not report it.",
            "An exclusion never stops the clock: play goes on with one player fewer.",
        ),
    ),
    PromptRuleBlock(
        title="Places",
        rules=(
            "`location_x` and `location_y` tell where in the pool the acting player was, in "
            "percent and from the view of the ACTING team. `location_x` is 0 at the goal line "
            "that this team defends and 100 at the goal line that it attacks, whichever side of "
            "the frame that is: a shot from close range has a `location_x` of about 90. "
            "`location_y` is 0 at the left and 100 at the right side of the pool for a swimmer "
            "who faces the attacked goal.",
            "For shots, goals and penalty throws `shot_target_x` and `shot_target_y` tell where "
            "the ball reached the goal, as seen from the field: `shot_target_x` is 0.0 at the "
            "left post, 0.5 in the middle and 1.0 at the right post; `shot_target_y` is 0.0 at "
            "the water and 1.0 at the crossbar. A ball that goes wide or over the goal has a "
            "value below 0.0 or above 1.0. Use null for every other action.",
            "A careful estimate is enough. Always give both values of a pair, or null for both "
            "when the place cannot be seen.",
        ),
    ),
    PromptRuleBlock(
        title="Dead Time",
        rules=(
            "Do NOT report actions during dead time: between a goal and the restart, during a "
            "timeout or a technical delay, and between periods. Only a penalty throw counts "
            "while the clock is stopped.",
        ),
    ),
)


def build_dual_prompt(
    snapshot: MatchStudioSnapshot,
    profile: SportProfile,
    actions: Sequence[EventDefinition],
    periods: MatchPeriods,
    chunk: VideoChunk,
) -> str:
    """Build the instructions for one chunk of the review video.

    Args:
        snapshot: Supplies the rules of the match; no team or player name is quoted.
        profile: Supplies the audio cues, the time anchor cues and the stoppage rules.
        actions: Catalog made by :func:`~.physical_actions.build_action_catalog`.
        periods: Tells which periods the chunk shows.
        chunk: Part of the review video.
    """
    configuration = snapshot.sport_configuration
    text = profile.pass1_text
    duration = f"{max(0.0, chunk.end_sec - chunk.start_sec):.3f}".rstrip("0").rstrip(".")
    clock_rule = profile.stoppage_clock_rule
    blocks = (*_RULES, *(clock_rule.pass1_blocks() if clock_rule is not None else ()))
    return "\n\n".join(
        (
            f"You are an expert {snapshot.sport.name} video and audio analyst.\n"
            "Watch this clip and report the actions of BOTH teams and the time anchors of the "
            "match clock.",
            "### Match Configuration\n"
            f"- Periods: {configuration.periods_count} x "
            f"{configuration.period_duration_minutes} minutes of play time\n"
            f"- {text.active_players_label}: {configuration.active_players_limit}\n"
            "- Cap colors: WHITE against BLUE, goalkeepers RED\n"
            f"- Clip duration: {duration}s\n"
            f"{_clip_lines(periods, chunk)}",
            "### Critical Rules\n"
            "1. ALWAYS return `time_sec` in seconds from the START of THIS clip (0.0 is the first "
            f"frame, valid range 0.0 to {duration}).\n"
            "2. ALWAYS use an `action` code from the catalog below. Never invent codes.\n"
            f"3. Use BOTH the picture AND the sound {text.audio_cues} to find the exact time.\n"
            "4. `actor_bbox_normalized` is REQUIRED whenever the acting player is visible: "
            "`[x1, y1, x2, y2]` as fractions of the frame width and height in `[0.0, 1.0]`, with "
            "x1 < x2 and y1 < y2. Use null only when the player cannot be seen.\n"
            "5. `secondary_actor_bbox_normalized` is the box of the second player where the "
            "catalog names one, otherwise null.\n"
            "6. `acting_cap_color` is `white` or `blue`; use `unknown` only when the caps cannot "
            "be told apart.\n"
            f"7. Report `time_anchors` of the types `PeriodStart` ({text.period_start_cue}), "
            f"`PeriodEnd` ({text.period_end_cue}), `StoppageStart` ({text.stoppage_start_cue}) "
            f"and `StoppageEnd` ({text.stoppage_end_cue}).",
            *(block.format() for block in blocks),
            "### Action Catalog\n" + "\n".join(_action_line(action) for action in actions),
        )
    )


def _clip_lines(periods: MatchPeriods, chunk: VideoChunk) -> str:
    """Tell which period the clip shows and where the recording was interrupted."""
    spans = [
        span
        for span in periods.spans
        if span.start_sec < chunk.end_sec and span.end_sec > chunk.start_sec
    ]
    first, *others = spans or [periods.at(chunk.start_sec)]
    lines = [f"- The clip starts in period {first.period_number}"]
    lines.extend(
        f"- At {span.start_sec - chunk.start_sec:.1f}s the recording of period "
        f"{span.period_number} begins"
        for span in others
    )
    lines.extend(
        f"- At {join - chunk.start_sec:.1f}s the recording was interrupted; play may have gone "
        "on in between, so never report an anchor or an action because of the cut"
        for span in spans
        for join in span.joins_between(chunk.start_sec, chunk.end_sec)
    )
    return "\n".join(lines)


def _action_line(action: EventDefinition) -> str:
    """Describe one action; the duration of its penalty comes from the match snapshot."""
    rule = ACTION_RULES[PhysicalAction(action.prompt_code)]
    seconds = action.penalty_duration_seconds
    duration = f" ({seconds}s)" if seconds is not None else ""
    second = f"; second player: {rule.secondary}" if rule.secondary else ""
    return f"- `{action.prompt_code}`: {rule.description}{duration}{second}"
