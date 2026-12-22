"""Tests for the tiered verifier: fast model for routine items, strong model for the rest (#265)."""

from __future__ import annotations

import json
import threading
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from tests.support import make_context
from tests.test_goal_backtrack import _backtrack_responder
from tests.test_verifier import FakeFFmpeg, FakeModels, _anchor, _event, _keep_all, _run
from video_analyzer.config import Settings, distinct_fast_model
from video_analyzer.debug import load_replay_bundle
from video_analyzer.debug.models import VerdictArtifactRecord
from video_analyzer.debug.recorder import ReplayRecorder
from video_analyzer.gemini.resilience import (
    BreakerReason,
    GeminiCallBlockedError,
    GeminiJobScope,
    GeminiResilience,
    job_scope,
)
from video_analyzer.pass1.deduplicator import DeduplicationResult
from video_analyzer.pass1.models import LabelConflictGroup, Pass1EventCandidate
from video_analyzer.pass1.period_segmenter import PeriodRules
from video_analyzer.pipeline.factory import build_verifier
from video_analyzer.pipeline.verification_stage import VerificationJob, VerificationStage
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import AnalysisContext, WaterPoloProfile
from video_analyzer.verifier import FastVerifierConfig, GeminiClipVerifier
from video_analyzer.verifier.clip_budget import (
    OUTPUT_TOKENS_PER_CALL,
    PROMPT_TOKENS_PER_CALL,
    PROMPT_TOKENS_PER_CLIP_SEC,
    ClipBudgetEstimate,
    estimate_clip_budget,
)
from video_analyzer.verifier.clip_items import (
    ClipItem,
    build_items,
    conflicting_event_ids,
    requires_strong_verifier,
    split_by_tier,
)
from video_analyzer.verifier.goal_backtrack import build_backtrack_requests
from video_analyzer.verifier.models import VerdictRecord, VerdictStatus

STRONG = "gemini-4-hydrogen"
FAST = "gemini-3.8-flash"
PROFILE = WaterPoloProfile()
PRICING = {STRONG: {"input": 1.50, "output": 7.50}, FAST: {"input": 0.50, "output": 3.00}}
Failure = Callable[[], Exception]


class _TieredModels(FakeModels):
    """Records the model and thinking level of every call; ``failures`` makes a model raise."""

    def __init__(self, responder=_keep_all, failures: dict[str, Failure] | None = None) -> None:
        super().__init__(responder)
        self.models: list[str] = []
        self.thinking_levels: dict[str, Any] = {}
        self._failures = failures or {}

    def generate_content(self, model, contents, config):
        self.models.append(model)
        thinking = config.thinking_config
        self.thinking_levels[model] = None if thinking is None else thinking.thinking_level
        if model in self._failures:
            raise self._failures[model]()
        return super().generate_content(model, contents, config)


class _CountingResilience(GeminiResilience):
    """Real guard without pacing delays that counts the calls routed through it."""

    def __init__(self, slot: str, model: str) -> None:
        super().__init__(slot, model, sleep=lambda _: None)
        self.calls = 0

    def call(self, *args, **kwargs):
        self.calls += 1
        return super().call(*args, **kwargs)


def _tiered(
    models: _TieredModels, ffmpeg: FakeFFmpeg | None = None, **kwargs: Any
) -> GeminiClipVerifier:
    kwargs.setdefault("fast_tier", FastVerifierConfig(FAST))
    kwargs.setdefault("max_concurrency", 1)
    return GeminiClipVerifier(
        api_key="test-key",
        ffmpeg_client=ffmpeg or FakeFFmpeg(),  # type: ignore[arg-type]
        client=SimpleNamespace(models=models),
        model_name=STRONG,
        **kwargs,
    )


def _blocked(slot: str, reason: BreakerReason) -> Failure:
    return lambda: GeminiCallBlockedError(slot, reason, "blocked in test")


def _conflict(context: AnalysisContext) -> list[Pass1EventCandidate]:
    return [_event(context, "Steal", 300.0), _event(context, "Save", 300.5)]


def _models_by_label(records: list[VerdictRecord]) -> dict[str, str | None]:
    return {record.label: record.model_name for record in records}


# ------------------------------------------------------------------ routing


def test_conflicting_event_ids_covers_every_member_of_every_group(
    sample_context: AnalysisContext,
) -> None:
    first, second = _conflict(sample_context), _conflict(sample_context)

    ids = conflicting_event_ids([LabelConflictGroup(first), LabelConflictGroup(second)])

    assert ids == frozenset(id(member) for member in [*first, *second])
    assert conflicting_event_ids([]) == frozenset()


@pytest.mark.parametrize(
    ("name", "positive", "expected"),
    [
        ("Goal", True, True),
        ("Goal", False, True),
        ("Own Goal", False, False),  # not a goal-role definition of the profile
        ("Shot on Goal", True, False),
        ("Shot Blocked", False, False),
        ("Steal", True, False),
    ],
)
def test_goal_role_events_need_the_strong_verifier_and_other_single_events_do_not(
    sample_context: AnalysisContext, name: str, positive: bool, expected: bool
) -> None:
    event = _event(sample_context, name, 50.0, positive=positive)
    item = build_items(PROFILE, [event], [])[0]

    assert requires_strong_verifier(item, PROFILE, frozenset()) is expected
    assert requires_strong_verifier(item, PROFILE, frozenset({id(event)})) is True


@pytest.mark.parametrize("anchor_type", list(TimeAnchorType))
def test_anchors_never_need_the_strong_verifier(anchor_type: TimeAnchorType) -> None:
    anchor = _anchor(50.0, anchor_type)
    item = build_items(PROFILE, [], [anchor])[0]

    assert requires_strong_verifier(item, PROFILE, frozenset({id(anchor)})) is False


def test_split_by_tier_keeps_the_relative_order(sample_context: AnalysisContext) -> None:
    names = ["Steal", "Goal", "Shot on Goal", "Goal", "Save"]
    events = [_event(sample_context, name, 100.0 * n) for n, name in enumerate(names, start=1)]
    items = build_items(PROFILE, events, [])

    strong, fast = split_by_tier(items, PROFILE, [])

    assert [item.time_sec for item in strong] == [200.0, 400.0]
    assert [item.time_sec for item in fast] == [100.0, 300.0, 500.0]


# ------------------------------------------------------------------ verifier execution


def test_routine_items_use_the_fast_tier_and_goals_and_conflicts_the_strong_one(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    models = _TieredModels()
    strong, fast = _CountingResilience("verifier", STRONG), _CountingResilience("fast", FAST)
    verifier = _tiered(
        models,
        resilience=strong,
        thinking_level="MEDIUM",
        fast_tier=FastVerifierConfig(FAST, thinking_level="LOW", resilience=fast),
        batch_size=4,
    )
    conflict = _conflict(sample_context)
    events = [
        _event(sample_context, "Shot on Goal", 50.0),
        _event(sample_context, "Goal", 120.0),
        *conflict,
    ]

    result = _run(
        verifier,
        sample_context,
        events,
        [_anchor(10.0, TimeAnchorType.PERIOD_START)],
        [LabelConflictGroup(conflict)],
        tmp_path=tmp_path,
    )

    by_time = {record.video_time_sec: record.model_name for record in result.verdicts}
    assert by_time == {10.0: FAST, 50.0: FAST, 120.0: STRONG, 300.0: STRONG, 300.5: STRONG}
    assert models.models == [STRONG, FAST], "one call per tier, the strong one first"
    assert (strong.calls, fast.calls) == (1, 1)
    assert models.thinking_levels[STRONG].name == "MEDIUM"
    assert models.thinking_levels[FAST].name == "LOW"
    assert [usage.model_name for usage in result.usages] == [STRONG, FAST]


def test_each_tier_is_batched_on_its_own(sample_context: AnalysisContext, tmp_path: Path) -> None:
    models = _TieredModels()
    events = [
        *(_event(sample_context, "Goal", 100.0 * n) for n in range(1, 4)),
        *(_event(sample_context, "Shot on Goal", 1000.0 + 100.0 * n) for n in range(5)),
    ]

    result = _run(_tiered(models, batch_size=2), sample_context, events, tmp_path=tmp_path)

    # 3 goals -> 2 strong calls, 5 shots -> 3 fast calls; no call mixes the tiers.
    assert Counter(models.models) == {STRONG: 2, FAST: 3}
    assert all(record.status == VerdictStatus.VERDICT for record in result.verdicts)
    assert len(result.events) == 8


def test_malformed_answers_are_retried_on_the_same_tier_and_every_call_is_tagged(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    class _Malformed(_TieredModels):
        def generate_content(self, model, contents, config):
            response = super().generate_content(model, contents, config)
            response.text = "not json"
            return response

    models = _Malformed()
    fast = _CountingResilience("fast", FAST)
    fast.backoff_delay = lambda attempt: 0.0  # type: ignore[method-assign]
    verifier = _tiered(models, fast_tier=FastVerifierConfig(FAST, resilience=fast), max_attempts=2)

    result = _run(
        verifier, sample_context, [_event(sample_context, "Steal", 50.0)], tmp_path=tmp_path
    )

    assert models.models == [FAST, FAST]
    assert [usage.model_name for usage in result.usages] == [FAST, FAST]
    # The record still names the model that was asked, although it gave no verdict.
    assert result.verdicts[0].status == VerdictStatus.MISSING
    assert result.verdicts[0].model_name == FAST


@pytest.mark.parametrize("fast_model", [None, "", "  ", STRONG, f"models/{STRONG.upper()} "])
def test_a_missing_or_equal_fast_model_keeps_the_single_model_batches(
    sample_context: AnalysisContext, tmp_path: Path, fast_model: str | None
) -> None:
    models = _TieredModels()
    fast_tier = None if fast_model is None else FastVerifierConfig(fast_model)
    verifier = _tiered(models, fast_tier=fast_tier, batch_size=4)
    events = [_event(sample_context, "Steal", 50.0), _event(sample_context, "Goal", 120.0)]

    result = _run(verifier, sample_context, events, tmp_path=tmp_path)

    assert models.models == [STRONG]
    assert _models_by_label(result.verdicts) == {
        event.definition.prompt_code: STRONG for event in events
    }


def test_skipped_items_carry_no_model(sample_context: AnalysisContext, tmp_path: Path) -> None:
    events = [_event(sample_context, "Goal", 120.0), _event(sample_context, "Steal", 50.0)]

    result = _run(
        _tiered(_TieredModels(), max_candidates=1), sample_context, events, tmp_path=tmp_path
    )

    statuses = {record.status: record.model_name for record in result.verdicts}
    assert statuses == {VerdictStatus.VERDICT: STRONG, VerdictStatus.SKIPPED: None}


def test_goal_backtracking_always_uses_the_strong_tier(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    code = next(d.prompt_code for d in sample_context.event_catalog if d.name == "Player Beaten")
    models = _TieredModels(_backtrack_responder(code))
    strong, fast = _CountingResilience("verifier", STRONG), _CountingResilience("fast", FAST)
    verifier = _tiered(
        models,
        resilience=strong,
        fast_tier=FastVerifierConfig(FAST, resilience=fast),
        thinking_level="LOW",
        batch_size=1,
    )
    goals = [
        _event(sample_context, "Goal", time_sec, positive=False) for time_sec in (100.0, 200.0)
    ]
    requests = build_backtrack_requests(PROFILE, sample_context.event_catalog, goals)

    response = verifier.backtrack_goals(sample_context, requests, tmp_path / "m.mp4", tmp_path)

    assert models.models == [STRONG, STRONG]
    assert (strong.calls, fast.calls) == (2, 0)
    assert [usage.model_name for usage in response.usages] == [STRONG, STRONG]


# ------------------------------------------------------------------ circuit breakers


@pytest.mark.parametrize(("failing", "healthy"), [(FAST, STRONG), (STRONG, FAST)])
@pytest.mark.parametrize("reason", [BreakerReason.API_ERROR, BreakerReason.QUOTA_EXHAUSTED])
def test_a_slot_breaker_stops_only_its_own_tier(
    sample_context: AnalysisContext,
    tmp_path: Path,
    failing: str,
    healthy: str,
    reason: BreakerReason,
) -> None:
    models = _TieredModels(failures={failing: _blocked("slot", reason)})
    events = [
        *(_event(sample_context, "Goal", 100.0 * n) for n in range(1, 4)),
        *(_event(sample_context, "Shot on Goal", 1000.0 + 100.0 * n) for n in range(3)),
    ]

    result = _run(_tiered(models, batch_size=1), sample_context, events, tmp_path=tmp_path)

    # The failing tier stops after its first call; the other tier judges all of its items.
    assert Counter(models.models) == {failing: 1, healthy: 3}
    judged = {r.model_name for r in result.verdicts if r.status == VerdictStatus.VERDICT}
    missing = {r.model_name for r in result.verdicts if r.status == VerdictStatus.MISSING}
    assert (judged, missing) == ({healthy}, {failing})
    assert len(result.events) == 6, "unverified candidates fail open"


@pytest.mark.parametrize("failing", [STRONG, FAST])
def test_an_exhausted_budget_stops_both_tiers(
    sample_context: AnalysisContext, tmp_path: Path, failing: str
) -> None:
    models = _TieredModels(failures={failing: _blocked("slot", BreakerReason.BUDGET_EXCEEDED)})
    events = [
        *(_event(sample_context, "Goal", 100.0 * n) for n in range(1, 3)),
        *(_event(sample_context, "Shot on Goal", 1000.0 + 100.0 * n) for n in range(3)),
    ]

    result = _run(_tiered(models, batch_size=1), sample_context, events, tmp_path=tmp_path)

    # Strong batches run first: a budget stop there leaves the fast tier uncalled.
    expected = {STRONG: 1} if failing == STRONG else {STRONG: 2, FAST: 1}
    assert Counter(models.models) == expected
    assert sum("Verifier stopped (budget_exceeded)" in w for w in result.warnings) == 1


def test_the_job_call_budget_is_shared_by_both_tiers(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    models = _TieredModels()
    events = [
        *(_event(sample_context, "Goal", 100.0 * n) for n in range(1, 3)),
        *(_event(sample_context, "Shot on Goal", 1000.0 + 100.0 * n) for n in range(3)),
    ]
    verifier = _tiered(
        models,
        batch_size=1,
        resilience=_CountingResilience("verifier", STRONG),
        fast_tier=FastVerifierConfig(FAST, resilience=_CountingResilience("verifier_fast", FAST)),
    )

    with job_scope(GeminiJobScope(max_calls=3)):
        result = _run(verifier, sample_context, events, tmp_path=tmp_path)

    assert models.models == [STRONG, STRONG, FAST]
    assert sum(r.status == VerdictStatus.MISSING for r in result.verdicts) == 2


# ------------------------------------------------------------------ strong tier before fast tier

_FAST_HEAD_START_SEC = 0.5
_BARRIER_TIMEOUT_SEC = 10.0


class _SlowStrongResilience(_CountingResilience):
    """Strong guard held up before it reserves budget, as by its pacer.

    It gives a concurrently dispatched fast batch every chance to take the last job call: it goes
    on only once a fast call is over, or after a head start in which none was made.
    """

    def __init__(self, fast_called: threading.Event) -> None:
        super().__init__("verifier", STRONG)
        self._fast_called = fast_called
        self.overtaken = False

    def call(self, *args, **kwargs):
        self.overtaken = self._fast_called.wait(_FAST_HEAD_START_SEC) or self.overtaken
        return super().call(*args, **kwargs)


class _SignallingResilience(_CountingResilience):
    """Fast guard that reports when a call through it is over."""

    def __init__(self, called: threading.Event) -> None:
        super().__init__("verifier_fast", FAST)
        self._called = called

    def call(self, *args, **kwargs):
        try:
            return super().call(*args, **kwargs)
        finally:
            self._called.set()


@pytest.mark.parametrize("max_concurrency", [2, 4])
def test_a_slow_strong_batch_gets_the_last_job_call_before_any_fast_batch(
    sample_context: AnalysisContext, tmp_path: Path, max_concurrency: int
) -> None:
    models = _TieredModels()
    fast_called = threading.Event()
    strong, fast = _SlowStrongResilience(fast_called), _SignallingResilience(fast_called)
    verifier = _tiered(
        models,
        resilience=strong,
        fast_tier=FastVerifierConfig(FAST, resilience=fast),
        max_concurrency=max_concurrency,
    )
    events = [_event(sample_context, "Steal", 50.0), _event(sample_context, "Goal", 120.0)]

    with job_scope(GeminiJobScope(max_calls=1)):
        result = _run(verifier, sample_context, events, tmp_path=tmp_path)

    assert strong.overtaken is False, "no fast batch ran while the strong one was pending"
    assert models.models == [STRONG]
    statuses = {record.model_name: record.status for record in result.verdicts}
    assert statuses == {STRONG: VerdictStatus.VERDICT, FAST: VerdictStatus.MISSING}


@pytest.mark.parametrize("reason", [BreakerReason.API_ERROR, BreakerReason.QUOTA_EXHAUSTED])
def test_a_strong_slot_breaker_lets_the_fast_tier_run_afterwards(
    sample_context: AnalysisContext, tmp_path: Path, reason: BreakerReason
) -> None:
    models = _TieredModels(failures={STRONG: _blocked("verifier", reason)})
    events = [
        *(_event(sample_context, "Goal", 100.0 * n) for n in range(1, 4)),
        *(_event(sample_context, "Steal", 1000.0 + 100.0 * n) for n in range(3)),
    ]

    result = _run(
        _tiered(models, batch_size=1, max_concurrency=2), sample_context, events, tmp_path=tmp_path
    )

    assert models.models[-3:] == [FAST, FAST, FAST]
    assert set(models.models[:-3]) == {STRONG}, "every strong call precedes the fast ones"
    judged = {r.model_name for r in result.verdicts if r.status == VerdictStatus.VERDICT}
    assert judged == {FAST}


@pytest.mark.parametrize("name", ["Goal", "Steal"])
def test_the_batches_of_one_tier_still_run_concurrently(
    sample_context: AnalysisContext, tmp_path: Path, name: str
) -> None:
    barrier = threading.Barrier(2)

    class _Meeting(_TieredModels):
        def generate_content(self, model, contents, config):
            # Passes only when both batches are in flight together; otherwise it breaks.
            barrier.wait(_BARRIER_TIMEOUT_SEC)
            return super().generate_content(model, contents, config)

    events = [_event(sample_context, name, time_sec) for time_sec in (100.0, 200.0)]

    result = _run(
        _tiered(_Meeting(), batch_size=1, max_concurrency=2),
        sample_context,
        events,
        tmp_path=tmp_path,
    )

    assert [record.status for record in result.verdicts] == [VerdictStatus.VERDICT] * 2


# ------------------------------------------------------------------ debug artifact


def test_the_verdict_artifact_records_the_model_of_every_item(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    events = [
        _event(sample_context, "Goal", 120.0),
        _event(sample_context, "Shot on Goal", 50.0),
        _event(sample_context, "Shot on Goal", 60.0),
    ]
    result = _run(
        _tiered(_TieredModels(), max_candidates=2), sample_context, events, tmp_path=tmp_path
    )

    ReplayRecorder(tmp_path / "debug", UUID(int=1)).record_verification(
        events, [], result, True, STRONG
    )

    raw = json.loads((tmp_path / "debug" / "verifier" / "verdicts.json").read_text())
    models = [(verdict["status"], verdict["modelName"]) for verdict in raw["verdicts"]]
    assert sorted(models, key=str) == sorted(
        [("verdict", STRONG), ("verdict", FAST), ("skipped", None)], key=str
    )
    verdicts = load_replay_bundle(tmp_path / "debug").verdicts
    assert verdicts is not None
    assert {record.model_name for record in verdicts.verdicts} == {STRONG, FAST, None}
    # Artifacts written before the tiered verifier have no such field and still load.
    legacy = {key: value for key, value in raw["verdicts"][0].items() if key != "modelName"}
    assert VerdictArtifactRecord.model_validate(legacy).model_name is None


# ------------------------------------------------------------------ settings and factory


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, internal_api_key="k", gemini_api_key="g", **overrides)


@pytest.fixture(autouse=True)
def _clean_verifier_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("MODEL", "FAST_MODEL", "THINKING_LEVEL", "FAST_THINKING_LEVEL", "FAST_RPM"):
        monkeypatch.delenv(f"GEMINI_VERIFIER_{name}", raising=False)


def test_the_fast_tier_is_configured_by_default() -> None:
    settings = _settings()

    assert settings.gemini_verifier_fast_model == FAST
    assert settings.gemini_verifier_fast_thinking_level == "LOW"
    assert settings.gemini_verifier_fast_rpm == 120
    assert settings.resolved_verifier_fast_model == FAST


@pytest.mark.parametrize("value", ["", "  ", "none", "NULL", "unset", "off"])
def test_unset_text_values_disable_the_fast_model(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("GEMINI_VERIFIER_FAST_MODEL", value)

    settings = _settings()

    assert settings.gemini_verifier_fast_model is None
    assert settings.resolved_verifier_fast_model is None


def test_the_fast_model_is_stripped_and_ignored_when_it_equals_the_verifier_model() -> None:
    custom = _settings(gemini_verifier_fast_model="  gemini-3.5-flash-lite  ")
    same = _settings(gemini_verifier_fast_model=f"models/{STRONG.upper()}")

    assert custom.gemini_verifier_fast_model == "gemini-3.5-flash-lite"
    assert custom.resolved_verifier_fast_model == "gemini-3.5-flash-lite"
    assert same.resolved_verifier_fast_model is None


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"gemini_verifier_fast_model": "models/Gemini-3.5-Flash-Lite"}, None),
        (
            {
                "gemini_verifier_fast_model": "gemini-3.5-flash-lite",
                "gemini_verifier_fast_thinking_level": "low",
            },
            "LOW",
        ),
        ({"gemini_verifier_fast_thinking_level": "none"}, None),
        ({"gemini_verifier_fast_thinking_level": "high"}, "HIGH"),
        ({"gemini_verifier_fast_model": "none"}, "LOW"),
    ],
)
def test_the_fast_thinking_level_follows_the_pass2_rules(
    overrides: dict[str, str], expected: str | None
) -> None:
    assert _settings(**overrides).gemini_verifier_fast_thinking_level == expected


def test_the_fast_rpm_must_be_positive() -> None:
    with pytest.raises(ValueError, match="gemini_verifier_fast_rpm"):
        _settings(gemini_verifier_fast_rpm=0)


def test_distinct_fast_model_returns_the_configured_name() -> None:
    assert distinct_fast_model(f"models/{FAST}", STRONG) == f"models/{FAST}"


def test_the_fast_slot_runs_on_its_own_pacer_at_its_own_rate() -> None:
    settings = _settings()

    pass1 = GeminiResilience.from_settings(settings, "pass1")
    strong = GeminiResilience.from_settings(settings, "verifier")
    fast = GeminiResilience.from_settings(settings, "verifier_fast")

    assert fast.model == FAST
    assert fast._pacer is not None
    assert strong._pacer is not None
    assert fast._pacer._interval_sec == pytest.approx(0.5)
    assert strong._pacer is pass1._pacer
    assert strong._pacer._interval_sec == pytest.approx(6.0)
    assert fast._pacer is not strong._pacer


def test_the_fast_slot_without_a_model_is_a_clear_error() -> None:
    settings = _settings(gemini_verifier_fast_model="none")

    with pytest.raises(ValueError, match="GEMINI_VERIFIER_FAST_MODEL is not set"):
        GeminiResilience.from_settings(settings, "verifier_fast")


def test_the_factory_wires_the_fast_tier() -> None:
    settings = _settings(gemini_verifier_fast_thinking_level="medium")

    verifier = build_verifier(settings, FakeFFmpeg())  # type: ignore[arg-type]

    assert isinstance(verifier, GeminiClipVerifier)
    tier = verifier._fast_tier
    assert tier is not None
    assert (tier.model_name, tier.thinking_level) == (FAST, "MEDIUM")
    assert (tier.resilience.slot, tier.resilience.model) == ("verifier_fast", FAST)
    assert verifier._resilience.slot == "verifier"


@pytest.mark.parametrize("fast_model", ["none", STRONG])
def test_the_factory_builds_a_single_tier_when_the_fast_model_is_off(fast_model: str) -> None:
    verifier = build_verifier(
        _settings(gemini_verifier_fast_model=fast_model),
        FakeFFmpeg(),  # type: ignore[arg-type]
    )

    assert isinstance(verifier, GeminiClipVerifier)
    assert verifier._fast_tier is None


# ------------------------------------------------------------------ clip budget


def _estimate(events, anchors=(), groups=(), *, fast=FAST, pricing=PRICING) -> ClipBudgetEstimate:
    return estimate_clip_budget(
        PROFILE,
        events,
        anchors,
        max_candidates=100,
        batch_size=4,
        model_name=STRONG,
        pricing_table=pricing,
        fast_model_name=fast,
        conflict_groups=groups,
    )


def _mixed_load(
    context: AnalysisContext,
) -> tuple[list[Pass1EventCandidate], list[Any], list[LabelConflictGroup]]:
    """2 goals and 2 conflict members (strong); 5 shots and 5 anchors (fast)."""
    conflict = _conflict(context)
    events = [
        _event(context, "Goal", 100.0),
        _event(context, "Goal", 200.0),
        *conflict,
        *(_event(context, "Shot on Goal", 1000.0 + 50.0 * n) for n in range(5)),
    ]
    anchors = [_anchor(2000.0 + 50.0 * n, TimeAnchorType.STOPPAGE_START) for n in range(5)]
    return events, anchors, [LabelConflictGroup(conflict)]


def _tier_cost(items: list[ClipItem], calls: int, model: str) -> tuple[int, int, float]:
    """Independent prompt/output token and USD computation for one tier."""
    seconds = sum(item.window.pre_sec + item.window.post_sec for item in items)
    prompt = round(seconds * PROMPT_TOKENS_PER_CLIP_SEC + calls * PROMPT_TOKENS_PER_CALL)
    output = calls * OUTPUT_TOKENS_PER_CALL
    rates = PRICING[model]
    return prompt, output, (prompt * rates["input"] + output * rates["output"]) / 1_000_000


def test_the_tiered_estimate_batches_and_prices_each_tier_at_its_own_model(
    sample_context: AnalysisContext,
) -> None:
    events, anchors, groups = _mixed_load(sample_context)
    strong, fast = split_by_tier(build_items(PROFILE, events, anchors), PROFILE, groups)

    estimate = _estimate(events, anchors, groups)

    # Strong: 4 events -> 1 call. Fast: 5 events -> 2 calls and 5 anchors -> 2 calls.
    strong_prompt, strong_output, strong_usd = _tier_cost(strong, 1, STRONG)
    fast_prompt, fast_output, fast_usd = _tier_cost(fast, 4, FAST)
    assert (len(strong), len(fast)) == (4, 10)
    assert estimate.call_count == 5
    assert (estimate.anchor_count, estimate.event_count) == (5, 9)
    assert estimate.prompt_tokens == strong_prompt + fast_prompt
    assert estimate.output_tokens == strong_output + fast_output
    assert estimate.cost_usd == pytest.approx(strong_usd + fast_usd, abs=2e-6)


@pytest.mark.parametrize("fast", [None, STRONG])
def test_the_estimate_without_a_fast_tier_matches_the_single_model_estimate(
    sample_context: AnalysisContext, fast: str | None
) -> None:
    events, anchors, groups = _mixed_load(sample_context)
    single = estimate_clip_budget(
        PROFILE,
        events,
        anchors,
        max_candidates=100,
        batch_size=4,
        model_name=STRONG,
        pricing_table=PRICING,
    )

    assert _estimate(events, anchors, groups, fast=fast) == single
    tiered = _estimate(events, anchors, groups)
    assert tiered.clip_sec == single.clip_sec
    assert tiered.cost_usd is not None
    assert single.cost_usd is not None
    assert tiered.cost_usd < single.cost_usd
    assert tiered.backtrack == single.backtrack, "back-tracking stays on the strong model"


def test_the_tiered_estimate_is_unpriced_only_when_a_used_tier_has_no_price(
    sample_context: AnalysisContext,
) -> None:
    strong_only = {STRONG: PRICING[STRONG]}
    goal, shot = _event(sample_context, "Goal", 100.0), _event(sample_context, "Steal", 300.0)

    assert _estimate([goal, shot], pricing=strong_only).cost_usd is None
    assert _estimate([goal, shot], pricing=strong_only).prompt_tokens > 0
    assert _estimate([goal], pricing=strong_only).cost_usd is not None
    assert _estimate([]).call_count == 0


def test_the_verification_stage_estimates_with_the_configured_tiers(tmp_path: Path) -> None:
    context = make_context()
    events, anchors, groups = _mixed_load(context)
    job = VerificationJob(
        analysis=context,
        dedup=DeduplicationResult(
            candidates=events, raw_count=len(events), warnings=[], conflict_groups=groups
        ),
        anchors=anchors,
        mezzanine_path=tmp_path / "m.mp4",
        work_dir=tmp_path,
        period_rules=PeriodRules(),
        duration_sec=None,
        max_candidates=100,
    )
    settings = _settings(verifier_batch_size=4)

    estimate = VerificationStage(_tiered(_TieredModels()), settings).estimate_clip_budget(job)

    assert estimate.call_count == 5
    assert estimate == _estimate(
        events, anchors, groups, pricing=settings.resolved_gemini_model_pricing
    )
