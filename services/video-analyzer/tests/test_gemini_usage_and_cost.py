"""Unit tests for Gemini default models, usage_metadata aggregation, and USD cost estimation."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from video_analyzer.config import (
    DEFAULT_GEMINI_MODEL,
    DEFAULT_GEMINI_MODEL_PRICING_USD_PER_1M,
    GEMINI_BATCH_PRICE_MULTIPLIER,
    Settings,
    normalize_gemini_model_name,
)
from video_analyzer.pass1.gemini_client import GeminiPass1Analyzer
from video_analyzer.pass1.models import Pass1ChunkResult
from video_analyzer.pass2.cap_resolver import GeminiCropGridCapResolver
from video_analyzer.schemas.draft import (
    GeminiCostEstimate,
    GeminiStageUsageDiagnostics,
    GeminiTokenUsage,
)
from video_analyzer.usage import (
    aggregate_token_usage,
    build_gemini_usage_diagnostics,
    estimate_call_cost_usd,
    estimate_stage_cost,
    extract_usage_metadata,
    extract_usage_or_unknown,
    usage_by_model,
    with_pass2_runs,
)

# Fixed rates keep the arithmetic assertions independent of the shipped default price list.
_FIXED_PRICING: dict[str, dict[str, float]] = {
    "gemini-4-hydrogen": {"input": 0.50, "output": 3.00},
    "gemini-4-neon": {"input": 3.00, "output": 15.00},
    "gemini-3.5-flash-lite": {"input": 0.10, "output": 0.40},
}

_ENV_KEYS_AFFECTING_DEFAULTS: tuple[str, ...] = (
    "GEMINI_PASS1_MODEL",
    "GEMINI_VERIFIER_MODEL",
    "GEMINI_VERIFIER_FAST_MODEL",
    "GEMINI_PASS2_MODEL",
    "GEMINI_PASS1_THINKING_LEVEL",
    "GEMINI_VERIFIER_THINKING_LEVEL",
    "GEMINI_VERIFIER_FAST_THINKING_LEVEL",
    "GEMINI_PASS2_THINKING_LEVEL",
    "GEMINI_MODEL_PRICING_USD_PER_1M",
    "GEMINI_MAX_CALLS_PER_JOB",
    "GEMINI_MAX_ESTIMATED_COST_USD",
)


@pytest.fixture(autouse=True)
def _clean_gemini_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default-settings tests must not see Gemini overrides from the developer's environment."""
    for name in _ENV_KEYS_AFFECTING_DEFAULTS:
        monkeypatch.delenv(name, raising=False)


def test_default_gemini_models_and_independent_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GEMINI_PASS1_MODEL",
        "GEMINI_VERIFIER_MODEL",
        "GEMINI_PASS2_MODEL",
        "GEMINI_MODEL_PRICING_USD_PER_1M",
    ):
        monkeypatch.delenv(name, raising=False)

    defaults = Settings(_env_file=None)
    assert defaults.gemini_pass1_model == "gemini-4-hydrogen"
    assert defaults.gemini_verifier_model == "gemini-4-hydrogen"
    assert defaults.gemini_pass2_model == "gemini-3.8-flash"
    assert DEFAULT_GEMINI_MODEL == "gemini-4-hydrogen"
    assert GeminiPass1Analyzer(api_key="test-key")._model_name == "gemini-4-hydrogen"
    assert GeminiCropGridCapResolver(api_key="test-key")._model_name == "gemini-3.8-flash"

    monkeypatch.setenv("GEMINI_PASS1_MODEL", "gemini-3.8-flash")
    monkeypatch.setenv("GEMINI_VERIFIER_MODEL", "gemini-4-neon")
    monkeypatch.setenv("GEMINI_PASS2_MODEL", "gemini-4-hydrogen")
    overridden = Settings(_env_file=None)
    assert overridden.gemini_pass1_model == "gemini-3.8-flash"
    assert overridden.gemini_verifier_model == "gemini-4-neon"
    assert overridden.gemini_pass2_model == "gemini-4-hydrogen"


def test_thinking_level_defaults_and_unset_values(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GEMINI_PASS1_THINKING_LEVEL",
        "GEMINI_VERIFIER_THINKING_LEVEL",
        "GEMINI_PASS2_THINKING_LEVEL",
    ):
        monkeypatch.delenv(name, raising=False)

    defaults = Settings(_env_file=None)
    assert defaults.gemini_pass1_thinking_level == "LOW"
    # An unset level would let the verifier think with the model's large default budget.
    assert defaults.gemini_verifier_thinking_level == "LOW"
    # gemini-3.8-flash rejects MINIMAL, so Pass 2 defaults to LOW (#210).
    assert defaults.gemini_pass2_thinking_level == "LOW"

    monkeypatch.setenv("GEMINI_PASS1_THINKING_LEVEL", "none")
    monkeypatch.setenv("GEMINI_VERIFIER_THINKING_LEVEL", "medium")
    monkeypatch.setenv("GEMINI_PASS2_THINKING_LEVEL", "")
    overridden = Settings(_env_file=None)
    assert overridden.gemini_pass1_thinking_level is None
    assert overridden.gemini_verifier_thinking_level == "MEDIUM"
    assert overridden.gemini_pass2_thinking_level is None

    monkeypatch.setenv("GEMINI_PASS1_THINKING_LEVEL", "extreme")
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_pricing_table_covers_all_three_default_model_slots() -> None:
    table = Settings(_env_file=None).resolved_gemini_model_pricing
    for model in ("gemini-4-hydrogen", "gemini-4-neon", "gemini-3.5-flash-lite"):
        assert model in DEFAULT_GEMINI_MODEL_PRICING_USD_PER_1M
        assert table[model]["input"] > 0
        assert table[model]["output"] > 0
    assert table["gemini-3.5-flash-lite"] == {"input": 0.30, "output": 2.50}
    assert table["gemini-4-hydrogen"] == {"input": 1.50, "output": 7.50}
    # Standard rate since 2027; the Batch API costs half of it.
    assert table["gemini-3.8-flash"] == {"input": 1.50, "output": 7.50}
    assert GEMINI_BATCH_PRICE_MULTIPLIER == 0.5


def test_budget_settings_default_and_unlimited_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_MAX_CALLS_PER_JOB", raising=False)
    monkeypatch.delenv("GEMINI_MAX_ESTIMATED_COST_USD", raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.gemini_max_calls_per_job == 120
    assert defaults.gemini_max_estimated_cost_usd == 3.0

    monkeypatch.setenv("GEMINI_MAX_CALLS_PER_JOB", "")
    monkeypatch.setenv("GEMINI_MAX_ESTIMATED_COST_USD", "none")
    unlimited = Settings(_env_file=None)
    assert unlimited.gemini_max_calls_per_job is None
    assert unlimited.gemini_max_estimated_cost_usd is None


def test_usage_diagnostics_include_verifier_slot_and_pass2_model() -> None:
    pricing = _FIXED_PRICING
    usage = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=1_000_000,
        candidates_tokens=100_000,
        thoughts_tokens=0,
        total_tokens=1_100_000,
    )
    diagnostics = build_gemini_usage_diagnostics(
        pass1_model="gemini-4-hydrogen",
        pass1_usages=[usage],
        pass2_model="gemini-3.5-flash-lite",
        pass2_usages=[usage],
        pricing_table=pricing,
        verifier_model="gemini-4-neon",
        verifier_usages=[usage],
    )
    assert diagnostics.pass2.model == "gemini-3.5-flash-lite"
    assert diagnostics.verifier.model == "gemini-4-neon"
    assert diagnostics.verifier.usage.call_count == 1
    assert diagnostics.total.call_count == 3
    # neon: $3.00 in + 0.1M * $15.00 out = $4.50
    assert diagnostics.verifier.estimated_cost is not None
    assert diagnostics.verifier.estimated_cost.total_cost_usd == pytest.approx(4.5)

    unused = build_gemini_usage_diagnostics(
        pass1_model="gemini-4-hydrogen",
        pass1_usages=[usage],
        pass2_model="gemini-3.5-flash-lite",
        pass2_usages=[],
        pricing_table=pricing,
        verifier_model="gemini-4-hydrogen",
    )
    assert unused.verifier.model == "gemini-4-hydrogen"
    assert unused.verifier.usage.call_count == 0
    assert unused.verifier.estimated_cost is None


def test_estimate_call_cost_usd_is_zero_without_pricing_or_metadata() -> None:
    pricing = _FIXED_PRICING
    usage = GeminiTokenUsage(
        call_count=1, prompt_tokens=1_000_000, candidates_tokens=0, total_tokens=1_000_000
    )
    assert estimate_call_cost_usd("gemini-4-hydrogen", usage, pricing) == pytest.approx(0.5)
    assert estimate_call_cost_usd("unpriced-model", usage, pricing) == 0.0
    assert estimate_call_cost_usd("gemini-4-hydrogen", GeminiTokenUsage(), pricing) == 0.0


def test_pass1_chunk_result_json_schema_excludes_token_usage() -> None:
    schema = Pass1ChunkResult.model_json_schema()
    assert "token_usage" not in schema.get("properties", {})
    assert set(schema.get("properties", {}).keys()) == {
        "tracked_attack_direction",
        "period_events",
        "time_anchors",
    }

    chunk = Pass1ChunkResult(
        period_events=[],
        time_anchors=[],
        token_usage=GeminiTokenUsage(call_count=1, prompt_tokens=10, total_tokens=10),
    )
    assert "token_usage" not in chunk.model_dump()


def test_normalize_gemini_model_name() -> None:
    assert normalize_gemini_model_name("  models/Gemini-4-Hydrogen  ") == "gemini-4-hydrogen"
    assert normalize_gemini_model_name("MODELS/gemini-3.8-flash") == "gemini-3.8-flash"
    assert normalize_gemini_model_name("gemini-3.5-flash-lite") == "gemini-3.5-flash-lite"


def test_extract_usage_metadata_handles_full_partial_and_missing_values() -> None:
    full_response = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count=1200,
            candidates_token_count=300,
            thoughts_token_count=150,
            cached_content_token_count=200,
            total_token_count=1650,
        )
    )
    full = extract_usage_metadata(full_response)
    assert full is not None
    assert full.call_count == 1
    assert full.prompt_tokens == 1200
    assert full.candidates_tokens == 300
    assert full.thoughts_tokens == 150
    assert full.cached_content_tokens == 200
    assert full.total_tokens == 1650

    partial_response = SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count=500,
            candidates_token_count=100,
            thoughts_token_count=None,
            cached_content_token_count=None,
            total_token_count=None,
        )
    )
    partial = extract_usage_metadata(partial_response)
    assert partial is not None
    assert partial.call_count == 1
    assert partial.prompt_tokens == 500
    assert partial.candidates_tokens == 100
    assert partial.thoughts_tokens is None
    assert partial.cached_content_tokens is None
    assert partial.total_tokens is None

    prompt_only = extract_usage_metadata(
        SimpleNamespace(
            usage_metadata=SimpleNamespace(
                prompt_token_count=400,
                candidates_token_count=None,
                thoughts_token_count=None,
                cached_content_token_count=None,
                total_token_count=None,
            )
        )
    )
    assert prompt_only is not None
    assert prompt_only.prompt_tokens == 400
    assert prompt_only.candidates_tokens is None
    assert prompt_only.thoughts_tokens is None

    assert extract_usage_metadata(SimpleNamespace(text="ok")) is None
    assert extract_usage_metadata(SimpleNamespace(usage_metadata=None)) is None
    assert (
        extract_usage_metadata(
            SimpleNamespace(
                usage_metadata=SimpleNamespace(
                    prompt_token_count=None,
                    candidates_token_count=None,
                    thoughts_token_count=None,
                    cached_content_token_count=None,
                    total_token_count=None,
                )
            )
        )
        is None
    )


def test_aggregate_token_usage_sums_across_calls_and_ignores_none() -> None:
    u1 = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=1000,
        candidates_tokens=200,
        thoughts_tokens=50,
        cached_content_tokens=100,
        total_tokens=1250,
    )
    u2 = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=2000,
        candidates_tokens=400,
        thoughts_tokens=100,
        cached_content_tokens=0,
        total_tokens=2500,
    )
    agg = aggregate_token_usage([u1, None, u2])
    assert agg.call_count == 2
    assert agg.prompt_tokens == 3000
    assert agg.candidates_tokens == 600
    assert agg.thoughts_tokens == 150
    assert agg.cached_content_tokens == 100
    assert agg.total_tokens == 3750


def test_estimate_stage_cost_bills_thinking_tokens_at_output_rate_without_double_counting() -> None:
    usage = GeminiTokenUsage(
        call_count=2,
        prompt_tokens=1_000_000,
        candidates_tokens=250_000,
        thoughts_tokens=250_000,
        cached_content_tokens=0,
        # Intentionally inflated total_tokens to verify billing uses prompt + candidates + thoughts
        total_tokens=9_999_999,
    )
    cost = estimate_stage_cost(
        "  models/gemini-4-hydrogen ",
        usage,
        _FIXED_PRICING,
    )
    assert cost.is_estimate is True
    assert cost.pricing_configured is True
    assert cost.currency == "USD"
    # 1M * $0.50 = $0.50 input; (250k + 250k) * $3.00 / 1M = $1.50 output
    assert cost.input_cost_usd == pytest.approx(0.50)
    assert cost.output_cost_usd == pytest.approx(1.50)
    assert cost.total_cost_usd == pytest.approx(2.00)


def test_custom_pricing_overrides_via_env_json_and_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(
        "GEMINI_MODEL_PRICING_USD_PER_1M",
        json.dumps(
            {
                "models/gemini-4-hydrogen": {"input": 1.00, "output": 4.00},
                "custom-gemini-next": {"input": 0.20, "output": 0.80},
            }
        ),
    )
    settings = Settings(_env_file=None)
    pricing = settings.resolved_gemini_model_pricing
    assert pricing["gemini-4-hydrogen"] == {"input": 1.00, "output": 4.00}
    assert pricing["custom-gemini-next"] == {"input": 0.20, "output": 0.80}
    # Default models not overridden remain available
    assert "gemini-3.5-flash-lite" in pricing

    pricing_file = tmp_path / "pricing.json"
    pricing_file.write_text(
        json.dumps({"gemini-custom-file": {"input": 0.75, "output": 2.25}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GEMINI_MODEL_PRICING_USD_PER_1M", str(pricing_file))
    file_settings = Settings(_env_file=None)
    assert file_settings.resolved_gemini_model_pricing["gemini-custom-file"] == {
        "input": 0.75,
        "output": 2.25,
    }


def test_mixed_pass1_and_pass2_models_pricing_and_unconfigured_fallback() -> None:
    p1_usage = GeminiTokenUsage(
        call_count=2,
        prompt_tokens=1_000_000,
        candidates_tokens=100_000,
        thoughts_tokens=100_000,
        total_tokens=1_200_000,
    )
    p2_usage = GeminiTokenUsage(
        call_count=3,
        prompt_tokens=500_000,
        candidates_tokens=50_000,
        thoughts_tokens=50_000,
        total_tokens=600_000,
    )

    # 1. Both stages use different configured models
    diag_both = build_gemini_usage_diagnostics(
        pass1_model="models/gemini-4-hydrogen",
        pass1_usages=[p1_usage],
        pass2_model="gemini-3.5-flash-lite",
        pass2_usages=[p2_usage],
        pricing_table=_FIXED_PRICING,
    )
    assert diag_both.pass1.estimated_cost is not None
    assert diag_both.pass2.estimated_cost is not None
    assert diag_both.estimated_cost is not None
    assert diag_both.estimated_cost.pricing_configured is True
    # Pass 1: 1.0*0.50 + 0.2*3.00 = 0.50 + 0.60 = 1.10
    # Pass 2: 0.5*0.10 + 0.1*0.40 = 0.05 + 0.04 = 0.09
    assert diag_both.pass1.estimated_cost.total_cost_usd == pytest.approx(1.10)
    assert diag_both.pass2.estimated_cost.total_cost_usd == pytest.approx(0.09)
    assert diag_both.estimated_cost.input_cost_usd == pytest.approx(0.55)
    assert diag_both.estimated_cost.output_cost_usd == pytest.approx(0.64)
    assert diag_both.estimated_cost.total_cost_usd == pytest.approx(1.19)

    # 2. Mixed: Pass 1 configured, Pass 2 unconfigured (both active) -> totalCostUsd must be None
    diag_mixed_unknown = build_gemini_usage_diagnostics(
        pass1_model="gemini-4-hydrogen",
        pass1_usages=[p1_usage],
        pass2_model="gemini-experimental-unknown",
        pass2_usages=[p2_usage],
        pricing_table=_FIXED_PRICING,
    )
    assert diag_mixed_unknown.pass1.estimated_cost is not None
    assert diag_mixed_unknown.pass1.estimated_cost.pricing_configured is True
    assert diag_mixed_unknown.pass1.estimated_cost.total_cost_usd == pytest.approx(1.10)

    assert diag_mixed_unknown.pass2.estimated_cost is not None
    assert diag_mixed_unknown.pass2.estimated_cost.pricing_configured is False
    assert diag_mixed_unknown.pass2.estimated_cost.total_cost_usd is None

    assert diag_mixed_unknown.estimated_cost is not None
    assert diag_mixed_unknown.estimated_cost.pricing_configured is False
    assert diag_mixed_unknown.estimated_cost.input_cost_usd is None
    assert diag_mixed_unknown.estimated_cost.output_cost_usd is None
    assert diag_mixed_unknown.estimated_cost.total_cost_usd is None
    assert "gemini-experimental-unknown" in (diag_mixed_unknown.estimated_cost.note or "")

    # 3. Pass 1 active & configured, Pass 2 inactive (0 calls) -> total equals Pass 1
    diag_inactive_p2 = build_gemini_usage_diagnostics(
        pass1_model="gemini-4-hydrogen",
        pass1_usages=[p1_usage],
        pass2_model="gemini-experimental-unknown",
        pass2_usages=[],
        pricing_table=_FIXED_PRICING,
    )
    assert diag_inactive_p2.pass2.estimated_cost is None
    assert diag_inactive_p2.estimated_cost is not None
    assert diag_inactive_p2.estimated_cost.pricing_configured is True
    assert diag_inactive_p2.estimated_cost.total_cost_usd == pytest.approx(1.10)


def test_pricing_validation_rejects_non_finite_and_negative_rates_but_allows_zero() -> None:
    zero_settings = Settings(
        _env_file=None,
        gemini_model_pricing_usd_per_1m={"gemini-4-hydrogen": {"input": 0.0, "output": 0}},
    )
    assert zero_settings.resolved_gemini_model_pricing["gemini-4-hydrogen"] == {
        "input": 0.0,
        "output": 0.0,
    }

    for bad_rate in (float("nan"), float("inf"), float("-inf"), -0.01):
        with pytest.raises(ValueError, match="finite non-negative"):
            Settings(
                _env_file=None,
                gemini_model_pricing_usd_per_1m={
                    "gemini-4-hydrogen": {"input": bad_rate, "output": 1.0}
                },
            )
        with pytest.raises(ValueError, match="finite non-negative"):
            Settings(
                _env_file=None,
                gemini_model_pricing_usd_per_1m={
                    "gemini-4-hydrogen": {"input": 1.0, "output": bad_rate}
                },
            )


def test_estimate_stage_cost_handles_nullable_counters_and_non_thinking_models() -> None:
    # 1. Missing prompt_tokens or candidates_tokens -> unavailable cost with note
    missing_candidates = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=1_000_000,
        candidates_tokens=None,
        thoughts_tokens=None,
        total_tokens=1_000_000,
    )
    cost_missing = estimate_stage_cost(
        "gemini-4-hydrogen",
        missing_candidates,
        _FIXED_PRICING,
    )
    assert cost_missing.pricing_configured is True
    assert cost_missing.input_cost_usd is None
    assert cost_missing.output_cost_usd is None
    assert cost_missing.total_cost_usd is None
    assert cost_missing.note is not None

    # 2. thoughts_tokens is None AND total_tokens > prompt + candidates -> unaccounted tokens
    unaccounted = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=1_000_000,
        candidates_tokens=100_000,
        thoughts_tokens=None,
        total_tokens=1_250_000,
    )
    cost_unaccounted = estimate_stage_cost(
        "gemini-4-hydrogen",
        unaccounted,
        _FIXED_PRICING,
    )
    assert cost_unaccounted.pricing_configured is True
    assert cost_unaccounted.total_cost_usd is None
    assert "thoughts_token_count" in (cost_unaccounted.note or "")

    # 3. Non-thinking model: thoughts_tokens is None, total_tokens absent -> billable cleanly
    non_thinking_no_total = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=1_000_000,
        candidates_tokens=100_000,
        thoughts_tokens=None,
        total_tokens=None,
    )
    cost_nt1 = estimate_stage_cost(
        "gemini-4-hydrogen",
        non_thinking_no_total,
        _FIXED_PRICING,
    )
    assert non_thinking_no_total.thoughts_tokens is None
    assert cost_nt1.pricing_configured is True
    assert cost_nt1.input_cost_usd == pytest.approx(0.50)
    assert cost_nt1.output_cost_usd == pytest.approx(0.30)
    assert cost_nt1.total_cost_usd == pytest.approx(0.80)

    # 4. Non-thinking model: thoughts_tokens is None, total_tokens matches sum -> billable
    non_thinking_exact_total = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=1_000_000,
        candidates_tokens=100_000,
        thoughts_tokens=None,
        total_tokens=1_100_000,
    )
    cost_nt2 = estimate_stage_cost(
        "gemini-4-hydrogen",
        non_thinking_exact_total,
        _FIXED_PRICING,
    )
    assert non_thinking_exact_total.thoughts_tokens is None
    assert cost_nt2.pricing_configured is True
    assert cost_nt2.total_cost_usd == pytest.approx(0.80)


def test_aggregate_preserves_unavailable_cost_across_mixed_partial_calls() -> None:
    call_with_unaccounted = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=1_000_000,
        candidates_tokens=100_000,
        thoughts_tokens=None,
        total_tokens=1_250_000,
    )
    call_without_total = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=500_000,
        candidates_tokens=50_000,
        thoughts_tokens=20_000,
        total_tokens=None,
    )

    aggregated = aggregate_token_usage([call_with_unaccounted, call_without_total])
    assert aggregated.call_count == 2
    assert aggregated.prompt_tokens == 1_500_000
    assert aggregated.candidates_tokens == 150_000
    assert aggregated.thoughts_tokens is None
    assert aggregated.total_tokens is None
    assert "hasUnaccountedTokens" not in aggregated.model_dump(by_alias=True)

    stage_cost = estimate_stage_cost(
        "gemini-4-hydrogen",
        aggregated,
        _FIXED_PRICING,
    )
    assert stage_cost.pricing_configured is True
    assert stage_cost.input_cost_usd is None
    assert stage_cost.output_cost_usd is None
    assert stage_cost.total_cost_usd is None
    assert "thoughts_token_count" in (stage_cost.note or "")

    diag = build_gemini_usage_diagnostics(
        pass1_model="gemini-4-hydrogen",
        pass1_usages=[call_with_unaccounted, call_without_total],
        pass2_model="gemini-4-hydrogen",
        pass2_usages=[],
        pricing_table=_FIXED_PRICING,
    )
    assert diag.pass1.estimated_cost is not None
    assert diag.pass1.estimated_cost.total_cost_usd is None
    assert diag.estimated_cost is not None
    assert diag.estimated_cost.pricing_configured is True
    assert diag.estimated_cost.total_cost_usd is None


def test_extract_usage_or_unknown_counts_calls_without_usable_metadata() -> None:
    unknown = extract_usage_or_unknown(SimpleNamespace(text="ok"))

    assert unknown.call_count == 1
    assert unknown.prompt_tokens is None
    assert unknown.total_tokens is None

    known = extract_usage_or_unknown(
        SimpleNamespace(usage_metadata=SimpleNamespace(prompt_token_count=5))
    )
    assert known.call_count == 1
    assert known.prompt_tokens == 5


def test_missing_metadata_calls_keep_aggregate_totals_unknown_instead_of_zero() -> None:
    full = GeminiTokenUsage(call_count=1, prompt_tokens=100, candidates_tokens=10, total_tokens=110)
    unknown = extract_usage_or_unknown(SimpleNamespace(text="ok"))

    total = aggregate_token_usage([full, unknown])

    assert total.call_count == 2
    assert total.prompt_tokens is None
    assert total.candidates_tokens is None
    assert total.total_tokens is None


def test_mixed_metadata_and_blind_calls_keep_optional_counters_unknown() -> None:
    reported = GeminiTokenUsage(
        call_count=1,
        prompt_tokens=100,
        candidates_tokens=10,
        thoughts_tokens=20,
        cached_content_tokens=30,
        total_tokens=130,
    )
    blind = extract_usage_or_unknown(SimpleNamespace(text="ok"))

    total = aggregate_token_usage([reported, blind])

    assert total.call_count == 2
    assert total.thoughts_tokens is None
    assert total.cached_content_tokens is None


def test_optional_counters_still_sum_when_every_call_reported_metadata() -> None:
    first = GeminiTokenUsage(
        call_count=1, prompt_tokens=1, candidates_tokens=1, thoughts_tokens=20, total_tokens=22
    )
    second = GeminiTokenUsage(call_count=1, prompt_tokens=1, candidates_tokens=1, total_tokens=2)

    total = aggregate_token_usage([first, second])

    assert total.thoughts_tokens == 20  # a call that omits thoughts is not a blind call
    assert total.cached_content_tokens is None


# ------------------------------------------------------------------ several models per stage (#265)

_TIER_PRICING: dict[str, dict[str, float]] = {
    "gemini-4-hydrogen": {"input": 1.50, "output": 7.50},
    "gemini-3.8-flash": {"input": 0.50, "output": 3.00},
}


def _tagged(
    model_name: str | None, prompt: int | None = 1_000_000, output: int = 100_000
) -> GeminiTokenUsage:
    return GeminiTokenUsage(
        call_count=1,
        prompt_tokens=prompt,
        candidates_tokens=output,
        thoughts_tokens=0,
        total_tokens=None if prompt is None else prompt + output,
        model_name=model_name,
    )


def _verifier_diagnostics(
    usages: list[GeminiTokenUsage], pricing: dict[str, dict[str, float]] | None = None
):
    return build_gemini_usage_diagnostics(
        pass1_model="gemini-4-hydrogen",
        pass1_usages=[_tagged(None)],
        pass2_model="gemini-3.8-flash",
        pass2_usages=[],
        pricing_table=pricing or _TIER_PRICING,
        verifier_model="gemini-4-hydrogen",
        verifier_usages=(usage for usage in usages),
    )


def test_verifier_cost_sums_each_model_at_its_own_rates() -> None:
    usages = [
        _tagged("gemini-4-hydrogen"),
        _tagged("models/Gemini-3.8-Flash"),
        _tagged("gemini-3.8-flash", prompt=2_000_000, output=200_000),
    ]

    diagnostics = _verifier_diagnostics(usages)

    verifier = diagnostics.verifier
    assert verifier.model == "gemini-4-hydrogen"
    assert (verifier.usage.call_count, verifier.usage.prompt_tokens) == (3, 4_000_000)
    assert verifier.estimated_cost is not None
    # strong: $1.50 + $0.75; fast: 3M x $0.50 + 0.3M x $3.00 = $1.50 + $0.90
    assert verifier.estimated_cost.input_cost_usd == pytest.approx(3.0)
    assert verifier.estimated_cost.output_cost_usd == pytest.approx(1.65)
    assert verifier.estimated_cost.total_cost_usd == pytest.approx(4.65)
    assert diagnostics.estimated_cost is not None
    assert diagnostics.estimated_cost.total_cost_usd == pytest.approx(4.65 + 2.25)
    assert diagnostics.total.call_count == 4


def test_a_verifier_that_only_used_the_fast_model_is_priced_at_the_fast_rates() -> None:
    diagnostics = _verifier_diagnostics([_tagged("gemini-3.8-flash")])

    assert diagnostics.verifier.model == "gemini-4-hydrogen"
    assert diagnostics.verifier.estimated_cost is not None
    assert diagnostics.verifier.estimated_cost.total_cost_usd == pytest.approx(0.8)


def test_tagging_every_usage_with_the_stage_model_changes_nothing() -> None:
    untagged = _verifier_diagnostics([_tagged(None), _tagged(None)])
    tagged = _verifier_diagnostics([_tagged(None), _tagged("models/gemini-4-hydrogen")])

    assert tagged == untagged


def test_an_unpriced_tier_makes_the_cost_unavailable_and_is_named() -> None:
    pricing = {"gemini-4-hydrogen": _TIER_PRICING["gemini-4-hydrogen"]}

    diagnostics = _verifier_diagnostics(
        [_tagged("gemini-4-hydrogen"), _tagged("gemini-3.8-flash")], pricing
    )

    for estimate in (diagnostics.verifier.estimated_cost, diagnostics.estimated_cost):
        assert estimate is not None
        assert estimate.pricing_configured is False
        assert estimate.total_cost_usd is None
        assert estimate.note is not None
        assert "model(s): gemini-3.8-flash." in estimate.note


def test_incomplete_metadata_of_one_tier_makes_the_cost_unavailable() -> None:
    diagnostics = _verifier_diagnostics(
        [_tagged("gemini-4-hydrogen"), _tagged("gemini-3.8-flash", prompt=None)]
    )

    estimate = diagnostics.verifier.estimated_cost
    assert estimate is not None
    assert estimate.pricing_configured is True
    assert estimate.total_cost_usd is None
    assert estimate.note is not None
    assert "incomplete token usage metadata" in estimate.note


def test_the_usage_model_name_stays_out_of_the_wire_format() -> None:
    usage = _tagged("gemini-3.8-flash")

    assert "modelName" not in usage.model_dump(by_alias=True)
    assert "model_name" not in usage.model_dump()
    schema = GeminiTokenUsage.model_json_schema(mode="serialization", by_alias=True)
    assert "modelName" not in schema["properties"]


# ------------------------------------------------------------------ Batch API prices (#291)


def _batch(model_name: str | None = None, **counters: int) -> GeminiTokenUsage:
    return _tagged(model_name, **counters).model_copy(update={"is_batch": True})


def test_a_batch_call_costs_half_of_an_interactive_one() -> None:
    interactive = estimate_stage_cost("gemini-4-hydrogen", _tagged(None), _TIER_PRICING)
    batch = estimate_stage_cost("gemini-4-hydrogen", _batch(), _TIER_PRICING)

    assert (interactive.pricing_tier, batch.pricing_tier) == ("standard", "batch")
    assert (interactive.input_cost_usd, interactive.output_cost_usd) == (1.5, 0.75)
    assert (batch.input_cost_usd, batch.output_cost_usd) == (0.75, 0.375)
    assert batch.total_cost_usd == 1.125
    assert estimate_call_cost_usd("gemini-4-hydrogen", _batch(), _TIER_PRICING) == 1.125


def test_batch_and_interactive_calls_of_one_model_are_priced_apart() -> None:
    usages = [_batch(), _tagged("models/Gemini-4-Hydrogen"), _batch("gemini-4-hydrogen"), None]

    runs = usage_by_model("gemini-4-hydrogen", usages, _TIER_PRICING)

    assert [(run.usage.call_count, run.usage.is_batch) for run in runs] == [(2, True), (1, False)]
    costs = [run.estimated_cost for run in runs if run.estimated_cost is not None]
    assert [(cost.pricing_tier, cost.total_cost_usd) for cost in costs] == [
        ("batch", 2.25),
        ("standard", 2.25),
    ]


@pytest.mark.parametrize(
    ("usages", "tier", "total"),
    [
        ([_batch(), _batch()], "batch", 2.25),
        ([_tagged(None), _tagged(None)], "standard", 4.5),
        ([_batch(), _tagged(None)], "mixed", 3.375),
    ],
)
def test_a_stage_tells_which_tier_its_calls_had(
    usages: list[GeminiTokenUsage], tier: str, total: float
) -> None:
    diagnostics = build_gemini_usage_diagnostics(
        pass1_model="gemini-4-hydrogen",
        pass1_usages=usages,
        pass2_model="gemini-3.8-flash",
        pass2_usages=[],
        pricing_table=_TIER_PRICING,
    )

    for estimate in (diagnostics.pass1.estimated_cost, diagnostics.estimated_cost):
        assert estimate is not None
        assert (estimate.pricing_tier, estimate.total_cost_usd) == (tier, total)


def test_an_interactive_rescan_after_a_batch_keeps_both_prices() -> None:
    analysed = build_gemini_usage_diagnostics(
        pass1_model="gemini-4-hydrogen",
        pass1_usages=[_batch()],
        pass2_model="gemini-3.8-flash",
        pass2_usages=[_batch()],
        pricing_table=_TIER_PRICING,
    )
    # A saved draft does not tell which calls were a batch, only what they cost.
    stored = type(analysed).model_validate_json(analysed.model_dump_json(by_alias=True))
    rescan = usage_by_model("gemini-3.8-flash", [_tagged(None)], _TIER_PRICING)

    updated = with_pass2_runs(stored, "gemini-3.8-flash", [stored.pass2, *rescan])

    assert updated.pass2.estimated_cost is not None
    assert updated.pass2.estimated_cost.pricing_tier == "mixed"
    # Batch: ($0.50 + $0.30) / 2; interactive: $0.50 + $0.30.
    assert updated.pass2.estimated_cost.total_cost_usd == pytest.approx(0.4 + 0.8)
    assert updated.estimated_cost is not None
    assert updated.estimated_cost.total_cost_usd == pytest.approx(1.125 + 0.4 + 0.8)


def test_costs_of_an_older_draft_have_no_tier() -> None:
    legacy = GeminiCostEstimate.model_validate(
        {"pricingConfigured": True, "inputCostUsd": 1.0, "outputCostUsd": 1.0, "totalCostUsd": 2.0}
    )
    assert legacy.pricing_tier is None
    stage = GeminiStageUsageDiagnostics(
        model="gemini-3.8-flash", usage=_tagged(None), estimated_cost=legacy
    )
    usage = build_gemini_usage_diagnostics(
        pass1_model="gemini-4-hydrogen",
        pass1_usages=[],
        pass2_model="gemini-3.8-flash",
        pass2_usages=[],
        pricing_table=_TIER_PRICING,
    )

    def tier_with(*usages: GeminiTokenUsage) -> str | None:
        runs = [stage, stage, *usage_by_model("gemini-3.8-flash", usages, _TIER_PRICING)]
        cost = with_pass2_runs(usage, "gemini-3.8-flash", runs).pass2.estimated_cost
        assert cost is not None
        return cost.pricing_tier

    assert tier_with() is None
    # Everything was interactive before there was another way.
    assert tier_with(_tagged(None)) == "standard"
    assert tier_with(_batch()) == "mixed"


def test_an_unknown_price_still_tells_the_tier() -> None:
    unpriced = estimate_stage_cost("some-model", _batch(), _TIER_PRICING)
    incomplete = estimate_stage_cost(
        "gemini-3.8-flash", GeminiTokenUsage(call_count=1, is_batch=True), _TIER_PRICING
    )

    assert (unpriced.pricing_configured, unpriced.total_cost_usd) == (False, None)
    assert (incomplete.pricing_configured, incomplete.total_cost_usd) == (True, None)
    assert unpriced.pricing_tier == incomplete.pricing_tier == "batch"


def test_only_a_sum_of_batch_calls_counts_as_a_batch() -> None:
    assert aggregate_token_usage([_batch(), None, _batch()]).is_batch
    assert not aggregate_token_usage([_batch(), _tagged(None)]).is_batch
    assert not aggregate_token_usage([]).is_batch


def test_the_batch_flag_stays_out_of_the_wire_format() -> None:
    assert "isBatch" not in _batch().model_dump(by_alias=True)
    schema = GeminiTokenUsage.model_json_schema(mode="serialization", by_alias=True)
    assert "isBatch" not in schema["properties"]
