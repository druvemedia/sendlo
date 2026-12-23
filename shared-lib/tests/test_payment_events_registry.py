"""Milestone 11: the 10 new payment/subscription event classes must
round-trip through `EVENT_REGISTRY` exactly like every other event —
`EventConsumer` looks up the concrete class purely by `event_name` and
calls `.model_validate()` on the raw dict, so a class missing from the
registry (or a class/`event_name` mismatch) would silently break consumption.
"""

from datetime import datetime, timezone

import pytest

from sendlo_shared.event_bus import (
    EVENT_REGISTRY,
    EntitlementChangedEvent,
    PaymentFailedEvent,
    PaymentSucceededEvent,
    SubscriptionActivatedEvent,
    SubscriptionCancelledEvent,
    SubscriptionCreatedEvent,
    SubscriptionExpiredEvent,
    SubscriptionPastDueEvent,
    SubscriptionRenewedEvent,
    TrialEndedEvent,
    TrialStartedEvent,
)

_NOW = datetime.now(timezone.utc)

_EVENTS = [
    PaymentSucceededEvent(
        user_id="u1", payment_id="p1", provider_payment_id="pay_1", plan_id="plan1", amount=100
    ),
    PaymentFailedEvent(user_id="u1", plan_id="plan1", amount=100),
    SubscriptionCreatedEvent(
        user_id="u1", subscription_id="s1", plan_id="plan1", status="PENDING",
        plan_name="Pro", billing_interval="MONTHLY", amount=100, renewal_mode="AUTO",
    ),
    SubscriptionActivatedEvent(
        user_id="u1", subscription_id="s1", plan_id="plan1",
        previous_status="PENDING", plan_name="Pro", billing_interval="MONTHLY", amount=100, renewal_mode="AUTO",
    ),
    SubscriptionRenewedEvent(
        user_id="u1", subscription_id="s1", plan_id="plan1", payment_id="p2", amount=100,
        plan_name="Pro", billing_interval="MONTHLY", renewal_mode="AUTO",
    ),
    SubscriptionCancelledEvent(
        user_id="u1", subscription_id="s1", plan_id="plan1", cancelled_at=_NOW,
        previous_status="ACTIVE", plan_name="Pro", billing_interval="MONTHLY", amount=100, renewal_mode="AUTO",
    ),
    SubscriptionExpiredEvent(
        user_id="u1", subscription_id="s1", plan_id="plan1", expired_at=_NOW,
        previous_status="PAST_DUE", plan_name="Pro", billing_interval="MONTHLY", amount=100, renewal_mode="AUTO",
    ),
    SubscriptionPastDueEvent(
        user_id="u1", subscription_id="s1", plan_id="plan1", previous_status="ACTIVE", current_period_end=_NOW,
        grace_until=_NOW, plan_name="Pro", billing_interval="MONTHLY", amount=100, renewal_mode="MANUAL",
    ),
    SubscriptionPastDueEvent(
        user_id="u1", subscription_id="s1", plan_id="plan1", previous_status="ACTIVE",
        plan_name="Pro", billing_interval="MONTHLY", amount=100, renewal_mode="AUTO",
    ),
    TrialStartedEvent(user_id="u1", subscription_id="s1", plan_id="plan1", trial_end=_NOW),
    TrialEndedEvent(user_id="u1", subscription_id="s1", plan_id="plan1", converted=True),
    EntitlementChangedEvent(user_id="u1", subscription_id="s1", plan_id="plan1", subscription_active=True),
]


@pytest.mark.parametrize("event", _EVENTS, ids=lambda e: e.event_name)
def test_event_is_registered_under_its_own_event_name(event):
    assert EVENT_REGISTRY[event.event_name] is type(event)


@pytest.mark.parametrize("event", _EVENTS, ids=lambda e: e.event_name)
def test_event_round_trips_through_model_dump_and_registry_lookup(event):
    payload = event.model_dump(mode="json")
    event_cls = EVENT_REGISTRY[payload["event_name"]]

    rehydrated = event_cls.model_validate(payload)

    assert rehydrated == event


def test_all_ten_payment_events_present_and_no_plan_slug_field():
    expected_names = {
        "payment.succeeded",
        "payment.failed",
        "subscription.created",
        "subscription.activated",
        "subscription.renewed",
        "subscription.cancelled",
        "subscription.expired",
        "subscription.past_due",
        "trial.started",
        "trial.ended",
        "entitlement.changed",
    }
    assert expected_names.issubset(EVENT_REGISTRY.keys())

    for name in expected_names:
        event_cls = EVENT_REGISTRY[name]
        assert "plan_slug" not in event_cls.model_fields
