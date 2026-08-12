"""`FollowCheckStatus` is the cross-service vocabulary for a follow-gate
verification outcome — automation-service's publish-time validation and
instagram-service's runtime `WorkflowEngine`/`FollowVerificationService`
must never drift on what these values mean, same reasoning as `StepType`
living here instead of being duplicated per-service.

Deliberately NOT a flat "supported/unsupported" capability flag. Meta's
Instagram User Profile API (`is_user_follow_business`) genuinely can answer
"does this user follow this account" — but only once Meta's own "user
consent" precondition is met (the user has messaged the business, or
clicked an icebreaker/persistent-menu/button interaction; a bare comment
does not establish it — see `instagram-service/app/services/
follow_verification.py`'s module docstring for the full citation and the
still-open question of whether Sendlo's own interaction pattern satisfies
this). So "can we verify right now" is a per-call runtime fact, not a
static constant — `CONSENT_REQUIRED` is Meta's own answer to that question
for one specific attempt, not a permanent unavailability.

Every one of these values except `FOLLOWING` must be treated identically by
a caller deciding whether to deliver gated content: don't. The distinct
values exist for observability/retry-policy purposes (a `RATE_LIMITED`
attempt is worth retrying sooner than a `CONSENT_REQUIRED` one is worth
retrying at all), never so a caller can partially trust a non-FOLLOWING
result.
"""

from enum import StrEnum


class FollowCheckStatus(StrEnum):
    FOLLOWING = "FOLLOWING"
    NOT_FOLLOWING = "NOT_FOLLOWING"
    # Meta's own "User consent is required to access the user profile"
    # error — the specific, expected outcome if Sendlo's interaction
    # pattern turns out not to satisfy Meta's consent precondition.
    CONSENT_REQUIRED = "CONSENT_REQUIRED"
    RATE_LIMITED = "RATE_LIMITED"
    # 5xx / timeout / connection failure - transient, worth retrying.
    TEMPORARY_ERROR = "TEMPORARY_ERROR"
    # An error shape that didn't match any recognized pattern above, or a
    # response missing the expected field entirely. Never silently treated
    # as NOT_FOLLOWING - an unrecognized failure is not evidence of
    # anything about the user's follow status.
    UNKNOWN = "UNKNOWN"
