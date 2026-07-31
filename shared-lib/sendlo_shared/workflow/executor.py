"""The `StepExecutor` contract every workflow step implementation follows —
same dispatch-table/handler-registry shape already proven by
payment-service's `payment_outbox_worker._HANDLERS`, just applied one level
down (per step_type instead of per event_type).

Deliberately generic over the context/step types (`TContext`/`TStep`) rather
than importing anything Instagram-specific — instagram-service defines its
own concrete `WorkflowContext`/`WorkflowExecutionStep` and parametrizes
`StepExecutor[WorkflowContext, WorkflowExecutionStep]`, so this module has
no dependency on that service at all.

Kept intentionally lean: `execute()` performs exactly one step and either
returns (success) or raises (failure). Retry policy, logging, and event
emission (`WorkflowStepStartedEvent`/`Completed`/`Failed`) are the engine's
job, applied uniformly around every executor — not each executor's own
concern. This mirrors `DeliveryManager`'s split: `graph_client.send_dm()`
just sends; `DeliveryManager` decides what happens next.
"""

from typing import Protocol, TypeVar, runtime_checkable

TContext = TypeVar("TContext")
TStep = TypeVar("TStep")


@runtime_checkable
class StepExecutor(Protocol[TContext, TStep]):
    async def execute(self, context: TContext, step: TStep) -> None:
        """Perform one step. Raise on failure — the engine decides whether
        to retry (per the step's own backoff state) or give up; an executor
        never schedules its own retries.
        """
        ...
