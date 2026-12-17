"""Sendlo V1.1 §5.7 — account-restriction enforcement, exercised on
review-service's real database and public collector.

The gate (`sendlo_shared.account_restrictions`) is tested here because it
needs a real Postgres table; auth-service is faked at its true boundary (the
snapshot fetch)."""

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete, text

from app.core.exceptions import CampaignInactiveError
from app.db.session import database
from app.models.account_restriction_snapshot import account_restriction_snapshot
from sendlo_shared.account_restrictions import (
    AccountRestrictionGate,
    RestrictionState,
    RestrictionUnavailableException,
)
from sendlo_shared.utils import utcnow
from tests._rc6_helpers import seed

pytestmark = pytest.mark.asyncio


class FakeAuth:
    def __init__(self, user_ids=(), fail=False):
        self.user_ids, self.fail, self.calls = list(user_ids), fail, 0

    async def __call__(self) -> dict:
        self.calls += 1
        if self.fail:
            raise ConnectionError("auth-service unreachable")
        return {"user_ids": [str(u) for u in self.user_ids], "server_time": utcnow().isoformat()}


def _gate(fetch, *, enabled=True, refresh=15.0, stale=60.0) -> AccountRestrictionGate:
    return AccountRestrictionGate(
        table=account_restriction_snapshot, session_factory=database.session_scope, fetch_snapshot=fetch,
        enabled=enabled, refresh_after_seconds=refresh, max_staleness_seconds=stale,
    )


async def _age_snapshot(seconds: int) -> None:
    async with database.session_scope() as session:
        await session.execute(text(
            "UPDATE review.account_restriction_snapshot SET synced_at = now() - make_interval(secs => :s) WHERE id = 1"
        ), {"s": seconds})


@pytest_asyncio.fixture(autouse=True)
async def _clean_snapshot():
    async def wipe():
        async with database.session_scope() as session:
            await session.execute(delete(account_restriction_snapshot))
    await wipe()
    yield
    await wipe()
    await database.dispose()


async def test_disabled_gate_always_allows_and_never_calls_auth():
    fetch = FakeAuth(fail=True)
    assert await _gate(fetch, enabled=False).state(uuid.uuid4()) is RestrictionState.ALLOW
    assert fetch.calls == 0


async def test_membership_from_a_fresh_authoritative_snapshot():
    restricted, free = uuid.uuid4(), uuid.uuid4()
    fetch = FakeAuth([restricted])
    gate = _gate(fetch)
    assert await gate.state(restricted) is RestrictionState.RESTRICTED
    assert await gate.state(free) is RestrictionState.ALLOW
    assert fetch.calls == 1  # second read served from the durable table, not auth


async def test_no_snapshot_and_auth_down_is_unknown_never_allow():
    gate = _gate(FakeAuth(fail=True))
    assert await gate.state(uuid.uuid4()) is RestrictionState.UNKNOWN
    assert await gate.state(None) is RestrictionState.UNKNOWN


async def test_stale_snapshot_is_used_only_within_max_staleness_then_fails_closed():
    restricted, free = uuid.uuid4(), uuid.uuid4()
    await _gate(FakeAuth([restricted])).state(free)  # stores a snapshot
    down = _gate(FakeAuth(fail=True))

    await _age_snapshot(30)  # older than refresh (15 s), within staleness (60 s)
    assert await down.state(restricted) is RestrictionState.RESTRICTED
    assert await down.state(free) is RestrictionState.ALLOW

    await _age_snapshot(120)  # beyond staleness: no answer is trusted
    # A fresh process (no in-memory copy; the in-memory clock is covered by
    # test_in_memory_snapshot_obeys_the_same_staleness_rule).
    restarted = _gate(FakeAuth(fail=True))
    assert await restarted.state(free) is RestrictionState.UNKNOWN
    assert await restarted.state(restricted) is RestrictionState.UNKNOWN


async def test_refresh_replaces_the_whole_set_so_a_lifted_restriction_is_lifted():
    user = uuid.uuid4()
    await _gate(FakeAuth([user])).state(user)
    await _age_snapshot(30)
    assert await _gate(FakeAuth([])).state(user) is RestrictionState.ALLOW  # e.g. the user cancelled


async def test_public_collector_refuses_a_restricted_owner_and_fails_closed_when_unknown(db_session, monkeypatch):
    from app.services import campaign_resolver
    from tests.test_collector_service import _collector

    _, _, campaign, _, owner = await seed(db_session)
    _, _, other_campaign, _, _ = await seed(db_session)
    collector = _collector(db_session)

    monkeypatch.setattr(campaign_resolver, "restriction_gate", _gate(FakeAuth([owner])))
    with pytest.raises(CampaignInactiveError):
        await collector.view_page(campaign.public_token, device=None, referrer=None, ip=None)
    assert await collector.view_page(other_campaign.public_token, device=None, referrer=None, ip=None)

    await _clean_and_fail(monkeypatch, campaign_resolver)
    with pytest.raises(RestrictionUnavailableException):
        await collector.view_page(other_campaign.public_token, device=None, referrer=None, ip=None)


async def _clean_and_fail(monkeypatch, campaign_resolver):
    async with database.session_scope() as session:
        await session.execute(delete(account_restriction_snapshot))
    monkeypatch.setattr(campaign_resolver, "restriction_gate", _gate(FakeAuth(fail=True)))


async def test_real_auth_snapshot_round_trip_when_auth_is_reachable():
    """End-to-end against the REAL auth-service (local stack): the shared
    HTTP fetcher authenticates with the platform credential and the gate
    stores the authoritative set. Skipped when no auth-service URL is
    configured for the test run."""
    import os

    import httpx

    from app.core.config import get_settings
    from sendlo_shared.account_restrictions import http_snapshot_fetcher

    base = os.environ.get("AUTH_SERVICE_URL")
    if not base:
        pytest.skip("AUTH_SERVICE_URL not set for this run")
    fetch = http_snapshot_fetcher(base_url=base, credential=get_settings().admin_service_credential, caller="review-service")
    try:
        data = await fetch()
    except httpx.HTTPStatusError as exc:  # credential differs from the running auth container's
        pytest.skip(f"auth-service refused the local credential ({exc.response.status_code})")
    assert isinstance(data["user_ids"], list) and data["server_time"]
    assert await _gate(fetch).state(uuid.uuid4()) is RestrictionState.ALLOW  # a random id is never restricted

    async with database.session_scope() as session:  # no snapshot left to fall back on
        await session.execute(delete(account_restriction_snapshot))
    wrong = http_snapshot_fetcher(base_url=base, credential="definitely-wrong", caller="review-service")
    assert await _gate(wrong).state(uuid.uuid4()) is RestrictionState.UNKNOWN  # 401 → fail closed


# ---------------------------------------------------------------------------
# Remediation 2026-11-07: staging found the gate deadlocking the request pool
# under 40 concurrent page loads. In-memory snapshot + single-flight refresh +
# a dedicated gate pool; every fail-closed rule unchanged.
# ---------------------------------------------------------------------------
async def test_concurrent_checks_single_flight_one_auth_fetch():
    import asyncio

    restricted = uuid.uuid4()
    fetch = FakeAuth([restricted])
    gate = _gate(fetch)
    results = await asyncio.gather(*(gate.state(restricted) for _ in range(50)))
    assert set(results) == {RestrictionState.RESTRICTED} and fetch.calls == 1


async def test_hot_path_needs_no_database_once_fresh():
    user = uuid.uuid4()
    calls = {"n": 0}

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def counting_sessions():
        calls["n"] += 1
        async with database.session_scope() as s:
            yield s

    gate = AccountRestrictionGate(table=account_restriction_snapshot, session_factory=counting_sessions,
                                  fetch_snapshot=FakeAuth([user]), enabled=True)
    await gate.state(user)
    before = calls["n"]
    for _ in range(20):
        assert await gate.state(user) is RestrictionState.RESTRICTED
    assert calls["n"] == before  # served from the in-process snapshot


async def test_unreadable_table_still_answers_from_a_fresh_authoritative_fetch():
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def broken_sessions():
        raise ConnectionError("database down")
        yield  # pragma: no cover

    user = uuid.uuid4()
    gate = AccountRestrictionGate(table=account_restriction_snapshot, session_factory=broken_sessions,
                                  fetch_snapshot=FakeAuth([user]), enabled=True)
    assert await gate.state(user) is RestrictionState.RESTRICTED
    down = AccountRestrictionGate(table=account_restriction_snapshot, session_factory=broken_sessions,
                                  fetch_snapshot=FakeAuth(fail=True), enabled=True)
    assert await down.state(user) is RestrictionState.UNKNOWN  # nothing trustworthy → never ALLOW


async def test_in_memory_snapshot_obeys_the_same_staleness_rule(monkeypatch):
    import time as time_module

    user = uuid.uuid4()
    gate = _gate(FakeAuth([user]))
    assert await gate.state(user) is RestrictionState.RESTRICTED
    gate._fetch = FakeAuth(fail=True)
    real = time_module.monotonic
    monkeypatch.setattr("sendlo_shared.account_restrictions.time.monotonic", lambda: real() + 30)
    await _age_snapshot(30)
    assert await gate.state(user) is RestrictionState.RESTRICTED  # within 60 s
    monkeypatch.setattr("sendlo_shared.account_restrictions.time.monotonic", lambda: real() + 120)
    await _age_snapshot(120)
    assert await gate.state(user) is RestrictionState.UNKNOWN  # memory never outlives max staleness


async def test_dedicated_gate_pool_round_trip():
    from app.core.config import get_settings
    from sendlo_shared.account_restrictions import _DedicatedSessions

    user = uuid.uuid4()
    gate = AccountRestrictionGate(table=account_restriction_snapshot,
                                  session_factory=_DedicatedSessions(get_settings().database_url).session,
                                  fetch_snapshot=FakeAuth([user]), enabled=True)
    assert await gate.state(user) is RestrictionState.RESTRICTED
    fresh = AccountRestrictionGate(table=account_restriction_snapshot,
                                   session_factory=_DedicatedSessions(get_settings().database_url).session,
                                   fetch_snapshot=FakeAuth(fail=True), enabled=True)
    assert await fresh.state(user) is RestrictionState.RESTRICTED  # read back from the durable table


# ---------------------------------------------------------------------------
# F1 (2026-11-07): the dedicated gate pool is 1 + 1 per process and stays
# fail-closed when exhausted.
# ---------------------------------------------------------------------------
def test_shipped_gate_wiring_uses_a_one_plus_one_dedicated_pool():
    from app.core.config import get_settings
    from sendlo_shared.account_restrictions import _DedicatedSessions, build_gate_from_settings

    assert (_DedicatedSessions.POOL_SIZE, _DedicatedSessions.MAX_OVERFLOW) == (1, 1)
    gate = build_gate_from_settings(get_settings(), table=account_restriction_snapshot, caller="review-service")
    sessions = gate._sessions.__self__
    assert isinstance(sessions, _DedicatedSessions)
    assert sessions._kw["pool_size"] == 1 and sessions._kw["max_overflow"] == 1
    assert sessions._kw["pool_timeout"] == _DedicatedSessions.POOL_TIMEOUT_SECONDS


async def test_exhausted_gate_pool_with_auth_down_is_unknown_not_a_hang():
    import time

    from app.core.config import get_settings
    from sendlo_shared.account_restrictions import _DedicatedSessions

    sessions = _DedicatedSessions(get_settings().database_url, pool_size=1, max_overflow=0, pool_timeout=0.5)
    gate = AccountRestrictionGate(table=account_restriction_snapshot, session_factory=sessions.session,
                                  fetch_snapshot=FakeAuth(fail=True), enabled=True)
    async with sessions.session() as held:  # take the pool's only connection
        await held.execute(text("SELECT 1"))
        t0 = time.monotonic()
        assert await gate.state(uuid.uuid4()) is RestrictionState.UNKNOWN  # never ALLOW
        assert time.monotonic() - t0 < 5  # bounded by pool_timeout, not a hang


async def test_exhausted_gate_pool_with_auth_up_still_answers_authoritatively():
    from app.core.config import get_settings
    from sendlo_shared.account_restrictions import _DedicatedSessions

    restricted = uuid.uuid4()
    sessions = _DedicatedSessions(get_settings().database_url, pool_size=1, max_overflow=0, pool_timeout=0.5)
    gate = AccountRestrictionGate(table=account_restriction_snapshot, session_factory=sessions.session,
                                  fetch_snapshot=FakeAuth([restricted]), enabled=True)
    async with sessions.session() as held:
        await held.execute(text("SELECT 1"))
        assert await gate.state(restricted) is RestrictionState.RESTRICTED
        assert await gate.state(uuid.uuid4()) is RestrictionState.ALLOW


async def test_fifty_concurrent_checks_through_the_real_one_plus_one_pool():
    import asyncio

    from app.core.config import get_settings
    from sendlo_shared.account_restrictions import _DedicatedSessions

    restricted, free = uuid.uuid4(), uuid.uuid4()
    fetch = FakeAuth([restricted])
    gate = AccountRestrictionGate(table=account_restriction_snapshot,
                                  session_factory=_DedicatedSessions(get_settings().database_url).session,
                                  fetch_snapshot=fetch, enabled=True)
    results = await asyncio.gather(*(gate.state(restricted if i % 2 else free) for i in range(50)))
    assert results.count(RestrictionState.RESTRICTED) == 25 and results.count(RestrictionState.ALLOW) == 25
    assert fetch.calls == 1

# ---------------------------------------------------------------------------
# Audit AD-06 (2026-12-16): an older snapshot never replaces a newer one, and
# no copy outlives `max_staleness_seconds` (what the deletion saga waits for).
# ---------------------------------------------------------------------------
class OrderedAuth:
    """auth-service with a clock of its own; `hold` keeps the next answer in transit until it is set."""

    def __init__(self):
        self.user_ids, self.now, self.hold, self.sent = [], utcnow(), None, None

    async def __call__(self) -> dict:
        answer = {"user_ids": [str(u) for u in self.user_ids], "server_time": self.now.isoformat()}
        if self.hold is not None:
            hold, self.hold = self.hold, None
            self.sent.set()
            await hold.wait()
        return answer


async def _stored() -> tuple[list[str], object, float]:
    async with database.session_scope() as session:
        row = (await session.execute(text(
            "SELECT user_ids, source_time, extract(epoch FROM now() - synced_at) "
            "FROM review.account_restriction_snapshot WHERE id = 1"))).one()
        return row[0], row[1], float(row[2])


async def test_a_delayed_older_snapshot_never_overwrites_a_newer_one():
    """Process A reads auth-service just before the lock, its answer is delayed; process B reads after the lock and
    stores first. A's late write must not undo the restriction for the service's other processes."""
    import asyncio
    from datetime import timedelta

    user, auth = uuid.uuid4(), OrderedAuth()
    hold, auth.sent = asyncio.Event(), asyncio.Event()
    auth.hold = hold
    slow, fast = _gate(auth), _gate(auth)
    late = asyncio.create_task(slow.state(user))
    await asyncio.wait_for(auth.sent.wait(), 5)

    auth.user_ids, auth.now = [user], auth.now + timedelta(seconds=1)  # the account is locked now
    assert await fast.state(user) is RestrictionState.RESTRICTED
    hold.set()
    await asyncio.wait_for(late, 5)

    assert (await _stored())[:2] == ([str(user)], auth.now)
    assert await _gate(FakeAuth(fail=True)).state(user) is RestrictionState.RESTRICTED  # a process reading it next
    assert await fast.state(user) is RestrictionState.RESTRICTED


async def test_writes_in_any_order_leave_the_newest_snapshot():
    import asyncio
    import random
    import time
    from datetime import timedelta

    gate, start = _gate(FakeAuth(fail=True)), utcnow()
    writes = [([str(uuid.uuid4())], start + timedelta(milliseconds=i)) for i in range(20)]
    for _ in range(5):
        random.shuffle(writes)
        await asyncio.gather(*(gate._store(m, at, requested_at=time.monotonic()) for m, at in writes))
        newest = max(writes, key=lambda w: w[1])
        assert (await _stored())[:2] == newest


async def test_memory_never_goes_back_to_an_older_reading():
    from datetime import timedelta

    user, now = uuid.uuid4(), utcnow()
    gate = _gate(FakeAuth(fail=True))
    gate._remember({str(user)}, 5.0, now)
    gate._remember(set(), 0.0, now - timedelta(seconds=1))  # older reading, synced more recently
    assert await gate.state(user) is RestrictionState.RESTRICTED
    gate._remember(set(), 0.0, now + timedelta(seconds=1))
    assert await gate.state(user) is RestrictionState.ALLOW


async def test_an_expired_copy_is_replaced_even_if_auth_s_clock_went_back():
    """Otherwise one wrong clock reading could block every later refresh."""
    from datetime import timedelta

    user, auth = uuid.uuid4(), OrderedAuth()
    auth.now += timedelta(hours=1)
    await _gate(auth).state(user)
    auth.user_ids, auth.now = [user], utcnow()
    await _age_snapshot(61)
    assert await _gate(auth).state(user) is RestrictionState.RESTRICTED
    assert (await _stored())[0] == [str(user)]


async def test_a_worker_s_stale_memory_stops_answering_at_max_staleness_not_later(monkeypatch):
    """A worker that can't reach auth-service keeps acting on its copy from before the lock. It may do that for
    `max_staleness_seconds`, the time the deletion saga waits (plus its margin), and not a moment longer."""
    import time as time_module

    locked = uuid.uuid4()
    worker = _gate(FakeAuth([]))
    assert await worker.state(locked) is RestrictionState.ALLOW  # read just before the lock
    worker._fetch = FakeAuth(fail=True)
    real = time_module.monotonic
    for passed, expected in ((59, RestrictionState.ALLOW), (61, RestrictionState.UNKNOWN)):
        monkeypatch.setattr("sendlo_shared.account_restrictions.time.monotonic", lambda: real() + passed)
        await _age_snapshot(passed)
        assert await worker.state(locked) is expected


async def test_a_slow_fetch_counts_towards_the_age_of_the_snapshot(monkeypatch):
    """The age starts when auth-service was asked: an answer 20 s in transit is already 20 s old."""
    import time as time_module

    real, shift = time_module.monotonic, {"s": 0.0}
    monkeypatch.setattr("sendlo_shared.account_restrictions.time.monotonic", lambda: real() + shift["s"])

    async def slow() -> dict:
        shift["s"] = 20.0
        return {"user_ids": [], "server_time": utcnow().isoformat()}

    gate = _gate(slow)
    assert await gate.state(uuid.uuid4()) is RestrictionState.ALLOW
    assert 19 < gate._mem_view()[1] < 25 and 19 < (await _stored())[2] < 25


async def test_zero_staleness_means_always_ask_never_refuse():
    user, auth = uuid.uuid4(), FakeAuth()
    gate = _gate(auth, refresh=0.0, stale=0.0)
    assert await gate.state(user) is RestrictionState.ALLOW
    auth.user_ids = [user]
    assert await gate.state(user) is RestrictionState.RESTRICTED and auth.calls == 2
    auth.fail = True
    assert await gate.state(user) is RestrictionState.UNKNOWN


async def test_a_process_frozen_right_after_its_fetch_does_not_act_on_that_answer(monkeypatch):
    import time as time_module

    real, shift = time_module.monotonic, {"s": 0.0}
    monkeypatch.setattr("sendlo_shared.account_restrictions.time.monotonic", lambda: real() + shift["s"])

    async def frozen() -> dict:
        shift["s"] = 61.0
        return {"user_ids": [], "server_time": utcnow().isoformat()}

    assert await _gate(frozen).state(uuid.uuid4()) is RestrictionState.UNKNOWN


async def test_a_snapshot_without_a_timezone_is_not_trusted():
    async def naive() -> dict:
        return {"user_ids": [], "server_time": "2026-12-16T10:00:00"}

    assert await _gate(naive).state(uuid.uuid4()) is RestrictionState.UNKNOWN
