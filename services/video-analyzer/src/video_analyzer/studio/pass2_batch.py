"""Reads the cap crops of both teams in Gemini batch jobs (#291)."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from video_analyzer.gemini.batch_client import BatchRequest
from video_analyzer.gemini.resilience import BreakerReason, GeminiCallBlockedError
from video_analyzer.pass2.cap_resolver import (
    CapResolutionError,
    CapResolutionResult,
    GeminiCropGridCapResolver,
)
from video_analyzer.pass2.known_readings import CapReading, CapSheet
from video_analyzer.studio.batch_session import (
    CAPS_RETRY_STAGE,
    CAPS_STAGE,
    BatchStage,
    StageAnswer,
    StudioBatchSession,
)
from video_analyzer.studio.batch_state import item_key, unique_keys

logger = logging.getLogger(__name__)

_SLOT = "pass2"


class BatchCapReader:
    """A :data:`~video_analyzer.pass2.known_readings.CapSheetReader` over batch jobs."""

    def __init__(
        self,
        resolver: GeminiCropGridCapResolver,
        batches: StudioBatchSession,
        detector_info: Mapping[str, str],
    ) -> None:
        """Create the reader.

        Args:
            resolver: Builds the requests and reads the answers.
            batches: Batch jobs of the analysis.
            detector_info: Another detector finds other crops, which need new answers.
        """
        self._resolver = resolver
        self._batches = batches
        self._identity = {
            "thinkingLevel": resolver.thinking_level,
            "prompt": resolver.prompt_identity,
            "detector": dict(detector_info),
        }
        self.warnings: list[str] = []

    def __call__(self, sheets: Sequence[CapSheet], is_retry: bool) -> list[CapReading]:
        """Return the reading of every sheet; a failed one is an error and never raised.

        Raises:
            GeminiBatchCancelledError: The analysis was cancelled.
            StudioProjectStorageError: The state of the jobs cannot be saved.
        """
        keys = unique_keys([self._key_of(sheet) for sheet in sheets])
        by_key = dict(zip(keys, sheets, strict=True))

        def build(key: str) -> BatchRequest:
            sheet = by_key[key]
            return self._resolver.batch_request(key, sheet.crops.contact_sheet_jpeg, sheet.question)

        def parse(key: str, response: Any) -> CapResolutionResult:
            allowed_caps = by_key[key].question["allowed_cap_numbers"]
            return self._resolver.read_batch_answer(response, allowed_caps)

        stage = BatchStage(
            CAPS_RETRY_STAGE if is_retry else CAPS_STAGE,
            self._resolver.model_name,
            self._resolver.resilience,
            self._identity,
        )
        try:
            answers = {
                answer.key: _reading_of(answer)
                for answer in self._batches.run(stage, list(by_key), build, parse)
            }
        except GeminiCallBlockedError as exc:
            self._warn(str(exc))
            return [GeminiCallBlockedError(_SLOT, exc.reason, exc.detail) for _ in sheets]
        failed = [item for item in answers.values() if isinstance(item, GeminiCallBlockedError)]
        if failed:
            self._warn(f"{len(failed)} cap sheets were not read: {failed[0].detail}")
        return [answers[key] for key in by_key]

    def _key_of(self, sheet: CapSheet) -> str:
        """Identify a sheet by its event, because the image may differ slightly after a restart."""
        candidate = sheet.candidate
        return item_key(
            f"sheet-{candidate.video_time_sec:08.1f}",
            candidate.definition.event_definition_id,
            candidate.video_time_sec,
            sheet.question,
            self._resolver.prompt_for(sheet.question),
        )

    def _warn(self, text: str) -> None:
        logger.warning("%s", text)
        self.warnings.append(text)


def _reading_of(answer: StageAnswer[CapResolutionResult]) -> CapReading:
    """Return the reading, or the error that a single request would have raised."""
    if answer.value is not None:
        return answer.value.model_copy(update={"token_usage": answer.usage})
    message = answer.error or "no answer"
    if answer.is_job_failure:
        return GeminiCallBlockedError(_SLOT, BreakerReason.API_ERROR, message)
    return CapResolutionError(message, token_usage=answer.usage)
