"""Named benchmark variants, the strict prompt and the resolver's prompt-builder hook (#209)."""

from __future__ import annotations

import pytest

from tests.cap_ocr_support import FakeGeminiClient, constant_reply, default_sheet_bytes, no_sleep
from video_analyzer.eval.cap_ocr_variants import (
    DEFAULT_CROP_FILTER,
    PRESET_VARIANTS,
    SOURCE_GEMINI,
    SOURCE_RECORDED,
    BenchmarkVariant,
    UnknownVariantError,
    format_variant_list,
    get_variant,
    resolve_variants,
    variant_names,
)
from video_analyzer.gemini.resilience import GeminiResilience
from video_analyzer.pass2.cap_resolver import (
    GeminiCropGridCapResolver,
    build_cap_grid_prompt,
    build_strict_cap_grid_prompt,
)
from video_analyzer.pass2.crop_selector import SelectedCrops

LITE = "gemini-3.5-flash-lite"
FLASH36 = "gemini-3.6-flash"
FLASH38 = "gemini-3.8-flash"
HYDROGEN = "gemini-4-hydrogen"

# name, model, prompt mode, filtered, thinking level
EXPECTED_PRESETS = [
    ("flash_lite_default", LITE, "default", False, None),
    ("flash_lite_strict", LITE, "strict", False, None),
    ("flash_lite_strict_filtered", LITE, "strict", True, None),
    ("flash36_minimal_default", FLASH36, "default", False, "MINIMAL"),
    ("flash36_minimal_strict", FLASH36, "strict", False, "MINIMAL"),
    ("flash36_low_strict", FLASH36, "strict", False, "LOW"),
    ("flash36_low_strict_filtered", FLASH36, "strict", True, "LOW"),
    ("flash38_low_strict", FLASH38, "strict", False, "LOW"),
    ("flash38_low_strict_filtered", FLASH38, "strict", True, "LOW"),
    ("hydrogen_low_strict", HYDROGEN, "strict", False, "LOW"),
    ("hydrogen_low_strict_filtered", HYDROGEN, "strict", True, "LOW"),
]


@pytest.mark.parametrize(("name", "model", "prompt", "filtered", "thinking"), EXPECTED_PRESETS)
def test_gemini_presets_combine_the_documented_axes(
    name: str, model: str, prompt: str, filtered: bool, thinking: str | None
) -> None:
    variant = get_variant(name)

    assert variant.source == SOURCE_GEMINI
    assert variant.uses_gemini
    assert variant.model == model
    assert variant.prompt_mode == prompt
    assert variant.thinking_level == thinking
    assert (variant.crop_filter is not None) == filtered


def test_recorded_preset_is_the_zero_cost_baseline() -> None:
    variant = get_variant("recorded")

    assert variant.source == SOURCE_RECORDED
    assert not variant.uses_gemini
    assert variant.model is None


def test_preset_table_has_the_recorded_baseline_and_eleven_gemini_variants() -> None:
    assert variant_names()[0] == "recorded"
    assert len(PRESET_VARIANTS) == 12
    assert len(set(variant_names())) == 12


def test_flash38_has_no_minimal_preset_because_the_api_rejects_that_level() -> None:
    flash38 = [v for v in PRESET_VARIANTS if v.model == FLASH38]

    assert flash38
    assert {v.thinking_level for v in flash38} == {"LOW"}
    assert "flash38_minimal_strict" not in variant_names()


def test_flash_lite_never_sends_a_thinking_level() -> None:
    lite = [v for v in PRESET_VARIANTS if v.model == LITE]

    assert lite
    assert {v.thinking_level for v in lite} == {None}


def test_thinking_capable_models_never_use_the_unbounded_default_thinking() -> None:
    thinking_models = [v for v in PRESET_VARIANTS if v.model in (FLASH36, FLASH38, HYDROGEN)]

    assert thinking_models
    assert None not in {v.thinking_level for v in thinking_models}


def test_filtered_presets_share_the_default_crop_filter() -> None:
    filtered = [v for v in PRESET_VARIANTS if v.crop_filter is not None]

    assert len(filtered) == 4
    assert {v.crop_filter for v in filtered} == {DEFAULT_CROP_FILTER}


def test_resolve_variants_keeps_order_and_drops_duplicates() -> None:
    names = ["flash_lite_strict", "recorded", "flash_lite_strict"]

    assert [v.name for v in resolve_variants(names)] == ["flash_lite_strict", "recorded"]


def test_unknown_variant_lists_the_available_names() -> None:
    with pytest.raises(UnknownVariantError, match="flash_lite_default"):
        get_variant("nope")


def test_variant_list_has_one_line_per_preset() -> None:
    lines = format_variant_list()

    assert len(lines) == len(PRESET_VARIANTS)
    assert lines[0].startswith("recorded")
    assert "thinking MINIMAL" in "\n".join(lines)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"source": "bogus", "model": LITE},
        {"model": LITE, "prompt_mode": "loud"},
        {"model": LITE, "thinking_level": "HIGH"},
        {"model": None},
    ],
)
def test_variant_validation(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        BenchmarkVariant(name="x", **kwargs)


def test_variant_to_dict_is_json_ready() -> None:
    payload = get_variant("flash36_low_strict_filtered").to_dict()

    assert payload["name"] == "flash36_low_strict_filtered"
    assert payload["thinkingLevel"] == "LOW"
    assert payload["promptMode"] == "strict"
    assert payload["cropFilter"] == DEFAULT_CROP_FILTER.to_dict()


def test_strict_prompt_requires_abstention_and_names_the_confusable_digits() -> None:
    prompt = build_strict_cap_grid_prompt([2, 6, 11], expected_cap_color="white")

    assert prompt.startswith(build_cap_grid_prompt([2, 6, 11], expected_cap_color="white"))
    assert "prefer null over guessing" in prompt
    assert "blurred, partial" in prompt
    assert "multi-pixel stroke evidence" in prompt
    for pair in ("11 vs 12", "14 vs 4", "6 vs 8 vs 9", "2 vs 3"):
        assert pair in prompt
    assert "Lower `confidence`" in prompt


def test_the_default_prompt_is_unchanged_by_the_strict_rules() -> None:
    prompt = build_cap_grid_prompt([6])

    assert "STRICT" not in prompt
    assert prompt.rstrip().endswith("set `consensus_cap_number` to null.")


def _resolve_with(prompt_builder: object | None) -> str:
    client = FakeGeminiClient(constant_reply(6))
    resolver = GeminiCropGridCapResolver(
        api_key="k",
        client=client,
        resilience=GeminiResilience("test", "gemini-3.5-flash-lite", sleep=no_sleep),
        prompt_builder=prompt_builder,  # type: ignore[arg-type]
    )
    crops = SelectedCrops(
        crops=[], contact_sheet_jpeg=default_sheet_bytes(), contact_sheet_bgr=None
    )  # type: ignore[arg-type]
    resolver.resolve(crops, [6], cap_color_hint="white")
    return client.calls[0].prompt


def test_resolver_without_a_prompt_builder_uses_the_production_prompt() -> None:
    assert _resolve_with(None) == build_cap_grid_prompt([6], expected_cap_color="white")


def test_resolver_uses_an_injected_prompt_builder() -> None:
    assert _resolve_with(build_strict_cap_grid_prompt) == build_strict_cap_grid_prompt(
        [6], expected_cap_color="white"
    )
