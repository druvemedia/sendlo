"""What a failed token refresh does to a creator's connection.

The worker and its Graph client are the real ones, against real Postgres and
Redis. Meta is an HTTP server on localhost that answers what each test tells
it to; tokens are fake and nothing here can reach Meta. Events are recorded
instead of published (`test_token_refresh_worker.py` covers RabbitMQ).
"""

import asyncio
import http.server
import json
import socket
import struct
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import delete

import app.core.account_restriction as account_restriction
from app.core.config import Settings, get_settings
from app.db.session import database
from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.services.graph_client import InstagramGraphClient
from app.services.oauth_service import InstagramOAuthService
from app.workers import token_refresh_worker as worker
from sendlo_shared.cache import instagram_account_cache_key
from sendlo_shared.redis import RedisClient

from tests.test_meta_token_log_privacy import events, logs  # noqa: F401 - `logs` is a fixture

HOUR = 3600
DAY = 24 * HOUR


def meta_error(code, **fields) -> dict:
    return {"error": {"message": "Something went wrong", "type": "OAuthException", "code": code, **fields}}


# ---------------------------------------------------------------------------
# Meta, the clock, and the accounts
# ---------------------------------------------------------------------------
@pytest.fixture
def meta():
    """`answer` is (status, body, headers), or "reset"/"hang up"/"time out".
    `per_token` overrides it for one token; `on_call` runs before answering."""
    state = SimpleNamespace(answer=None, per_token={}, on_call=None, seen=[], renewals=0)
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            url = httpx.URL(self.path)
            token = url.params["access_token"]
            with lock:
                state.seen.append((url.path, token))
            if state.on_call is not None:
                state.on_call()
            answer = state.per_token.get(token, state.answer)
            if answer == "time out":
                time.sleep(1.5)
                return
            if answer == "hang up":
                return
            if answer == "reset":  # closes with a TCP RST
                linger = struct.pack("hh" if sys.platform == "win32" else "ii", 1, 0)
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                socket.close(self.connection.detach())
                return
            if answer is None:
                with lock:
                    state.renewals += 1
                answer = (200, {"access_token": f"{token}+{state.renewals}", "expires_in": 60 * DAY}, {})
            status, body, headers = answer
            payload = (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_DELETE = do_GET

        def handle(self):
            try:
                super().handle()
            except OSError:
                pass  # we closed the connection ourselves

        def finish(self):
            try:
                super().finish()
            except (OSError, ValueError):
                pass

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


def make_client(url: str) -> InstagramGraphClient:
    settings = Settings(
        META_APP_ID="1234567890123456", META_APP_SECRET="fake-app-secret-value",
        META_GRAPH_API_BASE_URL=f"{url}/v21.0", META_GRAPH_API_HOST=url, META_TOKEN_EXCHANGE_BASE_URL=url,
    )
    return InstagramGraphClient(
        settings, http_client=httpx.AsyncClient(base_url=f"{url}/v21.0", timeout=1.0, trust_env=False)
    )


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list = []
        self.error: Exception | None = None

    async def publish(self, event) -> None:
        if self.error is not None:
            raise self.error
        self.events.append(event)

    def of(self, account) -> list[tuple[bool, bool]]:
        return [(e.connected, e.token_expired) for e in self.events if e.user_id == str(account.user_id)]

    def reasons(self, account) -> list[tuple[str | None, str | None]]:
        # Unified Notifications Phase 1: which account and why, so a consumer can tell a change from a replay.
        return [(e.instagram_account_id, e.reason) for e in self.events if e.user_id == str(account.user_id)]


class Gate:
    async def restricted_set(self):
        return set()

    async def is_restricted(self, *_):
        return False


@pytest_asyncio.fixture(autouse=True)
async def published(monkeypatch):
    """Nothing but this test's accounts is due; Redis holds no refresh state."""
    redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(worker, "redis_client", redis)
    monkeypatch.setattr(account_restriction, "restriction_gate", Gate())
    publisher = RecordingPublisher()
    monkeypatch.setattr(worker, "event_publisher", publisher)
    async with database.session_scope() as session:
        await session.execute(delete(InstagramAccount).where(InstagramAccount.instagram_user_id.like("resilience-%")))
        far = datetime.now(timezone.utc) + timedelta(days=3650)
        for account in await InstagramAccountRepository(session).get_by_token_expiring_before(far):
            account.token_expires_at = far + timedelta(days=1)
    for key in await redis.client.keys("*instagram_token_refresh:*"):
        await redis.client.delete(key)
    yield publisher
    async with database.session_scope() as session:
        await session.execute(delete(InstagramAccount).where(InstagramAccount.instagram_user_id.like("resilience-%")))
    await redis.close()
    await database.dispose()


@pytest_asyncio.fixture(autouse=True)
async def graph(monkeypatch, meta):
    client = make_client(meta.url)
    monkeypatch.setattr(worker, "graph_client", client)
    yield client
    await client.close()


@pytest.fixture
def clock(monkeypatch):
    """Moves the worker's clock; Redis keys that would be gone by then go too."""
    offset = timedelta()
    monkeypatch.setattr(worker, "utcnow", lambda: datetime.now(timezone.utc) + offset)

    async def advance(seconds: float) -> None:
        nonlocal offset
        offset += timedelta(seconds=seconds)
        for key in await worker.redis_client.client.keys("*instagram_token_refresh:*"):
            left = await worker.redis_client.client.ttl(key)
            if left > seconds:
                await worker.redis_client.client.expire(key, int(left - seconds))
            else:
                await worker.redis_client.client.delete(key)

    return advance


async def connect(token: str | None = None, *, expires_in_days: float = 9) -> InstagramAccount:
    async with database.session_scope() as session:
        account = await InstagramAccountRepository(session).upsert_by_instagram_user_id(
            user_id=uuid.uuid4(), instagram_user_id=f"resilience-{uuid.uuid4().hex}",
            access_token=token or f"fake-token-{uuid.uuid4().hex}",
            token_expires_at=datetime.now(timezone.utc) + timedelta(days=expires_in_days),
        )
        account.last_refreshed_at = datetime.now(timezone.utc) - timedelta(days=50)
    return account


async def reconnect(account: InstagramAccount, token: str) -> None:
    """What the OAuth callback stores."""
    async with database.session_scope() as session:
        again = await InstagramAccountRepository(session).upsert_by_instagram_user_id(
            user_id=account.user_id, instagram_user_id=account.instagram_user_id, access_token=token,
            token_expires_at=datetime.now(timezone.utc) + timedelta(days=60),
        )
        again.last_refreshed_at = datetime.now(timezone.utc)


async def stored(account: InstagramAccount) -> InstagramAccount:
    async with database.session_scope() as session:
        return await InstagramAccountRepository(session).get_by_id(account.id)


async def retry_state(account: InstagramAccount) -> dict | None:
    return await worker.redis_client.get_json(f"instagram_token_refresh:retry:{account.id}")


async def run() -> int:
    return await worker.run_once(settings=get_settings())


async def assert_untouched(account: InstagramAccount, published) -> None:
    now = await stored(account)
    assert now.connected is True
    assert now.access_token == account.access_token
    assert now.token_expires_at == account.token_expires_at
    assert now.last_refreshed_at == account.last_refreshed_at
    assert published.of(account) == []  # nobody is told that anything happened
    assert await worker.redis_client.get_json(instagram_account_cache_key(account.instagram_user_id)) is None


# ---------------------------------------------------------------------------
# Temporary failures
# ---------------------------------------------------------------------------
TEMPORARY_ANSWERS = {
    "timeout": "time out",
    "connection reset": "reset",
    "connection closed": "hang up",
    "408": (408, "", {}),
    "429": (429, meta_error(4), {}),
    "500": (500, meta_error(2), {}),
    "502 html": (502, "<html>Bad gateway</html>", {}),
    "503": (503, "", {}),
    "500 that blames the token": (500, meta_error(190), {}),
    "400 unknown api error": (400, meta_error(1), {}),
    "400 service down": (400, meta_error(2), {}),
    "400 app rate limit": (400, meta_error(4), {}),
    "400 user rate limit": (400, meta_error(17), {}),
    "400 app limit reached": (400, meta_error(341), {}),
    "403 temporarily blocked": (403, meta_error(368), {}),
    "400 marked transient": (400, meta_error(190, is_transient=True), {}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", TEMPORARY_ANSWERS)
async def test_temporary_answers_keep_the_creator_connected(meta, published, answer):
    meta.answer = TEMPORARY_ANSWERS[answer]
    account = await connect()

    assert await run() == 1

    await assert_untouched(account, published)
    state = await retry_state(account)
    assert state["failure"] == "temporary" and state["attempts"] == 1 and state["needs_attention"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", ["connection refused", "dns failure"])
async def test_unreachable_meta_keeps_the_creator_connected(monkeypatch, published, logs, problem):  # noqa: F811
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{free.getsockname()[1]}"
    if problem == "dns failure":
        url = "http://meta.invalid"
        loop = asyncio.get_running_loop()
        resolve = loop.getaddrinfo

        async def getaddrinfo(host, *args, **kwargs):
            if host in ("meta.invalid", b"meta.invalid"):
                raise socket.gaierror(socket.EAI_NONAME, "getaddrinfo failed")
            return await resolve(host, *args, **kwargs)

        monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)
    client = make_client(url)
    monkeypatch.setattr(worker, "graph_client", client)
    account = await connect()

    assert await run() == 1
    await client.close()

    await assert_untouched(account, published)
    assert (await retry_state(account))["failure"] == "temporary"
    (line,) = events(logs, "graph_api.transport_error")
    assert line["error_type"] in ("ConnectError", "ConnectTimeout")  # Windows is slow to refuse
    if problem == "dns failure":
        assert "getaddrinfo failed" in line["error"]


@pytest.mark.asyncio
async def test_a_refresh_after_a_temporary_failure_succeeds(meta, published, clock):
    meta.answer = (503, "", {})
    account = await connect()
    await run()
    meta.answer = None

    assert await run() == 0  # not yet: no tight loop on a failing account
    assert len(meta.seen) == 1

    await clock(2 * HOUR)
    assert await run() == 1
    renewed = await stored(account)
    assert renewed.access_token == f"{account.access_token}+1" and renewed.connected is True
    assert renewed.token_expires_at > account.token_expires_at + timedelta(days=40)
    assert published.of(account) == [(True, False)]
    assert published.reasons(account) == [(str(account.id), "token_refreshed")]
    assert await retry_state(account) is None


# ---------------------------------------------------------------------------
# Failures that only the creator can fix
# ---------------------------------------------------------------------------
REAUTH_ANSWERS = {
    "invalid token": (400, meta_error(190), {}),
    "expired token": (400, meta_error(190, error_subcode=463), {}),
    "expired token, 401": (401, meta_error(190, error_subcode=463), {}),
    "app removed by the creator": (400, meta_error(190, error_subcode=458), {}),
    "password changed": (400, meta_error(190, error_subcode=460), {}),
    "session invalid": (400, meta_error(102), {}),
    "permission removed": (403, meta_error(10), {}),
    "permission revoked": (403, meta_error(200), {}),
    "code sent as text": (400, meta_error("190"), {}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", REAUTH_ANSWERS)
async def test_confirmed_rejections_ask_the_creator_to_reconnect(meta, published, clock, answer):
    meta.answer = REAUTH_ANSWERS[answer]
    account = await connect()

    assert await run() == 1

    now = await stored(account)
    assert now.connected is False
    assert now.access_token == account.access_token  # the row is kept for the reconnect
    assert published.of(account) == [(False, True)]
    assert published.reasons(account) == [(str(account.id), "token_refresh_failed")]
    mapping = await worker.redis_client.get_json(instagram_account_cache_key(account.instagram_user_id))
    assert mapping["connected"] is False

    await clock(3 * DAY)
    assert await run() == 0 and len(meta.seen) == 1  # Meta isn't asked about it again

    # Reconnecting brings it back.
    meta.answer = None
    await reconnect(account, "fake-token-after-reconnect")
    assert (await stored(account)).connected is True


# ---------------------------------------------------------------------------
# Failures that say nothing about the creator
# ---------------------------------------------------------------------------
UNKNOWN_ANSWERS = {
    "400 without a body": (400, "", {}),
    "400 unknown code": (400, meta_error(987654), {}),
    "400 no code": (400, {"error": {"message": "?"}}, {}),
    "401 html": (401, "<html>Unauthorized</html>", {}),
    "401 unknown code": (401, meta_error(987654), {}),
    "403 without a body": (403, "", {}),
    "404": (404, meta_error(803), {}),
    "302": (302, "", {"Location": "/login"}),
    "invalid client: app not found": (400, meta_error(101), {}),
    "invalid client: oauth shape": (401, {"error": "invalid_client", "error_description": "Bad client"}, {}),
    "invalid client: instagram shape": (
        400, {"error_type": "OAuthException", "code": 400, "error_message": "Invalid platform app"}, {}),
    "200 not json": (200, "<html>Sign in to the wifi</html>", {}),
    "200 without a token": (200, {"expires_in": 100}, {}),
    "200 not an object": (200, [], {}),
    "200 useless expiry": (200, {"access_token": "fake-new-token", "expires_in": "soon"}, {}),
    "200 expired already": (200, {"access_token": "fake-new-token", "expires_in": 0}, {}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", UNKNOWN_ANSWERS)
async def test_unknown_failures_stay_connected_and_are_reported(meta, published, logs, answer):  # noqa: F811
    meta.answer = UNKNOWN_ANSWERS[answer]
    account = await connect()

    assert await run() == 1

    await assert_untouched(account, published)
    state = await retry_state(account)
    assert state["failure"] == "unknown" and state["needs_attention"] is True
    assert state["next_attempt_at"] is not None
    (line,) = events(logs, "token_refresh.needs_attention")
    assert line["level"] == "ERROR" and line["instagram_account_id"] == str(account.id)
    assert line["status"] == UNKNOWN_ANSWERS[answer][0]


# ---------------------------------------------------------------------------
# Retry schedule
# ---------------------------------------------------------------------------
def delay_of(state: dict) -> float:
    return (datetime.fromisoformat(state["next_attempt_at"]) - worker.utcnow()).total_seconds()


@pytest.mark.asyncio
async def test_backoff_grows_then_gives_way_to_a_daily_attempt_and_an_alert(meta, published, clock, logs):  # noqa: F811
    meta.answer = (500, "", {})
    account = await connect()
    maximum = get_settings().token_refresh_max_attempts
    bases = [1800, 3600, 7200, 14400, 21600, 21600, 21600, DAY, DAY]
    assert maximum == 8

    for attempt, base in enumerate(bases, start=1):
        assert await run() == 1
        state = await retry_state(account)
        assert state["attempts"] == attempt
        assert base - 5 <= delay_of(state) <= base * 1.25
        assert state["needs_attention"] is (attempt >= maximum)
        assert await run() == 0  # never before its time
        await clock(base * 1.25 + 1)

    await assert_untouched(account, published)
    assert len(meta.seen) == len(bases)
    assert len(events(logs, "token_refresh.needs_attention")) == len(bases) - maximum + 1

    # Meta is back: the account recovers by itself.
    meta.answer = None
    assert await run() == 1
    assert (await stored(account)).access_token == f"{account.access_token}+1"
    assert await retry_state(account) is None


@pytest.mark.asyncio
async def test_retries_end_with_the_retry_window(meta, published, clock):
    meta.answer = (400, meta_error(987654), {})
    account = await connect()
    for _ in range(40):
        await run()
        if (await retry_state(account))["next_attempt_at"] is None:
            break
        await clock(1.3 * DAY)
    asked = len(meta.seen)
    assert 8 < asked < 20

    await clock(5 * DAY)
    assert await run() == 0 and len(meta.seen) == asked
    await assert_untouched(account, published)
    assert (await retry_state(account))["needs_attention"] is True


@pytest.mark.asyncio
async def test_delays_differ_between_accounts(meta):
    meta.answer = (400, meta_error(17), {})
    accounts = [await connect() for _ in range(5)]
    await run()
    delays = {round(delay_of(await retry_state(account)), 1) for account in accounts}
    assert len(delays) == len(accounts)


@pytest.mark.asyncio
@pytest.mark.parametrize("header, expected", [
    ("7200", 2 * HOUR),
    ("date", 3 * HOUR),
    ("10", 1800),  # a shorter wait than ours doesn't shorten it
    (str(30 * DAY), DAY),  # the token keeps ageing
    ("nonsense", 1800),
    ("-5", 1800),
])
async def test_retry_after_is_respected(meta, published, clock, header, expected):
    if header == "date":
        header = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=expected), usegmt=True)
    meta.answer = (429, meta_error(4), {"Retry-After": header})
    account = await connect()
    await run()

    await assert_untouched(account, published)
    assert expected - 5 <= delay_of(await retry_state(account)) <= max(expected, 1800 * 1.25) + 5

    meta.answer = None
    await clock(expected - 60)
    assert await run() == 0 and len(meta.seen) == 1
    await clock(1800)
    assert await run() == 1


@pytest.mark.asyncio
async def test_an_app_wide_rate_limit_pauses_everyone(meta, clock):
    meta.answer = (429, meta_error(4), {"Retry-After": "7200"})
    first, second = await connect(expires_in_days=1), await connect(expires_in_days=2)
    assert await run() == 1  # the most urgent account goes first
    assert [token for _, token in meta.seen] == [first.access_token]

    meta.answer = None
    await clock(HOUR)
    assert await run() == 0 and len(meta.seen) == 1
    await clock(1.1 * HOUR)
    assert await run() == 2
    assert (await stored(second)).access_token == f"{second.access_token}+2"


@pytest.mark.asyncio
async def test_one_creators_rate_limit_does_not_pause_the_others(meta):
    limited, other = await connect(expires_in_days=1), await connect(expires_in_days=2)
    meta.per_token[limited.access_token] = (400, meta_error(17), {})
    assert await run() == 2
    assert (await stored(other)).access_token == f"{other.access_token}+1"


@pytest.mark.asyncio
async def test_an_outage_stops_the_pass_early_and_nobody_is_starved(meta, published, clock):
    meta.answer = (503, "", {})
    accounts = [await connect(expires_in_days=1 + i / 10) for i in range(7)]
    assert await run() == 5
    assert [await retry_state(account) is None for account in accounts] == [False] * 5 + [True] * 2
    assert await run() == 2  # the others get their turn in the next pass

    meta.answer = None
    await clock(HOUR)
    assert await run() == 7
    for account in accounts:
        assert published.of(account) == [(True, False)]


@pytest.mark.asyncio
async def test_the_loop_always_sleeps_between_passes(monkeypatch, meta):
    meta.answer = (503, "", {})
    await connect()
    naps = []

    class Stop(Exception):
        pass

    async def sleep(seconds):
        naps.append(seconds)
        if len(naps) == 2:
            raise Stop

    async def idle(**_):
        await asyncio.Event().wait()

    async def nothing():
        return None

    monkeypatch.setattr(worker, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(worker, "run_heartbeat", idle)
    monkeypatch.setattr(worker, "rabbitmq_client",
                        SimpleNamespace(connect=nothing, close=nothing, check_connection=nothing))
    monkeypatch.setattr(worker, "asyncio", SimpleNamespace(
        sleep=sleep, create_task=asyncio.create_task, CancelledError=asyncio.CancelledError))
    with pytest.raises(Stop):
        await worker.run_forever()
    assert naps == [get_settings().token_refresh_poll_interval_seconds] * 2
    assert len(meta.seen) == 1
    worker.redis_client = RedisClient(get_settings().redis_url)  # run_forever closed it


# ---------------------------------------------------------------------------
# Restarts and concurrency
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_a_restarted_worker_continues_the_schedule(monkeypatch, meta, clock):
    meta.answer = (500, "", {})
    account = await connect()
    await run()
    await clock(HOUR)
    await run()
    before = await retry_state(account)

    # A new process: nothing left but Postgres and Redis.
    await worker.redis_client.close()
    await database.dispose()
    monkeypatch.setattr(worker, "redis_client", RedisClient(get_settings().redis_url))

    assert await run() == 0 and await retry_state(account) == before
    await clock(1.3 * HOUR)
    assert await run() == 1
    after = await retry_state(account)
    assert after["attempts"] == 3 and after["first_failed_at"] == before["first_failed_at"]


@pytest.mark.asyncio
async def test_a_worker_stopped_during_the_call_leaves_the_account_refreshable(meta, published):
    account = await connect()
    started, release = threading.Event(), threading.Event()
    meta.on_call = lambda: (started.set(), release.wait(5))
    task = asyncio.create_task(run())
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await assert_untouched(account, published)

    meta.on_call = None
    assert await run() == 1
    assert (await stored(account)).access_token.startswith(f"{account.access_token}+")


@pytest.mark.asyncio
async def test_the_claim_of_a_killed_worker_expires(meta, clock):
    account = await connect()
    assert await worker.redis_client.acquire_idempotency_lock(
        f"instagram_token_refresh:{account.id}", ttl_seconds=worker._CLAIM_SECONDS)
    assert await run() == 0 and meta.seen == []
    await clock(worker._CLAIM_SECONDS)
    assert await run() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, (503, "", {})])
async def test_concurrent_workers_refresh_each_account_once(meta, published, answer):
    meta.answer = answer
    meta.on_call = lambda: time.sleep(0.2)
    accounts = [await connect() for _ in range(3)]

    attempted = await asyncio.gather(*(run() for _ in range(4)))

    assert sum(attempted) == 3
    assert sorted(token for _, token in meta.seen) == sorted(account.access_token for account in accounts)
    for account in accounts:
        if answer is None:
            assert published.of(account) == [(True, False)]
        else:
            assert (await retry_state(account))["attempts"] == 1


@pytest.mark.asyncio
async def test_even_without_the_claim_the_first_result_is_kept(monkeypatch, meta, published):
    """As if the claim had run out while both were waiting for Meta."""
    account = await connect()
    both = threading.Barrier(2, timeout=5)
    meta.on_call = both.wait

    async def always(*_, **__):
        return True

    monkeypatch.setattr(worker.redis_client, "acquire_idempotency_lock", always)
    assert await asyncio.gather(run(), run()) == [1, 1]

    assert (await stored(account)).access_token in (f"{account.access_token}+1", f"{account.access_token}+2")
    assert published.of(account) == [(True, False)]  # the second result was dropped


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, (400, meta_error(190), {}), (503, "", {})])
async def test_a_reconnect_during_the_call_wins(meta, published, answer):
    meta.answer = answer
    account = await connect()
    loop = asyncio.get_running_loop()
    meta.on_call = lambda: asyncio.run_coroutine_threadsafe(reconnect(account, "fake-newer-token"), loop).result(5)

    assert await run() == 1

    now = await stored(account)
    assert now.access_token == "fake-newer-token" and now.connected is True
    assert now.token_expires_at > datetime.now(timezone.utc) + timedelta(days=59)
    assert published.of(account) == []


@pytest.mark.asyncio
async def test_old_failures_do_not_delay_a_new_connection(meta):
    meta.answer = (400, meta_error(987654), {})
    account = await connect()
    await run()
    await reconnect(account, "fake-newer-token")
    async with database.session_scope() as session:
        current = await InstagramAccountRepository(session).get_by_id(account.id)
        current.token_expires_at = datetime.now(timezone.utc) + timedelta(days=1)

    meta.answer = None
    assert await run() == 1
    assert (await stored(account)).access_token == "fake-newer-token+1"


# ---------------------------------------------------------------------------
# The creator disconnects
# ---------------------------------------------------------------------------
async def user_disconnects(account: InstagramAccount, graph, published) -> None:
    """The real `POST /accounts/{id}/disconnect` service call."""
    async with database.session_scope() as session:
        await InstagramOAuthService(
            settings=get_settings(), oauth_state_repo=OAuthStateRepository(session),
            instagram_account_repo=InstagramAccountRepository(session), graph_client=graph,
            redis_client=worker.redis_client, event_publisher=published,
        ).disconnect(user_id=account.user_id, account_id=account.id)


@pytest.mark.asyncio
async def test_an_explicit_disconnect_ends_the_retries(meta, graph, published, clock):
    meta.answer = (503, "", {})
    account = await connect()
    await run()
    meta.answer = (200, {"success": True}, {})
    await user_disconnects(account, graph, published)
    assert published.of(account) == [(False, False)]

    meta.seen.clear()
    await clock(3 * DAY)
    assert await run() == 0 and meta.seen == []
    assert (await stored(account)).connected is False


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [None, (400, meta_error(190), {}), (503, "", {})])
async def test_an_explicit_disconnect_during_the_call_wins(monkeypatch, meta, graph, published, answer):
    account = await connect()
    loop = asyncio.get_running_loop()
    meta.answer = answer

    async def unsubscribed(**_):
        return True

    monkeypatch.setattr(graph, "unsubscribe_account_webhooks", unsubscribed)
    meta.on_call = lambda: asyncio.run_coroutine_threadsafe(
        user_disconnects(account, graph, published), loop).result(5)

    assert await run() == 1

    now = await stored(account)
    assert now.connected is False and now.access_token == account.access_token
    assert published.of(account) == [(False, False)]  # only the creator's own disconnect


# ---------------------------------------------------------------------------
# One account's problem stays with that account
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_each_account_is_judged_by_its_own_answer(meta, published):
    good, revoked, down = [await connect(expires_in_days=i) for i in (1, 2, 3)]
    meta.per_token = {revoked.access_token: (400, meta_error(190), {}), down.access_token: (500, "", {})}
    assert await run() == 3
    assert (await stored(good)).access_token == f"{good.access_token}+1"
    assert (await stored(revoked)).connected is False
    await assert_untouched(down, published)


@pytest.mark.asyncio
async def test_a_lost_event_does_not_lose_the_renewed_token(meta, published, logs):  # noqa: F811
    account = await connect()
    published.error = ConnectionError("broker down")
    assert await run() == 1
    assert (await stored(account)).access_token == f"{account.access_token}+1"
    assert events(logs, "token_refresh.status_event_failed")


@pytest.mark.asyncio
async def test_a_disconnect_whose_event_fails_is_repeated(meta, published):
    """Otherwise the rest of the platform would never hear of it."""
    meta.answer = (400, meta_error(190), {})
    account = await connect()
    published.error = ConnectionError("broker down")
    await run()
    assert (await stored(account)).connected is True

    published.error = None
    await run()
    assert (await stored(account)).connected is False
    assert published.of(account) == [(False, True)]


@pytest.mark.asyncio
async def test_without_redis_nothing_is_attempted(monkeypatch, meta, published, logs):  # noqa: F811
    account = await connect()

    async def down(*_, **__):
        raise RedisConnectionError("redis down")

    with monkeypatch.context() as patch:
        patch.setattr(worker.redis_client.client, "exists", down)
        assert await run() == 0
    assert meta.seen == [] and events(logs, "token_refresh.deferred_redis_unavailable")
    await assert_untouched(account, published)


# ---------------------------------------------------------------------------
# Nothing leaks
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("status, code", [(400, 190), (400, 987654), (500, 2), (429, 4), (200, 0)])
async def test_neither_tokens_nor_metas_answer_leak(meta, published, logs, status, code):  # noqa: F811
    token = f"opaque/fake+token=={uuid.uuid4().hex}"
    body = {
        **(meta_error(code, error_data={"note": "raw-body-marker"})), "request": {"access_token": token},
        "debug": "raw-body-marker",
    }
    body["error"]["message"] = f"Cannot use {token}"
    meta.answer = (status, body, {})
    account = await connect(token)
    await run()

    output = logs.getvalue() + json.dumps(await retry_state(account)) + "".join(
        event.model_dump_json() for event in published.events)
    assert "token_refresh." in output
    assert token not in output and httpx.QueryParams({"t": token})["t"] not in output
    assert "opaque" not in output and "raw-body-marker" not in output


@pytest.mark.asyncio
async def test_an_unreadable_answer_is_not_logged(meta, logs):  # noqa: F811
    meta.answer = (200, '{"access_token": "fake-cut-off-tok', {})
    await connect()
    await run()
    assert "fake-cut-off" not in logs.getvalue()
