"""`StepExecutor` is a structural (runtime-checkable) Protocol — any object
with an async `execute(context, step)` method satisfies it, with no
inheritance required. Generic over context/step types so this stays free
of any service-specific dependency (see the module docstring).
"""

import pytest

from sendlo_shared.workflow import StepExecutor


class _FakeSendDmExecutor:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def execute(self, context, step) -> None:
        self.calls.append((context, step))


class _NotAnExecutor:
    def do_something_else(self) -> None:
        pass


def test_object_with_matching_execute_method_satisfies_protocol():
    assert isinstance(_FakeSendDmExecutor(), StepExecutor)


def test_object_without_execute_method_does_not_satisfy_protocol():
    assert not isinstance(_NotAnExecutor(), StepExecutor)


@pytest.mark.asyncio
async def test_execute_runs_and_receives_context_and_step():
    executor = _FakeSendDmExecutor()

    await executor.execute("some-context", "some-step")

    assert executor.calls == [("some-context", "some-step")]
