"""Per-period pruning of stoppage anchors left unpaired after anchors were dropped.

Used after verification (dropped anchors) and again after chronological period segmentation
(re-timed periods), so a stoppage endpoint can never pair with one from another period.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.schemas.draft import TimeAnchorType


def prune_orphan_stoppage_ends(
    anchors: Sequence[Pass1AnchorCandidate],
) -> tuple[list[Pass1AnchorCandidate], list[str]]:
    """Remove ``StoppageEnd`` anchors left without a preceding ``StoppageStart`` in the period.

    Dropping a stoppage start during verification must not leave a dangling end behind.
    """
    by_period: dict[int, list[Pass1AnchorCandidate]] = defaultdict(list)
    for anchor in anchors:
        by_period[anchor.period_number].append(anchor)

    orphans: set[int] = set()
    for period_anchors in by_period.values():
        open_start = False
        for anchor in sorted(period_anchors, key=lambda a: (a.video_time_sec, a.type.value)):
            if anchor.type == TimeAnchorType.STOPPAGE_START:
                open_start = True
            elif anchor.type == TimeAnchorType.STOPPAGE_END:
                if not open_start:
                    orphans.add(id(anchor))
                open_start = False

    warnings = [
        f"Removed orphan StoppageEnd at {anchor.video_time_sec}s (period "
        f"{anchor.period_number}) after verification."
        for anchor in anchors
        if id(anchor) in orphans
    ]
    return [anchor for anchor in anchors if id(anchor) not in orphans], warnings


def prune_superseded_stoppage_starts(
    anchors: Sequence[Pass1AnchorCandidate],
) -> tuple[list[Pass1AnchorCandidate], list[str]]:
    """Remove ``StoppageStart`` anchors left unpaired before a later ``StoppageStart``.

    Reconciliation emits alternating start/end pairs, so a start directly followed by another
    start (same period, no end between) lost its end during verification. Keeping it would let it
    bridge live play up to the later stoppage's end, so it is removed.
    """
    by_period: dict[int, list[Pass1AnchorCandidate]] = defaultdict(list)
    for anchor in anchors:
        if anchor.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END):
            by_period[anchor.period_number].append(anchor)

    superseded: set[int] = set()
    for period_anchors in by_period.values():
        previous_start: Pass1AnchorCandidate | None = None
        for anchor in sorted(period_anchors, key=lambda a: (a.video_time_sec, a.type.value)):
            if anchor.type == TimeAnchorType.STOPPAGE_START:
                if previous_start is not None:
                    superseded.add(id(previous_start))
                previous_start = anchor
            else:
                previous_start = None

    warnings = [
        f"Removed unpaired StoppageStart at {anchor.video_time_sec}s (period "
        f"{anchor.period_number}) superseded by a later start after verification."
        for anchor in anchors
        if id(anchor) in superseded
    ]
    return [anchor for anchor in anchors if id(anchor) not in superseded], warnings
