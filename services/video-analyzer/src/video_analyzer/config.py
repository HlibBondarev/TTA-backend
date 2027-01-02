"""Environment-driven settings for the TTA video analyzer microservice."""

from __future__ import annotations

import ipaddress
import json
import math
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

INSECURE_PLACEHOLDER_API_KEYS: frozenset[str] = frozenset({"change-me-local-dev-key"})
# HTTP header carrying the shared internal service-to-service API key (both directions).
INTERNAL_API_KEY_HEADER = "X-Internal-Api-Key"

DEFAULT_GEMINI_MODEL: str = "gemini-4-hydrogen"
# Pass 2 cap-OCR default from the #209 offline benchmark (52 labelled v4 sheets): with the strict
# prompt and LOW thinking, gemini-3.8-flash cut confident-wrong readings from 20 to 0 and read the
# cap color on 46/46 sheets, at $0.114 per full match (gemini-4-hydrogen: $0.399, fewer reads).
# These are costs at the 2026 rates; the 2027 rate of gemini-3.8-flash is 2.5 to 3 times as high.
DEFAULT_GEMINI_PASS2_MODEL: str = "gemini-3.8-flash"
# gemini-3.8-flash rejects "MINIMAL" with HTTP 400, so "LOW" is its lowest valid thinking level.
DEFAULT_GEMINI_PASS2_THINKING_LEVEL: str = "LOW"
# Fast verifier tier: routine anchors and non-goal, non-conflicting events. Since 2027 it costs the
# same per token as gemini-4-hydrogen, but it has a much higher rate limit.
DEFAULT_GEMINI_VERIFIER_FAST_MODEL: str = DEFAULT_GEMINI_PASS2_MODEL
_FLASH_LITE_MODEL: str = "gemini-3.5-flash-lite"

ThinkingLevelName = Literal["MINIMAL", "LOW", "MEDIUM", "HIGH"]
_UNSET_TEXT_VALUES: frozenset[str] = frozenset({"", "none", "null", "unset", "off"})
_DEFAULT_PORT_BY_SCHEME: dict[str, int] = {"http": 80, "https": 443}
_ORIGIN_WILDCARD = "*"
_STUDIO_PROJECTS_DIR_NAME = "studio_projects"

# Default estimated USD pricing per 1,000,000 tokens (thinking tokens billed at output rate).
# Override or extend via GEMINI_MODEL_PRICING_USD_PER_1M.
# These are the 2027 rates of the standard paid tier, which every interactive request costs; the
# introductory rate of gemini-4-hydrogen ended on 2026-12-31. Verify them against the official
# pricing page and override them via the env var if they differ.
DEFAULT_GEMINI_MODEL_PRICING_USD_PER_1M: dict[str, dict[str, float]] = {
    "gemini-4-hydrogen": {"input": 1.50, "output": 7.50},
    "gemini-4-neon": {"input": 3.00, "output": 15.00},
    DEFAULT_GEMINI_PASS2_MODEL: {"input": 1.50, "output": 7.50},
    "gemini-3.6-flash": {"input": 0.30, "output": 2.50},
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
}
# The Batch API charges half of the standard rate of every model, for input and for output tokens.
GEMINI_BATCH_PRICE_MULTIPLIER: float = 0.5

DEFAULT_CLASS_MAP: dict[str, str] = {
    "White team": "player",
    "Blue team": "player",
    "Goalkeeper": "player",
    "ball": "ball",
    "Goal": "goal",
    "Referee": "referee",
}


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Service & security
    service_host: str = Field(default="127.0.0.1")
    service_port: int = Field(default=8000, ge=1, le=65535)
    internal_api_key: str = Field(default="")
    callback_api_key: str = Field(default="")
    callback_allowed_origins: list[str] | str = Field(default_factory=list)
    log_level: str = Field(default="INFO")

    # TTA .NET API used by the CLI to fetch the analysis-snapshot (optional)
    tta_api_base_url: str = Field(default="")
    tta_api_timeout_sec: float = Field(default=30.0, gt=0)
    # Explicit opt-in to send INTERNAL_API_KEY over plain HTTP to a non-loopback host.
    tta_api_allow_insecure_http: bool = Field(default=False)

    # Gemini API
    gemini_api_key: str = Field(default="")
    # Model slots. The verifier slot judges short clips cut around Pass 1 candidates.
    gemini_pass1_model: str = Field(default=DEFAULT_GEMINI_MODEL)
    gemini_verifier_model: str = Field(default=DEFAULT_GEMINI_MODEL)
    # Optional fast verifier tier. Anchors and non-goal, non-conflicting events go to this model;
    # goals, label conflicts and goal back-tracking stay on GEMINI_VERIFIER_MODEL. None (empty,
    # none, null, unset, off) or the same model as GEMINI_VERIFIER_MODEL disables the tier.
    gemini_verifier_fast_model: str | None = Field(default=DEFAULT_GEMINI_VERIFIER_FAST_MODEL)
    gemini_pass2_model: str = Field(default=DEFAULT_GEMINI_PASS2_MODEL)
    # Per-slot thinking level; unset (None) omits thinking_config from the request entirely,
    # which lets the model think with its (large) default budget. The verifier judges many short
    # clips per job, so it is capped at LOW by default (unset it explicitly to opt out).
    gemini_pass1_thinking_level: ThinkingLevelName | None = Field(default="LOW")
    gemini_verifier_thinking_level: ThinkingLevelName | None = Field(default="LOW")
    # Fast verifier tier: same LOW default and gemini-3.5-flash-lite exception as Pass 2 below.
    gemini_verifier_fast_thinking_level: ThinkingLevelName | None = Field(
        default=DEFAULT_GEMINI_PASS2_THINKING_LEVEL
    )
    # Pass 2 defaults to LOW because gemini-3.8-flash rejects MINIMAL. When the level is left
    # unset and the model is gemini-3.5-flash-lite (which rejects the field with HTTP 400), it
    # resolves to None; an explicitly configured value, including none/empty, is kept as is.
    gemini_pass2_thinking_level: ThinkingLevelName | None = Field(
        default=DEFAULT_GEMINI_PASS2_THINKING_LEVEL
    )
    # Match Studio paper protocol scanner: one image per request, same gemini-3.5-flash-lite
    # exception as Pass 2 above.
    gemini_protocol_model: str = Field(default=DEFAULT_GEMINI_MODEL)
    gemini_protocol_thinking_level: ThinkingLevelName | None = Field(default="LOW")
    gemini_request_timeout_sec: float = Field(default=180.0, gt=0)
    gemini_model_pricing_usd_per_1m: dict[str, dict[str, float]] | str = Field(
        default_factory=lambda: _default_gemini_pricing_table()
    )

    # Gemini resilience: per-model RPM pacing, retries, and per-job budget breaker.
    # Pass 1 and the verifier share one pacer (same model), so 10 RPM covers both: a full match
    # keeps a steady request rate instead of bursting into per-minute 429s. The fast verifier
    # tier runs on its own model's pacer and is never throttled by the Pass 1 rate.
    gemini_pass1_rpm: int = Field(default=10, ge=1)
    gemini_verifier_fast_rpm: int = Field(default=120, ge=1)
    gemini_pass2_rpm: int = Field(default=120, ge=1)
    gemini_max_retries: int = Field(default=6, ge=0, le=10)
    gemini_retry_base_sec: float = Field(default=5.0, gt=0)
    # Static per-job ceilings; they act as floors that per-video-minute scaling can only raise.
    gemini_max_calls_per_job: int | None = Field(default=120, ge=1)
    gemini_max_estimated_cost_usd: float | None = Field(default=3.0, ge=0.0)
    # Per-video-minute budget rates (a 40 min match gets ~240 calls / ~$4.80; 70 min 420 / $8.40).
    gemini_max_calls_per_video_minute: float = Field(default=6.0, ge=0.0)
    gemini_max_cost_usd_per_video_minute: float = Field(default=0.12, ge=0.0)

    # Clip-based Pass 1 verifier: re-checks every candidate on a short 4 fps clip before Pass 2.
    verifier_enabled: bool = Field(default=True)
    # Upper bound on candidates (events + anchors) sent to the verifier; the rest stay UNVERIFIED.
    # Acts as a floor for the per-video-minute rate below (40 min ~200, 70 min 350 candidates).
    verifier_max_candidates: int = Field(default=80, ge=1, le=1000)
    verifier_max_candidates_per_video_minute: float = Field(default=5.0, ge=0.0)
    # Clips per Gemini call (3-5 keeps each request small while amortizing the prompt).
    verifier_batch_size: int = Field(default=4, ge=3, le=5)
    verifier_max_concurrency: int = Field(default=2, ge=1, le=16)

    # Pipeline parallelism
    pass1_max_concurrency: int = Field(default=3, ge=1, le=16)
    pass2_phase_a_max_concurrency: int = Field(default=4, ge=1, le=16)
    pass2_phase_b_max_concurrency: int = Field(default=4, ge=1, le=16)
    # Events per Phase A -> Phase B batch; bounds how many crop bundles are alive at once.
    pass2_batch_size: int = Field(default=48, ge=1, le=1000)
    # Optional LOW_ACTOR_MARGIN gate: review when the top-2 actor scores are closer than this.
    # Off by default (None) because on v3 it also blocks a correct auto-confirm (0.035 tested).
    pass2_min_actor_margin: float | None = Field(default=None, ge=0.0, le=1.0)
    # Multi-frame actor matching with event-time refinement and ball-carrier evidence (#183).
    # On by default: Pass 2 Rerun #2 with live OCR confirmed candidate cap gains and zero false
    # auto-confirms. Set PASS2_REFINED_ACTOR_MATCHING=false to restore single-frame matching.
    pass2_refined_actor_matching: bool = Field(default=True)
    # Ball-release time anchoring before actor matching (#205). Re-centres the single-frame
    # matcher, its ball sub-window and crop selection on the release time; independent of
    # PASS2_REFINED_ACTOR_MATCHING. Without a visible release the Pass 1 time is kept.
    pass2_time_anchoring: bool = Field(default=True)
    # Water-ROI and world-static suppression of Pass 2 ball and player detections (#204).
    # Thresholds live in the sport profile; this switch only turns the whole filter off.
    pass2_scene_filter: bool = Field(default=True)
    # One bounded cap OCR retry on the runner-up tracked tracklet after OCR_CAP_COLOR_MISMATCH
    # (#208): at most one extra OCR call per event, never with --skip-ocr, review-only.
    pass2_cap_color_retry: bool = Field(default=True)
    # Cap-OCR prompt (#209/#210): "strict" tells the model to answer null for any cap it cannot
    # read with certainty instead of guessing; "default" keeps the pre-#210 guessing prompt.
    pass2_cap_ocr_prompt_mode: Literal["strict", "default"] = Field(default="strict")

    # Pluggable Object Detector
    detector_provider: Literal["roboflow", "local_yolo", "onnx"] = Field(default="roboflow")
    detector_model_path_or_id: str = Field(default="waterpolo-salvasc/5")
    detector_confidence: float = Field(default=0.25, ge=0.0, le=1.0)
    detector_iou: float = Field(default=0.45, ge=0.0, le=1.0)
    detector_device: str = Field(default="auto")
    detector_class_map: dict[str, str] | str = Field(
        default_factory=lambda: dict(DEFAULT_CLASS_MAP)
    )
    # Global cap on simultaneous remote detector calls across all Phase A tasks.
    detector_max_concurrency: int = Field(default=4, ge=1, le=32)
    # Frames are downscaled to this width for detection; boxes are rescaled to native pixels.
    detector_input_width: int = Field(default=1280, ge=320)
    detector_onnx_input_size: int = Field(default=640, ge=32)
    detector_onnx_output_layout: Literal["auto", "channels_first", "channels_last", "nms"] = Field(
        default="auto"
    )

    # Roboflow-specific settings
    roboflow_api_key: str = Field(default="")
    roboflow_api_url: str = Field(default="https://detect.roboflow.com")
    roboflow_allow_insecure_local_http: bool = Field(default=False)
    roboflow_timeout_sec: float = Field(default=30.0, gt=0)
    roboflow_max_retries: int = Field(default=3, ge=0, le=10)
    roboflow_retry_base_sec: float = Field(default=1.0, gt=0)

    # Pass 2 Tracking & Cap Number Resolution
    tracker_type: Literal["botsort"] = Field(default="botsort")
    cap_resolver_provider: Literal["gemini_crop_grid", "local_ocr"] = Field(
        default="gemini_crop_grid"
    )
    ocr_languages: list[str] = Field(default_factory=lambda: ["en"])

    # Media binaries & working storage
    ffmpeg_bin: str = Field(default="ffmpeg")
    ffprobe_bin: str = Field(default="ffprobe")
    # "auto" lets ffmpeg pick a decoder backend; "none" disables hardware decoding (CI default).
    ffmpeg_hwaccel: str = Field(default="auto")
    # "auto" probes `ffmpeg -encoders` (nvenc -> qsv -> amf -> libx264); or name an encoder.
    ffmpeg_video_encoder: str = Field(default="auto")
    # Cap on simultaneous 4K Pass 2 ffmpeg decoders. Each holds roughly 1-1.5 GB (HEVC 10-bit
    # frame threading), so this bounds peak RAM independently of PASS2_PHASE_A_MAX_CONCURRENCY,
    # which can stay high to overlap remote detector network I/O.
    ffmpeg_extraction_max_concurrency: int = Field(default=2, ge=1, le=16)
    # `-threads` for Pass 2 decoders (0 = ffmpeg default). Fewer threads shrink decoder RAM.
    ffmpeg_extraction_threads: int = Field(default=2, ge=0, le=64)
    # Hardware decode for Pass 2 windows. "none" by default: on the Clip 1 benchmark GPU surface
    # pools cost ~700 MB more RAM per 4K decoder for only ~12% speed. FFMPEG_HWACCEL still
    # applies to the (single, sequential) Pass 1 mezzanine transcode.
    ffmpeg_extraction_hwaccel: str = Field(default="none")
    work_dir: str | None = Field(default=None)

    # Match Studio local workspace: one folder per project (project JSON and stitched review video).
    # Unset or empty means WORK_DIR/studio_projects, or ./studio_projects without WORK_DIR.
    studio_projects_dir: str | None = Field(default=None)
    # Browser origins allowed to call this service (CORS). Empty disables CORS; "*" is rejected.
    studio_allowed_origins: list[str] | str = Field(default_factory=list)
    # Lifetime of the project-scoped tokens that <video> and <img> URLs carry instead of the key.
    studio_media_token_ttl_sec: int = Field(default=14400, ge=60, le=86400)
    # Bitrate ceiling of the stitched review video: glittering water would need over 50 Mbit/s.
    studio_review_max_bitrate_mbps: int = Field(default=8, ge=2, le=25)
    # A closer look at the protocol rows whose video time is only estimated: a fast model watches a
    # clip of +/- HALF_WINDOW_SEC around each of at most MAX_ROWS of them.
    studio_protocol_refinement_enabled: bool = Field(default=True)
    studio_protocol_refinement_half_window_sec: float = Field(default=25.0, ge=2.0, le=60.0)
    studio_protocol_refinement_max_rows: int = Field(default=30, ge=0, le=200)
    studio_protocol_refinement_min_confidence: float = Field(default=0.65, ge=0.0, le=1.0)
    # How often an analysis with executionMode "batch" asks Gemini whether its batch job has ended.
    studio_batch_poll_interval_sec: float = Field(default=30.0, ge=1.0, le=300.0)

    @field_validator(
        "gemini_pass1_thinking_level",
        "gemini_verifier_thinking_level",
        "gemini_verifier_fast_thinking_level",
        "gemini_pass2_thinking_level",
        "gemini_protocol_thinking_level",
        mode="before",
    )
    @classmethod
    def _normalize_thinking_level(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            stripped = value.strip()
            return None if stripped.lower() in _UNSET_TEXT_VALUES else stripped.upper()
        return value

    @field_validator("gemini_verifier_fast_model", mode="before")
    @classmethod
    def _normalize_optional_model(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return None if stripped.lower() in _UNSET_TEXT_VALUES else stripped
        return value

    @field_validator(
        "gemini_max_calls_per_job",
        "gemini_max_estimated_cost_usd",
        "pass2_min_actor_margin",
        mode="before",
    )
    @classmethod
    def _empty_budget_means_unlimited(cls, value: Any) -> Any:
        if isinstance(value, str) and value.strip().lower() in _UNSET_TEXT_VALUES:
            return None
        return value

    @field_validator(
        "ffmpeg_hwaccel", "ffmpeg_video_encoder", "ffmpeg_extraction_hwaccel", mode="before"
    )
    @classmethod
    def _normalize_ffmpeg_choice(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower() or "auto"
        return value

    @field_validator(
        "detector_provider",
        "cap_resolver_provider",
        "detector_onnx_output_layout",
        mode="before",
    )
    @classmethod
    def _normalize_provider(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("gemini_model_pricing_usd_per_1m", mode="before")
    @classmethod
    def _parse_gemini_model_pricing(cls, value: Any) -> dict[str, dict[str, float]]:
        return parse_gemini_model_pricing(value)

    @field_validator("detector_class_map", mode="before")
    @classmethod
    def _parse_class_map(cls, value: Any) -> dict[str, str]:
        if value is None or value == "":
            return dict(DEFAULT_CLASS_MAP)
        if isinstance(value, dict):
            return {str(k): str(v) for k, v in value.items()}
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return dict(DEFAULT_CLASS_MAP)
            candidate_path = Path(stripped)
            if not stripped.startswith("{") and candidate_path.is_file():
                loaded = json.loads(candidate_path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict):
                    raise ValueError("DETECTOR_CLASS_MAP file must contain a JSON object.")
                return {str(k): str(v) for k, v in loaded.items()}
            loaded = json.loads(stripped)
            if not isinstance(loaded, dict):
                raise ValueError("DETECTOR_CLASS_MAP must be a JSON object or path to a JSON file.")
            return {str(k): str(v) for k, v in loaded.items()}
        raise ValueError("Unsupported type for DETECTOR_CLASS_MAP.")

    @field_validator("callback_allowed_origins", mode="before")
    @classmethod
    def _parse_callback_allowed_origins(cls, value: Any) -> list[str]:
        items = _collect_origin_items(value, "CALLBACK_ALLOWED_ORIGINS")
        return _normalize_origins(items, normalize_origin)

    @field_validator("studio_allowed_origins", mode="before")
    @classmethod
    def _parse_studio_allowed_origins(cls, value: Any) -> list[str]:
        items = _collect_origin_items(value, "STUDIO_ALLOWED_ORIGINS")
        return _normalize_origins(items, normalize_browser_origin)

    @property
    def resolved_gemini_model_pricing(self) -> dict[str, dict[str, float]]:
        """Return the normalized per-1M-token USD pricing table for Gemini models."""
        if isinstance(self.gemini_model_pricing_usd_per_1m, dict):
            return self.gemini_model_pricing_usd_per_1m
        return parse_gemini_model_pricing(self.gemini_model_pricing_usd_per_1m)

    @property
    def resolved_verifier_fast_model(self) -> str | None:
        """Return the fast verifier model, or ``None`` when the verifier uses a single model."""
        return distinct_fast_model(self.gemini_verifier_fast_model, self.gemini_verifier_model)

    @property
    def resolved_protocol_refiner_model(self) -> str:
        """Return the model that looks for protocol rows: the fast verifier or that of Pass 2."""
        return self.gemini_verifier_fast_model or self.gemini_pass2_model

    @property
    def resolved_protocol_refiner_thinking_level(self) -> ThinkingLevelName | None:
        """Return the thinking level of that model, or ``None`` if it rejects the field."""
        model = normalize_gemini_model_name(self.resolved_protocol_refiner_model)
        return None if model == _FLASH_LITE_MODEL else "LOW"

    @property
    def resolved_class_map(self) -> dict[str, str]:
        """Return the normalized class map dictionary."""
        if isinstance(self.detector_class_map, dict):
            return self.detector_class_map
        return self._parse_class_map(self.detector_class_map)

    @property
    def resolved_callback_allowed_origins(self) -> tuple[str, ...]:
        """Return the normalized callback origin allowlist."""
        if isinstance(self.callback_allowed_origins, list):
            return tuple(self.callback_allowed_origins)
        return tuple(self._parse_callback_allowed_origins(self.callback_allowed_origins))

    @property
    def resolved_studio_allowed_origins(self) -> tuple[str, ...]:
        """Return the browser origins allowed by CORS, written the way browsers send them."""
        if isinstance(self.studio_allowed_origins, list):
            return tuple(self.studio_allowed_origins)
        return tuple(self._parse_studio_allowed_origins(self.studio_allowed_origins))

    @property
    def resolved_studio_projects_dir(self) -> Path:
        """Return the folder that holds one sub-folder per Match Studio project."""
        configured = (self.studio_projects_dir or "").strip()
        if configured:
            return Path(configured)
        return Path((self.work_dir or "").strip()) / _STUDIO_PROJECTS_DIR_NAME

    @model_validator(mode="after")
    def _omit_pass2_thinking_for_flash_lite(self) -> Settings:
        """Keep ``.env`` files pinned to ``gemini-3.5-flash-lite`` working without a level."""
        unset = "gemini_pass2_thinking_level" not in self.model_fields_set
        if unset and normalize_gemini_model_name(self.gemini_pass2_model) == _FLASH_LITE_MODEL:
            self.gemini_pass2_thinking_level = None
        return self

    @model_validator(mode="after")
    def _omit_fast_verifier_thinking_for_flash_lite(self) -> Settings:
        """Omit the unset fast-tier level when the fast model rejects the thinking field."""
        unset = "gemini_verifier_fast_thinking_level" not in self.model_fields_set
        fast_model = normalize_gemini_model_name(self.gemini_verifier_fast_model or "")
        if unset and fast_model == _FLASH_LITE_MODEL:
            self.gemini_verifier_fast_thinking_level = None
        return self

    @model_validator(mode="after")
    def _omit_protocol_thinking_for_flash_lite(self) -> Settings:
        """Omit the unset protocol level when the protocol model rejects the thinking field."""
        unset = "gemini_protocol_thinking_level" not in self.model_fields_set
        if unset and normalize_gemini_model_name(self.gemini_protocol_model) == _FLASH_LITE_MODEL:
            self.gemini_protocol_thinking_level = None
        return self

    @model_validator(mode="after")
    def _validate_roboflow_url(self) -> Settings:
        self.roboflow_api_url = validate_roboflow_api_url(
            self.roboflow_api_url,
            allow_insecure_local_http=self.roboflow_allow_insecure_local_http,
        )
        return self

    def require_internal_api_key(self) -> str:
        """Validate and return the configured internal API key for server startup."""
        key = self.internal_api_key.strip()
        if not key or key.lower() in INSECURE_PLACEHOLDER_API_KEYS:
            raise ValueError(
                "INTERNAL_API_KEY must be set to a unique non-placeholder secret before "
                "starting the API server."
            )
        return key


def _clean_text_items(items: Iterable[Any]) -> list[str]:
    """Stringify and strip items, dropping the ones that end up empty."""
    cleaned = (str(item).strip() for item in items)
    return [item for item in cleaned if item]


def _split_origin_text(text: str, setting_name: str) -> list[str]:
    """Split a raw origin allowlist (JSON list or comma-separated text) into items."""
    if not text.startswith("["):
        return _clean_text_items(text.split(","))
    loaded = json.loads(text)
    if not isinstance(loaded, list):
        raise ValueError(f"{setting_name} JSON value must be a list of origin strings.")
    return _clean_text_items(loaded)


def _collect_origin_items(value: Any, setting_name: str) -> list[str]:
    """Return the raw (not yet normalized) origin strings from an env/config value."""
    if value is None:
        return []
    if isinstance(value, str):
        return _split_origin_text(value.strip(), setting_name)
    if isinstance(value, (list, tuple, set)):
        return _clean_text_items(value)
    raise ValueError(f"Unsupported type for {setting_name}.")


def _normalize_origins(items: Iterable[str], normalize: Callable[[str], str]) -> list[str]:
    """Normalize every origin and drop duplicates, keeping the configured order."""
    return list(dict.fromkeys(normalize(item) for item in items))


def normalize_origin(raw_origin: str) -> str:
    """Validate and canonicalize an HTTP(S) origin string (scheme://host:port)."""
    return _parse_origin(raw_origin, allow_path_and_query=False)


def normalize_browser_origin(raw_origin: str) -> str:
    """Validate an origin and write it exactly as browsers send it in the ``Origin`` header.

    CORS compares that header as plain text. Browsers leave out the default port of the scheme
    and shorten IPv6 addresses. International names must already be in ASCII: Python converts
    some letters differently than browsers do, which would allow the site of somebody else.

    Raises:
        ValueError: The origin is malformed, contains a wildcard or has a non-ASCII host name.
    """
    if _ORIGIN_WILDCARD in raw_origin:
        raise ValueError("Wildcard origins are not allowed; list every browser origin explicitly.")
    origin = urlsplit(normalize_origin(raw_origin))
    hostname = origin.hostname or ""
    if not hostname.isascii():
        raise ValueError(
            f"Allowed origin '{raw_origin}' must have an ASCII host name; "
            "write international names in punycode ('xn--...'), as browsers send them."
        )
    if ":" in hostname:
        host = f"[{ipaddress.ip_address(hostname).compressed}]"
    else:
        # The codec leaves ASCII names as they are, but refuses empty and overlong labels.
        host = hostname.encode("idna").decode("ascii")
    is_default_port = origin.port == _DEFAULT_PORT_BY_SCHEME[origin.scheme]
    return f"{origin.scheme}://{host}" + ("" if is_default_port else f":{origin.port}")


def extract_origin(url: str) -> str:
    """Validate an HTTP(S) callback URL and return its canonical origin (scheme://host:port)."""
    return _parse_origin(url, allow_path_and_query=True)


def validate_roboflow_api_url(
    api_url: str,
    *,
    allow_insecure_local_http: bool = False,
) -> str:
    """Validate Roboflow endpoint URL, requiring HTTPS unless local loopback HTTP is enabled."""
    stripped = api_url.strip()
    if not stripped:
        raise ValueError("ROBOFLOW_API_URL cannot be empty.")

    parsed = urlsplit(stripped)
    scheme = parsed.scheme.lower()
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("ROBOFLOW_API_URL must not contain embedded userinfo credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("ROBOFLOW_API_URL must not contain query parameters or fragments.")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"ROBOFLOW_API_URL '{api_url}' is missing a valid host.")
    _ = parsed.port

    if scheme == "https":
        return stripped.rstrip("/")
    if scheme == "http":
        if allow_insecure_local_http and is_loopback_host(hostname):
            return stripped.rstrip("/")
        raise ValueError(
            "ROBOFLOW_API_URL must use https:// "
            "(plain http:// is disallowed unless ROBOFLOW_ALLOW_INSECURE_LOCAL_HTTP=true "
            "for a loopback host)."
        )
    raise ValueError(f"Unsupported ROBOFLOW_API_URL scheme '{parsed.scheme}'; expected https.")


def is_loopback_host(hostname: str) -> bool:
    """Return whether ``hostname`` is ``localhost`` or a loopback IP literal."""
    normalized = hostname.strip().lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _parse_origin(raw_url: str, *, allow_path_and_query: bool) -> str:
    stripped = raw_url.strip()
    if not stripped:
        raise ValueError("Origin/URL cannot be empty.")

    parsed = urlsplit(stripped)
    scheme = parsed.scheme.lower()
    if scheme not in _DEFAULT_PORT_BY_SCHEME:
        raise ValueError(f"Unsupported URL scheme '{parsed.scheme}'; expected http or https.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs containing embedded userinfo credentials are not allowed.")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError(f"URL '{raw_url}' is missing a valid host.")

    if not allow_path_and_query and (
        parsed.path not in ("", "/") or parsed.query or parsed.fragment
    ):
        raise ValueError(f"Allowed origin '{raw_url}' must contain only scheme, host, and port.")
    if allow_path_and_query and parsed.fragment:
        raise ValueError("Callback URLs must not contain URL fragments.")

    port = parsed.port
    if port is None:
        port = _DEFAULT_PORT_BY_SCHEME[scheme]
    formatted_host = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{formatted_host}:{port}"


def normalize_gemini_model_name(model_name: str) -> str:
    """Normalize a Gemini model identifier by stripping whitespace and optional 'models/' prefix."""
    normalized = model_name.strip().lower()
    if normalized.startswith("models/"):
        normalized = normalized[len("models/") :].strip()
    return normalized


def distinct_fast_model(fast_model_name: str | None, model_name: str) -> str | None:
    """Return the fast-tier model when it really is a second model, else ``None``.

    The settings, the clip verifier and the clip budget all decide here whether tiered
    verification is active, so they can never disagree.

    Args:
        fast_model_name: Configured fast-tier model; ``None`` or blank disables the tier.
        model_name: The strong model the fast one is compared with, after normalization.

    Returns:
        ``fast_model_name`` as configured, or ``None`` when it is missing or names the same model.
    """
    normalized = normalize_gemini_model_name(fast_model_name or "")
    if not normalized or normalized == normalize_gemini_model_name(model_name):
        return None
    return fast_model_name


def _default_gemini_pricing_table() -> dict[str, dict[str, float]]:
    return {
        normalize_gemini_model_name(model): {"input": rates["input"], "output": rates["output"]}
        for model, rates in DEFAULT_GEMINI_MODEL_PRICING_USD_PER_1M.items()
    }


def _load_pricing_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        raise ValueError("Unsupported type for GEMINI_MODEL_PRICING_USD_PER_1M.")
    stripped = value.strip()
    if not stripped:
        return {}
    candidate_path = Path(stripped)
    if not stripped.startswith("{") and candidate_path.is_file():
        loaded = json.loads(candidate_path.read_text(encoding="utf-8"))
    else:
        loaded = json.loads(stripped)
    if not isinstance(loaded, dict):
        raise ValueError(
            "GEMINI_MODEL_PRICING_USD_PER_1M must be a JSON object or path to a JSON file."
        )
    return loaded


def _validate_model_rate_entry(model_key: str, raw_rates: Any) -> dict[str, float]:
    if not isinstance(raw_rates, dict):
        raise ValueError(
            f"Pricing entry for model '{model_key}' must be an object with 'input' and 'output'."
        )
    validated: dict[str, float] = {}
    for rate_key in ("input", "output"):
        raw_val = raw_rates.get(rate_key)
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            raise ValueError(
                f"Pricing entry for model '{model_key}' must include numeric '{rate_key}' rate."
            )
        rate = float(raw_val)
        if not math.isfinite(rate) or rate < 0.0:
            raise ValueError(
                f"Pricing '{rate_key}' rate for model '{model_key}' "
                "must be a finite non-negative number."
            )
        validated[rate_key] = rate
    return validated


def parse_gemini_model_pricing(value: Any) -> dict[str, dict[str, float]]:
    """Parse and merge Gemini per-1M-token USD pricing overrides onto default model rates."""
    merged = _default_gemini_pricing_table()
    if value is None or value == "":
        return merged
    raw_mapping = _load_pricing_mapping(value)
    for raw_model, raw_rates in raw_mapping.items():
        normalized_model = normalize_gemini_model_name(str(raw_model))
        if not normalized_model:
            raise ValueError("GEMINI_MODEL_PRICING_USD_PER_1M cannot contain an empty model name.")
        merged[normalized_model] = _validate_model_rate_entry(normalized_model, raw_rates)
    return merged
