"""Unit tests for `map_event` — spot-checks representative event types
across every product_area, plus the two important edge cases: an event
with no resolvable workspace owner, and a genuinely unmapped event type.
"""

import uuid

import pytest

from app.services.event_mapper import SUBSCRIBED_EVENT_NAMES, map_event
from sendlo_shared.event_bus import (
    EVENT_REGISTRY,
    AutomationMatchedEvent,
    CommentReceivedEvent,
    DMSentEvent,
    FollowGateCheckedEvent,
    InstagramAccountProfileSnapshotEvent,
    LinkClickedEvent,
    SubscriptionActivatedEvent,
    UserLoggedInEvent,
    UserRegisteredEvent,
)
from sendlo_shared.utils import utcnow


def test_user_registered_maps_to_auth_with_workspace():
    user_id = str(uuid.uuid4())
    dims = map_event(UserRegisteredEvent(user_id=user_id, email="a@b.com"))
    assert dims.workspace_id == user_id
    assert dims.product_area == "auth"
    assert dims.source == "auth-service"


def test_user_registered_without_an_email_is_accepted():
    """An account created from a verified mobile number has no email yet
    (docs/auth/UNIFIED_AUTH.md). Goes through the registry, as the consumer does."""
    user_id = str(uuid.uuid4())
    payload = {"event_name": "user.registered", "user_id": user_id, "email": None, "phone": "+919845550001"}
    event = EVENT_REGISTRY["user.registered"].model_validate(payload)
    assert map_event(event).workspace_id == user_id


def test_user_logged_in_maps_session_entity():
    user_id, session_id = str(uuid.uuid4()), str(uuid.uuid4())
    dims = map_event(UserLoggedInEvent(user_id=user_id, session_id=session_id))
    assert dims.workspace_id == user_id
    assert dims.entity_type == "session"
    assert dims.entity_id == session_id


def test_dm_sent_maps_channel_and_workspace():
    user_id, account_id, automation_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    dims = map_event(
        DMSentEvent(
            automation_id=automation_id, user_id=user_id, instagram_account_id=account_id,
            recipient_id="r1", delivery_id="d1",
        )
    )
    assert dims.workspace_id == user_id
    assert dims.channel == "instagram"
    assert dims.channel_account_id == account_id
    assert dims.product_area == "messaging"


def test_automation_matched_maps_workspace():
    user_id, account_id, automation_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    dims = map_event(
        AutomationMatchedEvent(
            automation_id=automation_id, user_id=user_id, instagram_account_id=account_id,
            comment_id="c1", recipient_id="r1", matched_keyword="hi", message="hello",
            comment_created_at=utcnow(),
        )
    )
    assert dims.workspace_id == user_id
    assert dims.product_area == "automation"


def test_profile_snapshot_maps_instagram_account():
    user_id, account_id = str(uuid.uuid4()), str(uuid.uuid4())
    dims = map_event(
        InstagramAccountProfileSnapshotEvent(
            user_id=user_id, instagram_account_id=account_id, followers_count=100, media_count=5
        )
    )
    assert dims.workspace_id == user_id
    assert dims.channel_account_id == account_id
    assert dims.entity_type == "instagram_account"


def test_subscription_activated_maps_billing():
    user_id, sub_id = str(uuid.uuid4()), str(uuid.uuid4())
    dims = map_event(
        SubscriptionActivatedEvent(
            user_id=user_id, subscription_id=sub_id, plan_id=str(uuid.uuid4()),
            previous_status="PENDING", plan_name="Pro", billing_interval="MONTHLY",
            amount=99900, currency="INR", renewal_mode="AUTO",
        )
    )
    assert dims.workspace_id == user_id
    assert dims.product_area == "billing"
    assert dims.entity_type == "subscription"
    assert dims.entity_id == sub_id


def test_comment_received_has_no_workspace_owner():
    """webhook-service never resolves the Sendlo user who owns an Instagram
    account — only instagram-service does. This must stay None here rather
    than a synchronous cross-service lookup (see module docstring)."""
    dims = map_event(
        CommentReceivedEvent(
            instagram_account_id=str(uuid.uuid4()), media_id="m1", comment_id="c1",
            commenter_instagram_id="ci1", comment_text="hi",
        )
    )
    assert dims.workspace_id is None
    assert dims.channel == "instagram"


def test_follow_gate_checked_maps_workspace_and_channel():
    user_id, account_id, automation_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    dims = map_event(
        FollowGateCheckedEvent(
            workflow_execution_id=str(uuid.uuid4()), automation_id=automation_id, user_id=user_id,
            instagram_account_id=account_id, recipient_id="fan-1", step_order=2, attempt=1,
            status="FOLLOWING",
        )
    )
    assert dims.workspace_id == user_id
    assert dims.channel == "instagram"
    assert dims.channel_account_id == account_id
    assert dims.product_area == "automation"
    assert dims.entity_id == automation_id


@pytest.mark.parametrize(
    "fields",
    [{}, {"kept_session_id": str(uuid.uuid4()), "sessions_revoked": True}, {"sessions_revoked": False}],
    ids=["before-m-a-phase-2", "kept-session", "first-number"],
)
def test_security_event_maps_with_or_without_the_session_fields(fields):
    """M-A Phase 2 added two optional fields to `auth.security_event`; mapping is unchanged.
    Goes through the registry, as the consumer does."""
    user_id = str(uuid.uuid4())
    payload = {"event_name": "auth.security_event", "user_id": user_id, "action": "PHONE_CHANGED", **fields}
    dims = map_event(EVENT_REGISTRY["auth.security_event"].model_validate(payload))
    assert (dims.workspace_id, dims.entity_type, dims.entity_id) == (user_id, "user", user_id)


def test_session_revoked_is_not_subscribed():
    """`auth.session_revoked` is for notification-service only; analytics never receives it."""
    assert "auth.session_revoked" not in SUBSCRIBED_EVENT_NAMES


def test_unmapped_event_type_raises():
    with pytest.raises(ValueError, match="No dimension mapping"):
        map_event(LinkClickedEvent(automation_id="a1", recipient_instagram_id="r1", url="https://x.test"))


def test_every_subscribed_event_name_is_in_the_shared_registry():
    """Catches a typo'd routing key before it ever reaches production —
    a name in SUBSCRIBED_EVENT_NAMES that isn't a real event would silently
    bind a queue to a routing key nothing ever publishes."""
    for name in SUBSCRIBED_EVENT_NAMES:
        assert name in EVENT_REGISTRY, f"{name!r} is not a registered event_name"
