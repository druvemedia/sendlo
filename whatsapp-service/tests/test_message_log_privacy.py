"""Message ids, phone numbers and texts stay out of this service's logs and
stored errors, while the full message id stays where it is needed.
No Meta call is made."""

import io
import json
import logging
import sys
import uuid

import httpx
import pytest
import respx

from app.core.redis import redis_client as worker_redis_client
from app.services import conversation_service, realtime_publisher
from app.services.whatsapp_client import WhatsAppCredentialsInvalidError
from app.workers.whatsapp_outbound_worker import _classify_send_failure, run_once
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import configure_logging
from sendlo_shared.logging.privacy import message_ref
from sendlo_shared.redis import RedisClient
from tests.fake_whatsapp_client import FakeWhatsAppClient
from tests.redis_test_utils import isolated_redis_url
from tests.test_conversation_service import _event, _make_account, _make_conversation_for, _make_service, _status_event
from tests.test_whatsapp_client import _PHONE_NUMBER_ID, _SEND_URL, _make_client
from tests.test_whatsapp_outbound_worker import (  # noqa: F401 - two are fixtures
    _create_queued,
    _get,
    _isolate_outbound_sends_table_and_dispose_engine,
    _seed,
    _send_url,
    _use_real_client_with_known_base_url,
)

pytestmark = pytest.mark.asyncio

MESSAGE = 'Order "42"\nfor (Meera), it\'s urgent'
WA_ID = "447911123456"
SECRETS = ("Order", "Meera", "urgent", WA_ID, "wamid.", "t0ken")


@pytest.fixture
def logs():
    """Everything this service writes, through its real logging set-up."""
    root = logging.getLogger()
    handlers, level, excepthook = list(root.handlers), root.level, sys.excepthook
    configure_logging("whatsapp-service", "INFO", protect_credentials=True)
    stream = io.StringIO()
    root.handlers[0].setStream(stream)
    yield stream
    root.handlers[:], sys.excepthook = handlers, excepthook
    root.setLevel(level)


def _lines(stream: io.StringIO, event: str) -> list[dict]:
    return [line for line in map(json.loads, stream.getvalue().splitlines()) if line["message"] == event]


def _assert_no_customer_data(output: str) -> None:
    assert [secret for secret in SECRETS if secret in output] == []


def _wamid() -> str:
    return f"wamid.{uuid.uuid4().hex}"


async def test_every_step_of_a_message_can_be_followed_by_its_reference(db_session, monkeypatch, logs):
    published = []

    async def publish(redis_client, *, user_id, event_type, data):
        published.append(data)

    monkeypatch.setattr(conversation_service, "publish_event", publish)
    redis_client = RedisClient(isolated_redis_url())
    await redis_client.client.flushdb()
    account = await _make_account(db_session)
    service = _make_service(db_session, whatsapp_client=FakeWhatsAppClient(), redis_client=redis_client)

    received = _event(whatsapp_account_id=str(account.id), wa_message_id=_wamid(), contact_wa_id=WA_ID)
    message = await service.record_inbound_message(received)
    await service.record_inbound_message(received)
    lost = _event(whatsapp_account_id=str(uuid.uuid4()), wa_message_id=_wamid())
    await service.record_inbound_message(lost)
    conversation = await _make_conversation_for(db_session, account)
    reply = await service.send_reply(
        user_id=account.user_id, conversation_id=conversation.id, text=MESSAGE, idempotency_key=uuid.uuid4().hex
    )
    unknown = _wamid()
    for wamid, status in ((reply.wa_message_id, "delivered"), (unknown, "delivered"), (reply.wa_message_id, "new?")):
        await service.apply_status_update(
            _status_event(whatsapp_account_id=str(account.id), wa_message_id=wamid, status=status)
        )
    await redis_client.close()

    _assert_no_customer_data(logs.getvalue())
    assert {line["message"]: line["wa_message_ref"] for line in map(json.loads, logs.getvalue().splitlines()) if "wa_message_ref" in line} == {
        "whatsapp_conversation.message_persisted": message_ref(received.wa_message_id),
        "whatsapp_conversation.duplicate_message_skipped": message_ref(received.wa_message_id),
        "whatsapp_conversation.account_not_found": message_ref(lost.wa_message_id),
        "whatsapp_conversation.reply_sent": message_ref(reply.wa_message_id),
        "whatsapp_conversation.status_applied": message_ref(reply.wa_message_id),
        "whatsapp_conversation.status_update_skipped": message_ref(unknown),
        "whatsapp_conversation.unrecognized_status": message_ref(reply.wa_message_id),
    }
    # The database and live updates keep the id itself.
    assert message.wa_message_id == received.wa_message_id
    assert {data["wa_message_id"] for data in published if "wa_message_id" in data} == {
        received.wa_message_id, reply.wa_message_id,
    }


async def test_the_id_itself_is_not_passed_to_the_logger(db_session, caplog):
    """`redact` recognises a WhatsApp id. The reference must not depend on it."""
    account = await _make_account(db_session)
    event = _event(whatsapp_account_id=str(account.id), wa_message_id=_wamid())
    with caplog.at_level(logging.INFO):
        await _make_service(db_session).record_inbound_message(event)
    assert caplog.records
    assert not any(event.wa_message_id in str(record.__dict__) for record in caplog.records)


@respx.mock
async def test_the_worker_logs_the_same_reference_as_every_other_service(logs):
    user_id, conversation_id, phone_number_id = await _seed()
    wamid = _wamid()
    respx.post(_send_url(phone_number_id)).mock(return_value=httpx.Response(200, json={"messages": [{"id": wamid}]}))
    send_id = await _create_queued(user_id, conversation_id)

    await run_once()
    await worker_redis_client.close()  # its connection belongs to this test's event loop

    [line] = _lines(logs, "whatsapp_outbound_worker.sent")
    assert line["wa_message_ref"] == message_ref(wamid) and wamid not in logs.getvalue()
    assert (await _get(send_id)).wa_message_id == wamid


@respx.mock
@pytest.mark.parametrize("status", [400, 401, 500])
@pytest.mark.parametrize("answer", [
    "Bad token t0ken", f"No such recipient {WA_ID}", f"Text is not allowed: {MESSAGE}", "x" * 190 + f" t0ken {WA_ID} {MESSAGE}",
])
async def test_an_answer_that_repeats_the_request(logs, status, answer):
    respx.post(_SEND_URL).mock(return_value=httpx.Response(status, json={"error": {"code": 100, "message": answer}}))
    client = _make_client()
    with pytest.raises(ExternalServiceException) as caught:
        await client.send_text_message(access_token="t0ken", phone_number_id=_PHONE_NUMBER_ID, to=WA_ID, body=MESSAGE)
    await client.close()

    failure = _classify_send_failure(caught.value)  # what the worker logs and stores as `last_error`
    _assert_no_customer_data(logs.getvalue() + str(caught.value) + failure.message)
    assert "100" in failure.message and isinstance(caught.value, WhatsAppCredentialsInvalidError) == (status == 401)
    [line] = _lines(logs, "whatsapp_api.error")
    assert line["whatsapp_error"]["error_code"] == 100


@respx.mock
@pytest.mark.parametrize("body", ["[]", '{"error": "x"}', "not json", '{"error": null}'])
async def test_an_unusual_answer_is_still_an_error(logs, body):
    respx.post(_SEND_URL).mock(return_value=httpx.Response(400, text=body))
    client = _make_client()
    with pytest.raises(ExternalServiceException):
        await client.send_text_message(access_token="t0ken", phone_number_id=_PHONE_NUMBER_ID, to=WA_ID, body=MESSAGE)
    await client.close()
    assert len(_lines(logs, "whatsapp_api.error")) == 1


async def test_an_unknown_error_is_stored_without_its_text():
    failure = _classify_send_failure(ValueError(f"cannot send {MESSAGE} to {WA_ID}"))
    assert failure.category is None and failure.message == "unclassified error (treated as ambiguous): ValueError"


async def test_a_live_update_that_fails_is_logged_without_its_content(logs):
    class Broken:
        async def publish(self, channel, data):
            raise ValueError(f"cannot send {data}")

    redis_client = RedisClient(isolated_redis_url())
    real, redis_client.client = redis_client.client, Broken()
    await realtime_publisher.publish_event(
        redis_client, user_id=uuid.uuid4(), event_type="message.created", data={"text_body": MESSAGE, "from": WA_ID}
    )
    await real.aclose()
    _assert_no_customer_data(logs.getvalue())
    [line] = _lines(logs, "whatsapp_realtime.publish_failed")
    assert line["error"].startswith("ValueError at ")
