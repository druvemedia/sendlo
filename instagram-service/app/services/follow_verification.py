"""Follow to Get Link: whether an Instagram user follows the connected
creator/business account, via Meta's real Instagram User Profile API
(`InstagramGraphClient.get_user_follow_status`, `is_user_follow_business`).

This is genuinely real — not a stub. It was almost built as a permanent
stub after an initial pass concluded Meta had no follow-verification
capability at all; that conclusion was wrong (a plain web search
under-indexes Meta's deep API reference pages). Directly fetching Meta's
own documentation confirmed the field is real, gated behind Meta's own
"user consent" precondition: the Instagram user must have messaged the
business, or clicked an icebreaker/persistent-menu/button interaction — a
bare comment does not establish it.

**What is NOT confirmed**: whether Sendlo's own interaction pattern
(Private Reply → the user taps a Button Template "postback" button) is
sufficient to satisfy that precondition, versus Meta requiring a literal
typed message. This can't be resolved from documentation alone or from an
environment with no live Meta test account — it needs empirical staging
validation (see `instagram_follow_gate`'s rollout notes in
`app/core/config.py`), watching specifically for how often `check()`
returns `CONSENT_REQUIRED` on a real button tap.

Because that's unresolved, `check()` NEVER collapses an ambiguous or
error outcome into `FOLLOWING` or `NOT_FOLLOWING` — every recognized Meta
error shape gets its own distinct `FollowCheckStatus`, and anything
unrecognized becomes `UNKNOWN`. `WorkflowEngine.resume_follow_gate` treats
`FOLLOWING` as the only status that ever delivers gated content — this
class existing to answer that one question honestly, every time, is the
entire security property the Follow Gate feature depends on.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.graph_client import (
    InstagramGraphClient,
    MetaConsentRequiredError,
    MetaGraphRateLimitedError,
)
from sendlo_shared.enums import FollowCheckStatus
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import get_logger
from sendlo_shared.utils import utcnow

logger = get_logger("instagram-service.follow_verification")


@dataclass
class FollowCheckResult:
    status: FollowCheckStatus
    checked_at: datetime
    detail: str | None = None


@runtime_checkable
class FollowVerificationService(Protocol):
    async def check(self, *, instagram_account_id: uuid.UUID, recipient_id: str) -> FollowCheckResult: ...


class MetaFollowVerificationService:
    """The one registered implementation. Calls the real Graph API through
    the connected account's own token (same auth model every other
    Instagram-directed call in this service already uses — never a token
    belonging to `recipient_id`, which Sendlo never has)."""

    def __init__(self, *, graph_client: InstagramGraphClient, account_repo: InstagramAccountRepository) -> None:
        self._graph = graph_client
        self._accounts = account_repo

    async def check(self, *, instagram_account_id: uuid.UUID, recipient_id: str) -> FollowCheckResult:
        account = await self._accounts.get_by_id(instagram_account_id)
        if account is None or not account.connected:
            return FollowCheckResult(
                status=FollowCheckStatus.TEMPORARY_ERROR, checked_at=utcnow(),
                detail="Instagram account not found or disconnected",
            )

        try:
            data = await self._graph.get_user_follow_status(
                instagram_scoped_id=recipient_id, access_token=account.access_token
            )
        except MetaConsentRequiredError as exc:
            return FollowCheckResult(status=FollowCheckStatus.CONSENT_REQUIRED, checked_at=utcnow(), detail=str(exc))
        except MetaGraphRateLimitedError as exc:
            return FollowCheckResult(status=FollowCheckStatus.RATE_LIMITED, checked_at=utcnow(), detail=str(exc))
        except ExternalServiceException as exc:
            return FollowCheckResult(status=FollowCheckStatus.TEMPORARY_ERROR, checked_at=utcnow(), detail=str(exc))

        is_following = data.get("is_user_follow_business")
        if is_following is None:
            logger.warning(
                "follow_verification.missing_field",
                extra={"instagram_account_id": str(instagram_account_id), "recipient_id": recipient_id},
            )
            return FollowCheckResult(
                status=FollowCheckStatus.UNKNOWN, checked_at=utcnow(),
                detail="Response was missing is_user_follow_business",
            )
        return FollowCheckResult(
            status=FollowCheckStatus.FOLLOWING if is_following else FollowCheckStatus.NOT_FOLLOWING,
            checked_at=utcnow(),
        )
