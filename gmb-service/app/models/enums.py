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


class ReviewSyncStatus(str, Enum):
    """Outcome of a location's most recent review-sync attempt (Phase 2).

    A small, stable, Sendlo-owned set — modeled as a native Postgres enum,
    unlike `GmbReview.reply_state` (see that model's docstring for why
    that one is a plain string instead).
    """

    PENDING = "PENDING"  # never synced yet
    OK = "OK"  # every page fetched successfully
    PARTIAL = "PARTIAL"  # at least one page synced before a later page failed
    FAILED = "FAILED"  # failed before any page synced this attempt


class GmbReplyGenerationStatus(str, Enum):
    """Outcome of one AI reply-generation attempt (AI-COMMON-3).

    A small, stable, Sendlo-owned set — modeled as a native Postgres enum,
    same reasoning as `ReviewSyncStatus` (contrast `GmbReview.reply_state`,
    which is Google's own growing enum and stays a plain string).
    """

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class GmbPostType(str, Enum):
    """Google Business Profile post categories generation supports
    (AI-COMMON-4). A deliberately small, closed set of the three
    long-standing GBP post categories — Sendlo's own operational
    taxonomy for the GENERATION contract, not verified this session
    against Google's current live API documentation (nothing here ever
    calls Google's Posts API — see `gmb_post_generation_service.py`'s
    module docstring). OFFER/EVENT require the caller to explicitly
    supply offer/event details; generation never invents them.
    """

    UPDATE = "UPDATE"
    OFFER = "OFFER"
    EVENT = "EVENT"


class GmbPostGenerationStatus(str, Enum):
    """Outcome of one AI post-generation attempt (AI-COMMON-4). Same
    reasoning as `GmbReplyGenerationStatus`."""

    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
