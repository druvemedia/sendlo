"""Whose conversation is it (WA5-1a): customers are told apart by Meta's user id, with or without a phone number.

All ids and numbers are made up; Meta is never called.
"""

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app.db.session import database
from app.models.conversation import Conversation
from app.models.conversation_message import ConversationMessage
from app.repositories.conversation_message_repository import ConversationMessageRepository
from app.repositories.conversation_repository import ConversationRepository, MissingContactIdentityError
from app.repositories.whatsapp_account_repository import WhatsAppAccountRepository
from app.repositories.whatsapp_outbound_send_repository import WhatsAppOutboundSendRepository
from app.services.conversation_service import ConversationService
from app.workers import whatsapp_inbound_consumer, whatsapp_outbound_worker
from sendlo_shared.event_bus import WhatsAppMessageReceivedEvent
from sendlo_shared.exceptions import ConflictException

pytestmark = pytest.mark.asyncio

PHONE = "15550001111"
USER_A, USER_B, USER_C = "US.1349120865530274", "US.9900000000000001", "US.9900000000000002"


async def _account(session):
    return await WhatsAppAccountRepository(session).upsert_by_phone_number_id(
        user_id=uuid.uuid4(), waba_id="waba", phone_number_id=f"phone-{uuid.uuid4().hex}", access_token="fake-token",
        display_phone_number=None, verified_name=None,
    )


@pytest_asyncio.fixture
async def account(db_session):
    return await _account(db_session)


@pytest_asyncio.fixture
async def find(db_session, account):
    async def get(wa_id=None, user_id=None, *, on=account, **fields):
        return await ConversationRepository(db_session).get_or_create(
            user_id=on.user_id, whatsapp_account_id=on.id, contact_wa_id=wa_id, contact_user_id=user_id,
            **{"contact_name": None, **fields},
        )

    return get


def _event(account_id, **fields) -> WhatsAppMessageReceivedEvent:
    return WhatsAppMessageReceivedEvent(**{
        "whatsapp_account_id": str(account_id), "wa_message_id": f"wamid-{uuid.uuid4().hex}", "message_type": "text",
        "text_body": "hello", "message_timestamp": datetime(2026, 1, 1, tzinfo=timezone.utc), **fields,
    })


async def test_one_customer_keeps_one_conversation_with_and_without_the_number(find):
    first = await find(PHONE, USER_A)
    assert (await find(None, USER_A)).id == first.id
    assert (await find(PHONE, USER_A)).id == first.id
    assert first.contact_wa_id == PHONE  # not cleared by the message without it


async def test_a_number_that_appears_later_is_added_to_the_same_conversation(find):
    first = await find(None, USER_A)
    assert first.contact_wa_id is None
    again = await find(PHONE, USER_A)
    assert (again.id, again.contact_wa_id) == (first.id, PHONE)


async def test_customers_without_a_number_never_share_a_conversation(find):
    assert (await find(None, USER_A)).id != (await find(None, USER_B)).id


async def test_the_same_user_id_on_another_account_is_another_conversation(find, db_session):
    other = await _account(db_session)
    assert (await find(None, USER_A)).id != (await find(None, USER_A, on=other)).id
    # Nor does the other account's number lead here.
    assert (await find(PHONE)).id != (await find(PHONE, USER_B, on=other)).id


async def test_an_existing_conversation_gets_its_first_user_id_and_keeps_its_messages(find, db_session):
    old = await find(PHONE, contact_name="Jane")
    message = await _store_message(db_session, old.id)

    linked = await find(PHONE, USER_A, contact_username="jane.d")

    assert (linked.id, linked.contact_user_id, linked.contact_wa_id) == (old.id, USER_A, PHONE)
    assert (linked.contact_name, linked.contact_username) == ("Jane", "jane.d")
    assert await db_session.scalar(
        select(ConversationMessage.conversation_id).where(ConversationMessage.id == message.id)
    ) == old.id
    assert (await find(None, USER_A)).id == old.id


async def _store_message(session, conversation_id):
    from app.models.enums import MessageDirection

    return await ConversationMessageRepository(session).create_if_not_duplicate(
        conversation_id=conversation_id, direction=MessageDirection.INBOUND, wa_message_id=f"wamid-{uuid.uuid4().hex}",
        message_type="text", text_body="old", payload={}, occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


async def test_a_number_of_another_user_id_starts_a_new_conversation(find):
    first = await find(PHONE, USER_A)
    second = await find(PHONE, USER_B)
    assert first.id != second.id
    assert (first.contact_user_id, second.contact_user_id) == (USER_A, USER_B)
    assert (first.contact_wa_id, second.contact_wa_id) == (PHONE, PHONE)


async def test_a_known_user_id_never_merges_with_a_conversation_of_its_number(find):
    phone_only, by_user = await find(PHONE), await find(None, USER_A)
    assert (await find(PHONE, USER_A)).id == by_user.id
    assert phone_only.contact_user_id is None


async def test_names_and_usernames_are_never_used_to_match(find):
    same = {"contact_name": "Jane", "contact_username": "jane.d"}
    assert (await find(None, USER_A, **same)).id != (await find(None, USER_B, **same)).id


async def test_phone_only_events_work_as_before(find):
    first = await find(PHONE)
    assert (await find(PHONE)).id == first.id
    assert (await find("15550002222")).id != first.id


async def test_a_phone_only_event_finds_the_conversation_that_got_a_user_id(find):
    linked = await find(PHONE, USER_A)
    assert (await find(PHONE)).id == linked.id


async def test_a_phone_only_event_is_not_guessed_between_two_owners_of_the_number(find):
    owners = {(await find(PHONE, USER_A)).id, (await find(PHONE, USER_B)).id}
    neither = await find(PHONE)
    assert neither.id not in owners and neither.contact_user_id is None


async def test_a_third_owner_never_gets_the_messages_nobody_could_attribute(find, db_session):
    first, second = await find(PHONE, USER_A), await find(PHONE, USER_B)
    unattributed = await find(PHONE)
    messages = {(await _store_message(db_session, c.id)).id: c.id for c in (first, second, unattributed)}

    third = await find(PHONE, USER_C)

    assert len({first.id, second.id, unattributed.id, third.id}) == 4
    for conversation in (first, second, unattributed, third):
        await db_session.refresh(conversation)
    assert [c.contact_user_id for c in (first, second, unattributed, third)] == [USER_A, USER_B, None, USER_C]
    assert {c.contact_wa_id for c in (first, second, unattributed, third)} == {PHONE}
    stored = await db_session.execute(
        select(ConversationMessage.id, ConversationMessage.conversation_id).where(ConversationMessage.id.in_(messages))
    )
    assert dict(stored.tuples().all()) == messages
    assert (await find(PHONE, USER_C)).id == third.id  # and stays there
    assert (await find(PHONE)).id == unattributed.id


async def test_one_known_owner_is_enough_to_leave_the_unattributed_conversation_alone(find):
    unattributed, owner = await find(PHONE), await find(None, USER_A)
    await find(PHONE, USER_A)  # the owner's number becomes known
    other = await find(PHONE, USER_B)
    assert other.id not in (unattributed.id, owner.id)
    assert unattributed.contact_user_id is None


async def test_an_owner_of_the_number_on_another_account_does_not_prevent_linking(find, db_session):
    elsewhere = await _account(db_session)
    await find(PHONE, USER_A, on=elsewhere)
    old = await find(PHONE)
    assert (await find(PHONE, USER_B)).id == old.id


@pytest.mark.parametrize("wa_id, user_id", [(None, None), ("", None), ("", "")])
async def test_without_any_identifier_nothing_is_created(find, db_session, account, wa_id, user_id):
    with pytest.raises(MissingContactIdentityError):
        await find(wa_id, user_id)
    count = select(func.count()).select_from(Conversation).where(Conversation.whatsapp_account_id == account.id)
    assert await db_session.scalar(count) == 0


async def test_an_old_conversation_with_an_empty_number_is_never_found(find, db_session, account):
    old = await _insert_legacy(db_session, account)
    assert (await find("", USER_A)).id != old
    assert (await find(None, USER_B)).id != old


async def _insert_legacy(session, account):
    return await session.scalar(
        text(
            "INSERT INTO whatsapp.conversations (id, user_id, whatsapp_account_id, contact_wa_id, created_at) "
            "VALUES (gen_random_uuid(), :user, :account, '', '2020-01-01') RETURNING id"
        ),
        {"user": account.user_id, "account": account.id},
    )


@pytest.mark.parametrize(
    "rows",
    [
        [{"contact_user_id": USER_A}, {"contact_user_id": USER_A}],
        [{"contact_wa_id": PHONE}, {"contact_wa_id": PHONE}],
        [{}],
        [{"contact_wa_id": "", "contact_user_id": ""}],
    ],
    ids=["user id twice", "number twice", "no identifier", "empty identifiers"],
)
async def test_the_database_itself_refuses(db_session, account, rows):
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            for row in rows:
                db_session.add(Conversation(user_id=account.user_id, whatsapp_account_id=account.id, **row))
            await db_session.flush()


# --- several consumers at once: real, committed transactions ---


@pytest_asyncio.fixture
async def committed_account():
    async with database.session_scope() as session:
        account = await _account(session)
    yield account
    async with database.session_scope() as session:
        conversations = select(Conversation.id).where(Conversation.whatsapp_account_id == account.id)
        await session.execute(
            ConversationMessage.__table__.delete().where(ConversationMessage.conversation_id.in_(conversations))
        )
        await ConversationRepository(session).delete_for_user(account.user_id)
        await WhatsAppAccountRepository(session).delete_for_user(account.user_id)
    await database.dispose()


async def _handle_at_once(account, *identities) -> list[Conversation]:
    """Each event in its own transaction, past the lock that only orders events inside one process."""

    async def handle(identity):
        async with database.session_scope() as session:
            service = whatsapp_inbound_consumer._make_service(session)
            service._redis = None
            assert await service.record_inbound_message(_event(account.id, **identity)) is not None

    await asyncio.gather(*(handle(identity) for identity in identities))
    async with database.session_scope() as session:
        return list(await session.scalars(select(Conversation).where(Conversation.whatsapp_account_id == account.id)))


async def test_concurrent_first_messages_create_one_conversation(committed_account):
    identities = [{"contact_user_id": USER_A, "contact_wa_id": PHONE if n % 2 else None} for n in range(8)]
    [conversation] = await _handle_at_once(committed_account, *identities)
    assert (conversation.contact_user_id, conversation.contact_wa_id) == (USER_A, PHONE)


async def test_concurrent_events_with_and_without_the_user_id_create_one_conversation(committed_account):
    identities = [{"contact_wa_id": PHONE, "contact_user_id": USER_A if n % 2 else None} for n in range(8)]
    [conversation] = await _handle_at_once(committed_account, *identities)
    assert conversation.contact_user_id == USER_A


async def test_two_user_ids_racing_for_one_old_conversation_dont_share_it(committed_account):
    async with database.session_scope() as session:
        old = await ConversationRepository(session).get_or_create(
            user_id=committed_account.user_id, whatsapp_account_id=committed_account.id, contact_wa_id=PHONE,
            contact_name=None,
        )
    conversations = await _handle_at_once(
        committed_account, *({"contact_wa_id": PHONE, "contact_user_id": user} for user in (USER_A, USER_B) * 4)
    )
    assert sorted(c.contact_user_id for c in conversations) == [USER_A, USER_B]
    assert old.id in {c.id for c in conversations}


async def test_a_number_getting_its_first_owner_at_the_same_moment_is_not_missed(committed_account):
    """The owner is known already, only the number is new. Its transaction is still open when the other one starts."""
    ids = {"user_id": committed_account.user_id, "whatsapp_account_id": committed_account.id, "contact_name": None}
    async with database.session_scope() as session:
        unattributed = await ConversationRepository(session).get_or_create(**ids, contact_wa_id=PHONE)
        await ConversationRepository(session).get_or_create(**ids, contact_wa_id=None, contact_user_id=USER_A)

    async def arrives(user):
        async with database.session_scope() as session:
            return (
                await ConversationRepository(session).get_or_create(**ids, contact_wa_id=PHONE, contact_user_id=user)
            ).id

    async with database.session_scope() as session:
        await ConversationRepository(session).get_or_create(**ids, contact_wa_id=PHONE, contact_user_id=USER_A)
        newcomer = asyncio.create_task(arrives(USER_B))
        await asyncio.wait({newcomer}, timeout=0.5)
        assert not newcomer.done()
    assert await newcomer != unattributed.id
    async with database.session_scope() as session:
        assert (await session.get(Conversation, unattributed.id)).contact_user_id is None


@pytest.mark.parametrize("old_number", [None, PHONE], ids=["create", "link"])
async def test_a_writer_without_the_lock_is_caught_by_the_unique_index(committed_account, monkeypatch, old_number):
    """The other transaction commits the same customer after both of our look-ups: our write fails, theirs is used."""
    ids = {"user_id": committed_account.user_id, "whatsapp_account_id": committed_account.id}
    if old_number:
        async with database.session_scope() as session:
            session.add(Conversation(**ids, contact_wa_id=old_number))
    real, calls = ConversationRepository._find, []

    async def find(self, *args):
        found = await real(self, *args)
        calls.append(found)
        if len(calls) == 2:
            async with database.session_scope() as other:
                other.add(Conversation(**ids, contact_user_id=USER_A))
        return found

    monkeypatch.setattr(ConversationRepository, "_find", find)
    async with database.session_scope() as session:
        got = await ConversationRepository(session).get_or_create(
            **ids, contact_wa_id=PHONE, contact_name="Jane", contact_user_id=USER_A
        )
        assert (got.contact_user_id, got.contact_wa_id, got.contact_name) == (USER_A, PHONE, "Jane")
    assert calls[:2] == [None, None] and calls[2].id == got.id


# --- the rest of the service with a customer who has no number ---


async def test_the_stored_message_keeps_the_identity(db_session, account):
    service = ConversationService(
        session=db_session, accounts_repo=WhatsAppAccountRepository(db_session),
        conversations_repo=ConversationRepository(db_session), messages_repo=ConversationMessageRepository(db_session),
    )
    message = await service.record_inbound_message(_event(account.id, contact_user_id=USER_A, contact_username="jane.d"))
    assert (message.payload["contact_user_id"], message.payload["contact_wa_id"]) == (USER_A, None)


async def test_a_reply_without_a_number_is_refused_and_not_queued(db_session, account, find):
    conversation = await find(None, USER_A)
    service = ConversationService(
        session=db_session, accounts_repo=WhatsAppAccountRepository(db_session),
        conversations_repo=ConversationRepository(db_session), messages_repo=ConversationMessageRepository(db_session),
        outbound_sends_repo=WhatsAppOutboundSendRepository(db_session),
    )
    request = {"user_id": account.user_id, "conversation_id": conversation.id, "text": "hi", "idempotency_key": "k"}
    with pytest.raises(ConflictException, match="phone number"):
        await service.queue_outbound_send(**request)
    assert await WhatsAppOutboundSendRepository(db_session).get_by_idempotency_key(
        user_id=account.user_id, idempotency_key="k"
    ) is None


async def test_the_outbound_worker_never_calls_meta_without_a_number(committed_account):
    async with database.session_scope() as session:
        without, with_number = [
            await ConversationRepository(session).get_or_create(
                user_id=committed_account.user_id, whatsapp_account_id=committed_account.id, contact_name=None, **identity
            )
            for identity in ({"contact_wa_id": None, "contact_user_id": USER_A}, {"contact_wa_id": PHONE})
        ]
    assert await whatsapp_outbound_worker._load_send_target(without.id) is None
    assert (await whatsapp_outbound_worker._load_send_target(with_number.id))[2] == PHONE
