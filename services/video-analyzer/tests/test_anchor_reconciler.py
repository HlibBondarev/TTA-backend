"""Tests for Pass 1 time-anchor reconciliation and normalization invariants."""

from __future__ import annotations

from pathlib import Path

from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.anchor_reconciler import AnchorReconciler, _StoppageInterval
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1ChunkResult, Pass1RawAnchor
from video_analyzer.schemas.draft import TimeAnchorType


def test_anchor_reconciler_collapses_duplicate_period_boundaries_and_pairs_stoppages(
    tmp_path: Path,
) -> None:
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=120.0, path=tmp_path / "c0.mp4")
    chunk1 = VideoChunk(index=1, start_sec=105.0, end_sec=240.0, path=tmp_path / "c1.mp4")

    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=10.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.92
            ),
            Pass1RawAnchor(
                time_sec=30.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.80
            ),
            Pass1RawAnchor(
                time_sec=60.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=75.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.90
            ),
        ]
    )
    res1 = Pass1ChunkResult(
        time_anchors=[
            # Dangling StoppageStart with no matching StoppageEnd before PeriodEnd
            Pass1RawAnchor(
                time_sec=45.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.85
            ),
            Pass1RawAnchor(
                time_sec=110.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
            ),
        ]
    )

    reconciled, warnings = AnchorReconciler().reconcile(
        chunk_results=[(chunk0, res0), (chunk1, res1)],
        total_duration_sec=240.0,
    )

    types = [a.type for a in reconciled]
    assert types.count(TimeAnchorType.PERIOD_START) == 1
    assert types.count(TimeAnchorType.PERIOD_END) == 1
    assert types == [
        TimeAnchorType.PERIOD_START,
        TimeAnchorType.STOPPAGE_START,
        TimeAnchorType.STOPPAGE_END,
        TimeAnchorType.PERIOD_END,
    ]
    assert reconciled[0].video_time_sec == 10.0
    assert reconciled[-1].video_time_sec == 215.0
    assert any("collapsed 2 PeriodStart" in w for w in warnings)
    assert any("dropped unpaired StoppageStart" in w for w in warnings)


def test_anchor_reconciler_splits_an_end_before_a_start_into_consecutive_periods(
    tmp_path: Path,
) -> None:
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=120.0, path=tmp_path / "c0.mp4")
    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=80.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=40.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
            ),
        ]
    )

    reconciled, warnings = AnchorReconciler().reconcile(
        chunk_results=[(chunk0, res0)],
        total_duration_sec=120.0,
    )

    # Raw labels are ignored: the earlier PeriodEnd closes one period, the PeriodStart opens
    # the next, so nothing is inverted and nothing needs review.
    assert [(a.period_number, a.type, a.video_time_sec) for a in reconciled] == [
        (1, TimeAnchorType.PERIOD_END, 40.0),
        (2, TimeAnchorType.PERIOD_START, 80.0),
    ]
    assert not any(a.needs_review for a in reconciled)
    assert not any("was not after PeriodStart" in w for w in warnings)


def test_anchor_reconciler_ignores_out_of_range_chunk_offsets(tmp_path: Path) -> None:
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=120.0, path=tmp_path / "c0.mp4")
    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=5.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=150.0,  # exceeds chunk duration 120.0s
                period_number=1,
                type=TimeAnchorType.PERIOD_END,
                confidence=0.95,
            ),
        ]
    )

    reconciled, warnings = AnchorReconciler().reconcile(
        chunk_results=[(chunk0, res0)],
        total_duration_sec=240.0,
    )

    assert len(reconciled) == 1
    assert reconciled[0].type == TimeAnchorType.PERIOD_START
    assert any("out-of-range" in w for w in warnings)


def test_anchor_reconciler_preserves_distinct_stoppages_and_avoids_cross_pairing(
    tmp_path: Path,
) -> None:
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=120.0, path=tmp_path / "c0.mp4")
    chunk1 = VideoChunk(index=1, start_sec=105.0, end_sec=225.0, path=tmp_path / "c1.mp4")

    # Two distinct close stoppages ([60..61] and [62..63]) in chunk0, overlap stoppage [110..112]
    # observed in both chunks, plus a true cross-chunk stoppage (Start 118 in c0 -> End 130 in c1)
    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=5.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=60.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=61.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=62.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=63.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=110.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.80
            ),
            Pass1RawAnchor(
                time_sec=112.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.80
            ),
            Pass1RawAnchor(
                time_sec=118.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.90
            ),
        ]
    )
    res1 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=5.4,  # abs = 110.4s (higher-conf observation of [110..112])
                period_number=1,
                type=TimeAnchorType.STOPPAGE_START,
                confidence=0.95,
            ),
            Pass1RawAnchor(
                time_sec=7.3,  # abs = 112.3s
                period_number=1,
                type=TimeAnchorType.STOPPAGE_END,
                confidence=0.95,
            ),
            Pass1RawAnchor(
                time_sec=25.0,  # abs = 130.0s (pairs with chunk0's 118.0s start)
                period_number=1,
                type=TimeAnchorType.STOPPAGE_END,
                confidence=0.92,
            ),
            Pass1RawAnchor(
                time_sec=100.0,  # abs = 205.0s
                period_number=1,
                type=TimeAnchorType.PERIOD_END,
                confidence=0.95,
            ),
        ]
    )

    reconciled, warnings = AnchorReconciler(merge_window_sec=3.0).reconcile(
        chunk_results=[(chunk0, res0), (chunk1, res1)],
        total_duration_sec=240.0,
    )

    assert warnings == []
    stoppages = [
        (a.type, a.video_time_sec)
        for a in reconciled
        if a.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
    ]
    assert stoppages == [
        (TimeAnchorType.STOPPAGE_START, 60.0),
        (TimeAnchorType.STOPPAGE_END, 61.0),
        (TimeAnchorType.STOPPAGE_START, 62.0),
        (TimeAnchorType.STOPPAGE_END, 63.0),
        (TimeAnchorType.STOPPAGE_START, 110.4),
        (TimeAnchorType.STOPPAGE_END, 112.3),
        (TimeAnchorType.STOPPAGE_START, 118.0),
        (TimeAnchorType.STOPPAGE_END, 130.0),
    ]


def test_anchor_reconciler_keeps_full_match_boundaries_that_share_one_raw_label(
    tmp_path: Path,
) -> None:
    # v3 regression: every boundary came back labelled period 1 and the label-based grouping
    # collapsed them into one 9.0-1784.5s period.
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=1800.0, path=tmp_path / "c0.mp4")
    boundaries = [
        (9.0, TimeAnchorType.PERIOD_START),
        (543.0, TimeAnchorType.PERIOD_END),
        (560.5, TimeAnchorType.PERIOD_START),
        (1156.5, TimeAnchorType.PERIOD_END),
        (1163.5, TimeAnchorType.PERIOD_START),
        (1784.5, TimeAnchorType.PERIOD_END),
    ]
    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(time_sec=time_sec, period_number=1, type=kind, confidence=0.95)
            for time_sec, kind in boundaries
        ]
    )

    reconciled, warnings = AnchorReconciler().reconcile(
        chunk_results=[(chunk0, res0)],
        total_duration_sec=1800.0,
    )

    assert [(a.period_number, a.video_time_sec) for a in reconciled] == [
        (1, 9.0),
        (1, 543.0),
        (2, 560.5),
        (2, 1156.5),
        (3, 1163.5),
        (3, 1784.5),
    ]
    assert not any("collapsed" in w for w in warnings)


def test_anchor_reconciler_preserves_cross_chunk_unpaired_stoppage_pairs(
    tmp_path: Path,
) -> None:
    # Case 1: Unpaired endpoints across three overlapping chunks
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=30.0, path=tmp_path / "c0.mp4")
    chunk1 = VideoChunk(index=1, start_sec=8.0, end_sec=20.0, path=tmp_path / "c1.mp4")
    chunk2 = VideoChunk(index=2, start_sec=10.0, end_sec=40.0, path=tmp_path / "c2.mp4")

    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=2.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=10.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.80
            ),
        ]
    )
    res1 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=3.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=4.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.95
            ),
        ]
    )
    res2 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=3.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.80
            ),
            Pass1RawAnchor(
                time_sec=30.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
            ),
        ]
    )

    reconciled, warnings = AnchorReconciler(merge_window_sec=3.0).reconcile(
        chunk_results=[(chunk0, res0), (chunk1, res1), (chunk2, res2)],
        total_duration_sec=50.0,
    )
    assert warnings == []
    stoppages = [
        (a.type, a.video_time_sec)
        for a in reconciled
        if a.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
    ]
    assert stoppages == [
        (TimeAnchorType.STOPPAGE_START, 10.0),
        (TimeAnchorType.STOPPAGE_END, 11.0),
        (TimeAnchorType.STOPPAGE_START, 12.0),
        (TimeAnchorType.STOPPAGE_END, 13.0),
    ]

    # Case 2: Mixed unpaired cross-chunk stoppage [10..11] plus within-chunk stoppage [12..13]
    mixed_chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=30.0, path=tmp_path / "mc0.mp4")
    mixed_chunk1 = VideoChunk(index=1, start_sec=8.0, end_sec=40.0, path=tmp_path / "mc1.mp4")
    mixed_res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=2.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=10.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.80
            ),
        ]
    )
    mixed_res1 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=3.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=4.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=5.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=30.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
            ),
        ]
    )
    mixed_reconciled, mixed_warnings = AnchorReconciler(merge_window_sec=3.0).reconcile(
        chunk_results=[(mixed_chunk0, mixed_res0), (mixed_chunk1, mixed_res1)],
        total_duration_sec=50.0,
    )
    assert mixed_warnings == []
    mixed_stoppages = [
        (a.type, a.video_time_sec)
        for a in mixed_reconciled
        if a.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
    ]
    assert mixed_stoppages == [
        (TimeAnchorType.STOPPAGE_START, 10.0),
        (TimeAnchorType.STOPPAGE_END, 11.0),
        (TimeAnchorType.STOPPAGE_START, 12.0),
        (TimeAnchorType.STOPPAGE_END, 13.0),
    ]


def test_anchor_reconciler_preserves_split_stoppage_when_chunk_misses_middle_end(
    tmp_path: Path,
) -> None:
    # Case 1: Chunk 0 has starts at 10 and 12 plus end at 13; overlapping chunk 1 has end at 11.
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=30.0, path=tmp_path / "c0.mp4")
    chunk1 = VideoChunk(index=1, start_sec=5.0, end_sec=20.0, path=tmp_path / "c1.mp4")

    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=2.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=10.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=12.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=13.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=28.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
            ),
        ]
    )
    res1 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=6.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.92
            ),
        ]
    )

    reconciled, warnings = AnchorReconciler(merge_window_sec=3.0).reconcile(
        chunk_results=[(chunk0, res0), (chunk1, res1)],
        total_duration_sec=40.0,
    )
    assert warnings == []
    stoppages = [
        (a.type, a.video_time_sec)
        for a in reconciled
        if a.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
    ]
    assert stoppages == [
        (TimeAnchorType.STOPPAGE_START, 10.0),
        (TimeAnchorType.STOPPAGE_END, 11.0),
        (TimeAnchorType.STOPPAGE_START, 12.0),
        (TimeAnchorType.STOPPAGE_END, 13.0),
    ]

    # Case 2: Chunk 0 only sees outer [10, 13] while chunk 1 sees inner [11 (end), 12 (start)].
    split_chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=30.0, path=tmp_path / "sc0.mp4")
    split_chunk1 = VideoChunk(index=1, start_sec=5.0, end_sec=20.0, path=tmp_path / "sc1.mp4")
    split_res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=2.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=10.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=13.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.90
            ),
            Pass1RawAnchor(
                time_sec=28.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
            ),
        ]
    )
    split_res1 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=6.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.92
            ),
            Pass1RawAnchor(
                time_sec=7.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.92
            ),
        ]
    )

    split_reconciled, split_warnings = AnchorReconciler(merge_window_sec=3.0).reconcile(
        chunk_results=[(split_chunk0, split_res0), (split_chunk1, split_res1)],
        total_duration_sec=40.0,
    )
    assert split_warnings == []
    split_stoppages = [
        (a.type, a.video_time_sec)
        for a in split_reconciled
        if a.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
    ]
    assert split_stoppages == [
        (TimeAnchorType.STOPPAGE_START, 10.0),
        (TimeAnchorType.STOPPAGE_END, 11.0),
        (TimeAnchorType.STOPPAGE_START, 12.0),
        (TimeAnchorType.STOPPAGE_END, 13.0),
    ]


def test_anchor_reconciler_preserves_and_flags_touching_stoppage_endpoints(
    tmp_path: Path,
) -> None:
    # Case 1: Single chunk reports touching stoppages [10, 11] and [11, 13]
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=30.0, path=tmp_path / "c0.mp4")
    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=2.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=10.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=11.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=11.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=13.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=28.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
            ),
        ]
    )

    reconciled, warnings = AnchorReconciler(merge_window_sec=3.0).reconcile(
        chunk_results=[(chunk0, res0)],
        total_duration_sec=30.0,
    )
    stoppages = [
        a
        for a in reconciled
        if a.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
    ]
    assert [(a.type, a.video_time_sec) for a in stoppages] == [
        (TimeAnchorType.STOPPAGE_START, 10.0),
        (TimeAnchorType.STOPPAGE_END, 11.0),
        (TimeAnchorType.STOPPAGE_START, 11.0),
        (TimeAnchorType.STOPPAGE_END, 13.0),
    ]
    assert stoppages[0].needs_review is False
    assert stoppages[1].needs_review is True
    assert stoppages[2].needs_review is True
    assert stoppages[3].needs_review is False
    assert any("share boundary timestamp 11.0s" in w for w in warnings)

    # Case 2: Cross-chunk touching endpoints across overlapping chunks
    cc0 = VideoChunk(index=0, start_sec=0.0, end_sec=30.0, path=tmp_path / "cc0.mp4")
    cc1 = VideoChunk(index=1, start_sec=5.0, end_sec=20.0, path=tmp_path / "cc1.mp4")
    cc2 = VideoChunk(index=2, start_sec=8.0, end_sec=35.0, path=tmp_path / "cc2.mp4")
    cr0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=2.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=10.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.95
            ),
        ]
    )
    cr1 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=6.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=6.0, period_number=1, type=TimeAnchorType.STOPPAGE_START, confidence=0.95
            ),
        ]
    )
    cr2 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(
                time_sec=5.0, period_number=1, type=TimeAnchorType.STOPPAGE_END, confidence=0.95
            ),
            Pass1RawAnchor(
                time_sec=20.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
            ),
        ]
    )

    cross_reconciled, cross_warnings = AnchorReconciler(merge_window_sec=3.0).reconcile(
        chunk_results=[(cc0, cr0), (cc1, cr1), (cc2, cr2)],
        total_duration_sec=35.0,
    )
    cross_stoppages = [
        a
        for a in cross_reconciled
        if a.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
    ]
    assert [(a.type, a.video_time_sec) for a in cross_stoppages] == [
        (TimeAnchorType.STOPPAGE_START, 10.0),
        (TimeAnchorType.STOPPAGE_END, 11.0),
        (TimeAnchorType.STOPPAGE_START, 11.0),
        (TimeAnchorType.STOPPAGE_END, 13.0),
    ]
    assert cross_stoppages[1].needs_review is True
    assert cross_stoppages[2].needs_review is True
    assert any("share boundary timestamp 11.0s" in w for w in cross_warnings)


def test_anchor_reconciler_numbers_out_of_order_raw_labels_chronologically(
    tmp_path: Path,
) -> None:
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=2410.0, path=tmp_path / "c0.mp4")
    raw = [
        (9.0, 2, TimeAnchorType.PERIOD_START),
        (543.0, 2, TimeAnchorType.PERIOD_END),
        (560.5, 1, TimeAnchorType.PERIOD_START),
        (1156.5, 1, TimeAnchorType.PERIOD_END),
        (1163.5, 4, TimeAnchorType.PERIOD_START),
        (1784.5, 4, TimeAnchorType.PERIOD_END),
        (1799.0, 1, TimeAnchorType.PERIOD_START),
        (2404.5, 1, TimeAnchorType.PERIOD_END),
    ]
    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(time_sec=time_sec, period_number=label, type=kind, confidence=0.95)
            for time_sec, label, kind in raw
        ]
    )

    reconciled, warnings = AnchorReconciler().reconcile(
        chunk_results=[(chunk0, res0)],
        total_duration_sec=2410.0,
    )

    assert [a.period_number for a in reconciled] == [1, 1, 2, 2, 3, 3, 4, 4]
    assert [a.video_time_sec for a in reconciled] == [time_sec for time_sec, _, _ in raw]
    assert not any(a.needs_review for a in reconciled)
    assert not any("precedes Period" in w for w in warnings)


def test_anchor_reconciler_keeps_late_stoppages_whose_raw_label_is_an_earlier_period(
    tmp_path: Path,
) -> None:
    # v3 regression: 12 Q4 stoppages labelled period 1 and 2 Q3 stoppages labelled period 2
    # fell outside the raw-label period bounds and were discarded.
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=2410.0, path=tmp_path / "c0.mp4")
    boundaries = [
        Pass1RawAnchor(
            time_sec=9.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
        ),
        Pass1RawAnchor(
            time_sec=543.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
        ),
        Pass1RawAnchor(
            time_sec=560.5, period_number=2, type=TimeAnchorType.PERIOD_START, confidence=0.95
        ),
        Pass1RawAnchor(
            time_sec=1156.5, period_number=2, type=TimeAnchorType.PERIOD_END, confidence=0.95
        ),
        Pass1RawAnchor(
            time_sec=1784.5, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
        ),
        Pass1RawAnchor(
            time_sec=2404.5, period_number=4, type=TimeAnchorType.PERIOD_END, confidence=0.95
        ),
    ]
    q3_pair = [(1384.0, 1400.0)]
    q4_pairs = [
        (1873.0, 1890.0),
        (1932.0, 1953.0),
        (1989.0, 2004.0),
        (2109.0, 2130.0),
        (2208.0, 2225.0),
        (2267.0, 2299.0),
    ]
    stoppages = [
        Pass1RawAnchor(time_sec=time_sec, period_number=label, type=kind, confidence=0.9)
        for pairs, label in ((q3_pair, 2), (q4_pairs, 1))
        for start, end in pairs
        for time_sec, kind in (
            (start, TimeAnchorType.STOPPAGE_START),
            (end, TimeAnchorType.STOPPAGE_END),
        )
    ]
    assert len(stoppages) == 14
    res0 = Pass1ChunkResult(time_anchors=[*boundaries, *stoppages])

    reconciled, warnings = AnchorReconciler().reconcile(
        chunk_results=[(chunk0, res0)],
        total_duration_sec=2410.0,
    )

    kept = [
        a
        for a in reconciled
        if a.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
    ]
    assert len(kept) == 14
    assert {a.period_number for a in kept if a.video_time_sec < 1784.5} == {3}
    assert {a.period_number for a in kept if a.video_time_sec > 1784.5} == {4}
    assert not any("outside period bounds" in w for w in warnings)


def _candidate(time_sec: float, anchor_type: TimeAnchorType) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_sec, period_number=1, type=anchor_type, confidence=0.9
    )


def test_leftover_start_before_a_completed_interval_is_dropped_not_kept_as_trailing() -> None:
    completed = _StoppageInterval(
        start=_candidate(50.0, TimeAnchorType.STOPPAGE_START),
        end=_candidate(60.0, TimeAnchorType.STOPPAGE_END),
    )
    early_start = _candidate(10.0, TimeAnchorType.STOPPAGE_START)
    warnings: list[str] = []

    paired, trailing = AnchorReconciler._pair_cross_chunk_endpoints(
        1, [early_start], [], [completed], warnings, keep_trailing_start=True
    )

    assert paired == []
    assert trailing == []
    assert early_start.needs_review is False
    assert warnings == ["Period 1: dropped unpaired StoppageStart at 10.0s."]


def test_leftover_start_after_every_completed_interval_is_kept_and_flagged() -> None:
    completed = _StoppageInterval(
        start=_candidate(10.0, TimeAnchorType.STOPPAGE_START),
        end=_candidate(20.0, TimeAnchorType.STOPPAGE_END),
    )
    late_start = _candidate(50.0, TimeAnchorType.STOPPAGE_START)
    warnings: list[str] = []

    paired, trailing = AnchorReconciler._pair_cross_chunk_endpoints(
        1, [late_start], [], [completed], warnings, keep_trailing_start=True
    )

    assert paired == []
    assert trailing == [late_start]
    assert late_start.needs_review is True
    assert "kept trailing unpaired StoppageStart" in warnings[0]


def test_stoppages_after_a_provisional_period_end_survive_to_verification(
    tmp_path: Path,
) -> None:
    # Verification may still drop the 630 s start, so the 620-625 s stoppage is kept until
    # chronological segmentation knows the final period bounds.
    chunk0 = VideoChunk(index=0, start_sec=0.0, end_sec=1300.0, path=tmp_path / "c0.mp4")
    res0 = Pass1ChunkResult(
        time_anchors=[
            Pass1RawAnchor(time_sec=t, period_number=1, type=kind, confidence=0.95)
            for t, kind in (
                (10.0, TimeAnchorType.PERIOD_START),
                (600.0, TimeAnchorType.PERIOD_END),
                (620.0, TimeAnchorType.STOPPAGE_START),
                (625.0, TimeAnchorType.STOPPAGE_END),
                (630.0, TimeAnchorType.PERIOD_START),
                (1250.0, TimeAnchorType.PERIOD_END),
            )
        ]
    )

    reconciled, warnings = AnchorReconciler().reconcile(
        chunk_results=[(chunk0, res0)],
        total_duration_sec=1300.0,
    )

    assert [a.video_time_sec for a in reconciled] == [10.0, 600.0, 620.0, 625.0, 630.0, 1250.0]
    assert not any("outside period bounds" in w for w in warnings)
