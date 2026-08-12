"""Workflow Engine Phase A, Milestone 2: the 5 new workflow event classes
must round-trip through `EVENT_REGISTRY` exactly like every other event —
see `test_payment_events_registry.py` for why this matters (a class missing
from the registry, or a class/`event_name` mismatch, silently breaks
consumption since `EventConsumer` looks up the concrete class purely by
`event_name`).
"""

from datetime import datetime, timezone

import pytest

from sendlo_shared.event_bus import (
    EVENT_REGISTRY,
    AutomationMatchedEvent,
    FollowGateCheckedEvent,
    InstagramMessageReceivedEvent,
    InstagramPostbackReceivedEvent,
    WorkflowCompletedEvent,
    WorkflowPublishedEvent,
    WorkflowStepCompletedEvent,
    WorkflowStepFailedEvent,
    WorkflowStepSnapshot,
    WorkflowStepStartedEvent,
)

_NOW = datetime.now(timezone.utc)

_EVENTS = [
    WorkflowPublishedEvent(
        automation_id="a1",
        workflow_id="w1",
        version=1,
        steps=[WorkflowStepSnapshot(step_order=0, step_type="SEND_DM", config={"message": "hi"})],
        content_hash="deadbeef",
    ),
    WorkflowStepStartedEvent(
        workflow_execution_id="e1",
        automation_id="a1",
        user_id="u1",
        workflow_id="w1",
        workflow_version=1,
        step_order=0,
        step_type="SEND_DM",
    ),
    WorkflowStepCompletedEvent(
        workflow_execution_id="e1",
        automation_id="a1",
        user_id="u1",
        workflow_id="w1",
        workflow_version=1,
        step_order=0,
        step_type="SEND_DM",
        duration_ms=42,
    ),
    WorkflowStepFailedEvent(
        workflow_execution_id="e1",
        automation_id="a1",
        user_id="u1",
        workflow_id="w1",
        workflow_version=1,
        step_order=0,
        step_type="SEND_DM",
        error_message="Meta API rate limit reached",
        attempts=1,
        will_retry=True,
    ),
    WorkflowCompletedEvent(
        workflow_execution_id="e1",
        automation_id="a1",
        user_id="u1",
        workflow_id="w1",
        workflow_version=1,
        status="COMPLETED",
        completed_at=_NOW,
    ),
    FollowGateCheckedEvent(
        workflow_execution_id="e1",
        automation_id="a1",
        user_id="u1",
        instagram_account_id="ig1",
        recipient_id="fan-1",
        step_order=2,
        attempt=1,
        status="FOLLOWING",
    ),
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


def test_all_five_workflow_events_present():
    expected_names = {
        "workflow.published",
        "workflow_step.started",
        "workflow_step.completed",
        "workflow_step.failed",
        "workflow.completed",
    }
    assert expected_names.issubset(EVENT_REGISTRY.keys())


def test_follow_gate_checked_event_is_registered():
    assert EVENT_REGISTRY["follow_gate.checked"] is FollowGateCheckedEvent


def test_automation_matched_event_workflow_fields_are_additive_and_default_none():
    event = AutomationMatchedEvent(
        automation_id="a1",
        user_id="u1",
        instagram_account_id="ig1",
        comment_id="c1",
        recipient_id="r1",
        matched_keyword="guide",
        message="hi",
        comment_created_at=_NOW,
    )

    assert event.workflow_id is None
    assert event.workflow_version is None


def test_automation_matched_event_accepts_workflow_reference():
    event = AutomationMatchedEvent(
        automation_id="a1",
        user_id="u1",
        instagram_account_id="ig1",
        comment_id="c1",
        recipient_id="r1",
        matched_keyword="guide",
        message="hi",
        comment_created_at=_NOW,
        workflow_id="w1",
        workflow_version=2,
    )

    assert event.workflow_id == "w1"
    assert event.workflow_version == 2


def test_instagram_message_received_event_is_registered():
    event = InstagramMessageReceivedEvent(
        instagram_account_id="ig1", sender_id="fan-1", message_id="mid-1", text="yes please"
    )

    assert EVENT_REGISTRY[event.event_name] is InstagramMessageReceivedEvent

    payload = event.model_dump(mode="json")
    rehydrated = EVENT_REGISTRY[payload["event_name"]].model_validate(payload)
    assert rehydrated == event


def test_instagram_postback_received_event_is_registered():
    event = InstagramPostbackReceivedEvent(
        instagram_account_id="ig1",
        sender_id="fan-1",
        payload="confirm_follow",
        title="I've Followed You",
        mid="mid-1",
    )

    assert EVENT_REGISTRY[event.event_name] is InstagramPostbackReceivedEvent

    rehydrated_payload = event.model_dump(mode="json")
    rehydrated = EVENT_REGISTRY[rehydrated_payload["event_name"]].model_validate(rehydrated_payload)
    assert rehydrated == event
