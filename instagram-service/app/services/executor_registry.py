"""Builds the `StepType -> StepExecutor` dispatch table `WorkflowEngine`
uses — same dispatch-table shape as payment-service's
`payment_outbox_worker._HANDLERS`, one level down (per step_type instead of
per event_type). `SEND_DM`, `PUBLIC_REPLY`, and `HIDE_COMMENT` exist today;
a new step type performing a Meta action is a new entry here, nothing about
`WorkflowEngine` itself changes. `test_executor_registry.py` asserts every
`StepType` member is accounted for — either a registered executor here, or
listed in `ENGINE_HANDLED_STEP_TYPES` below — so a future step type added to
the enum without either fails that test, not silently at runtime.
"""

from app.services.delivery_manager import DeliveryManager
from app.services.executors.hide_comment_executor import HideCommentExecutor
from app.services.executors.public_reply_executor import PublicReplyExecutor
from app.services.executors.send_dm_executor import SendDMExecutor
from app.services.graph_client import InstagramGraphClient
from app.services.meta_call_guard import MetaCallGuard
from sendlo_shared.enums import StepType
from sendlo_shared.event_bus import EventPublisher
from sendlo_shared.redis import RedisClient
from sendlo_shared.workflow import StepExecutor

# Step types handled directly by `WorkflowEngine.advance()` before it ever
# looks up the registry — they perform no Meta action of their own (nothing
# to dispatch to a `StepExecutor`), only control execution flow/timing.
# `WAIT_FOR_MESSAGE` pauses on an external event; `FOLLOW_GATE` does too
# (it performs a real Meta call, but shares the same "pause an execution
# until an external event or timeout" shape — see
# `sendlo_shared.enums.StepType.FOLLOW_GATE`'s docstring and
# `WorkflowEngine._start_follow_gate`/`resume_follow_gate`, which are NOT
# wired through this registry).
ENGINE_HANDLED_STEP_TYPES: frozenset[StepType] = frozenset({StepType.WAIT_FOR_MESSAGE, StepType.FOLLOW_GATE})


def build_executor_registry(
    *,
    delivery_manager: DeliveryManager,
    graph_client: InstagramGraphClient,
    guard: MetaCallGuard,
    redis_client: RedisClient | None = None,
    event_publisher: EventPublisher | None = None,
) -> dict[StepType, StepExecutor]:
    return {
        StepType.SEND_DM: SendDMExecutor(delivery_manager=delivery_manager, redis_client=redis_client),
        StepType.PUBLIC_REPLY: PublicReplyExecutor(
            graph_client=graph_client, guard=guard, redis_client=redis_client, event_publisher=event_publisher
        ),
        StepType.HIDE_COMMENT: HideCommentExecutor(graph_client=graph_client, guard=guard),
    }
