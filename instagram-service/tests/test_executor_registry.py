"""`build_executor_registry` wires up the StepType -> StepExecutor dispatch
table `WorkflowEngine` uses. Pure construction test — no DB/Meta calls.
"""

from app.services.delivery_manager import DeliveryManager
from app.services.executor_registry import ENGINE_HANDLED_STEP_TYPES, build_executor_registry
from app.services.executors.hide_comment_executor import HideCommentExecutor
from app.services.executors.public_reply_executor import PublicReplyExecutor
from app.services.executors.send_dm_executor import SendDMExecutor
from app.services.meta_call_guard import MetaCallGuard
from sendlo_shared.enums import StepType


def _make_registry() -> dict:
    return build_executor_registry(
        delivery_manager=object.__new__(DeliveryManager),
        graph_client=object.__new__(object),
        guard=object.__new__(MetaCallGuard),
    )


def test_registry_has_an_executor_for_every_implemented_step_type():
    registry = _make_registry()

    assert set(registry.keys()) == {StepType.SEND_DM, StepType.PUBLIC_REPLY, StepType.HIDE_COMMENT}
    assert isinstance(registry[StepType.SEND_DM], SendDMExecutor)
    assert isinstance(registry[StepType.PUBLIC_REPLY], PublicReplyExecutor)
    assert isinstance(registry[StepType.HIDE_COMMENT], HideCommentExecutor)


def test_every_step_type_is_registered_or_engine_handled():
    """The exhaustiveness guard: a future `StepType` member added to the
    shared enum without either a registered executor or an
    `ENGINE_HANDLED_STEP_TYPES` entry fails this test, rather than only
    surfacing at runtime the first time `WorkflowEngine` looks up a step it
    has no executor for (which today fails the step, not loudly at startup
    or in CI).
    """
    registry = _make_registry()

    for step_type in StepType:
        assert step_type in registry or step_type in ENGINE_HANDLED_STEP_TYPES, (
            f"{step_type} has no registered executor and is not in ENGINE_HANDLED_STEP_TYPES"
        )


def test_wait_for_message_is_engine_handled_not_executor_dispatched():
    """Pins the design decision explicitly: WAIT_FOR_MESSAGE performs no
    Meta action, so it must never gain a StepExecutor entry — it's handled
    directly by `WorkflowEngine.advance()` before the registry is consulted.
    """
    registry = _make_registry()

    assert StepType.WAIT_FOR_MESSAGE not in registry
    assert StepType.WAIT_FOR_MESSAGE in ENGINE_HANDLED_STEP_TYPES
