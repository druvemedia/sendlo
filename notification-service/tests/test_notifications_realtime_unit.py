"""R2: real-time notification signals — pure unit tests (no database, no Redis).

Covers the event allowlist (no title, body or link can ever be published or relayed), ticket hashing and input
checks, the best-effort publisher (switch off, failure, hang, cooldown), the per-user connection limiter, the
commit-then-publish order of mark-read / mark-all-read, and the defaults of the feature switch.
"""

import asyncio
import hashlib
import json
import logging
import uuid

import pytest

from app.core.config import Settings
from app.services import notification_realtime as rt
from app.services.in_app_notification_service import InAppNotificationService
from sendlo_shared.exceptions import NotFoundException



# --- events ------------------------------------------------------------------------------------------------------


def test_build_event_accepts_only_the_allowlisted_data():
    nid = str(uuid.uuid4())
    assert json.loads(rt.build_event(rt.EVENT_CREATED, {"id": nid})) == {"event": "notification.created", "data": {"id": nid}}
    assert json.loads(rt.build_event(rt.EVENT_READ, {"ids": [nid]}))["data"] == {"ids": [nid]}
    assert json.loads(rt.build_event(rt.EVENT_READ_ALL, {"marked_read": 3}))["data"] == {"marked_read": 3}


@pytest.mark.parametrize("extra", ["title", "body", "action_url", "notification_key", "icon_url", "user_id"])
def test_build_event_refuses_content_fields(extra):
    with pytest.raises(ValueError):
        rt.build_event(rt.EVENT_CREATED, {"id": "x", extra: "secret"})


def test_build_event_refuses_an_unknown_event():
    with pytest.raises(ValueError):
        rt.build_event("notification.updated", {"id": "x"})
    with pytest.raises(ValueError):
        rt.build_event(rt.EVENT_HEARTBEAT, {})


def test_relayable_passes_only_well_formed_known_events():
    good = rt.build_event(rt.EVENT_CREATED, {"id": "x"})
    assert rt.relayable(good) == good
    for bad in [
        "not json",
        None,
        "[]",
        json.dumps({"event": "notification.created"}),
        json.dumps({"event": "notification.created", "data": {"id": "x", "title": "secret"}}),
        json.dumps({"event": "notification.created", "data": {"id": "x"}, "title": "secret"}),
        json.dumps({"event": "whatsapp.message", "data": {}}),
        json.dumps({"event": "ready", "data": {}}),
        json.dumps({"event": "notification.read", "data": ["x"]}),
    ]:
        assert rt.relayable(bad) is None, bad


def test_each_user_has_their_own_channel():
    a, b = uuid.uuid4(), uuid.uuid4()
    assert rt.user_channel(a) != rt.user_channel(b)
    assert rt.user_channel(a) == f"notification:events:user:{a}"
    # Not the WhatsApp channel namespace.
    assert not rt.user_channel(a).startswith("whatsapp:")


# --- tickets -----------------------------------------------------------------------------------------------------


class _RecordingRedisClient:
    """`redis.client` stand-in recording SET / GETDEL; fails the test on anything else."""

    def __init__(self, store=None):
        self.store = store if store is not None else {}
        self.calls = []

    async def set(self, key, value, ex=None, nx=False):
        self.calls.append(("set", key, ex, nx))
        self.store[key] = value
        return True

    async def getdel(self, key):
        self.calls.append(("getdel", key))
        return self.store.pop(key, None)


class _FakeRedis:
    def __init__(self, store=None):
        self.client = _RecordingRedisClient(store)


@pytest.mark.asyncio
async def test_a_ticket_is_stored_only_as_its_hash_with_a_ttl():
    redis = _FakeRedis()
    user_id = uuid.uuid4()
    ticket = await rt.mint_ticket(redis, user_id=user_id, ttl_seconds=30)
    (op, key, ex, nx), = redis.client.calls
    assert (op, ex, nx) == ("set", 30, True)
    assert ticket not in key
    assert key == "notification:realtime:ticket:" + hashlib.sha256(ticket.encode()).hexdigest()
    assert ticket not in redis.client.store[key]
    assert len(ticket) >= 40


@pytest.mark.asyncio
async def test_a_ticket_is_consumed_once():
    redis = _FakeRedis()
    user_id = uuid.uuid4()
    ticket = await rt.mint_ticket(redis, user_id=user_id, ttl_seconds=30)
    assert await rt.consume_ticket(redis, ticket) == user_id
    assert await rt.consume_ticket(redis, ticket) is None
    assert [c[0] for c in redis.client.calls] == ["set", "getdel", "getdel"]


@pytest.mark.parametrize("ticket", [None, "", "x" * 129])
@pytest.mark.asyncio
async def test_a_missing_or_oversized_ticket_never_reaches_redis(ticket):
    redis = _FakeRedis()
    assert await rt.consume_ticket(redis, ticket) is None
    assert redis.client.calls == []


@pytest.mark.parametrize("stored", ["not json", json.dumps({}), json.dumps({"user_id": "nope"}), json.dumps([1])])
@pytest.mark.asyncio
async def test_a_corrupt_ticket_record_is_refused(stored):
    ticket = "t" * 43
    redis = _FakeRedis({"notification:realtime:ticket:" + hashlib.sha256(ticket.encode()).hexdigest(): stored})
    assert await rt.consume_ticket(redis, ticket) is None


# --- publisher ---------------------------------------------------------------------------------------------------


class _PubClient:
    def __init__(self, *, fail=False, hang=False):
        self.published = []
        self._fail = fail
        self._hang = hang

    async def publish(self, channel, payload):
        if self._hang:
            await asyncio.sleep(30)
        if self._fail:
            raise ConnectionError("redis down")
        self.published.append((channel, payload))
        return 1


class _PubRedis:
    def __init__(self, **kwargs):
        self.client = _PubClient(**kwargs)


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _publisher(redis, *, enabled=True, timeout=1.0, cooldown=30.0, clock=None):
    return rt.NotificationRealtimePublisher(
        enabled=enabled, redis_provider=lambda: redis, timeout_seconds=timeout, cooldown_seconds=cooldown,
        clock=clock or _Clock(),
    )


@pytest.mark.asyncio
async def test_switched_off_the_publisher_never_touches_redis():
    def explode():
        raise AssertionError("Redis must not be resolved while the switch is off")

    publisher = rt.NotificationRealtimePublisher(
        enabled=False, redis_provider=explode, timeout_seconds=1, cooldown_seconds=30
    )
    uid = uuid.uuid4()
    assert await publisher.notification_created(user_id=uid, notification_id=uuid.uuid4()) is False
    assert await publisher.notifications_read(user_id=uid, notification_ids=[uuid.uuid4()]) is False
    assert await publisher.all_read(user_id=uid, marked_read=5) is False


@pytest.mark.asyncio
async def test_events_carry_ids_and_counts_only():
    redis = _PubRedis()
    publisher = _publisher(redis)
    uid, nid = uuid.uuid4(), uuid.uuid4()
    assert await publisher.notification_created(user_id=uid, notification_id=nid)
    assert await publisher.notifications_read(user_id=uid, notification_ids=[nid])
    assert await publisher.all_read(user_id=uid, marked_read=4)
    channels = {c for c, _ in redis.client.published}
    assert channels == {f"notification:events:user:{uid}"}
    assert [json.loads(p) for _, p in redis.client.published] == [
        {"event": "notification.created", "data": {"id": str(nid)}},
        {"event": "notification.read", "data": {"ids": [str(nid)]}},
        {"event": "notification.read_all", "data": {"marked_read": 4}},
    ]


@pytest.mark.asyncio
async def test_nothing_to_announce_publishes_nothing():
    redis = _PubRedis()
    publisher = _publisher(redis)
    uid = uuid.uuid4()
    assert await publisher.notifications_read(user_id=uid, notification_ids=[]) is False
    assert await publisher.all_read(user_id=uid, marked_read=0) is False
    assert redis.client.published == []


@pytest.mark.asyncio
async def test_a_long_read_list_becomes_a_refetch_signal():
    redis = _PubRedis()
    uid = uuid.uuid4()
    await _publisher(redis).notifications_read(user_id=uid, notification_ids=[uuid.uuid4() for _ in range(101)])
    assert json.loads(redis.client.published[0][1]) == {"event": "notification.read_all", "data": {"marked_read": 101}}


@pytest.mark.asyncio
async def test_a_redis_failure_is_swallowed_logged_without_ids_and_pauses_publishing(caplog):
    clock = _Clock()
    failing = _PubRedis(fail=True)
    publisher = _publisher(failing, cooldown=30, clock=clock)
    uid, nid = uuid.uuid4(), uuid.uuid4()
    with caplog.at_level(logging.WARNING):
        assert await publisher.notification_created(user_id=uid, notification_id=nid) is False
    record = next(r for r in caplog.records if r.getMessage() == "notification_realtime.publish_failed")
    assert record.error_type == "ConnectionError"
    assert str(uid) not in str(record.__dict__) and str(nid) not in str(record.__dict__)

    # Paused: no further attempt until the cooldown has passed.
    failing.client._fail = False
    assert await publisher.notification_created(user_id=uid, notification_id=nid) is False
    assert failing.client.published == []
    clock.now += 31
    assert await publisher.notification_created(user_id=uid, notification_id=nid) is True
    assert len(failing.client.published) == 1


@pytest.mark.asyncio
async def test_a_hung_redis_costs_at_most_the_publish_timeout():
    publisher = _publisher(_PubRedis(hang=True), timeout=0.05)
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert await publisher.notification_created(user_id=uuid.uuid4(), notification_id=uuid.uuid4()) is False
    assert loop.time() - started < 2


@pytest.mark.asyncio
async def test_redis_unavailable_when_resolving_the_client_is_swallowed():
    def no_redis():
        raise RuntimeError("cannot build client")

    publisher = rt.NotificationRealtimePublisher(enabled=True, redis_provider=no_redis, timeout_seconds=1, cooldown_seconds=0)
    assert await publisher.notification_created(user_id=uuid.uuid4(), notification_id=uuid.uuid4()) is False


# --- connection limiter ------------------------------------------------------------------------------------------


def test_connection_limiter_counts_per_user():
    limiter = rt.ConnectionLimiter()
    a, b = uuid.uuid4(), uuid.uuid4()
    assert limiter.try_acquire(a, 2) and limiter.try_acquire(a, 2)
    assert not limiter.try_acquire(a, 2)
    assert limiter.try_acquire(b, 2)  # another user is unaffected
    limiter.release(a)
    assert limiter.open_count(a) == 1
    assert limiter.try_acquire(a, 2)
    limiter.release(a)
    limiter.release(a)
    limiter.release(a)  # never below zero
    assert limiter.open_count(a) == 0


# --- mark read: commit, then publish -----------------------------------------------------------------------------


class _Notification:
    def __init__(self, *, is_read=False):
        self.id = uuid.uuid4()
        self.is_read = is_read


class _Repo:
    def __init__(self, log, notification=None, marked=0):
        self.log = log
        self.notification = notification
        self.marked = marked

    async def get_by_id_for_user(self, *, notification_id, user_id):
        return self.notification if self.notification and self.notification.id == notification_id else None

    async def mark_read(self, notification):
        self.log.append("mark")
        notification.is_read = True

    async def mark_all_read_for_user(self, user_id):
        self.log.append("mark_all")
        return self.marked


class _Publisher:
    def __init__(self, log, enabled=True):
        self.log = log
        self.enabled = enabled

    async def notifications_read(self, *, user_id, notification_ids):
        self.log.append(("read", list(notification_ids)))
        return True

    async def all_read(self, *, user_id, marked_read):
        self.log.append(("read_all", marked_read))
        return True


def _service(log, *, notification=None, marked=0, enabled=True, with_publisher=True):
    async def commit():
        log.append("commit")

    return InAppNotificationService(
        in_app_repo=_Repo(log, notification, marked),
        realtime=_Publisher(log, enabled) if with_publisher else None,
        commit=commit,
    )


@pytest.mark.asyncio
async def test_mark_read_commits_before_announcing():
    log, n = [], _Notification()
    await _service(log, notification=n).mark_read(user_id=uuid.uuid4(), notification_id=n.id)
    assert log == ["mark", "commit", ("read", [n.id])]


@pytest.mark.asyncio
async def test_mark_all_read_commits_before_announcing():
    log = []
    assert await _service(log, marked=3).mark_all_read(uuid.uuid4()) == 3
    assert log == ["mark_all", "commit", ("read_all", 3)]


@pytest.mark.asyncio
async def test_nothing_changed_means_no_commit_and_no_event():
    log, n = [], _Notification(is_read=True)
    await _service(log, notification=n).mark_read(user_id=uuid.uuid4(), notification_id=n.id)
    assert await _service(log, marked=0).mark_all_read(uuid.uuid4()) == 0
    assert log == ["mark_all"]


@pytest.mark.parametrize("enabled,with_publisher", [(False, True), (True, False)])
@pytest.mark.asyncio
async def test_switched_off_mark_read_behaves_as_before(enabled, with_publisher):
    log, n = [], _Notification()
    await _service(log, notification=n, enabled=enabled, with_publisher=with_publisher).mark_read(
        user_id=uuid.uuid4(), notification_id=n.id
    )
    await _service(log, marked=2, enabled=enabled, with_publisher=with_publisher).mark_all_read(uuid.uuid4())
    # No early commit (the request's own session commits as before) and no event.
    assert log == ["mark", "mark_all"]


@pytest.mark.asyncio
async def test_another_users_notification_is_not_found_and_not_announced():
    log, n = [], _Notification()
    service = _service(log, notification=n)
    with pytest.raises(NotFoundException):
        await service.mark_read(user_id=uuid.uuid4(), notification_id=uuid.uuid4())
    assert log == []


# --- the switch --------------------------------------------------------------------------------------------------


def test_realtime_is_off_by_default_with_safe_limits():
    settings = Settings(_env_file=None)
    assert settings.notifications_realtime_enabled is False
    assert settings.notifications_realtime_ticket_ttl_seconds == 30
    assert settings.notifications_realtime_heartbeat_seconds < settings.notifications_realtime_max_connection_seconds
    # Inside Nginx's 3600 s read timeout for the stream location.
    assert settings.notifications_realtime_max_connection_seconds < 3600
    with pytest.raises(ValueError):
        Settings(_env_file=None, NOTIFICATIONS_REALTIME_TICKET_TTL_SECONDS=600)
    with pytest.raises(ValueError):
        Settings(_env_file=None, NOTIFICATIONS_REALTIME_MAX_CONNECTION_SECONDS=7200)


def test_the_default_publisher_follows_the_switch():
    off = rt.build_publisher(Settings(_env_file=None))
    on = rt.build_publisher(Settings(_env_file=None, NOTIFICATIONS_REALTIME_ENABLED=True))
    assert off.enabled is False and on.enabled is True
