"""Wires the Match Studio workspace from the service settings."""

from __future__ import annotations

from dataclasses import dataclass

from video_analyzer.config import Settings
from video_analyzer.media.ffmpeg_client import FFmpegClient
from video_analyzer.studio.loupe import StudioLoupe
from video_analyzer.studio.media_tokens import StudioMediaTokens
from video_analyzer.studio.project_store import StudioProjectStore
from video_analyzer.studio.stitch_manager import StudioStitchManager
from video_analyzer.studio.stitcher import StudioStitcher


@dataclass(frozen=True, slots=True)
class StudioServices:
    """Everything the Match Studio endpoints work with."""

    store: StudioProjectStore
    stitch_manager: StudioStitchManager
    loupe: StudioLoupe
    media_tokens: StudioMediaTokens


def build_studio_services(settings: Settings, ffmpeg: FFmpegClient | None = None) -> StudioServices:
    """Open the project store, recover interrupted stitches and create the media services.

    Args:
        settings: Service settings; the internal API key must be configured.
        ffmpeg: FFmpeg client; built from ``settings`` when omitted.
    """
    client = ffmpeg or FFmpegClient.from_settings(settings)
    store = StudioProjectStore(settings.resolved_studio_projects_dir)
    return StudioServices(
        store=store,
        stitch_manager=StudioStitchManager(store, StudioStitcher(client)),
        loupe=StudioLoupe(client, settings.ffmpeg_extraction_max_concurrency),
        media_tokens=StudioMediaTokens(
            settings.require_internal_api_key(), settings.studio_media_token_ttl_sec
        ),
    )
