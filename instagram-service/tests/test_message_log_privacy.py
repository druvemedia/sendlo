"""What a customer or creator wrote never leaves through a failed workflow
step or a failed call to Meta: not in a log, a stored error or an event.

The database errors are real ones from PostgreSQL. Meta is mocked.
"""

import io
import json
import logging
import sys
from types import SimpleNamespace

import httpx
import pytest
import respx
from sqlalchemy import text

from app.services.executors.send_dm_executor import SendDMExecutor
from app.services.workflow_engine import WorkflowEngine
from sendlo_shared.enums import FollowCheckStatus, StepType
from sendlo_shared.event_bus import PublicReplySentEvent, WorkflowStepFailedEvent
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import configure_logging
from tests.fake_event_publisher import FakeEventPublisher
from tests.fake_graph_client import FakeInstagramGraphClient
from tests.test_graph_client import _make_client
from tests.test_public_reply_executor_usage_limit import _executor, _make_account, _make_execution_with_step
from tests.test_workflow_engine import (
    _FakeExecutor,
    _FakeFollowGatePrompter,
    _follow_gate_engine,
    _make_execution_with_steps,
    _make_follow_gate_execution,
)

pytestmark = pytest.mark.asyncio

MESSAGE = 'Order "42"\nfor (Meera), it\'s urgent'
PHONE = "+919876543210"
SECRETS = ("Order", "Meera", "urgent", "9876543210")


@pytest.fixture
def logs():
    """Everything this service writes, through its real logging set-up."""
    root = logging.getLogger()
    handlers, level, excepthook = list(root.handlers), root.level, sys.excepthook
    configure_logging("instagram-service", "INFO", protect_credentials=True)
    stream = io.StringIO()
    root.handlers[0].setStream(stream)
    yield stream
    root.handlers[:], sys.excepthook = handlers, excepthook
    root.setLevel(level)


def _lines(stream: io.StringIO, event: str) -> list[dict]:
    return [line for line in map(json.loads, stream.getvalue().splitlines()) if line["message"] == event]


def _assert_no_customer_data(output: str) -> None:
    assert [secret for secret in SECRETS if secret in output] == []


async def _database_error(db_session, statement: str) -> Exception:
    values = {"body": MESSAGE, "contact": PHONE}
    try:
        async with db_session.begin_nested():
            await db_session.execute(text("CREATE TEMP TABLE privacy_check (contact text UNIQUE, body text, n int CHECK (n > 0))"))
            await db_session.execute(text("INSERT INTO privacy_check VALUES (:contact, :body, 1)"), values)
            await db_session.execute(text(statement), {name: values[name] for name in values if f":{name}" in statement})
    except Exception as exc:
        return exc
    raise AssertionError("PostgreSQL accepted it")


DATABASE_ERRORS = {
    "duplicate": ("INSERT INTO privacy_check VALUES (:contact, :body, 1)", "sqlstate=23505"),
    "constraint": ("INSERT INTO privacy_check VALUES (NULL, :body, -1)", "sqlstate=23514"),
    "wrong type": ("SELECT CAST(CAST(:body AS text) AS uuid)", "sqlstate=22P02"),
}


def _assert_failed_safely(logs, step, published) -> str:
    """The same text is stored, published and logged. Returns it."""
    [event] = [event for event in published if isinstance(event, WorkflowStepFailedEvent)]
    [line] = _lines(logs, "workflow_step.failed")
    assert step.last_error == event.error_message == line["error"]
    _assert_no_customer_data(step.last_error)
    _assert_no_customer_data("".join(event.model_dump_json() for event in published))
    _assert_no_customer_data(logs.getvalue())
    return step.last_error


@pytest.mark.parametrize(("statement", "fact"), DATABASE_ERRORS.values(), ids=DATABASE_ERRORS)
@pytest.mark.parametrize("chained", [False, True])
async def test_a_step_that_fails_on_a_database_error(db_session, logs, statement, fact, chained):
    error = await _database_error(db_session, statement)
    if chained:
        error = _chain(ValueError(f"could not save {MESSAGE}"), error)
    execution, repo = await _make_execution_with_steps(db_session, step_configs=[{"message": "hi"}])
    publisher = FakeEventPublisher()
    engine = WorkflowEngine(
        execution_repo=repo, registry={StepType.SEND_DM: _FakeExecutor(fail_with=error)}, event_publisher=publisher
    )

    await engine.advance(execution)

    [step] = await repo.list_steps_for_execution(execution.id)
    stored = _assert_failed_safely(logs, step, publisher.published)
    assert stored.startswith("ValueError at ") if chained else fact in stored


def _chain(error: Exception, cause: Exception) -> Exception:
    error.__cause__ = cause
    return error


@pytest.mark.parametrize("error", [ValueError(f"cannot send {MESSAGE} to {PHONE}"), KeyError(MESSAGE)])
async def test_a_step_that_fails_with_the_message_in_the_exception(db_session, logs, error):
    execution, repo = await _make_execution_with_steps(db_session, step_configs=[{"message": "hi"}])
    publisher = FakeEventPublisher()
    engine = WorkflowEngine(
        execution_repo=repo, registry={StepType.SEND_DM: _FakeExecutor(fail_with=error)}, event_publisher=publisher
    )

    await engine.advance(execution)

    [step] = await repo.list_steps_for_execution(execution.id)
    assert _assert_failed_safely(logs, step, publisher.published).startswith(f"{type(error).__name__} at ")


async def test_a_wrong_step_configuration_is_still_explained(db_session, logs):
    execution, repo = await _make_execution_with_steps(db_session, step_configs=[{}])
    publisher = FakeEventPublisher()
    executor = SendDMExecutor(delivery_manager=SimpleNamespace())
    engine = WorkflowEngine(execution_repo=repo, registry={StepType.SEND_DM: executor}, event_publisher=publisher)

    await engine.advance(execution)

    [step] = await repo.list_steps_for_execution(execution.id)
    assert _assert_failed_safely(logs, step, publisher.published) == "SEND_DM step config is missing 'message_template'"


class _FailingPrompter(_FakeFollowGatePrompter):
    def __init__(self, *failing: str) -> None:
        super().__init__()
        for name in failing:
            setattr(self, name, self._fail)

    async def _fail(self, execution, step) -> None:
        raise ValueError(f"cannot send {MESSAGE} to {PHONE}")


async def test_a_follow_gate_that_cannot_send_its_first_message(db_session, logs):
    execution, repo = await _make_follow_gate_execution(db_session)
    publisher = FakeEventPublisher()
    engine = _follow_gate_engine(repo, publisher=publisher, prompter=_FailingPrompter("send_confirm"))

    await engine.advance(execution)

    [step] = await repo.list_steps_for_execution(execution.id)
    assert _assert_failed_safely(logs, step, publisher.published).startswith("ValueError at ")


async def test_a_follow_gate_that_cannot_send_its_last_message(db_session, logs):
    execution, repo = await _make_follow_gate_execution(db_session)
    publisher = FakeEventPublisher()
    engine = _follow_gate_engine(repo, publisher=publisher, prompter=_FailingPrompter("send_unavailable"))
    await engine.advance(execution)
    [step] = await repo.list_steps_for_execution(execution.id)

    await engine._give_up_on_follow_gate(execution, step, last_status=FollowCheckStatus.NOT_FOLLOWING)

    assert "did not succeed" in _assert_failed_safely(logs, step, publisher.published)
    [line] = _lines(logs, "follow_gate.unavailable_message_send_failed")
    assert line["error"].startswith("ValueError at ")


async def test_a_public_reply_that_fails_publishes_no_text(db_session):
    account = await _make_account(db_session)
    execution, step = await _make_execution_with_step(db_session, account=account)
    graph_client = FakeInstagramGraphClient()
    graph_client.raise_on_reply = ValueError(f"cannot send {MESSAGE} to {PHONE}")
    events = FakeEventPublisher()

    with pytest.raises(ValueError):
        await _executor(db_session, graph_client=graph_client, redis_client=None, event_publisher=events).execute(
            SimpleNamespace(execution=execution), step
        )

    [event] = events.published
    assert isinstance(event, PublicReplySentEvent) and event.error_message.startswith("ValueError at ")
    _assert_no_customer_data(event.model_dump_json())


BUTTONS = [{"type": "web_url", "title": "Meera's urgent guide", "url": "https://example.com/Order"}]
CALLS = {
    "private reply": lambda client: client.send_dm(
        instagram_user_id="1784", comment_id="comment-of-Meera", message=MESSAGE, buttons=BUTTONS, access_token="t0ken"
    ),
    "message": lambda client: client.send_message(
        instagram_user_id="1784", recipient_id="99887766554433", message=MESSAGE, buttons=None, access_token="t0ken"
    ),
    "public reply": lambda client: client.reply_to_comment(comment_id="1", message=MESSAGE, access_token="t0ken"),
}


@respx.mock
@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS)
@pytest.mark.parametrize("quotes_it", [False, True])
async def test_a_message_meta_refuses_is_logged_without_its_text(logs, call, quotes_it):
    refusal = f"Invalid parameter {MESSAGE}" if quotes_it else "Outside of the allowed window"
    respx.post(url__regex=".*").mock(return_value=httpx.Response(400, json={"error": {"code": 100, "message": refusal}}))
    client = _make_client()

    with pytest.raises(ExternalServiceException) as caught:
        await call(client)
    await client.close()

    _assert_no_customer_data(logs.getvalue())
    _assert_no_customer_data(str(caught.value))
    [line] = _lines(logs, "graph_api.error")
    error = line["graph_error"]
    assert error["status"] == 400 and error["error_code"] == 100
    assert "99887766554433" not in logs.getvalue() and "t0ken" not in logs.getvalue()
    assert f"<{len(MESSAGE)} chars>" in json.dumps(error["payload"])
    if not quotes_it:
        assert error["message"] == refusal and refusal in str(caught.value)


@respx.mock
async def test_a_recipient_meta_quotes_is_replaced_in_its_answer(logs):
    refusal = "No matching user 99887766554433 found"
    respx.post(url__regex=".*").mock(return_value=httpx.Response(400, json={"error": {"code": 100, "message": refusal}}))
    client = _make_client()
    with pytest.raises(ExternalServiceException) as caught:
        await CALLS["message"](client)
    await client.close()
    assert "99887766554433" not in logs.getvalue() + str(caught.value)
    assert _lines(logs, "graph_api.error")[0]["graph_error"]["message"] == "No matching user <redacted> found"


@respx.mock
async def test_a_connection_error_that_quotes_the_request(logs):
    respx.post(url__regex=".*").mock(side_effect=httpx.ConnectError(f"cannot send {MESSAGE}"))
    client = _make_client()
    with pytest.raises(ExternalServiceException) as caught:
        await CALLS["message"](client)
    await client.close()
    _assert_no_customer_data(logs.getvalue() + str(caught.value))
    assert _lines(logs, "graph_api.transport_error")[0]["error_type"] == "ConnectError"
