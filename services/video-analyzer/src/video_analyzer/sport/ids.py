"""Typed canonical identifiers of the .NET system catalog.

UUID namespaces overlap across kinds: the seed reuses ``...4f61``-``...4f66`` both as water
polo ``positionId`` values and as ``eventDefinitionId`` values. Each identifier kind therefore has
its own type, and role maps are keyed by exactly one kind so a position id can never answer an
event-definition lookup (or vice versa).
"""

from __future__ import annotations

from typing import NewType
from uuid import UUID

EventDefinitionId = NewType("EventDefinitionId", UUID)
"""``eventDefinitions[].id`` of a system event definition."""

SportId = NewType("SportId", UUID)
"""``sport.id`` of a system sport."""

PositionId = NewType("PositionId", UUID)
"""``lineup[].positionId`` of a system player position definition."""
