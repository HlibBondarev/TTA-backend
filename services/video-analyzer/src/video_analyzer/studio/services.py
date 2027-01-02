"""Wires the Match Studio workspace from the service settings."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from video_analyzer.config import Settings
from video_analyzer.gemini.batch_client import GeminiBatchClient
from video_analyzer.media.ffmpeg_client import FFmpegClient
from video_analyzer.studio.analysis_manager import StudioAnalysisManager
from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.analyzer import StudioAnalyzer
from video_analyzer.studio.batch_session import StudioBatches
from video_analyzer.studio.crop_rescan import CropSheetRescan
from video_analyzer.studio.loupe import StudioLoupe
from video_analyzer.studio.media_tokens import StudioMediaTokens
from video_analyzer.studio.project_store import StudioProjectStore
from video_analyzer.studio.reattributor import StudioReattributor
from video_analyzer.studio.reentry_detector import StudioReentryDetector
from video_analyzer.studio.stitch_manager import StudioStitchManager
from video_analyzer.studio.stitcher import StudioStitcher


@dataclass(frozen=True, slots=True)
class StudioServices:
    """Everything the Match Studio endpoints work with."""

    store: StudioProjectStore
    stitch_manager: StudioStitchManager
    analyses: StudioAnalysisStore
    analysis_manager: StudioAnalysisManager
    loupe: StudioLoupe
    media_tokens: StudioMediaTokens
    reentry_detector: StudioReentryDetector

    def shutdown(self) -> None:
        """Stop the background jobs and mark them as interrupted."""
        self.reentry_detector.shutdown()
        self.stitch_manager.shutdown()
        self.analysis_manager.shutdown()


def build_studio_services(settings: Settings, ffmpeg: FFmpegClient | None = None) -> StudioServices:
    """Open the project store, recover interrupted jobs and create the media services.

    Analyses that waited for Gemini batch jobs go on at once.

    Args:
        settings: Service settings; the internal API key must be configured.
        ffmpeg: FFmpeg client; built from ``settings`` when omitted.
    """
    client = ffmpeg or FFmpegClient.from_settings(settings)
    # Recovers whatever was interrupted, except for analyses that wait for batch jobs.
    store = StudioProjectStore(settings.resolved_studio_projects_dir)
    analyses = StudioAnalysisStore(store)
    max_decoders = settings.ffmpeg_extraction_max_concurrency
    decoder_slots = threading.BoundedSemaphore(max_decoders)
    services = StudioServices(
        store=store,
        stitch_manager=StudioStitchManager(store, StudioStitcher(client)),
        analyses=analyses,
        analysis_manager=build_analysis_manager(settings, client, analyses),
        loupe=StudioLoupe(client, max_decoders, decoder_slots=decoder_slots),
        media_tokens=StudioMediaTokens(
            settings.require_internal_api_key(), settings.studio_media_token_ttl_sec
        ),
        reentry_detector=StudioReentryDetector(analyses, client, decoder_slots),
    )
    services.analysis_manager.resume_pending_batches()
    return services


def build_analysis_manager(
    settings: Settings, ffmpeg: FFmpegClient, analyses: StudioAnalysisStore
) -> StudioAnalysisManager:
    """Wire the dual-team analysis; no model is loaded or called before the first job.

    Args:
        settings: Service settings.
        ffmpeg: FFmpeg client.
        analyses: Drafts of the projects to work on.
    """
    return StudioAnalysisManager(
        analyses,
        StudioAnalyzer.from_settings(settings, ffmpeg),
        StudioReattributor(settings, analyses, CropSheetRescan(settings, analyses)),
        StudioBatches(GeminiBatchClient.from_settings(settings), analyses.projects),
    )
