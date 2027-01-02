"""Failures of the Match Studio workspace; every message is safe to show to the caller."""

from __future__ import annotations


class StudioError(RuntimeError):
    """Base class of Match Studio workspace failures."""


class StudioProjectNotFoundError(StudioError):
    """No project with this id is stored."""


class StudioProjectBusyError(StudioError):
    """The operation conflicts with a running job or with a file in the project folder."""


class StudioProjectStorageError(StudioError):
    """The project file cannot be read or written."""


class StudioNoClipsError(StudioError):
    """The project has no period clips to stitch."""


class StudioSourceMissingError(StudioError):
    """A source clip is not on disk, e.g. because its drive is unplugged."""


class StudioReviewNotReadyError(StudioError):
    """The project has no stitched review video yet."""


class StudioDraftNotFoundError(StudioError):
    """The project has not been analysed yet."""


class StudioDraftOutdatedError(StudioError):
    """The match data changed so much that the draft does not fit the project any more."""


class StudioCropSheetNotFoundError(StudioError):
    """No crop sheet was saved for the event."""


class StudioAnalysisUnavailableError(StudioError):
    """The service is not configured for the analysis, e.g. an API key is missing."""


class StudioVisionModelError(StudioError):
    """The vision model gave no usable answer. The API key never appears in the message."""


class StudioTimeRangeError(StudioError, ValueError):
    """A time lies outside the stitched review video."""


class StudioLoupeBusyError(StudioError):
    """Too many native crops are requested at once."""


class StudioScanBusyError(StudioError):
    """A review video is being scanned already, or no decoder is free."""


class StudioReentryScanError(StudioError):
    """The review video could not be scanned for activity in the re-entry zones."""


class StudioCropError(StudioError):
    """A native crop could not be decoded or encoded."""
