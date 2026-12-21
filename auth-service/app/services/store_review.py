"""Sign-in for Apple App Review and Google Play reviewers.

Store reviewers cannot receive an SMS, so while `STORE_REVIEW_DEMO_ENABLED`
is on, one dedicated account can sign in with a fixed code. The exception is
as narrow as it can be:

- Only the `login_phone` channel (`POST /auth/phone/start` and `/verify`,
  `POST /auth/login/otp/*`). Registration,
  recovery, step-up, number/email change and account deletion keep their
  ordinary SMS codes.
- Only the number `STORE_REVIEW_PHONE`, compared after normalization, and
  only while that number belongs to the account whose id is
  `STORE_REVIEW_DEMO_USER_ID`. If the number ever belonged to anyone else
  (a real customer), the fixed code would not work for it.
- The fixed code is not a bypass. It becomes the code *issued* by an
  ordinary sign-in request, so `OtpService` still applies the IP and number
  limits, the resend cooldown, the five attempts per code, the five-minute
  expiry and the single use. `AuthService` still refuses suspended,
  deleted and deletion-pending accounts afterwards.
- Wrong codes for the review number are counted for 24 hours; past
  `STORE_REVIEW_DEMO_MAX_FAILURES_PER_DAY` the fixed code stops working for
  the rest of the window and the number gets the ordinary SMS flow.

The code itself lives only in the environment (`STORE_REVIEW_DEMO_OTP`). It
is never logged, returned or sent anywhere, and the log events here carry
neither the number nor the code.
"""

import uuid

from app.core.config import Settings
from app.models.user import User
from sendlo_shared.logging import get_logger
from sendlo_shared.redis import RedisClient

logger = get_logger("auth-service.store_review")

STORE_REVIEW_PHONE = "+918169770297"

_FAILURE_WINDOW_SECONDS = 86400
_FAILURES_KEY = "store_review:failures"
_LOCKED_KEY = "store_review:locked"


class StoreReviewSignIn:
    def __init__(self, settings: Settings, redis_client: RedisClient) -> None:
        self._settings = settings
        self._redis = redis_client

    def _covers_number(self, normalized_phone: str) -> bool:
        return self._settings.store_review_demo_enabled and normalized_phone == STORE_REVIEW_PHONE

    def _is_review_account(self, user: User | None) -> bool:
        return (
            user is not None
            and user.phone == STORE_REVIEW_PHONE
            and str(user.id) == str(uuid.UUID(self._settings.store_review_demo_user_id))
        )

    async def code_for(self, *, normalized_phone: str, user: User | None) -> str | None:
        """The fixed code, when a sign-in request for this number should issue
        it instead of a random one; otherwise None (the ordinary flow)."""
        if not self._covers_number(normalized_phone):
            return None
        if not self._is_review_account(user):
            # Flag on, but the number is not (or no longer) the review
            # account's: never issue the fixed code to anyone else.
            logger.warning("store_review.account_mismatch")
            return None
        if await self._redis.client.exists(_LOCKED_KEY):
            logger.warning("store_review.code_refused_locked")
            return None
        logger.info("store_review.code_issued")
        return self._settings.store_review_demo_otp

    async def record_failure(self, *, normalized_phone: str, reason: str) -> None:
        """Counts a wrong code for the review number. Only an actual guess
        (an incorrect code) counts, not an expired or missing one."""
        if not self._covers_number(normalized_phone):
            return
        logger.warning("store_review.login_failed", extra={"reason": reason})
        if reason != "otp_invalid":
            return
        if await self._redis.is_rate_limited(
            _FAILURES_KEY,
            limit=self._settings.store_review_demo_max_failures_per_day - 1,
            window_seconds=_FAILURE_WINDOW_SECONDS,
        ):
            # The lock outlives the counter window by at most one window, so
            # the fixed code stays off for a full 24 hours after the limit.
            if await self._redis.client.set(_LOCKED_KEY, "1", nx=True, ex=_FAILURE_WINDOW_SECONDS):
                logger.error("store_review.locked")

    def record_success(self, *, normalized_phone: str) -> None:
        if self._covers_number(normalized_phone):
            logger.info("store_review.login_succeeded")
