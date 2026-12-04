"""Sport-agnostic analysis core plus pluggable per-sport profiles.

Exports resolve lazily (PEP 562) so leaf modules such as :mod:`video_analyzer.sport.ids` can be
imported by :mod:`video_analyzer.schemas.request` without pulling in the analysis context, which
itself depends on the request schemas.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from video_analyzer.sport.context import (
        AnalysisContext,
        build_analysis_context,
        ensure_system_snapshot,
    )
    from video_analyzer.sport.events import EventDefinition, build_event_catalog
    from video_analyzer.sport.ids import EventDefinitionId, PositionId, SportId
    from video_analyzer.sport.profile import (
        CapZoneGeometry,
        DefaultProfile,
        Pass1PromptText,
        PromptRuleBlock,
        SportProfile,
        UnsupportedSnapshotError,
        WaterPoloProfile,
        resolve_sport_profile,
    )

_CONTEXT = "video_analyzer.sport.context"
_EVENTS = "video_analyzer.sport.events"
_IDS = "video_analyzer.sport.ids"
_PROFILE = "video_analyzer.sport.profile"

_EXPORTS: dict[str, str] = {
    "AnalysisContext": _CONTEXT,
    "build_analysis_context": _CONTEXT,
    "ensure_system_snapshot": _CONTEXT,
    "EventDefinition": _EVENTS,
    "build_event_catalog": _EVENTS,
    "EventDefinitionId": _IDS,
    "PositionId": _IDS,
    "SportId": _IDS,
    "CapZoneGeometry": _PROFILE,
    "DefaultProfile": _PROFILE,
    "Pass1PromptText": _PROFILE,
    "PromptRuleBlock": _PROFILE,
    "SportProfile": _PROFILE,
    "UnsupportedSnapshotError": _PROFILE,
    "WaterPoloProfile": _PROFILE,
    "resolve_sport_profile": _PROFILE,
}

__all__ = [
    "AnalysisContext",
    "CapZoneGeometry",
    "DefaultProfile",
    "EventDefinition",
    "EventDefinitionId",
    "Pass1PromptText",
    "PositionId",
    "PromptRuleBlock",
    "SportId",
    "SportProfile",
    "UnsupportedSnapshotError",
    "WaterPoloProfile",
    "build_analysis_context",
    "build_event_catalog",
    "ensure_system_snapshot",
    "resolve_sport_profile",
]


def __getattr__(name: str) -> Any:
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value
