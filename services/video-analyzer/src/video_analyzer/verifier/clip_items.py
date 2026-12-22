"""Verification items: one clip per candidate, with its window, retime bound, priority and tier."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from video_analyzer.pass1.models import (
    LabelConflictGroup,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.pass1.stoppage_plausibility import (
    StoppageRules,
    possibly_early_stoppage_ends,
)
from video_analyzer.sport.profile import ClipWindow, SportProfile

# A re-timed anchor stays this far before the next submitted anchor.
RETIME_NEXT_ANCHOR_GAP_SEC: float = 0.5


@dataclass(slots=True)
class ClipItem:
    """One candidate (event or anchor) queued for verification."""

    item_id: int
    window: ClipWindow
    event: Pass1EventCandidate | None = None
    anchor: Pass1AnchorCandidate | None = None
    # Latest time a retime verdict may move the anchor to; ``None`` when it cannot be re-timed.
    retime_latest_sec: float | None = None
    # Sent even above the candidate cap (a possibly early StoppageEnd).
    always_send: bool = False

    @property
    def is_anchor(self) -> bool:
        return self.anchor is not None

    @property
    def time_sec(self) -> float:
        if self.anchor is not None:
            return self.anchor.video_time_sec
        assert self.event is not None
        return self.event.video_time_sec

    @property
    def pre_sec(self) -> float:
        return self.window.pre_sec

    @property
    def post_sec(self) -> float:
        return self.window.post_sec

    @property
    def clip_start_sec(self) -> float:
        return max(0.0, self.time_sec - self.pre_sec)

    @property
    def clip_end_sec(self) -> float:
        return self.time_sec + self.post_sec


def build_items(
    profile: SportProfile,
    events: Sequence[Pass1EventCandidate],
    anchors: Sequence[Pass1AnchorCandidate],
    duration_sec: float | None = None,
) -> list[ClipItem]:
    """Anchors first (they define dead time), then events, each with a stable item id.

    Each item carries its profile clip window, its retime bound (anchors of a re-timeable type,
    never past ``duration_sec`` when the video duration is known) and whether it must be sent
    above the candidate cap.
    """
    early_ends = {
        id(end) for end in possibly_early_stoppage_ends(anchors, StoppageRules.for_profile(profile))
    }
    items = [
        ClipItem(
            item_id=0,
            window=profile.verifier_anchor_window(anchor.type),
            anchor=anchor,
            retime_latest_sec=_retime_latest_sec(profile, anchor, anchors, duration_sec),
            always_send=id(anchor) in early_ends,
        )
        for anchor in anchors
    ]
    items += [
        ClipItem(
            item_id=0,
            window=profile.verifier_event_window(event.definition.event_definition_id),
            event=event,
        )
        for event in events
    ]
    for index, item in enumerate(items, start=1):
        item.item_id = index
    return items


def select_items(items: Sequence[ClipItem], limit: int) -> tuple[list[ClipItem], list[ClipItem]]:
    """Split ``items`` into the ones sent (the first ``limit`` plus every always-sent item) and
    the skipped rest, both in input order."""
    selected: list[ClipItem] = []
    skipped: list[ClipItem] = []
    for index, item in enumerate(items):
        (selected if index < limit or item.always_send else skipped).append(item)
    return selected, skipped


def conflicting_event_ids(conflict_groups: Sequence[LabelConflictGroup]) -> frozenset[int]:
    """``id()`` of every candidate that belongs to a Pass 1 label-conflict group."""
    return frozenset(id(member) for group in conflict_groups for member in group.candidates)


def requires_strong_verifier(
    item: ClipItem, profile: SportProfile, conflict_ids: frozenset[int]
) -> bool:
    """True when ``item`` must be judged by the strong verifier model.

    Goal-role events (scored and conceded) and events with a competing label need the strong
    model; every anchor and every other event is routine and may go to the fast tier.

    Args:
        item: The clip item to route.
        profile: Supplies the goal-role event definitions.
        conflict_ids: Members of the label-conflict groups (:func:`conflicting_event_ids`).
    """
    if item.event is None:
        return False
    is_goal = item.event.definition.event_definition_id in profile.goal_event_ids
    return is_goal or id(item.event) in conflict_ids


def split_by_tier(
    items: Sequence[ClipItem],
    profile: SportProfile,
    conflict_groups: Sequence[LabelConflictGroup],
) -> tuple[list[ClipItem], list[ClipItem]]:
    """Split ``items`` into ``(strong, fast)`` tier items, both in input order.

    The verifier and the clip budget estimate share this split, so they cannot drift apart.
    """
    conflict_ids = conflicting_event_ids(conflict_groups)
    strong: list[ClipItem] = []
    fast: list[ClipItem] = []
    for item in items:
        if requires_strong_verifier(item, profile, conflict_ids):
            strong.append(item)
        else:
            fast.append(item)
    return strong, fast


def _retime_latest_sec(
    profile: SportProfile,
    anchor: Pass1AnchorCandidate,
    anchors: Sequence[Pass1AnchorCandidate],
    duration_sec: float | None,
) -> float | None:
    """Latest retime target: within the profile maximum, the clip, before the next anchor and
    inside the video; ``None`` when no forward target fits (a retime is then rejected)."""
    if anchor.type not in profile.verifier_retime_anchor_types:
        return None
    claimed = anchor.video_time_sec
    next_anchor = min(
        (other.video_time_sec for other in anchors if other.video_time_sec > claimed),
        default=float("inf"),
    )
    latest = min(
        claimed + profile.verifier_max_retime_sec,
        claimed + profile.verifier_anchor_window(anchor.type).post_sec,
        next_anchor - RETIME_NEXT_ANCHOR_GAP_SEC,
        float("inf") if duration_sec is None else duration_sec,
    )
    # Full precision: rounding could lift the ceiling past a fractional video duration.
    return latest if latest > claimed >= 0.0 else None
