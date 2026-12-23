"""WA-3: every state change of a reply reaches the owner's open inbox, and rejected credentials cause a check."""

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

import app.workers.whatsapp_outbound_worker as worker
from app.core.config import Settings
from app.db.session import database
from app.models.whatsapp_account import WhatsAppAccount
from app.models.whatsapp_outbound_send import WhatsAppOutboundSend
from app.repositories.conversation_repository import ConversationRepository
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services.whatsapp_client import WhatsAppClient
from sendlo_shared.redis import RedisClient
from tests.redis_test_utils import isolated_redis_url

pytestmark = pytest.mark.asyncio


class RecordingRedis:
    """Records what is published, and that the row was already committed in that state."""

    def __init__(self) -> None:
        self.client, self.events = self, []

    async def publish(self, channel: str, raw: str) -> None:
        event = json.loads(raw)
        async with database.session_scope() as session:
            row = await session.get(WhatsAppOutboundSend, uuid.UUID(event["data"]["outbound_send_id"]))
            assert row.status.value == event["data"]["status"], "published before the commit"
        self.events.append((channel, event))

    @property
    def states(self) -> list[str]:
        return [event["data"]["status"] for _, event in self.events]


@pytest_asyncio.fixture(autouse=True)
async def _clean():
    async with database.session_scope() as session:
        await session.execute(delete(WhatsAppOutboundSend))
    yield
    async with database.session_scope() as session:
        await session.execute(delete(WhatsAppOutboundSend))
    await database.dispose()


@pytest.fixture
def published(monkeypatch) -> RecordingRedis:
    recording = RecordingRedis()
    monkeypatch.setattr(worker, "redis_client", recording)
    return recording


@pytest.fixture
def answer(monkeypatch):
    def set_answer(result) -> None:
        def handle(request):
            if isinstance(result, Exception):
                raise result
            return result

        http = httpx.AsyncClient(base_url="https://graph.test", transport=httpx.MockTransport(handle))
        monkeypatch.setattr(worker, "whatsapp_client", WhatsAppClient(Settings(), http_client=http))

    return set_answer


async def _queue() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    async with database.session_scope() as session:
        account = await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
            user_id=uuid.uuid4(), waba_id="waba-events", phone_number_id=f"phone-{uuid.uuid4().hex}",
            access_token="t", display_phone_number=None, verified_name=None,
        )
        conversation = await ConversationRepository(session).get_or_create(
            user_id=account.user_id, whatsapp_account_id=account.id, contact_wa_id="15550001", contact_name=None
        )
        send = await WhatsAppOutboundSendRepository(session).create(
            conversation_id=conversation.id, user_id=account.user_id, idempotency_key=str(uuid.uuid4()),
            text_body="private words",
        )
        return account.user_id, account.id, send.id


def _refusal(status: int, code: int) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": "private words refused"}})


@pytest.mark.parametrize(
    ("result", "states"),
    [
        (httpx.Response(200, json={"messages": [{"id": "wamid.state-event"}]}), ["SENDING", "SENT"]),
        (_refusal(400, 131026), ["SENDING", "FAILED"]),
        (_refusal(429, 130429), ["SENDING", "FAILED"]),
        (httpx.ReadTimeout("x"), ["SENDING", "UNKNOWN"]),
    ],
)
async def test_each_state_is_announced_to_the_owner_after_its_commit_without_any_text(published, answer, result, states):
    answer(result)
    user_id, _, send_id = await _queue()
    assert await worker._process_one(send_id)
    assert published.states == states
    for channel, event in published.events:
        assert channel == f"whatsapp:events:user:{user_id}"
        assert event["event"] == "outbound_send.updated"
        assert set(event["data"]) == {"conversation_id", "outbound_send_id", "status", "next_retry_at", "updated_at"}
        assert "private words" not in json.dumps(event)
    stamps = [event["data"]["updated_at"] for _, event in published.events]
    assert stamps == sorted(stamps) and stamps[0] != stamps[1]


async def test_automatic_retry_and_stale_recovery_are_announced(published, answer):
    answer(_refusal(429, 130429))
    _, _, send_id = await _queue()
    await worker._process_one(send_id)
    async with database.session_scope() as session:
        (await session.get(WhatsAppOutboundSend, send_id)).next_retry_at = datetime.now(timezone.utc) - timedelta(1)
    assert await worker._requeue_one(send_id, max_attempts=5)
    assert await worker._claim(send_id) is not None
    assert await worker._recover_one(send_id, stale_before=datetime.now(timezone.utc) + timedelta(seconds=5))
    assert published.states == ["SENDING", "FAILED", "QUEUED", "UNKNOWN"]


async def test_a_redis_outage_never_changes_the_outcome(answer, monkeypatch):
    broken = RedisClient(isolated_redis_url())

    async def fail(*args):
        raise ConnectionError("down")

    monkeypatch.setattr(broken.client, "publish", fail)
    monkeypatch.setattr(worker, "redis_client", broken)
    answer(httpx.Response(200, json={"messages": [{"id": "wamid.outage"}]}))
    _, _, send_id = await _queue()
    assert await worker._process_one(send_id)
    async with database.session_scope() as session:
        assert (await session.get(WhatsAppOutboundSend, send_id)).status.value == "SENT"


@pytest.mark.parametrize(
    ("result", "checked_soon"),
    [
        (_refusal(401, 190), True),
        (_refusal(400, 190), True),
        (_refusal(400, 10), True),
        (_refusal(400, 131026), False),
        (_refusal(429, 130429), False),
        (httpx.ConnectError("x"), False),
    ],
)
async def test_only_a_credential_problem_brings_the_connection_check_forward(published, answer, result, checked_soon):
    answer(result)
    _, account_id, send_id = await _queue()
    later = datetime.now(timezone.utc) + timedelta(hours=6)
    async with database.session_scope() as session:
        account = await session.get(WhatsAppAccount, account_id)
        account.health_next_check_at, account.health_checked_at = later, later - timedelta(hours=7)
    await worker._process_one(send_id)
    async with database.session_scope() as session:
        due = await session.scalar(select(WhatsAppAccount.health_next_check_at).where(WhatsAppAccount.id == account_id))
    assert (due < later) is checked_soon


async def test_rejected_credentials_bring_the_check_forward_at_most_once_in_five_minutes(published, answer):
    answer(_refusal(401, 190))
    _, account_id, send_id = await _queue()
    now = datetime.now(timezone.utc)
    async with database.session_scope() as session:
        account = await session.get(WhatsAppAccount, account_id)
        account.health_next_check_at, account.health_checked_at = now + timedelta(hours=6), now - timedelta(minutes=1)
    await worker._process_one(send_id)
    async with database.session_scope() as session:
        assert (await session.get(WhatsAppAccount, account_id)).health_next_check_at == now + timedelta(hours=6)
