"""Pass 2 cap-OCR production defaults adopted from the #209 benchmark (#210)."""

from __future__ import annotations

import pytest

from video_analyzer.config import (
    DEFAULT_GEMINI_PASS2_MODEL,
    DEFAULT_GEMINI_PASS2_THINKING_LEVEL,
    Settings,
)
from video_analyzer.eval.cap_ocr_variants import get_variant
from video_analyzer.pass2.cap_resolver import (
    CapResolverFactory,
    GeminiCropGridCapResolver,
    LocalOcrCapResolver,
    build_cap_grid_prompt,
    build_strict_cap_grid_prompt,
)
from video_analyzer.schemas.request import AnalysisOptions

_PASS2_ENV_VARS = (
    "GEMINI_PASS2_MODEL",
    "GEMINI_PASS2_THINKING_LEVEL",
    "PASS2_CAP_OCR_PROMPT_MODE",
)


@pytest.fixture(autouse=True)
def _clean_pass2_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _PASS2_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _create(**overrides: object) -> GeminiCropGridCapResolver:
    settings = Settings(_env_file=None, gemini_api_key="key", **overrides)  # type: ignore[arg-type]
    resolver = CapResolverFactory.create(settings)
    assert isinstance(resolver, GeminiCropGridCapResolver)
    return resolver


def test_settings_default_to_the_209_benchmark_winner() -> None:
    settings = Settings(_env_file=None)

    assert settings.gemini_pass2_model == "gemini-3.8-flash"
    assert settings.gemini_pass2_thinking_level == "LOW"
    assert settings.pass2_cap_ocr_prompt_mode == "strict"
    assert DEFAULT_GEMINI_PASS2_MODEL == "gemini-3.8-flash"
    assert DEFAULT_GEMINI_PASS2_THINKING_LEVEL == "LOW"


def test_defaults_match_the_flash38_low_strict_benchmark_preset() -> None:
    preset = get_variant("flash38_low_strict")
    resolver = _create()

    assert preset.model == resolver._model_name
    assert preset.thinking_level == resolver._thinking_level
    assert preset.crop_filter is None
    assert resolver._prompt_builder is build_strict_cap_grid_prompt


def test_factory_wires_the_strict_prompt_and_low_thinking_by_default() -> None:
    resolver = _create()

    assert resolver._model_name == "gemini-3.8-flash"
    assert resolver._thinking_level == "LOW"
    assert resolver._prompt_builder is build_strict_cap_grid_prompt


def test_prompt_mode_default_restores_the_original_prompt() -> None:
    resolver = _create(pass2_cap_ocr_prompt_mode="default")

    assert resolver._prompt_builder is build_cap_grid_prompt


def test_unset_thinking_level_and_another_model_stay_configurable() -> None:
    resolver = _create(gemini_pass2_model="gemini-3.5-flash-lite", gemini_pass2_thinking_level=None)

    assert resolver._model_name == "gemini-3.5-flash-lite"
    assert resolver._thinking_level is None


def test_environment_overrides_every_pass2_ocr_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_PASS2_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("GEMINI_PASS2_THINKING_LEVEL", "none")
    monkeypatch.setenv("PASS2_CAP_OCR_PROMPT_MODE", "default")

    settings = Settings(_env_file=None)

    assert settings.gemini_pass2_model == "gemini-3.5-flash-lite"
    assert settings.gemini_pass2_thinking_level is None
    assert settings.pass2_cap_ocr_prompt_mode == "default"


def test_unknown_prompt_mode_is_rejected() -> None:
    with pytest.raises(ValueError, match="pass2_cap_ocr_prompt_mode"):
        Settings(_env_file=None, pass2_cap_ocr_prompt_mode="lenient")  # type: ignore[arg-type]


def test_local_ocr_provider_ignores_the_prompt_mode() -> None:
    settings = Settings(_env_file=None, cap_resolver_provider="local_ocr")

    assert isinstance(CapResolverFactory.create(settings), LocalOcrCapResolver)


def test_both_prompts_stay_available_for_the_benchmark_presets() -> None:
    kwargs = {"allowed_cap_numbers": [2, 3]}

    assert build_cap_grid_prompt(**kwargs) != build_strict_cap_grid_prompt(**kwargs)
    assert get_variant("flash_lite_default").prompt_mode == "default"
    assert get_variant("flash38_low_strict").prompt_mode == "strict"


def test_min_cap_confidence_keeps_the_calibrated_209_threshold() -> None:
    assert AnalysisOptions().min_cap_confidence == 0.80


def test_unset_thinking_level_resolves_to_none_for_gemini_35_flash_lite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_PASS2_MODEL", "gemini-3.5-flash-lite")

    settings = Settings(_env_file=None)

    assert settings.gemini_pass2_model == "gemini-3.5-flash-lite"
    assert settings.gemini_pass2_thinking_level is None


def test_explicit_thinking_level_is_kept_for_gemini_35_flash_lite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_PASS2_MODEL", "models/Gemini-3.5-Flash-Lite")
    monkeypatch.setenv("GEMINI_PASS2_THINKING_LEVEL", "LOW")

    assert Settings(_env_file=None).gemini_pass2_thinking_level == "LOW"


def test_explicitly_unset_thinking_level_is_kept_for_gemini_38_flash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_PASS2_THINKING_LEVEL", "none")

    settings = Settings(_env_file=None)

    assert settings.gemini_pass2_model == "gemini-3.8-flash"
    assert settings.gemini_pass2_thinking_level is None
