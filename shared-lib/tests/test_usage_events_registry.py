"""Usage & Limits Tracking, Phase 1: `PublicReplySentEvent` and
`EntitlementChangedEvent`'s new `limits`/`period_start`/`period_end` fields
must round-trip through `EVENT_REGISTRY` exactly like every other event —
same reasoning as `test_payment_events_registry.py`.
"""

from datetime import datetime, timezone

import pytest

from sendlo_shared.event_bus import EVENT_REGISTRY, EntitlementChangedEvent, PublicReplySentEvent

_NOW = datetime.now(timezone.utc)

_EVENTS = [
    PublicReplySentEvent(
        automation_id="a1", user_id="u1", instagram_account_id="i1", comment_id="c1", reply_comment_id="r1"
    ),
    PublicReplySentEvent(
        automation_id="a1", user_id="u1", instagram_account_id="i1", comment_id="c1", success=False, error_message="boom"
    ),
    EntitlementChangedEvent(
        user_id="u1",
        subscription_id="s1",
        plan_id="plan1",
        subscription_active=True,
        limits={"monthly_dm": 10000, "accounts": 3},
        period_start=_NOW,
        period_end=_NOW,
    ),
]


@pytest.mark.parametrize("event", _EVENTS, ids=lambda e: f"{e.event_name}-{e.success if hasattr(e, 'success') else ''}")
def test_event_is_registered_under_its_own_event_name(event):
    assert EVENT_REGISTRY[event.event_name] is type(event)


@pytest.mark.parametrize("event", _EVENTS, ids=lambda e: f"{e.event_name}-{e.success if hasattr(e, 'success') else ''}")
def test_event_round_trips_through_model_dump_and_registry_lookup(event):
    payload = event.model_dump(mode="json")
    event_cls = EVENT_REGISTRY[payload["event_name"]]

    rehydrated = event_cls.model_validate(payload)

    assert rehydrated == event


def test_entitlement_changed_event_defaults_to_empty_limits_and_no_period():
    """A Free user's synthesized entitlement (no real Subscription row) must
    never accidentally produce this event, but any existing caller building
    one without limits (pre-Phase-1 code paths) shouldn't break either."""
    event = EntitlementChangedEvent(user_id="u1", subscription_active=False)

    assert event.limits == {}
    assert event.period_start is None
    assert event.period_end is None


def test_public_reply_sent_event_defaults_to_success():
    event = PublicReplySentEvent(automation_id="a1", user_id="u1", instagram_account_id="i1", comment_id="c1")

    assert event.success is True
    assert event.error_message is None
    assert event.reply_comment_id is None
