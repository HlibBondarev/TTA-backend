"""Event-role roster filter shared by cap OCR and lineup resolution (#210).

A goalkeeper event can only be performed by a goalkeeper and any other event is read from the
field players, so the roster a cap reading may resolve to depends on the event. Filtering it
before the OCR prompt and again in the lineup matcher stops a goalkeeper cap (for example ``#13``
on a ``Sprint Won``) from ever becoming the actor of a field event.
"""

from __future__ import annotations

from collections.abc import Sequence

from video_analyzer.schemas.request import LineupEntry
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import SportProfile


def role_filtered_lineup(
    lineup: Sequence[LineupEntry],
    event_definition_id: EventDefinitionId,
    profile: SportProfile,
) -> list[LineupEntry]:
    """Lineup entries whose role fits the event, in lineup order.

    Goalkeeper events (``profile.is_goalkeeper_event``, which includes ``Goalkeeper Error``)
    keep only goalkeepers; every other event keeps only non-goalkeepers. When that leaves no
    entry (no goalkeeper in the lineup, or only goalkeepers) the full lineup is returned, so
    the roster is never empty. A sport profile without goalkeeper events is never restricted:
    nothing would be left for a player whom the database marks as a goalkeeper.

    Exclusion-class events (``profile.goalkeeper_exclusion_event_ids``) keep the full lineup: a
    goalkeeper can be excluded, and the goalkeeper attribution (#180, #201) relies on resolving
    that exclusion to the goalkeeper to send its later saves and conceded goals to review.
    """
    if (
        not profile.goalkeeper_event_ids
        or event_definition_id in profile.goalkeeper_exclusion_event_ids
    ):
        return list(lineup)
    wants_goalkeeper = profile.is_goalkeeper_event(event_definition_id)
    role_entries = [
        entry for entry in lineup if profile.is_goalkeeper_entry(entry) == wants_goalkeeper
    ]
    return role_entries or list(lineup)


def role_allowed_caps(
    lineup: Sequence[LineupEntry],
    event_definition_id: EventDefinitionId,
    profile: SportProfile,
) -> list[int]:
    """Sorted unique cap numbers a cap reading may resolve to for the event."""
    entries = role_filtered_lineup(lineup, event_definition_id, profile)
    return sorted({entry.number for entry in entries})
