"""Idempotency for `POST /gmb/locations/{location_id}/post-series` against the real app and
real Postgres/Redis (same posture as `test_gmb_post_series_api` / `test_gmb_post_series_races`).

HTTP tests: first create, replay after a lost reply, mismatch, ownership/scope, validation,
the documented no-key behaviour. Service tests: REAL concurrency (each contender in its own
committed session, released together) and a failure after the series insert (rollback must
leave neither a series nor a key behind, and must not burn the key). Assertions are the
INVARIANTS — at most one series per key and scope, a faithful replay — not a particular winner.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import app.api.deps as deps
from app.core.redis import redis_client
from app.db.session import database
from app.main import app
from app.models.gmb_account import GmbAccount
from app.models.gmb_post_series import GmbPostSeries, GmbPostSeriesCreateKey
from app.repositories.gmb_post_series_repository import GmbPostSeriesRepository
from app.schemas.post_series import GmbPostSeriesCreateRequest
from app.services.gmb_post_series_service import GmbPostSeriesService
from app.services.series_idempotency import key_hash
from tests.conftest import safe_close_redis_client
from tests.fake_google_client import FakeGoogleBusinessProfileClient
from tests.series_test_utils import SeededLocation, cleanup, graph, seed_location
from tests.test_gmb_post_publish_api import _auth_header, _seed_enabled_location
from tests.test_gmb_post_series_api import _body, _create, _env  # noqa: F401  (`_env`: the autouse fixture)

ROUNDS = 6


def _key() -> str:
    return str(uuid.uuid4())


def _post(client, owner, location_id, key: str | None, **kw):
    headers = _auth_header(owner) | ({"Idempotency-Key": key} if key is not None else {})
    return client.post(f"/api/v1/gmb/locations/{location_id}/post-series", json=_body(**kw), headers=headers)


def _total(client, owner, location_id) -> int:
    return client.get(f"/api/v1/gmb/locations/{location_id}/post-series", headers=_auth_header(owner)).json()["metadata"]["total"]


# ================================================================== HTTP


def test_first_request_creates_exactly_one_series():
    owner, key = uuid.uuid4(), _key()
    with TestClient(app) as client:
        loc = _seed_enabled_location(owner, deps.google_client)["location_id"]
        resp = _post(client, owner, loc, key)
        assert resp.status_code == 200, resp.text
        assert "Idempotent-Replayed" not in resp.headers
        assert resp.json()["data"]["status"] == "ACTIVE"
        assert _total(client, owner, loc) == 1


def test_replay_after_a_lost_reply_returns_the_original_and_creates_nothing():
    owner, key = uuid.uuid4(), _key()
    with TestClient(app) as client:
        loc = _seed_enabled_location(owner, deps.google_client)["location_id"]
        first = _post(client, owner, loc, key)  # the client never saw this reply
        again = _post(client, owner, loc, key)
        third = _post(client, owner, loc, key)
        assert first.status_code == again.status_code == third.status_code == 200
        assert again.json()["data"] == first.json()["data"] == third.json()["data"]
        assert again.headers["Idempotent-Replayed"] == "true"
        assert _total(client, owner, loc) == 1


def test_replay_returns_the_original_even_when_a_new_request_would_now_be_refused():
    """The original succeeded; re-validating now (the cap reached — by this very series among
    others — or the series since paused) must not turn its replay into a refusal."""
    owner, key = uuid.uuid4(), _key()
    with TestClient(app) as client:
        loc = _seed_enabled_location(owner, deps.google_client)["location_id"]
        original = _post(client, owner, loc, key).json()["data"]
        assert _create(client, owner, loc).status_code == 200
        assert _create(client, owner, loc).status_code == 200  # the location is now at its active-series cap
        assert _create(client, owner, loc).status_code == 409
        client.post(f"/api/v1/gmb/post-series/{original['id']}/pause", headers=_auth_header(owner))
        replay = _post(client, owner, loc, key)
        assert replay.status_code == 200 and replay.json()["data"] == original  # the original snapshot (ACTIVE)
        current = client.get(f"/api/v1/gmb/post-series/{original['id']}", headers=_auth_header(owner)).json()["data"]
        assert current["status"] == "PAUSED"  # the current state is read with GET
        assert _total(client, owner, loc) == 3


def test_same_key_with_a_different_request_is_a_stable_409_and_leaves_the_original():
    owner, key = uuid.uuid4(), _key()
    with TestClient(app) as client:
        loc = _seed_enabled_location(owner, deps.google_client)["location_id"]
        original = _post(client, owner, loc, key).json()["data"]
        changed = _post(client, owner, loc, key, interval=2)
        assert changed.status_code == 409
        assert changed.json()["errors"][0]["code"] == "IDEMPOTENCY_KEY_MISMATCH"
        assert key not in changed.text
        assert _total(client, owner, loc) == 1
        assert _post(client, owner, loc, key).json()["data"] == original


def test_a_key_never_crosses_owners_or_reveals_another_owners_series():
    owner_a, owner_b, key = uuid.uuid4(), uuid.uuid4(), _key()
    with TestClient(app) as client:
        # Two DISTINCT fake Google identities (one identity can't be connected to two Sendlo users).
        loc_a = _seed_enabled_location(owner_a, FakeGoogleBusinessProfileClient())["location_id"]
        loc_b = _seed_enabled_location(owner_b, FakeGoogleBusinessProfileClient())["location_id"]
        series_a = _post(client, owner_a, loc_a, key).json()["data"]
        # B replaying A's key on A's location: ownership refuses it first — nothing disclosed.
        foreign = _post(client, owner_b, loc_a, key)
        assert foreign.status_code == 404 and series_a["id"] not in foreign.text
        # B using the same key value on B's own location: B's own, new series.
        series_b = _post(client, owner_b, loc_b, key).json()["data"]
        assert series_b["id"] != series_a["id"]
        assert _total(client, owner_a, loc_a) == 1 and _total(client, owner_b, loc_b) == 1


def test_an_invalid_key_is_a_422_and_creates_nothing():
    owner = uuid.uuid4()
    with TestClient(app) as client:
        loc = _seed_enabled_location(owner, deps.google_client)["location_id"]
        for bad in ("short", "x" * 129, "has spaces in the key here"):
            resp = _post(client, owner, loc, bad)
            assert resp.status_code == 422 and resp.json()["errors"][0]["code"] == "INVALID_IDEMPOTENCY_KEY"
        assert _total(client, owner, loc) == 0


def test_a_refused_create_does_not_use_up_its_key():
    owner, key = uuid.uuid4(), _key()
    with TestClient(app) as client:
        loc = _seed_enabled_location(owner, deps.google_client)["location_id"]
        refused = _post(client, owner, loc, key, frequency_unit="WEEK", weekdays=[])  # 422: weekly needs a day
        assert refused.status_code == 422
        fixed = _post(client, owner, loc, key, frequency_unit="WEEK", weekdays=["MON"])
        assert fixed.status_code == 200 and "Idempotent-Replayed" not in fixed.headers
        assert _total(client, owner, loc) == 1


def test_the_active_series_cap_still_applies_and_a_capped_attempt_can_be_retried_later():
    owner, key = uuid.uuid4(), _key()
    with TestClient(app) as client:
        loc = _seed_enabled_location(owner, deps.google_client)["location_id"]
        first = [_create(client, owner, loc).json()["data"] for _ in range(3)]
        capped = _post(client, owner, loc, key)
        assert capped.status_code == 409 and capped.json()["errors"][0]["code"] == "CONFLICT"
        client.post(f"/api/v1/gmb/post-series/{first[0]['id']}/pause", headers=_auth_header(owner))
        retried = _post(client, owner, loc, key)
        assert retried.status_code == 200 and "Idempotent-Replayed" not in retried.headers
        assert _total(client, owner, loc) == 4


def test_without_a_key_nothing_changes_and_there_is_no_duplicate_protection():
    """Documented compatibility behaviour for older clients."""
    owner = uuid.uuid4()
    with TestClient(app) as client:
        loc = _seed_enabled_location(owner, deps.google_client)["location_id"]
        a, b = _create(client, owner, loc), _create(client, owner, loc)
        assert a.status_code == b.status_code == 200
        assert a.json()["data"]["id"] != b.json()["data"]["id"]
        assert "Idempotent-Replayed" not in b.headers
        assert _total(client, owner, loc) == 2


# ================================================================== service: concurrency and rollback


@pytest_asyncio.fixture
async def created():
    rows: list[SeededLocation] = []
    yield rows
    async with database.session_scope() as session:
        await cleanup(session, *rows)  # deleting the series cascades to their key records
    await database.dispose()
    await safe_close_redis_client(redis_client)


async def _seed(created) -> SeededLocation:
    async with database.session_scope() as session:
        loc = await seed_location(session)
    created.append(loc)
    return loc


def _data(**kw) -> dict:
    return GmbPostSeriesCreateRequest(**_body(**kw)).model_dump()


async def _attempt(loc: SeededLocation, key: str, data: dict, *, user_id=None):
    async with database.session_scope() as session:
        service = await graph(session)
        return await service.create_idempotent(user_id=user_id or loc.owner_id, location_id=loc.location_id, data=data, idempotency_key=key)


async def _counts(loc: SeededLocation) -> tuple[int, int]:
    async with database.session_scope() as session:
        series = await session.scalar(select(func.count()).select_from(GmbPostSeries).where(GmbPostSeries.gmb_location_id == loc.location_id))
        keys = await session.scalar(
            select(func.count()).select_from(GmbPostSeriesCreateKey).where(GmbPostSeriesCreateKey.gmb_location_id == loc.location_id)
        )
    return int(series or 0), int(keys or 0)


async def _together(*fns, return_exceptions: bool = False):
    """Every contender released at once; all of them finish before this returns."""
    barrier = asyncio.Barrier(len(fns))

    async def run(fn):
        await barrier.wait()
        return await fn()

    return await asyncio.gather(*(run(fn) for fn in fns), return_exceptions=return_exceptions)


@pytest.mark.asyncio
async def test_concurrent_identical_requests_create_at_most_one_series(created):
    for _ in range(ROUNDS):
        loc, key, data = await _seed(created), _key(), _data()
        a, b = await _together(lambda: _attempt(loc, key, data), lambda: _attempt(loc, key, data))
        assert a.body["id"] == b.body["id"]
        assert a.body == b.body
        assert sorted([a.replayed, b.replayed]) == [False, True]  # exactly one created; the other replayed it
        assert await _counts(loc) == (1, 1)


@pytest.mark.asyncio
async def test_concurrent_different_requests_with_one_key_create_one_series_and_one_mismatch(created):
    from app.services.series_idempotency import IdempotencyKeyMismatch

    for _ in range(ROUNDS):
        loc, key = await _seed(created), _key()
        results = await _together(
            lambda: _attempt(loc, key, _data()), lambda: _attempt(loc, key, _data(interval=2)), return_exceptions=True
        )
        mismatches = [r for r in results if isinstance(r, IdempotencyKeyMismatch)]
        winners = [r for r in results if not isinstance(r, BaseException)]
        assert len(mismatches) == 1 and len(winners) == 1, results
        assert winners[0].replayed is False
        assert await _counts(loc) == (1, 1)


def _blind_first_lookups(monkeypatch, misses: int = 2):
    """Makes a request's first `misses` key lookups miss a winner that IS committed (what the
    pre-validation and under-lock checks see under REPEATABLE READ, or in any interleaving the lock
    doesn't cover) — so it reaches the key INSERT and the unique scope index has to catch it."""
    real = GmbPostSeriesService._replay
    calls = {"n": 0}

    async def replay(self, *args, **kwargs):
        calls["n"] += 1
        return None if calls["n"] <= misses else await real(self, *args, **kwargs)

    monkeypatch.setattr(GmbPostSeriesService, "_replay", replay)
    return calls


@pytest.mark.asyncio
async def test_a_unique_index_race_rolls_back_the_loser_then_replays_the_committed_winner(created, monkeypatch):
    loc, key, data = await _seed(created), _key(), _data()
    winner = await _attempt(loc, key, data)
    calls = _blind_first_lookups(monkeypatch)
    loser = await _attempt(loc, key, data)
    assert calls["n"] == 3  # both checks missed; the third read came after the rollback
    assert loser.replayed is True and loser.body == winner.body
    assert await _counts(loc) == (1, 1)  # the loser's own series was rolled back with its transaction


@pytest.mark.asyncio
async def test_a_unique_index_race_with_a_different_body_is_a_mismatch_and_creates_nothing(created, monkeypatch):
    from app.services.series_idempotency import IdempotencyKeyMismatch

    loc, key = await _seed(created), _key()
    await _attempt(loc, key, _data())
    _blind_first_lookups(monkeypatch)
    with pytest.raises(IdempotencyKeyMismatch):
        await _attempt(loc, key, _data(interval=2))
    assert await _counts(loc) == (1, 1)


@pytest.mark.asyncio
async def test_a_failure_after_the_series_insert_leaves_nothing_and_does_not_burn_the_key(created, monkeypatch):
    loc, key, data = await _seed(created), _key(), _data()

    async def crash(self, **fields):
        raise RuntimeError("simulated failure before commit")

    monkeypatch.setattr(GmbPostSeriesRepository, "insert_create_key", crash)
    with pytest.raises(RuntimeError):
        await _attempt(loc, key, data)
    monkeypatch.undo()
    assert await _counts(loc) == (0, 0)  # no series, and no false "success" record

    retried = await _attempt(loc, key, data)
    assert retried.replayed is False
    assert await _counts(loc) == (1, 1)
    assert (await _attempt(loc, key, data)).body == retried.body


@pytest.mark.asyncio
async def test_the_record_is_durable_scoped_and_holds_only_a_hash(created):
    loc, key, data = await _seed(created), _key(), _data()
    first = await _attempt(loc, key, data)
    await database.dispose()  # a new connection pool — as after a worker/process restart
    async with database.session_scope() as session:
        record = await session.scalar(select(GmbPostSeriesCreateKey).where(GmbPostSeriesCreateKey.gmb_location_id == loc.location_id))
    assert record.key_hash == key_hash(key) and key not in (record.key_hash, record.request_fingerprint)
    assert key not in str(record.response_body)
    assert (record.user_id, record.series_id, record.response_status) == (loc.owner_id, uuid.UUID(first.body["id"]), 200)
    assert (await _attempt(loc, key, data)).replayed is True


@pytest.mark.asyncio
async def test_the_same_owner_and_key_on_another_location_is_a_separate_attempt(created):
    loc_a, loc_b, key, data = await _seed(created), await _seed(created), _key(), _data()
    async with database.session_scope() as session:  # give location B to A's owner
        (await session.get(GmbAccount, loc_b.account_id)).user_id = loc_a.owner_id
    a = await _attempt(loc_a, key, data)
    b = await _attempt(loc_b, key, data, user_id=loc_a.owner_id)
    assert a.body["id"] != b.body["id"] and not a.replayed and not b.replayed
    assert await _counts(loc_a) == (1, 1) and await _counts(loc_b) == (1, 1)
