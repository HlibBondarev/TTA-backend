"""Hints at substitutions that nobody has entered, taken from the caps that the video shows (#285).

An event only goes to a player who is in the water by the entered presences. So when the cap of a
player on the bench is seen clearly, the event stays open, and the reviewer should learn why.
"""

from __future__ import annotations

from video_analyzer.pass2.cap_resolver import CapResolutionResult
from video_analyzer.pass2.color_constants import cap_color_rejected
from video_analyzer.pass2.roster_filter import role_allowed_caps
from video_analyzer.sport.profile import SportProfile
from video_analyzer.studio.active_roster import ActiveRoster, MatchMoment, PlayerStatus
from video_analyzer.studio.cap_readings import read_caps
from video_analyzer.studio.draft_entry import DraftEntry
from video_analyzer.studio.draft_models import (
    SOURCE_VISUAL,
    StudioDraftEvent,
    VisualSubstitutionHint,
    VisualSubstitutionHintReason,
)
from video_analyzer.studio.protocol_models import opposite_color

MIN_HINT_CONFIDENCE = 0.85
"""Confidence of a cap reading that is worth a hint."""


def visual_substitution_hint(
    entry: DraftEntry, roster: ActiveRoster, profile: SportProfile
) -> VisualSubstitutionHint | None:
    """Return a hint if the video clearly shows a player of the bench in an event.

    Args:
        entry: Event and its stored evidence.
        roster: Knows who was in the water at that moment.
        profile: Tells which events belong to goalkeepers.
    """
    event = entry.event
    if event.video_time_sec is None or not _is_read_from_caps(event, profile):
        return None
    moment = MatchMoment.of(event)
    team = roster.eligible(event.team_side, moment)
    allowed = role_allowed_caps(team, event.event_definition_id, profile)
    reading = read_caps(entry.evidence, allowed)
    if reading is None or not _is_clear(reading, event, profile):
        return None
    wearers = [item for item in team if item.number == reading.resolved_cap_number]
    if len(wearers) != 1:
        # The lineup may have a cap number twice; then the cap does not tell who was seen.
        return None
    (player,) = wearers
    if roster.status(event.team_side, player.id, moment) != PlayerStatus.ON_BENCH:
        return None
    return VisualSubstitutionHint(
        event_id=event.id,
        team_side=event.team_side,
        match_lineup_id=player.id,
        cap_number=player.number,
        period_number=event.period_number,
        video_time_sec=event.video_time_sec,
        event_name=event.event_name,
        cap_confidence=reading.confidence,
        reason=VisualSubstitutionHintReason.VISUAL_CAP_ON_BENCH,
        message=(
            f"The video shows cap {player.number} ({event.team_side}) in '{event.event_name}' at "
            f"{event.video_time_sec:.1f}s, but the player is on the bench by the entered "
            "presences. Check whether a substitution is missing."
        ),
    )


def _is_read_from_caps(event: StudioDraftEvent, profile: SportProfile) -> bool:
    """Tell whether the cap decides about the player, not the protocol or the role."""
    return (
        event.source == SOURCE_VISUAL
        and not event.is_team_event
        and not profile.is_strict_goalkeeper_event(event.event_definition_id)
    )


def _is_clear(reading: CapResolutionResult, event: StudioDraftEvent, profile: SportProfile) -> bool:
    """Tell whether the reading is certain and the cap has the color of the team."""
    is_goalkeeper = profile.is_goalkeeper_event(event.event_definition_id)
    keeper_color = profile.goalkeeper_cap_color if is_goalkeeper else None
    is_wrong_color = cap_color_rejected(
        reading.observed_cap_color,
        reading.tile_cap_colors,
        keeper_color or event.cap_color,
        opposite_color(event.cap_color),
    )
    return reading.confidence >= MIN_HINT_CONFIDENCE and not is_wrong_color
