"""Factory wiring concrete pipeline strategies from environment Settings."""

from __future__ import annotations

import importlib.util
from collections.abc import Sequence

from video_analyzer.config import Settings
from video_analyzer.detectors.base import BaseObjectDetector
from video_analyzer.detectors.counting import CountingDetector
from video_analyzer.detectors.factory import DetectorFactory
from video_analyzer.gemini.resilience import (
    VERIFIER_FAST_SLOT,
    VERIFIER_SLOT,
    GeminiResilience,
)
from video_analyzer.media.ffmpeg_client import FFmpegClient
from video_analyzer.pass1.gemini_client import BasePass1Analyzer, GeminiPass1Analyzer
from video_analyzer.pass2.cap_resolver import (
    BaseCapResolver,
    CapResolutionResult,
    CapResolverFactory,
    LocalOcrCapResolver,
)
from video_analyzer.pipeline.orchestrator import VideoAnalysisOrchestrator
from video_analyzer.verifier.base import BaseEventVerifier
from video_analyzer.verifier.gemini_verifier import FastVerifierConfig, GeminiClipVerifier


def build_fallback_cap_resolver(settings: Settings) -> BaseCapResolver | None:
    """Return a local OCR resolver to use if the Gemini Pass 2 breaker opens, when available.

    The fallback only makes sense when Gemini is the primary resolver and the optional
    ``easyocr`` dependency is installed; otherwise remaining events are marked explicitly.
    """
    if settings.cap_resolver_provider != "gemini_crop_grid":
        return None
    if importlib.util.find_spec("easyocr") is None:
        return None
    return LocalOcrCapResolver(languages=settings.ocr_languages)


def build_verifier(settings: Settings, ffmpeg_client: FFmpegClient) -> BaseEventVerifier | None:
    """Return the clip verifier, or None when ``VERIFIER_ENABLED`` is false."""
    if not settings.verifier_enabled:
        return None
    return GeminiClipVerifier(
        api_key=settings.gemini_api_key,
        ffmpeg_client=ffmpeg_client,
        model_name=settings.gemini_verifier_model,
        timeout_sec=settings.gemini_request_timeout_sec,
        thinking_level=settings.gemini_verifier_thinking_level,
        resilience=GeminiResilience.from_settings(settings, VERIFIER_SLOT),
        max_candidates=settings.verifier_max_candidates,
        batch_size=settings.verifier_batch_size,
        max_concurrency=settings.verifier_max_concurrency,
        fast_tier=_fast_verifier_config(settings),
    )


def _fast_verifier_config(settings: Settings) -> FastVerifierConfig | None:
    """The fast verifier tier, or None unless ``GEMINI_VERIFIER_FAST_MODEL`` is a second model."""
    fast_model = settings.resolved_verifier_fast_model
    if fast_model is None:
        return None
    return FastVerifierConfig(
        model_name=fast_model,
        thinking_level=settings.gemini_verifier_fast_thinking_level,
        resilience=GeminiResilience.from_settings(settings, VERIFIER_FAST_SLOT),
    )


def build_default_orchestrator(settings: Settings) -> VideoAnalysisOrchestrator:
    """Wire Pass 1, verifier, detector, BoT-SORT tracker and cap-resolver from settings."""
    ffmpeg_client = FFmpegClient(
        ffmpeg_bin=settings.ffmpeg_bin,
        ffprobe_bin=settings.ffprobe_bin,
        hwaccel=settings.ffmpeg_hwaccel,
        video_encoder=settings.ffmpeg_video_encoder,
        extraction_threads=settings.ffmpeg_extraction_threads,
        extraction_hwaccel=settings.ffmpeg_extraction_hwaccel,
    )
    pass1_analyzer = GeminiPass1Analyzer(
        api_key=settings.gemini_api_key,
        model_name=settings.gemini_pass1_model,
        timeout_sec=settings.gemini_request_timeout_sec,
        thinking_level=settings.gemini_pass1_thinking_level,
        resilience=GeminiResilience.from_settings(settings, "pass1"),
    )
    detector = DetectorFactory.create(settings)
    cap_resolver = CapResolverFactory.create(
        settings, resilience=GeminiResilience.from_settings(settings, "pass2")
    )
    return VideoAnalysisOrchestrator(
        settings=settings,
        ffmpeg_client=ffmpeg_client,
        pass1_analyzer=pass1_analyzer,
        detector=detector,
        cap_resolver=cap_resolver,
        fallback_cap_resolver=build_fallback_cap_resolver(settings),
        verifier=build_verifier(settings, ffmpeg_client),
    )


class _ReplayForbiddenPass1Analyzer(BasePass1Analyzer):
    """Pass 2 replays make no Pass 1 video calls; reaching this analyzer is a bug."""

    def analyze_chunk(self, context, chunk):  # type: ignore[no-untyped-def]
        raise RuntimeError("replay-pass2 must never call Pass 1.")


class ForbiddenCapResolver(BaseCapResolver):
    """Cap resolver of ``--skip-ocr`` replays: any call is a bug and fails loudly."""

    def resolve(  # type: ignore[override]
        self, selected_crops, allowed_cap_numbers, *args, **kwargs
    ) -> CapResolutionResult:
        raise RuntimeError("--skip-ocr forbids every cap resolver call.")


def build_replay_orchestrator(
    settings: Settings, *, skip_ocr: bool
) -> tuple[VideoAnalysisOrchestrator, CountingDetector]:
    """Wire an orchestrator for ``replay-pass2``: detector and (unless skipped) cap OCR only.

    No Pass 1 analyzer and no verifier are wired. With ``skip_ocr`` the cap resolver is a stub
    that raises, so no Gemini key is needed and an accidental OCR call can never go unnoticed.

    Returns:
        The orchestrator and the counting detector that tallies its inference calls.
    """
    ffmpeg_client = FFmpegClient(
        ffmpeg_bin=settings.ffmpeg_bin,
        ffprobe_bin=settings.ffprobe_bin,
        hwaccel=settings.ffmpeg_hwaccel,
        video_encoder=settings.ffmpeg_video_encoder,
        extraction_threads=settings.ffmpeg_extraction_threads,
        extraction_hwaccel=settings.ffmpeg_extraction_hwaccel,
    )
    return assemble_replay_orchestrator(
        settings,
        ffmpeg_client,
        DetectorFactory.create(settings),
        None if skip_ocr else _real_cap_resolvers(settings),
    )


def _real_cap_resolvers(
    settings: Settings,
) -> Sequence[BaseCapResolver | None]:
    primary = CapResolverFactory.create(
        settings, resilience=GeminiResilience.from_settings(settings, "pass2")
    )
    return (primary, build_fallback_cap_resolver(settings))


def assemble_replay_orchestrator(
    settings: Settings,
    ffmpeg_client: FFmpegClient,
    detector: BaseObjectDetector,
    resolvers: Sequence[BaseCapResolver | None] | None,
) -> tuple[VideoAnalysisOrchestrator, CountingDetector]:
    """Build the replay orchestrator from parts; ``resolvers=None`` forbids all cap OCR."""
    counting = CountingDetector(detector)
    primary, fallback = (ForbiddenCapResolver(), None) if resolvers is None else resolvers
    assert primary is not None
    orchestrator = VideoAnalysisOrchestrator(
        settings=settings,
        ffmpeg_client=ffmpeg_client,
        pass1_analyzer=_ReplayForbiddenPass1Analyzer(),
        detector=counting,
        cap_resolver=primary,
        fallback_cap_resolver=fallback,
        verifier=None,
    )
    return orchestrator, counting
