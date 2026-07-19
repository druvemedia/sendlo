"""Unit tests for `EligibilityChecker` — pure time-window arithmetic, no infra needed."""

from datetime import datetime, timedelta, timezone

from app.services.eligibility_checker import EligibilityChecker


def test_comment_within_window_is_eligible():
    checker = EligibilityChecker(messaging_window_hours=24)
    comment_created_at = datetime.now(timezone.utc) - timedelta(hours=1)

    assert checker.is_eligible(comment_created_at=comment_created_at) is True


def test_comment_outside_window_is_not_eligible():
    checker = EligibilityChecker(messaging_window_hours=24)
    comment_created_at = datetime.now(timezone.utc) - timedelta(hours=25)

    assert checker.is_eligible(comment_created_at=comment_created_at) is False


def test_comment_exactly_at_window_boundary_is_eligible():
    checker = EligibilityChecker(messaging_window_hours=24)
    comment_created_at = datetime.now(timezone.utc) - timedelta(hours=24, seconds=-5)

    assert checker.is_eligible(comment_created_at=comment_created_at) is True
