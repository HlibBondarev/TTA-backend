"""Cap-OCR benchmark runner with a fake Gemini client: scoring, filters and thinking levels."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.cap_ocr_support import (
    FakeCall,
    FakeGeminiClient,
    blurry_crop,
    build_sheet,
    constant_reply,
    gemini_reply,
    jpeg_roundtrip,
    no_sleep,
    pass2_record,
    sharp_crop,
    write_debug_dir,
    write_labels,
)
from video_analyzer.config import parse_gemini_model_pricing
from video_analyzer.eval.cap_ocr_benchmark import (
    BenchmarkConfigError,
    BenchmarkInputs,
    BenchmarkReport,
    CapOcrBenchmark,
    GeminiAccess,
    write_report,
)
from video_analyzer.eval.cap_ocr_filter import decode_sheet, slice_contact_sheet
from video_analyzer.eval.cap_ocr_labels import (
    UNREADABLE,
    CropLabel,
    load_crop_labels,
)
from video_analyzer.eval.cap_ocr_variants import get_variant
from video_analyzer.pass2.cap_resolver import build_cap_grid_prompt
from video_analyzer.sport.profile import WaterPoloProfile

ROSTER = (2, 4, 6, 8, 11, 12, 14)
PRICING = parse_gemini_model_pricing(None)
# One call with the fake client's default usage: 1000 prompt + 1000 output tokens.
FLASH_LITE_CALL_COST = (1000 * 0.30 + 1000 * 2.50) / 1_000_000


class FakeApiError(Exception):
    """An API failure carrying an HTTP status, which the resilience layer classifies."""

    def __init__(self, code: int) -> None:
        super().__init__(f"HTTP {code}")
        self.code = code


def _make(
    tmp_path: Path,
    labels: dict[int, CropLabel],
    events: dict[int, dict[str, Any] | None] | None = None,
    *,
    client: FakeGeminiClient | None = None,
    max_cost: float = 1.0,
    pricing: Any = PRICING,
    roster: tuple[int, ...] | None = ROSTER,
    tracked: str | None = None,
    opponent: str | None = None,
    sheet_bytes: bytes | None = None,
) -> CapOcrBenchmark:
    if events is None:
        events = {index: pass2_record(index, cap=6) for index in labels}
    debug_dir = write_debug_dir(tmp_path / "debug", events, sheet_bytes)
    label_path = write_labels(tmp_path / "labels.json", labels)
    inputs = BenchmarkInputs(
        debug_dir=debug_dir,
        labels=load_crop_labels(label_path),
        allowed_cap_numbers=roster,
        tracked_cap_color=tracked,
        opponent_cap_color=opponent,
    )
    access = GeminiAccess(api_key="test-key", client=client, sleep=no_sleep)
    return CapOcrBenchmark(inputs, pricing, max_cost, access)


def _never_called(_index: int, _call: FakeCall) -> dict[str, Any]:
    raise AssertionError("no Gemini call was expected")


def _sequence(*caps: int | None, confidence: float = 0.9) -> Any:
    def respond(index: int, _call: FakeCall) -> dict[str, Any]:
        return gemini_reply(caps[index], confidence)

    return respond


def _labels(*visible: int | str | None) -> dict[int, CropLabel]:
    return {index: CropLabel(cap, "white") for index, cap in enumerate(visible, start=1)}


def test_recorded_variant_scores_the_persisted_ocr_block_without_any_call(tmp_path: Path) -> None:
    client = FakeGeminiClient(_never_called)
    events = {
        1: pass2_record(1, cap=6, confidence=0.9),
        2: pass2_record(2, cap=12, confidence=0.85),
        3: pass2_record(3, cap=None, confidence=0.0),
        4: pass2_record(4, cap=4, confidence=0.8),
    }
    bench = _make(tmp_path, _labels(6, 11, 14, UNREADABLE), events, client=client)

    report = bench.run([get_variant("recorded")])

    (variant,) = report.variants
    assert client.calls == []
    assert report.total_spent_usd == 0.0
    assert variant.usage_dict()["calls"] == 0
    assert variant.usage_dict()["estimatedCostUsd"] == 0.0
    assert [row.outcome for row in variant.rows] == [
        "correct",
        "wrong",
        "abstained",
        "hallucinated",
    ]
    assert variant.metrics["confidentWrongCount"] == 2
    assert variant.metrics["capColorAccuracy"] == 1.0


def test_recorded_variant_runs_without_a_roster_or_api_key(tmp_path: Path) -> None:
    bench = _make(tmp_path, _labels(6), roster=None)
    bench = CapOcrBenchmark(bench._inputs, PRICING, 1.0, GeminiAccess())

    report = bench.run([get_variant("recorded")])

    assert report.variants[0].metrics["readableCorrect"] == 1


def test_recorded_variant_flags_events_without_an_ocr_block(tmp_path: Path) -> None:
    events = {1: pass2_record(1, with_ocr=False), 2: None}
    bench = _make(tmp_path, _labels(6, 8), events)

    (variant,) = bench.run([get_variant("recorded")]).variants

    assert variant.metrics["errorCount"] == 2
    assert variant.metrics["scoredSheets"] == 0
    assert "no recorded ocr block" in (variant.rows[0].error or "")


def test_gemini_variant_scores_each_labelled_sheet_and_skips_unlabelled_ones(
    tmp_path: Path,
) -> None:
    labels = {**_labels(6, 11, UNREADABLE), 4: CropLabel(None)}
    events = {index: pass2_record(index) for index in (1, 2, 3, 4)}
    client = FakeGeminiClient(_sequence(6, 12, None))
    bench = _make(tmp_path, labels, events, client=client)

    report = bench.run([get_variant("flash_lite_default")])

    (variant,) = report.variants
    assert len(client.calls) == 3
    assert [row.outcome for row in variant.rows] == ["correct", "wrong", "abstained"]
    assert [row.predicted_cap for row in variant.rows] == [6, 12, None]
    assert report.labelled_sheets == 3
    assert report.unlabelled_sheets == ["event_004_crops.jpg"]
    assert report.to_dict()["unlabelledSkipped"] == 1
    assert variant.metrics["readableAccuracy"] == 0.5
    assert variant.metrics["unreadableAbstentionRate"] == 1.0
    assert variant.metrics["confidentWrongCount"] == 1


def test_gemini_variant_reports_tokens_and_cost_from_real_usage(tmp_path: Path) -> None:
    client = FakeGeminiClient(constant_reply(6), prompt_tokens=2000, candidates_tokens=500)
    client.thoughts_tokens = 300
    bench = _make(tmp_path, _labels(6, 6), client=client)

    report = bench.run([get_variant("flash_lite_default")])

    usage = report.variants[0].usage_dict()
    expected_per_call = (2000 * 0.30 + (500 + 300) * 2.50) / 1_000_000
    assert usage["calls"] == 2
    assert usage["promptTokens"] == 4000
    assert usage["candidatesTokens"] == 1000
    assert usage["thoughtsTokens"] == 600
    assert usage["totalTokens"] == 5600
    assert usage["estimatedCostUsd"] == pytest.approx(2 * expected_per_call, abs=1e-6)
    assert usage["stoppedByBudget"] is False
    assert report.total_spent_usd == pytest.approx(2 * expected_per_call)
    assert report.variants[0].rows[0].cost_usd == pytest.approx(expected_per_call, abs=1e-6)


def test_thinking_config_is_omitted_for_none_and_sent_for_minimal_and_low(tmp_path: Path) -> None:
    from google.genai import types

    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6), client=client)

    bench.run(
        [
            get_variant("flash_lite_default"),
            get_variant("flash36_minimal_default"),
            get_variant("flash36_low_strict"),
        ]
    )

    lite, minimal, low = client.calls
    assert lite.model == "gemini-3.5-flash-lite"
    assert lite.config.thinking_config is None
    assert minimal.model == "gemini-3.6-flash"
    assert minimal.config.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    assert low.config.thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert minimal.config.thinking_config.include_thoughts is None
    assert lite.config.temperature == 0.0


def test_default_prompt_is_the_production_prompt_with_sheet_colors(tmp_path: Path) -> None:
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6), client=client)
    profile = WaterPoloProfile()

    bench.run([get_variant("flash_lite_default")])

    expected = build_cap_grid_prompt(
        allowed_cap_numbers=list(ROSTER),
        expected_cap_color="white",
        opponent_cap_color="blue",
        crop_subject=profile.pass2_crop_subject,
        occlusion_hint=profile.pass2_occlusion_hint,
        goalkeeper_cap_color=profile.goalkeeper_cap_color,
    )
    assert client.calls[0].prompt == expected
    assert "STRICT ABSTENTION" not in client.calls[0].prompt


def test_strict_prompt_extends_the_default_with_abstention_rules(tmp_path: Path) -> None:
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6), client=client)

    bench.run([get_variant("flash_lite_default"), get_variant("flash_lite_strict")])

    default_prompt, strict_prompt = (call.prompt for call in client.calls)
    assert strict_prompt.startswith(default_prompt)
    assert "STRICT ABSTENTION" in strict_prompt
    assert "11 vs 12" in strict_prompt
    assert "14 vs 4" in strict_prompt
    assert "6 vs 8 vs 9" in strict_prompt
    assert "2 vs 3" in strict_prompt


def test_cli_color_overrides_win_and_fill_skip_ocr_runs(tmp_path: Path) -> None:
    events = {1: pass2_record(1, with_ocr=False)}
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6), events, client=client, tracked="white", opponent="blue")

    bench.run([get_variant("flash_lite_default")])

    prompt = client.calls[0].prompt
    assert "Expected cap color of the acting player: white." in prompt
    assert "Opponent team cap color (must NOT be accepted): blue." in prompt


def test_recorded_colors_are_used_when_no_override_is_given(tmp_path: Path) -> None:
    events = {1: pass2_record(1, expected="blue", opponent="white")}
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6), events, client=client)

    bench.run([get_variant("flash_lite_default")])

    assert "Expected cap color of the acting player: blue." in client.calls[0].prompt


def test_crop_filtered_variant_sends_a_repacked_sheet_of_the_surviving_tiles(
    tmp_path: Path,
) -> None:
    crops = [sharp_crop(100, 80, 1), blurry_crop(100, 80), sharp_crop(100, 80, 3)]
    saved, _ = jpeg_roundtrip(build_sheet(crops))
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6), client=client, sheet_bytes=saved)

    bench.run([get_variant("flash_lite_default"), get_variant("flash_lite_strict_filtered")])

    unfiltered, filtered = client.calls
    assert unfiltered.image_bytes == saved
    assert filtered.image_bytes != saved
    assert len(slice_contact_sheet(decode_sheet(unfiltered.image_bytes))) == 3
    assert len(slice_contact_sheet(decode_sheet(filtered.image_bytes))) == 2


def test_crop_filter_with_no_surviving_tile_abstains_locally_without_a_call(
    tmp_path: Path,
) -> None:
    saved, _ = jpeg_roundtrip(build_sheet([blurry_crop(100, 80), blurry_crop(100, 60)]))
    client = FakeGeminiClient(_never_called)
    bench = _make(tmp_path, _labels(6, UNREADABLE), client=client, sheet_bytes=saved)

    report = bench.run([get_variant("flash_lite_strict_filtered")])

    (variant,) = report.variants
    assert client.calls == []
    assert report.total_spent_usd == 0.0
    assert variant.usage_dict()["calls"] == 0
    assert [row.skipped_by_filter for row in variant.rows] == [True, True]
    assert [row.predicted_cap for row in variant.rows] == [None, None]
    assert [row.confidence for row in variant.rows] == [0.0, 0.0]
    assert [row.outcome for row in variant.rows] == ["abstained", "abstained"]
    assert variant.metrics["skippedByFilter"] == 2
    assert variant.metrics["unreadableAbstentionRate"] == 1.0
    assert variant.metrics["readableAbstained"] == 1


def test_a_missing_sheet_image_is_an_error_row_not_a_crash(tmp_path: Path) -> None:
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6, 6), client=client)
    (tmp_path / "debug" / "event_001_crops.jpg").unlink()

    (variant,) = bench.run([get_variant("flash_lite_default")]).variants

    assert len(client.calls) == 1
    assert "cannot load the crop sheet" in (variant.rows[0].error or "")
    assert variant.rows[1].outcome == "correct"


# --- failures ---------------------------------------------------------------------------


def test_an_unexpected_failure_is_recorded_and_the_variant_continues(tmp_path: Path) -> None:
    def respond(index: int, _call: FakeCall) -> dict[str, Any]:
        if index == 0:
            raise RuntimeError("boom")
        return gemini_reply(6)

    client = FakeGeminiClient(respond)
    bench = _make(tmp_path, _labels(6, 6), client=client)

    (variant,) = bench.run([get_variant("flash_lite_default")]).variants

    assert [row.outcome for row in variant.rows] == ["error", "correct"]
    assert variant.rows[0].error == "boom"
    assert variant.rows[0].cost_usd == 0.0
    assert variant.metrics["errorCount"] == 1
    assert variant.metrics["scoredSheets"] == 1


def test_an_unparsable_answer_is_an_error_row_that_is_still_charged(tmp_path: Path) -> None:
    client = FakeGeminiClient(lambda _i, _c: {"consensus_cap_number": "not a number"})
    bench = _make(tmp_path, _labels(6), client=client)

    report = bench.run([get_variant("flash_lite_default")])

    (row,) = report.variants[0].rows
    assert row.outcome == "error"
    assert row.cost_usd == pytest.approx(FLASH_LITE_CALL_COST)
    assert report.total_spent_usd == pytest.approx(FLASH_LITE_CALL_COST)
    assert report.variants[0].usage_dict()["calls"] == 1


def test_a_response_without_usage_is_charged_its_conservative_estimate(tmp_path: Path) -> None:
    client = FakeGeminiClient(constant_reply(6), prompt_tokens=None)
    bench = _make(tmp_path, _labels(6), client=client)

    report = bench.run([get_variant("flash_lite_default")])

    # Never free: the ledger charges the pre-call estimate instead of 0.
    assert report.total_spent_usd > FLASH_LITE_CALL_COST
    assert report.variants[0].rows[0].cost_usd == pytest.approx(report.total_spent_usd)
    assert report.variants[0].usage_dict()["promptTokens"] is None


def test_a_permanent_api_error_aborts_only_that_variant(tmp_path: Path) -> None:
    def respond(_index: int, call: FakeCall) -> dict[str, Any]:
        if call.model == "gemini-3.6-flash":
            raise FakeApiError(400)
        return gemini_reply(6)

    client = FakeGeminiClient(respond)
    bench = _make(tmp_path, _labels(6, 6, 6), client=client)

    report = bench.run([get_variant("flash36_minimal_default"), get_variant("flash_lite_default")])

    broken, healthy = report.variants
    assert broken.aborted is not None
    assert "api_error" in broken.aborted
    assert broken.usage_dict()["calls"] == 1  # the rejected request was dispatched
    assert broken.usage_dict()["totalTokens"] is None  # but it returned no usage
    assert len(broken.rows) == 1
    assert broken.not_evaluated == 2
    assert healthy.aborted is None
    assert healthy.metrics["readableCorrect"] == 3
    assert [c.model for c in client.calls].count("gemini-3.6-flash") == 1


# --- configuration guards ---------------------------------------------------------------


def test_gemini_variants_require_the_roster_before_any_call(tmp_path: Path) -> None:
    client = FakeGeminiClient(_never_called)
    bench = _make(tmp_path, _labels(6), client=client, roster=None)

    variants = [get_variant("flash_lite_default")]

    with pytest.raises(BenchmarkConfigError, match="--snapshot"):
        bench.run(variants)

    assert client.calls == []


def test_gemini_variants_require_an_api_key_or_client(tmp_path: Path) -> None:
    bench = _make(tmp_path, _labels(6))
    bench = CapOcrBenchmark(bench._inputs, PRICING, 1.0, GeminiAccess(api_key="  "))

    variants = [get_variant("flash_lite_default")]

    with pytest.raises(BenchmarkConfigError, match="GEMINI_API_KEY"):
        bench.run(variants)


def test_unpriced_models_are_refused_before_any_call(tmp_path: Path) -> None:
    pricing = {k: v for k, v in PRICING.items() if k != "gemini-3.6-flash"}
    client = FakeGeminiClient(_never_called)
    bench = _make(tmp_path, _labels(6), client=client, pricing=pricing)

    variants = [get_variant("flash_lite_default"), get_variant("flash36_minimal_default")]

    with pytest.raises(BenchmarkConfigError, match="gemini-3.6-flash"):
        bench.run(variants)

    assert client.calls == []


def test_labels_outside_the_roster_are_rejected_before_any_call(tmp_path: Path) -> None:
    client = FakeGeminiClient(_never_called)
    bench = _make(tmp_path, _labels(6, 9), client=client)
    variants = [get_variant("flash_lite_default")]

    with pytest.raises(BenchmarkConfigError, match=r"event_002_crops.jpg \(#9\)"):
        bench.run(variants)

    assert client.calls == []


def test_a_clear_non_roster_reading_on_an_unreadable_sheet_scores_as_an_abstention(
    tmp_path: Path,
) -> None:
    # The resolver only accepts roster caps, so the model's clear "#9" is dropped: that is the
    # production behavior the benchmark measures, and "unreadable" is the matching label.
    client = FakeGeminiClient(constant_reply(9, 0.95))
    bench = _make(tmp_path, _labels(UNREADABLE), client=client)

    (variant,) = bench.run([get_variant("flash_lite_default")]).variants

    assert len(client.calls) == 1
    assert variant.rows[0].predicted_cap is None
    assert variant.rows[0].outcome == "abstained"


def test_the_recorded_variant_needs_no_roster_so_any_label_is_scored(tmp_path: Path) -> None:
    bench = _make(tmp_path, _labels(9), roster=None)

    (variant,) = bench.run([get_variant("recorded")]).variants

    assert variant.metrics["scoredSheets"] == 1


def test_a_negative_max_cost_is_rejected(tmp_path: Path) -> None:
    bench = _make(tmp_path, _labels(6))

    with pytest.raises(BenchmarkConfigError, match="non-negative"):
        CapOcrBenchmark(bench._inputs, PRICING, -0.01)


# --- budget guard -----------------------------------------------------------------------


def _floor_estimate(tmp_path: Path, variant_name: str = "flash_lite_default") -> float:
    """The guard's conservative estimate for the first call of a variant on the fake sheets."""
    from video_analyzer.eval.cap_ocr_budget import BudgetGuard

    probe_client = FakeGeminiClient(constant_reply(6))
    probe = _make(tmp_path / "probe", _labels(6), client=probe_client)
    probe.run([get_variant(variant_name)])
    sheet = decode_sheet(probe_client.calls[0].image_bytes)
    guard = BudgetGuard(1.0, PRICING)
    return guard.estimate_next_call(
        get_variant(variant_name), sheet.shape[0], sheet.shape[1], probe_client.calls[0].prompt
    )


def test_budget_guard_stops_before_the_call_that_could_pass_the_limit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    floor = _floor_estimate(tmp_path)
    assert floor > FLASH_LITE_CALL_COST
    # Two real calls fit; a third would need spent + floor > limit.
    limit = 2 * FLASH_LITE_CALL_COST + floor - 1e-5
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6, 6, 6, 6, 6), client=client, max_cost=limit)

    with caplog.at_level("INFO", logger="video_analyzer.eval.cap_ocr_benchmark"):
        report = bench.run([get_variant("flash_lite_default")])

    (variant,) = report.variants
    assert len(client.calls) == 2
    assert variant.stopped_by_budget is True
    assert variant.not_evaluated == 3
    assert len(variant.rows) == 2
    assert report.stopped_by_budget is True
    assert report.total_spent_usd == pytest.approx(2 * FLASH_LITE_CALL_COST)
    assert report.total_spent_usd <= limit
    assert variant.usage_dict()["stoppedByBudget"] is True
    assert variant.metrics["scoredSheets"] == 2
    messages = " ".join(record.getMessage() for record in caplog.records)
    assert "flash_lite_default stopped before its next call" in messages
    assert "variant flash_lite_default: 2 call(s)" in messages
    assert "STOPPED BY BUDGET" in messages


def test_budget_guard_applies_across_variants(tmp_path: Path) -> None:
    floor = _floor_estimate(tmp_path)
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(
        tmp_path, _labels(6, 6), client=client, max_cost=FLASH_LITE_CALL_COST + floor - 1e-5
    )

    report = bench.run([get_variant("flash_lite_default"), get_variant("flash_lite_strict")])

    first, second = report.variants
    assert len(client.calls) == 1
    assert first.stopped_by_budget is True
    assert len(first.rows) == 1
    assert second.stopped_by_budget is True
    assert second.rows == []
    assert second.not_evaluated == 2
    assert report.total_spent_usd == pytest.approx(FLASH_LITE_CALL_COST)


def test_a_zero_budget_issues_no_call_at_all(tmp_path: Path) -> None:
    client = FakeGeminiClient(_never_called)
    bench = _make(tmp_path, _labels(6, 6), client=client, max_cost=0.0)

    report = bench.run([get_variant("recorded"), get_variant("flash_lite_default")])

    recorded, gemini = report.variants
    assert client.calls == []
    assert recorded.stopped_by_budget is False
    assert recorded.metrics["scoredSheets"] == 2
    assert gemini.stopped_by_budget is True
    assert report.total_spent_usd == 0.0


def test_the_guard_uses_the_most_expensive_call_seen_for_the_next_estimate(tmp_path: Path) -> None:
    from video_analyzer.eval.cap_ocr_budget import BudgetGuard
    from video_analyzer.schemas.draft import GeminiTokenUsage

    variant = get_variant("flash_lite_default")
    guard = BudgetGuard(1.0, PRICING)
    floor = guard.estimate_next_call(variant, 256, 768, "prompt")

    cost = guard.charge(
        variant, GeminiTokenUsage(call_count=1, prompt_tokens=400_000, candidates_tokens=0), 0.0
    )

    assert cost == pytest.approx(0.12)
    assert guard.estimate_next_call(variant, 256, 768, "prompt") == pytest.approx(0.12)
    assert guard.estimate_next_call(variant, 256, 768, "prompt") > floor
    assert guard.would_exceed(0.9) is True
    assert guard.would_exceed(0.88) is False


def test_the_job_scope_budget_breaker_is_a_second_line_of_defense(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Even if the pre-call estimate wrongly allowed every call, the resilience layer's budget
    # ceiling trips once the real spend reaches --max-cost and blocks the next call.
    from video_analyzer.eval.cap_ocr_budget import BudgetGuard

    monkeypatch.setattr(BudgetGuard, "would_exceed", lambda _self, _estimate: False)
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6, 6, 6), client=client, max_cost=FLASH_LITE_CALL_COST / 2)

    (variant,) = bench.run([get_variant("flash_lite_default")]).variants

    assert len(client.calls) == 1
    assert variant.stopped_by_budget is True
    assert variant.aborted is None
    assert len(variant.rows) == 1


# --- report -----------------------------------------------------------------------------


def test_report_json_carries_variant_metrics_usage_and_rows(tmp_path: Path) -> None:
    client = FakeGeminiClient(_sequence(6, 12))
    bench = _make(tmp_path, _labels(6, 11), client=client)

    report = bench.run([get_variant("flash_lite_default")])
    out = tmp_path / "out" / "report.json"
    write_report(report, out)

    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["schemaVersion"] == 1
    assert payload["maxCostUsd"] == 1.0
    assert payload["stoppedByBudget"] is False
    (variant,) = payload["variants"]
    assert variant["name"] == "flash_lite_default"
    assert variant["model"] == "gemini-3.5-flash-lite"
    assert variant["promptMode"] == "default"
    assert variant["thinkingLevel"] is None
    assert variant["cropFilter"] is None
    assert variant["scoredSheets"] == 2
    assert variant["readableAccuracy"] == 0.5
    assert variant["confidentWrongCount"] == 1
    assert len(variant["calibration"]) == 5
    assert variant["usage"]["calls"] == 2
    assert [row["predictedCap"] for row in variant["rows"]] == [6, 12]
    assert variant["rows"][1]["outcome"] == "wrong"


def test_report_table_lists_every_variant_and_flags_a_budget_stop(tmp_path: Path) -> None:
    client = FakeGeminiClient(constant_reply(6))
    bench = _make(tmp_path, _labels(6, 6), client=client, max_cost=0.0)

    report = bench.run([get_variant("recorded"), get_variant("flash_lite_default")])
    table = "\n".join(report.format_table())

    assert isinstance(report, BenchmarkReport)
    assert "recorded" in table
    assert "flash_lite_default" in table
    assert "STOPPED BY BUDGET" in table
    assert "total spent $0.0000 of $0.00 budget" in table


def test_calls_count_dispatched_requests_including_retries(tmp_path: Path) -> None:
    def respond(index: int, _call: FakeCall) -> dict[str, Any]:
        if index == 0:
            raise FakeApiError(503)  # transient: retried by the resilience layer
        return gemini_reply(6)

    client = FakeGeminiClient(respond)
    bench = _make(tmp_path, _labels(6), client=client)

    report = bench.run([get_variant("flash_lite_default")])

    usage = report.variants[0].usage_dict()
    assert len(client.calls) == 2
    assert usage["calls"] == 2
    assert usage["totalTokens"] == 2000  # only the successful response carried usage
    assert report.variants[0].metrics["readableCorrect"] == 1


def test_calls_blocked_before_dispatch_are_not_counted(tmp_path: Path) -> None:
    client = FakeGeminiClient(_never_called)
    bench = _make(tmp_path, _labels(6, 6), client=client, max_cost=0.0)

    report = bench.run([get_variant("recorded"), get_variant("flash_lite_default")])

    assert [v.usage_dict()["calls"] for v in report.variants] == [0, 0]
    assert client.calls == []
