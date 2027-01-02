"""Tells which models and providers an analysis worked with."""

from __future__ import annotations

from collections.abc import Mapping

from video_analyzer.config import Settings
from video_analyzer.schemas.draft import ModelMetadata

_GEMINI_CAP_RESOLVER_PROVIDER = "gemini_crop_grid"
_SKIPPED = "skipped"


def uses_gemini_cap_ocr(settings: Settings) -> bool:
    """Tell whether Gemini reads the caps, not a local OCR model."""
    return settings.cap_resolver_provider == _GEMINI_CAP_RESOLVER_PROVIDER


def cap_ocr_model_name(settings: Settings) -> str:
    """Return what identifies the model that reads the caps: its name, or its provider."""
    if uses_gemini_cap_ocr(settings):
        return settings.gemini_pass2_model
    return settings.cap_resolver_provider


def build_model_metadata(
    settings: Settings, detector_info: Mapping[str, str], *, skip_pass2: bool
) -> ModelMetadata:
    """Return the models of an analysis, without those of the clip verifier.

    Args:
        settings: Service settings.
        detector_info: Provider and model as the object detector reports them, if it was loaded.
        skip_pass2: Whether the players were not tracked and no caps were read.
    """
    reads_caps_with_gemini = uses_gemini_cap_ocr(settings) and not skip_pass2
    return ModelMetadata(
        pass1_vlm_model=settings.gemini_pass1_model,
        detector_provider=detector_info.get("provider", settings.detector_provider),
        detector_model=detector_info.get("model", settings.detector_model_path_or_id),
        tracker=settings.tracker_type,
        cap_resolver=_SKIPPED if skip_pass2 else settings.cap_resolver_provider,
        pass2_cap_model=settings.gemini_pass2_model if reads_caps_with_gemini else None,
    )
