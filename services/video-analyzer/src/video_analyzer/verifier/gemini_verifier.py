"""Clip-based Gemini verifier: re-checks Pass 1 candidates on short 4 fps clips."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from video_analyzer.config import DEFAULT_GEMINI_MODEL, distinct_fast_model
from video_analyzer.gemini.request_config import build_generate_content_config
from video_analyzer.gemini.resilience import (
    GENERATE_CONTENT_LABEL,
    VERIFIER_FAST_SLOT,
    VERIFIER_SLOT,
    BreakerReason,
    GeminiCallBlockedError,
    GeminiResilience,
    GeminiResilienceError,
)
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError, FFmpegClient
from video_analyzer.pass1.models import (
    LabelConflictGroup,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.pass1.stoppage_plausibility import (
    StoppageEndJudgement,
    StoppageRules,
    close_orphaned_stoppage_starts,
)
from video_analyzer.pass1.stoppage_pruning import prune_orphan_stoppage_ends
from video_analyzer.pipeline.parallel import ordered_parallel_map
from video_analyzer.schemas.draft import GeminiTokenUsage, TimeAnchorType
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.profile import SportProfile, StoppageClockRule
from video_analyzer.usage import extract_usage_or_unknown
from video_analyzer.verifier.apply import (
    RetimeBounds,
    apply_anchor_verdict,
    apply_event_verdict,
    mark_anchor_unverified,
    mark_event_unverified,
    settle_conflict_groups,
)
from video_analyzer.verifier.base import BaseEventVerifier
from video_analyzer.verifier.clip_items import (
    ClipItem,
    build_items,
    select_items,
    split_by_tier,
)
from video_analyzer.verifier.goal_backtrack import GoalBacktrackRequest, GoalBacktrackResponse
from video_analyzer.verifier.goal_backtrack_prompt import (
    build_backtrack_clip_header,
    build_backtrack_prompt,
    build_backtrack_response_schema,
)
from video_analyzer.verifier.models import (
    GoalCauseBatchResponse,
    GoalCauseVerdict,
    VerdictRecord,
    VerdictStatus,
    VerificationResult,
    VerifierBatchResponse,
    VerifierVerdict,
)
from video_analyzer.verifier.prompt import (
    ClipDescriptor,
    build_clip_header,
    build_verifier_prompt,
    build_verifier_response_schema,
)

logger = logging.getLogger(__name__)

# Clip windows come from the sport profile (per event definition / anchor type).
VERIFIER_VIDEO_FPS: int = 4
VERIFIER_MIME_TYPE: str = "video/mp4"
VERIFIER_CLIP_DIRNAME: str = "verifier_clips"
DEFAULT_MAX_ATTEMPTS: int = 2
_TIME_DECIMALS: int = 3


@dataclass(frozen=True, slots=True)
class FastVerifierConfig:
    """Optional fast tier of :class:`GeminiClipVerifier`.

    Attributes:
        model_name: Fast model; blank or the same model as the verifier's keeps a single tier.
        thinking_level: Thinking level of the fast model; ``None`` omits the field.
        resilience: Pacer and circuit breaker of the fast tier; ``None`` builds a default one.
    """

    model_name: str
    thinking_level: str | None = None
    resilience: GeminiResilience | None = None


@dataclass(frozen=True, slots=True)
class _VerifierTier:
    """One verifier model with its own thinking level, pacer and circuit breaker."""

    model_name: str
    thinking_level: str | None
    resilience: GeminiResilience


@dataclass(frozen=True, slots=True)
class _StopSignal:
    """Tells the remaining batches of one tier to stop calling Gemini.

    A slot breaker (bad request, exhausted quota) stops only its own tier. The job budget is
    shared, so the tiers of one run share one ``budget_blocked`` event.
    """

    budget_blocked: threading.Event = field(default_factory=threading.Event)
    tier_blocked: threading.Event = field(default_factory=threading.Event)

    def is_set(self) -> bool:
        return self.budget_blocked.is_set() or self.tier_blocked.is_set()

    def trip(self, reason: BreakerReason) -> None:
        """Record an open breaker: the budget stops every tier, any other reason only this one."""
        if reason == BreakerReason.BUDGET_EXCEEDED:
            self.budget_blocked.set()
        else:
            self.tier_blocked.set()


@dataclass(frozen=True, slots=True)
class _TierBatch:
    """Clip items of one Gemini call, the tier that judges them and its stop signal."""

    items: list[ClipItem]
    tier: _VerifierTier
    stop: _StopSignal


@dataclass(slots=True)
class _BatchOutcome:
    """Verdicts and accounting of one Gemini batch call (empty when the batch failed open)."""

    verdicts: dict[int, VerifierVerdict] = field(default_factory=dict)
    usages: list[GeminiTokenUsage] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _backtrack_envelope(response: Any) -> dict[str, Any]:
    """The JSON object of a text response; ``RuntimeError`` when it is empty or unreadable."""
    raw_text = getattr(response, "text", None)
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise RuntimeError("Gemini goal back-tracking returned an empty response.")
    try:
        envelope = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Gemini goal back-tracking returned invalid JSON: {exc}") from exc
    if not isinstance(envelope, dict):
        raise RuntimeError("Gemini goal back-tracking returned a non-object JSON payload.")
    return envelope


@dataclass(frozen=True, slots=True)
class _ClipCut:
    """Where one clip is cut from the mezzanine and how its temporary file is named."""

    item_id: int
    center_sec: float
    pre_sec: float
    post_sec: float
    prefix: str


def _run_failing_open(request: Callable[[], None], stop: _StopSignal, warnings: list[str]) -> None:
    """Run one Gemini batch request; any failure becomes a warning (the batch fails open).

    An open breaker also stops the later batches of the same tier, and an exhausted budget those
    of every tier.
    """
    try:
        request()
    except GeminiCallBlockedError as exc:
        stop.trip(exc.reason)
        warnings.append(f"Verifier stopped ({exc.reason.value}): {exc.detail}".rstrip(": "))
    except GeminiResilienceError as exc:
        warnings.append(f"Verifier batch failed open: {exc}")
    except Exception as exc:
        logger.warning("Verifier batch failed: %s", exc)
        warnings.append(f"Verifier batch failed open: {exc}")


class GeminiClipVerifier(BaseEventVerifier):
    """Verifies candidates by sending 3-5 short inline video clips per Gemini call.

    Clips are re-encoded from the 4 fps mezzanine and attached as ``video/mp4`` inline parts with
    ``VideoMetadata(fps=4)`` so the model samples every real frame. Every failure mode (open
    breaker, exhausted budget, API or clip errors, missing verdicts) fails open: the candidate is
    kept and flagged for review as ``UNVERIFIED``.

    With a second model in ``fast_tier`` the verifier is tiered: anchors and non-goal,
    non-conflicting events go to the fast model, while goals, label conflicts and goal
    back-tracking stay on ``model_name``. Each call holds clips of one tier only.
    """

    def __init__(
        self,
        api_key: str,
        ffmpeg_client: FFmpegClient,
        model_name: str = DEFAULT_GEMINI_MODEL,
        timeout_sec: float = 180.0,
        client: Any = None,
        thinking_level: str | None = None,
        resilience: GeminiResilience | None = None,
        max_candidates: int = 80,
        batch_size: int = 4,
        max_concurrency: int = 2,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        fast_tier: FastVerifierConfig | None = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._ffmpeg = ffmpeg_client
        self._model_name = model_name
        self._timeout_sec = timeout_sec
        self._client = client
        self._thinking_level = thinking_level
        self._resilience = resilience or GeminiResilience(VERIFIER_SLOT, model_name)
        self._fast_tier = self._build_fast_tier(fast_tier, model_name)
        self._max_candidates = max(1, max_candidates)
        self._batch_size = max(1, batch_size)
        self._max_concurrency = max(1, max_concurrency)
        self._max_attempts = max(1, max_attempts)

    @property
    def _strong_tier(self) -> _VerifierTier:
        """The configured verifier model: the only tier unless a fast one is active."""
        return _VerifierTier(self._model_name, self._thinking_level, self._resilience)

    @staticmethod
    def _build_fast_tier(
        config: FastVerifierConfig | None, strong_model_name: str
    ) -> _VerifierTier | None:
        """The fast tier, or ``None`` when no second model is configured."""
        if config is None or distinct_fast_model(config.model_name, strong_model_name) is None:
            return None
        guard = config.resilience or GeminiResilience(VERIFIER_FAST_SLOT, config.model_name)
        return _VerifierTier(config.model_name, config.thinking_level, guard)

    # ------------------------------------------------------------------ public API

    @property
    def max_candidates(self) -> int | None:
        return self._max_candidates

    def verify(
        self,
        context: AnalysisContext,
        events: Sequence[Pass1EventCandidate],
        anchors: Sequence[Pass1AnchorCandidate],
        mezzanine_path: Path,
        work_dir: Path,
        conflict_groups: Sequence[LabelConflictGroup] = (),
        cancel_event: threading.Event | None = None,
        max_candidates: int | None = None,
        duration_sec: float | None = None,
    ) -> VerificationResult:
        """Verify the candidates; see :meth:`BaseEventVerifier.verify`.

        Every strong-tier batch finishes before the first fast-tier batch starts, so within one
        call goals and label conflicts have first claim on the remaining job budget. The priority
        does not reach across calls: ``VerificationStage`` verifies the anchors in an earlier call
        on purpose, because they establish the period orientation the events are judged with.
        """
        limit = self._max_candidates if max_candidates is None else max(1, max_candidates)
        items = build_items(context.profile, events, anchors, duration_sec)
        selected, skipped = select_items(items, limit)
        competing = self._competing_labels(conflict_groups)
        tiers = self._tier_batches(selected, context.profile, conflict_groups)

        def run_batch(batch: _TierBatch) -> _BatchOutcome:
            return self._verify_batch(
                context, batch, mezzanine_path, work_dir, competing, cancel_event
            )

        outcomes: list[_BatchOutcome] = []
        for batches in tiers:
            # One map per tier: it returns only when all of the tier's batches are done.
            outcomes += ordered_parallel_map(
                run_batch,
                batches,
                self._max_concurrency,
                before_task=lambda: self._raise_if_cancelled(cancel_event),
            )
        verdicts: dict[int, VerifierVerdict] = {}
        warnings: list[str] = []
        usages: list[GeminiTokenUsage | None] = []
        for outcome in outcomes:
            verdicts.update(outcome.verdicts)
            warnings.extend(outcome.warnings)
            usages.extend(outcome.usages)
        if skipped:
            warnings.append(
                f"Verifier skipped {len(skipped)} candidate(s) above VERIFIER_MAX_CANDIDATES="
                f"{limit}; they stay UNVERIFIED."
            )
        # Skipped items are in no batch, so they have no model.
        models = {
            item.item_id: batch.tier.model_name
            for batches in tiers
            for batch in batches
            for item in batch.items
        }
        return self._apply(context, items, verdicts, conflict_groups, usages, warnings, models)

    def backtrack_goals(
        self,
        context: AnalysisContext,
        requests: Sequence[GoalBacktrackRequest],
        mezzanine_path: Path,
        work_dir: Path,
        cancel_event: threading.Event | None = None,
    ) -> GoalBacktrackResponse:
        stop = _StopSignal()

        def run_batch(batch: list[GoalBacktrackRequest]) -> GoalBacktrackResponse:
            return self._backtrack_batch(
                context, batch, mezzanine_path, work_dir, stop, cancel_event
            )

        response = GoalBacktrackResponse()
        for outcome in ordered_parallel_map(
            run_batch,
            self._chunked(requests),
            self._max_concurrency,
            before_task=lambda: self._raise_if_cancelled(cancel_event),
        ):
            response.verdicts.update(outcome.verdicts)
            response.usages.extend(outcome.usages)
            response.warnings.extend(outcome.warnings)
        return response

    def _backtrack_batch(
        self,
        context: AnalysisContext,
        batch: list[GoalBacktrackRequest],
        mezzanine_path: Path,
        work_dir: Path,
        stop: _StopSignal,
        cancel_event: threading.Event | None,
    ) -> GoalBacktrackResponse:
        outcome = GoalBacktrackResponse()
        if stop.is_set():
            return outcome
        cut: list[tuple[GoalBacktrackRequest, bytes]] = []
        for request in batch:
            clip = self._cut_clip(
                _ClipCut(
                    request.item_id,
                    request.goal_time_sec,
                    request.window.pre_sec,
                    request.window.post_sec,
                    "goal_cause",
                ),
                mezzanine_path,
                work_dir,
                cancel_event,
                outcome.warnings,
            )
            if clip is not None:
                cut.append((request, clip))
        if not cut:
            return outcome
        submitted = {request.item_id for request, _ in cut}

        def request_answers() -> None:
            usages: list[GeminiTokenUsage] = []
            try:
                answers = self._request_backtrack(context, cut, usages)
            finally:
                outcome.usages.extend(usages)
            outcome.verdicts = {key: v for key, v in answers.items() if key in submitted}

        _run_failing_open(request_answers, stop, outcome.warnings)
        return outcome

    def _request_backtrack(
        self,
        context: AnalysisContext,
        cut: list[tuple[GoalBacktrackRequest, bytes]],
        usages: list[GeminiTokenUsage],
    ) -> dict[int, GoalCauseVerdict]:
        """Ask the strong tier which action caused each goal; it never uses the fast model."""
        if not self._api_key and self._client is None:
            raise RuntimeError("GEMINI_API_KEY must be set to run the goal back-tracking clips.")

        from google.genai import types

        client = self._get_client()
        contents: list[Any] = []
        for request, data in cut:
            part = types.Part.from_bytes(data=data, mime_type=VERIFIER_MIME_TYPE)
            part.video_metadata = types.VideoMetadata(fps=VERIFIER_VIDEO_FPS)
            contents.extend([build_backtrack_clip_header(request), part])
        contents.append(build_backtrack_prompt(context, [request for request, _ in cut]))
        tier = self._strong_tier
        config = build_generate_content_config(
            types,
            thinking_level=tier.thinking_level,
            response_mime_type="application/json",
            response_schema=build_backtrack_response_schema(types),
            temperature=0.0,
        )
        return self._generate_with_retry(
            client, contents, config, usages, self._parse_backtrack_response, tier
        )

    @staticmethod
    def _parse_backtrack_response(response: Any) -> dict[int, GoalCauseVerdict]:
        """Valid answers by item id; each answer is validated on its own.

        An invalid answer is skipped with a warning so the other answers of the batch survive;
        an unreadable envelope raises ``RuntimeError`` and the batch is retried.
        """
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, GoalCauseBatchResponse):
            return {answer.item_id: answer for answer in parsed.verdicts}
        envelope = parsed if isinstance(parsed, dict) else _backtrack_envelope(response)
        raw_answers = envelope.get("verdicts")
        if not isinstance(raw_answers, list):
            raise RuntimeError("Gemini goal back-tracking returned no `verdicts` list.")
        answers: dict[int, GoalCauseVerdict] = {}
        for position, raw in enumerate(raw_answers):
            try:
                answer = GoalCauseVerdict.model_validate(raw)
            except ValidationError as exc:
                logger.warning(
                    "Ignored invalid goal back-tracking answer at position %d: %s",
                    position,
                    exc.errors(include_url=False),
                )
                continue
            answers[answer.item_id] = answer
        return answers

    # ------------------------------------------------------------------ batching

    def _chunked[T](self, items: Sequence[T]) -> list[list[T]]:
        """Consecutive chunks of at most ``batch_size`` items."""
        size = self._batch_size
        return [list(items[offset : offset + size]) for offset in range(0, len(items), size)]

    def _tier_batches(
        self,
        selected: Sequence[ClipItem],
        profile: SportProfile,
        conflict_groups: Sequence[LabelConflictGroup],
    ) -> list[list[_TierBatch]]:
        """The batches of each tier, strong tier first, with the items in their relative order.

        :meth:`verify` completes one tier before it starts the next, which gives the strong tier
        first claim on the shared job budget within that call. Without a fast tier every item goes
        to the strong one.
        """
        assignments = [(self._strong_tier, list(selected))]
        if self._fast_tier is not None:
            strong_items, fast_items = split_by_tier(selected, profile, conflict_groups)
            assignments = [(self._strong_tier, strong_items), (self._fast_tier, fast_items)]
        budget_blocked = threading.Event()
        tiers: list[list[_TierBatch]] = []
        for tier, items in assignments:
            stop = _StopSignal(budget_blocked=budget_blocked)
            tiers.append([_TierBatch(chunk, tier, stop) for chunk in self._chunked(items)])
        return tiers

    @staticmethod
    def _competing_labels(groups: Sequence[LabelConflictGroup]) -> dict[int, tuple[str, ...]]:
        """Map each conflict-group member (by object id) to the labels of its competitors."""
        competing: dict[int, tuple[str, ...]] = {}
        for group in groups:
            for member in group.candidates:
                competing[id(member)] = tuple(
                    other.definition.prompt_code
                    for other in group.candidates
                    if other is not member
                    and other.definition.event_definition_id
                    != member.definition.event_definition_id
                )
        return competing

    @staticmethod
    def _raise_if_cancelled(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise FFmpegCancelledError("Candidate verification cancelled.")

    def _verify_batch(
        self,
        context: AnalysisContext,
        batch: _TierBatch,
        mezzanine_path: Path,
        work_dir: Path,
        competing: dict[int, tuple[str, ...]],
        cancel_event: threading.Event | None,
    ) -> _BatchOutcome:
        outcome = _BatchOutcome()
        if batch.stop.is_set():
            return outcome
        descriptors, clips = self._prepare_clips(
            context, batch.items, mezzanine_path, work_dir, competing, cancel_event, outcome
        )
        if not descriptors:
            return outcome

        def request() -> None:
            verdicts = self._request_verdicts(
                context, descriptors, clips, outcome.usages, batch.tier
            )
            outcome.verdicts = self._restrict_to_batch(verdicts, descriptors, outcome.warnings)

        _run_failing_open(request, batch.stop, outcome.warnings)
        return outcome

    @staticmethod
    def _restrict_to_batch(
        verdicts: dict[int, VerifierVerdict],
        descriptors: list[ClipDescriptor],
        warnings: list[str],
    ) -> dict[int, VerifierVerdict]:
        """Keep only verdicts for clips submitted in this batch; reject any other item id.

        A hallucinated or foreign id must never alter a skipped or other-batch candidate. Missing
        verdicts are untouched, so those candidates still fail open as ``UNVERIFIED``.
        """
        submitted = {descriptor.item_id for descriptor in descriptors}
        rejected = sorted(item_id for item_id in verdicts if item_id not in submitted)
        if rejected:
            warnings.append(
                f"Verifier ignored verdict(s) for item id(s) {rejected} "
                "outside the submitted batch."
            )
        return {item_id: v for item_id, v in verdicts.items() if item_id in submitted}

    def _prepare_clips(
        self,
        context: AnalysisContext,
        batch: list[ClipItem],
        mezzanine_path: Path,
        work_dir: Path,
        competing: dict[int, tuple[str, ...]],
        cancel_event: threading.Event | None,
        outcome: _BatchOutcome,
    ) -> tuple[list[ClipDescriptor], list[bytes]]:
        """Cut one clip per item; items whose clip cannot be cut are left unverified."""
        descriptors: list[ClipDescriptor] = []
        clips: list[bytes] = []
        for item in batch:
            cut = _ClipCut(item.item_id, item.time_sec, item.pre_sec, item.post_sec, "clip")
            clip = self._cut_clip(cut, mezzanine_path, work_dir, cancel_event, outcome.warnings)
            if clip is not None:
                clips.append(clip)
                descriptors.append(self._describe(context, item, competing))
        return descriptors, clips

    def _cut_clip(
        self,
        cut: _ClipCut,
        mezzanine_path: Path,
        work_dir: Path,
        cancel_event: threading.Event | None,
        warnings: list[str],
    ) -> bytes | None:
        """Cut one clip and return its bytes, or ``None`` (with a warning) when cutting fails."""
        clip_path = work_dir / VERIFIER_CLIP_DIRNAME / f"{cut.prefix}_{cut.item_id:04d}.mp4"
        try:
            self._ffmpeg.cut_verification_clip(
                mezzanine_path=mezzanine_path,
                center_sec=cut.center_sec,
                pre_sec=cut.pre_sec,
                post_sec=cut.post_sec,
                out_path=clip_path,
                cancel_event=cancel_event,
            )
            return clip_path.read_bytes()
        except FFmpegCancelledError:
            raise
        except Exception as exc:
            warnings.append(f"Verifier could not cut {cut.prefix} {cut.item_id}: {exc}")
            return None
        finally:
            clip_path.unlink(missing_ok=True)

    @staticmethod
    def _describe(
        context: AnalysisContext, item: ClipItem, competing: dict[int, tuple[str, ...]]
    ) -> ClipDescriptor:
        start = max(0.0, item.time_sec - item.pre_sec)
        offset = item.time_sec - start
        duration = item.time_sec + item.post_sec - start
        if item.anchor is not None:
            asks_reason = (
                context.profile.stoppage_clock_rule is not None
                and item.anchor.type == TimeAnchorType.STOPPAGE_START
            )
            return ClipDescriptor(
                item_id=item.item_id,
                is_anchor=True,
                label=item.anchor.type.value,
                period_number=item.anchor.period_number,
                candidate_offset_sec=offset,
                clip_duration_sec=duration,
                max_retime_offset_sec=(
                    None
                    if item.retime_latest_sec is None
                    else round(item.retime_latest_sec - item.time_sec, _TIME_DECIMALS)
                ),
                asks_stoppage_reason=asks_reason,
                claimed_stoppage_reason=item.anchor.stoppage_reason if asks_reason else None,
            )
        assert item.event is not None
        event = item.event
        alternatives = tuple(
            definition
            for definition in context.event_catalog
            if context.profile.can_relabel(
                event.definition.event_definition_id, definition.event_definition_id
            )
        )
        return ClipDescriptor(
            item_id=item.item_id,
            is_anchor=False,
            label=f"`{event.definition.prompt_code}` ({event.definition.name}, "
            f"{'POSITIVE' if event.definition.is_positive else 'NEGATIVE'})",
            period_number=event.orientation_period_number or event.period_number,
            candidate_offset_sec=offset,
            clip_duration_sec=duration,
            alternatives=alternatives,
            competing_labels=competing.get(id(event), ()),
            resolved_defended_side=event.orientation_defended_side,
            asks_goal_cues=event.definition.event_definition_id in context.profile.goal_event_ids,
        )

    # ------------------------------------------------------------------ Gemini call

    def _request_verdicts(
        self,
        context: AnalysisContext,
        descriptors: list[ClipDescriptor],
        clips: list[bytes],
        usages: list[GeminiTokenUsage],
        tier: _VerifierTier,
    ) -> dict[int, VerifierVerdict]:
        if not self._api_key and self._client is None:
            raise RuntimeError("GEMINI_API_KEY must be set to run the Pass 1 verifier.")

        from google.genai import types

        client = self._get_client()
        contents: list[Any] = []
        for descriptor, data in zip(descriptors, clips, strict=True):
            part = types.Part.from_bytes(data=data, mime_type=VERIFIER_MIME_TYPE)
            part.video_metadata = types.VideoMetadata(fps=VERIFIER_VIDEO_FPS)
            contents.extend([build_clip_header(descriptor), part])
        contents.append(build_verifier_prompt(context, descriptors))
        config = build_generate_content_config(
            types,
            thinking_level=tier.thinking_level,
            response_mime_type="application/json",
            response_schema=build_verifier_response_schema(types),
            temperature=0.0,
        )
        return self._generate_with_retry(
            client, contents, config, usages, self._parse_response, tier
        )

    def _generate_with_retry[V](
        self,
        client: Any,
        contents: list[Any],
        config: Any,
        usages: list[GeminiTokenUsage],
        parse: Callable[[Any], dict[int, V]],
        tier: _VerifierTier,
    ) -> dict[int, V]:
        """Call the tier's model, retrying malformed answers; every call's usage names the model."""
        last_exc: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            response = tier.resilience.call(
                lambda: client.models.generate_content(
                    model=tier.model_name, contents=contents, config=config
                ),
                label=GENERATE_CONTENT_LABEL,
            )
            usage = extract_usage_or_unknown(response)
            usages.append(usage.model_copy(update={"model_name": tier.model_name}))
            try:
                return parse(response)
            except (RuntimeError, ValidationError) as exc:
                last_exc = exc
                logger.warning(
                    "Verifier response attempt %d/%d was malformed: %s",
                    attempt,
                    self._max_attempts,
                    exc,
                )
                time.sleep(tier.resilience.backoff_delay(attempt - 1))
        raise RuntimeError(f"Verifier returned malformed output: {last_exc}")

    @staticmethod
    def _parse_response(response: Any) -> dict[int, VerifierVerdict]:
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, VerifierBatchResponse):
            payload = parsed
        elif isinstance(parsed, dict):
            payload = VerifierBatchResponse.model_validate(parsed)
        else:
            raw_text = getattr(response, "text", None)
            if not isinstance(raw_text, str) or not raw_text.strip():
                raise RuntimeError("Gemini verifier returned an empty response.")
            payload = VerifierBatchResponse.model_validate_json(raw_text)
        return {verdict.item_id: verdict for verdict in payload.verdicts}

    def _get_client(self) -> Any:
        if self._client is None:
            from google import genai
            from google.genai import types

            timeout_ms = max(1, int(round(self._timeout_sec * 1000.0)))
            self._client = genai.Client(
                api_key=self._api_key,
                http_options=types.HttpOptions(timeout=timeout_ms),
            )
        return self._client

    # ------------------------------------------------------------------ result assembly

    @staticmethod
    def _apply(
        context: AnalysisContext,
        items: list[ClipItem],
        verdicts: dict[int, VerifierVerdict],
        conflict_groups: Sequence[LabelConflictGroup],
        usages: list[GeminiTokenUsage | None],
        warnings: list[str],
        models: Mapping[int, str],
    ) -> VerificationResult:
        """Apply the verdicts; ``models`` maps every item that was not skipped to its model."""
        catalog = {definition.prompt_code: definition for definition in context.event_catalog}
        events: list[Pass1EventCandidate] = []
        anchors: list[Pass1AnchorCandidate] = []
        records: list[VerdictRecord] = []
        unverified = 0
        for item in items:
            verdict = verdicts.get(item.item_id)
            if verdict is None:
                unverified += 1
            records.append(
                GeminiClipVerifier._new_record(item, verdict, catalog, models.get(item.item_id))
            )
            if item.anchor is not None:
                kept_anchor = GeminiClipVerifier._settle_anchor(
                    item, verdict, warnings, context.profile.stoppage_clock_rule
                )
                if kept_anchor is not None:
                    anchors.append(kept_anchor)
            elif item.event is not None:
                kept_event = GeminiClipVerifier._settle_event(
                    item, verdict, catalog, context, warnings
                )
                if kept_event is not None:
                    events.append(kept_event)

        events, settle_warnings = settle_conflict_groups(events, conflict_groups)
        # A start whose end was dropped is kept with an inferred end unless it is contradicted.
        dropped_ends = GeminiClipVerifier._dropped_stoppage_end_items(items, anchors)
        anchors, superseded_warnings = close_orphaned_stoppage_starts(
            anchors,
            StoppageRules.for_profile(context.profile),
            [item.anchor for item in dropped_ends if item.anchor is not None],
            GeminiClipVerifier._dropped_end_judgements(dropped_ends, verdicts),
        )
        anchors, orphan_warnings = prune_orphan_stoppage_ends(anchors)
        warnings.extend(settle_warnings)
        warnings.extend(superseded_warnings)
        warnings.extend(orphan_warnings)
        if unverified:
            warnings.append(f"Verifier left {unverified} candidate(s) UNVERIFIED (failed open).")
        GeminiClipVerifier._finalize_records(records, items, events, anchors)
        return VerificationResult(
            events=events, anchors=anchors, usages=usages, warnings=warnings, verdicts=records
        )

    @staticmethod
    def _dropped_stoppage_end_items(
        items: Sequence[ClipItem], kept: Sequence[Pass1AnchorCandidate]
    ) -> list[ClipItem]:
        """Items of the ``StoppageEnd`` anchors the verifier removed."""
        kept_ids = {id(anchor) for anchor in kept}
        return [
            item
            for item in items
            if item.anchor is not None
            and item.anchor.type == TimeAnchorType.STOPPAGE_END
            and id(item.anchor) not in kept_ids
        ]

    @staticmethod
    def _dropped_end_judgements(
        dropped_ends: Sequence[ClipItem], verdicts: dict[int, VerifierVerdict]
    ) -> list[StoppageEndJudgement]:
        """Live-play judgements of the dropped ``StoppageEnd`` items that got a verdict."""
        return [
            StoppageEndJudgement(
                video_time_sec=item.time_sec,
                is_live_play=verdict.is_live_play,
                confidence=verdict.confidence,
            )
            for item in dropped_ends
            if (verdict := verdicts.get(item.item_id)) is not None
        ]

    @staticmethod
    def _new_record(
        item: ClipItem,
        verdict: VerifierVerdict | None,
        catalog: dict[str, Any],
        model_name: str | None,
    ) -> VerdictRecord:
        """Describe ``item`` and its verdict before the verdict mutates the candidate.

        ``model_name`` is the model the item was routed to, or ``None`` when it was skipped.
        """
        record = VerdictRecord(
            item_id=item.item_id,
            is_anchor=item.is_anchor,
            video_time_sec=item.time_sec,
            period_number=GeminiClipVerifier._period_of(item),
            label=GeminiClipVerifier._label_of(item),
            clip_start_sec=round(item.clip_start_sec, 3),
            clip_end_sec=round(item.clip_end_sec, 3),
            fps=VERIFIER_VIDEO_FPS,
            status=VerdictStatus.SKIPPED if model_name is None else VerdictStatus.MISSING,
            event_definition_id=item.event.definition.event_definition_id if item.event else None,
            model_name=model_name,
            subject_object_id=id(item.anchor if item.anchor is not None else item.event),
        )
        if verdict is None:
            return record
        target = catalog.get(verdict.relabel_prompt_code or "")
        record.status = VerdictStatus.VERDICT
        record.verdict = verdict.verdict
        record.relabel_prompt_code = verdict.relabel_prompt_code
        record.relabel_event_definition_id = target.event_definition_id if target else None
        record.retime_offset_sec = verdict.retime_offset_sec
        record.acting_team = verdict.acting_team
        record.is_live_play = verdict.is_live_play
        record.actor_cap_color = verdict.actor_cap_color
        record.confidence = verdict.confidence
        record.rationale = verdict.reason
        record.stoppage_reason = verdict.stoppage_reason
        record.goal_cues = None if verdict.goal_cues is None else list(verdict.goal_cues)
        record.actor_bbox_normalized = (
            None if verdict.actor_bbox_normalized is None else list(verdict.actor_bbox_normalized)
        )
        record.actor_time_sec = verdict.actor_time_sec
        logger.info(
            "Verifier verdict for item %d (%s at %.3fs): %s, confidence %.2f.",
            item.item_id,
            record.label,
            item.time_sec,
            verdict.verdict.value,
            verdict.confidence,
        )
        return record

    @staticmethod
    def _finalize_records(
        records: list[VerdictRecord],
        items: list[ClipItem],
        events: list[Pass1EventCandidate],
        anchors: list[Pass1AnchorCandidate],
    ) -> None:
        """Record the final label and survival of every item after verdicts and pruning."""
        survivors = {id(event) for event in events} | {id(anchor) for anchor in anchors}
        for record, item in zip(records, items, strict=True):
            candidate = item.anchor if item.anchor is not None else item.event
            record.survived = id(candidate) in survivors
            record.final_label = GeminiClipVerifier._label_of(item)
            record.final_video_time_sec = item.time_sec
            if item.event is not None:
                record.final_event_definition_id = item.event.definition.event_definition_id

    @staticmethod
    def _label_of(item: ClipItem) -> str:
        if item.anchor is not None:
            return item.anchor.type.value
        assert item.event is not None
        return item.event.definition.prompt_code

    @staticmethod
    def _period_of(item: ClipItem) -> int:
        if item.anchor is not None:
            return item.anchor.period_number
        assert item.event is not None
        return item.event.period_number

    @staticmethod
    def _settle_event(
        item: ClipItem,
        verdict: VerifierVerdict | None,
        catalog: dict[str, Any],
        context: AnalysisContext,
        warnings: list[str],
    ) -> Pass1EventCandidate | None:
        event = item.event
        assert event is not None
        if verdict is None:
            mark_event_unverified(event)
            return event
        kept, warning = apply_event_verdict(
            event,
            verdict,
            catalog,
            context.profile,
            context.tracked_cap_color_hint,
            clip_start_sec=item.clip_start_sec,
            clip_end_sec=item.clip_end_sec,
        )
        if warning:
            warnings.append(warning)
        return kept

    @staticmethod
    def _settle_anchor(
        item: ClipItem,
        verdict: VerifierVerdict | None,
        warnings: list[str],
        stoppage_clock_rule: StoppageClockRule | None = None,
    ) -> Pass1AnchorCandidate | None:
        anchor = item.anchor
        assert anchor is not None
        if verdict is None:
            mark_anchor_unverified(anchor)
            return anchor
        bounds = None if item.retime_latest_sec is None else RetimeBounds(item.retime_latest_sec)
        kept, warning = apply_anchor_verdict(anchor, verdict, bounds, stoppage_clock_rule)
        if warning:
            warnings.append(warning)
        return kept
