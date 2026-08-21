"""Enum types for gmb-service's models."""

from enum import Enum


class AutomationStatus(str, Enum):
    """Whether AI review-reply automation is active for a location.

    Just a kill switch at this phase — the AUTO/APPROVAL/DISABLED mode
    distinction from the approved architecture is a Phase 5+ concern (it
    only matters once AI generation exists); for now a location's
    automation is either on or off.
    """

    AUTOMATION_ENABLED = "AUTOMATION_ENABLED"
    AUTOMATION_DISABLED = "AUTOMATION_DISABLED"
