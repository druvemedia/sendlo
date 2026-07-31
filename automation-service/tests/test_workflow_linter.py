"""Unit tests for `lint_steps` — pure function, no DB/HTTP. Warnings only,
never errors (a linted workflow can still publish)."""

from app.services.workflow_linter import lint_steps


def _step(step_order: int, step_type: str, config: dict | None = None, is_active: bool = True) -> dict:
    return {"step_order": step_order, "step_type": step_type, "config": config or {}, "is_active": is_active}


def test_no_warnings_for_a_reasonable_workflow():
    steps = [
        _step(0, "PUBLIC_REPLY", {"message_template": "thanks!"}),
        _step(1, "WAIT_FOR_MESSAGE", {"timeout_hours": 24}),
        _step(2, "SEND_DM", {"message_template": "here you go"}),
    ]
    assert lint_steps(steps) == []


def test_empty_steps_produce_no_warnings():
    assert lint_steps([]) == []


def test_wait_for_message_as_last_step_warns():
    steps = [
        _step(0, "SEND_DM", {"message_template": "hi"}),
        _step(1, "WAIT_FOR_MESSAGE", {}),
    ]
    warnings = lint_steps(steps)
    assert any("ends on WAIT_FOR_MESSAGE" in w["message"] for w in warnings)
    assert any(w["step"] == 1 for w in warnings)


def test_consecutive_send_dm_warns():
    steps = [
        _step(0, "SEND_DM", {"message_template": "one"}),
        _step(1, "SEND_DM", {"message_template": "two"}),
    ]
    warnings = lint_steps(steps)
    assert any("consecutive SEND_DM" in w["message"] for w in warnings)
    assert any(w["step"] == 1 for w in warnings)


def test_public_reply_after_send_dm_warns():
    steps = [
        _step(0, "SEND_DM", {"message_template": "hi"}),
        _step(1, "PUBLIC_REPLY", {"message_template": "thanks"}),
    ]
    warnings = lint_steps(steps)
    assert any("PUBLIC_REPLY runs after a SEND_DM" in w["message"] for w in warnings)
    assert any(w["step"] == 1 for w in warnings)


def test_hide_comment_after_wait_warns():
    steps = [
        _step(0, "SEND_DM", {"message_template": "hi"}),
        _step(1, "WAIT_FOR_MESSAGE", {}),
        _step(2, "HIDE_COMMENT", {}),
    ]
    warnings = lint_steps(steps)
    assert any("HIDE_COMMENT runs after WAIT_FOR_MESSAGE" in w["message"] for w in warnings)
    assert any(w["step"] == 2 for w in warnings)


def test_long_wait_timeout_warns():
    steps = [
        _step(0, "SEND_DM", {"message_template": "hi"}),
        _step(1, "WAIT_FOR_MESSAGE", {"timeout_hours": 100}),
        _step(2, "SEND_DM", {"message_template": "done"}),
    ]
    warnings = lint_steps(steps)
    assert any("timeout is 100h" in w["message"] for w in warnings)


def test_short_wait_timeout_does_not_warn():
    steps = [
        _step(0, "SEND_DM", {"message_template": "hi"}),
        _step(1, "WAIT_FOR_MESSAGE", {"timeout_hours": 24}),
        _step(2, "SEND_DM", {"message_template": "done"}),
    ]
    assert lint_steps(steps) == []


def test_inactive_steps_are_ignored():
    """A disabled step is functionally absent (see WorkflowStep.is_active's
    own semantics) — it shouldn't trigger a lint warning about its position."""
    steps = [
        _step(0, "SEND_DM", {"message_template": "hi"}),
        _step(1, "WAIT_FOR_MESSAGE", {}, is_active=False),
    ]
    assert lint_steps(steps) == []
