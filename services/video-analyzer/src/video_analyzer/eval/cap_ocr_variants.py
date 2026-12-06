"""Named cap-OCR benchmark variants (#209).

A variant fixes every axis the benchmark compares: where the reading comes from (the recorded
``ocr`` block or a Gemini call), the model, the prompt strictness, an optional crop-quality
filter and the thinking level. The built-in presets cover the axes of the issue. #210 adopted
``flash38_low_strict`` as the production default; the presets stay reproducible and none of them
reads the production settings.

Thinking levels are model specific. ``gemini-3.5-flash-lite`` rejects ``thinking_config`` with
HTTP 400, so it must use ``None`` (field omitted). On ``gemini-3.6-flash``, ``gemini-3.8-flash``
and ``gemini-4-hydrogen`` ``None`` would let the model spend its large default thinking budget,
so ``"MINIMAL"`` means thinking (almost) off and ``"LOW"`` means light thinking.
``gemini-3.8-flash`` rejects ``"MINIMAL"`` with HTTP 400 (``Thinking level MINIMAL is not
supported for this model``), so it has no ``minimal`` preset: ``"LOW"`` is its lowest level.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

from video_analyzer.eval.cap_ocr_filter import CropQualityFilter
from video_analyzer.pass2.cap_resolver import build_cap_grid_prompt, build_strict_cap_grid_prompt

SOURCE_RECORDED: Final = "recorded"
SOURCE_GEMINI: Final = "gemini"
PROMPT_DEFAULT: Final = "default"
PROMPT_STRICT: Final = "strict"
THINKING_MINIMAL: Final = "MINIMAL"
THINKING_LOW: Final = "LOW"
RECORDED_NAME: Final = "recorded"

_SOURCES = frozenset({SOURCE_RECORDED, SOURCE_GEMINI})
_THINKING_LEVELS = frozenset({None, THINKING_MINIMAL, THINKING_LOW})
PROMPT_BUILDERS: Final[dict[str, Callable[..., str]]] = {
    PROMPT_DEFAULT: build_cap_grid_prompt,
    PROMPT_STRICT: build_strict_cap_grid_prompt,
}

MODEL_FLASH_LITE: Final = "gemini-3.5-flash-lite"
MODEL_FLASH_36: Final = "gemini-3.6-flash"
MODEL_FLASH_38: Final = "gemini-3.8-flash"
MODEL_HYDROGEN: Final = "gemini-4-hydrogen"

DEFAULT_CROP_FILTER: Final = CropQualityFilter(
    min_native_height_px=64, min_sharpness=4.0, max_tiles=3
)
"""Starting-point floors for the ``*_filtered`` presets; tune them on the labelled sheets.

Chosen from the 1209 tiles of 252 saved v4-era sheets: tile Laplacian variance is heavy-tailed
(median 3.1, 90th percentile 30) because crops are upscaled, so ``4.0`` drops roughly the blurriest
half of the tiles yet leaves at least one tile on about 70% of the sheets.
"""


class UnknownVariantError(ValueError):
    """Raised when a ``--variant`` name is not a built-in preset."""


@dataclass(frozen=True, slots=True)
class BenchmarkVariant:
    """One named combination of benchmark axes.

    Attributes:
        name: Stable CLI name.
        source: ``"recorded"`` (the persisted ``ocr`` block, zero cost) or ``"gemini"``.
        model: Gemini model name; ``None`` for the recorded source.
        prompt_mode: ``"default"`` (the production prompt) or ``"strict"`` (null abstention).
        crop_filter: ``None`` sends the saved sheet as is; otherwise tiles are filtered first.
        thinking_level: ``None`` omits ``thinking_config``; ``"MINIMAL"`` or ``"LOW"``.
    """

    name: str
    source: str = SOURCE_GEMINI
    model: str | None = None
    prompt_mode: str = PROMPT_DEFAULT
    crop_filter: CropQualityFilter | None = None
    thinking_level: str | None = None

    def __post_init__(self) -> None:
        if self.source not in _SOURCES:
            raise ValueError(f"unknown variant source '{self.source}'.")
        if self.prompt_mode not in PROMPT_BUILDERS:
            raise ValueError(f"unknown prompt mode '{self.prompt_mode}'.")
        if self.thinking_level not in _THINKING_LEVELS:
            raise ValueError(f"unsupported thinking level '{self.thinking_level}'.")
        if self.uses_gemini and not self.model:
            raise ValueError(f"variant '{self.name}' needs a model.")

    @property
    def uses_gemini(self) -> bool:
        """True when the variant issues paid Gemini calls."""
        return self.source == SOURCE_GEMINI

    def to_dict(self) -> dict[str, object]:
        """JSON form used in the benchmark report."""
        return {
            "name": self.name,
            "source": self.source,
            "model": self.model,
            "promptMode": self.prompt_mode,
            "cropFilter": self.crop_filter.to_dict() if self.crop_filter else None,
            "thinkingLevel": self.thinking_level,
        }

    def describe(self) -> str:
        """One-line description for ``--list-variants``."""
        if not self.uses_gemini:
            return "persisted ocr block of event_NNN_pass2.json (no API calls)"
        crops = "filtered crops" if self.crop_filter else "saved sheet"
        thinking = self.thinking_level or "omitted"
        return f"{self.model}, {self.prompt_mode} prompt, {crops}, thinking {thinking}"


def _gemini(
    name: str,
    model: str,
    prompt_mode: str,
    thinking_level: str | None,
    *,
    filtered: bool = False,
) -> BenchmarkVariant:
    return BenchmarkVariant(
        name=name,
        model=model,
        prompt_mode=prompt_mode,
        crop_filter=DEFAULT_CROP_FILTER if filtered else None,
        thinking_level=thinking_level,
    )


PRESET_VARIANTS: Final[tuple[BenchmarkVariant, ...]] = (
    BenchmarkVariant(name=RECORDED_NAME, source=SOURCE_RECORDED),
    _gemini("flash_lite_default", MODEL_FLASH_LITE, PROMPT_DEFAULT, None),
    _gemini("flash_lite_strict", MODEL_FLASH_LITE, PROMPT_STRICT, None),
    _gemini("flash_lite_strict_filtered", MODEL_FLASH_LITE, PROMPT_STRICT, None, filtered=True),
    _gemini("flash36_minimal_default", MODEL_FLASH_36, PROMPT_DEFAULT, THINKING_MINIMAL),
    _gemini("flash36_minimal_strict", MODEL_FLASH_36, PROMPT_STRICT, THINKING_MINIMAL),
    _gemini("flash36_low_strict", MODEL_FLASH_36, PROMPT_STRICT, THINKING_LOW),
    _gemini(
        "flash36_low_strict_filtered", MODEL_FLASH_36, PROMPT_STRICT, THINKING_LOW, filtered=True
    ),
    _gemini("flash38_low_strict", MODEL_FLASH_38, PROMPT_STRICT, THINKING_LOW),
    _gemini(
        "flash38_low_strict_filtered", MODEL_FLASH_38, PROMPT_STRICT, THINKING_LOW, filtered=True
    ),
    _gemini("hydrogen_low_strict", MODEL_HYDROGEN, PROMPT_STRICT, THINKING_LOW),
    _gemini(
        "hydrogen_low_strict_filtered", MODEL_HYDROGEN, PROMPT_STRICT, THINKING_LOW, filtered=True
    ),
)
_PRESETS_BY_NAME: Final = {variant.name: variant for variant in PRESET_VARIANTS}


def variant_names() -> list[str]:
    """Names of the built-in variants, in preset order."""
    return [variant.name for variant in PRESET_VARIANTS]


def get_variant(name: str) -> BenchmarkVariant:
    """Return the preset called ``name``.

    Raises:
        UnknownVariantError: When no preset has that name.
    """
    variant = _PRESETS_BY_NAME.get(name)
    if variant is None:
        raise UnknownVariantError(
            f"unknown variant '{name}'. Available: {', '.join(variant_names())}."
        )
    return variant


def resolve_variants(names: list[str]) -> list[BenchmarkVariant]:
    """Resolve repeated ``--variant`` names, dropping duplicates and keeping the given order.

    Raises:
        UnknownVariantError: When a name is not a preset.
    """
    unique = dict.fromkeys(names)
    return [get_variant(name) for name in unique]


def format_variant_list() -> list[str]:
    """Lines of the ``--list-variants`` output."""
    width = max(len(variant.name) for variant in PRESET_VARIANTS)
    return [f"{variant.name:<{width}}  {variant.describe()}" for variant in PRESET_VARIANTS]
