"""A refresh whose answer was lost can be repeated; every other reuse of a consumed token still ends the session.

Through the real app and real Postgres. The races between connections, and the old version of this service, are in
`test_refresh_concurrency.py`.
"""

import asyncio
import io
import json
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.api.v1 import auth as auth_api
from app.core.config import Settings
from app.main import app
from app.repositories.session_repository import SessionRepository, hash_operation_id, hash_refresh_token
from sendlo_shared.logging import configure_logging
from sendlo_shared.security import create_refresh_token, decode_token
from tests.test_auth_api import _register_full_via_api
from tests.test_otp_only_auth import _bearer, _sql, captured, client, redis_sync  # noqa: F401 - fixtures
from tests.test_session_revocation_events import _query, _revoked, _sid, _uid, events, settings, switch_on  # noqa: F401

A = "/api/v1/auth"


@pytest.fixture(autouse=True)
def replay_on(monkeypatch):
    monkeypatch.setattr(settings, "refresh_replay_enabled", True)


@pytest.fixture
def tokens(client, captured):
    return _register_full_via_api(client, captured)[0]


def _refresh(client, token: str, operation_id=None):
    body = {"refresh_token": token}
    if operation_id is not None:
        body["operation_id"] = str(operation_id)
    return client.post(f"{A}/refresh", json=body)


def _row(tokens: dict) -> dict:
    [row] = _query("SELECT to_jsonb(s.*) FROM auth.sessions s WHERE id = :s", s=uuid.UUID(_sid(tokens)))
    return row[0]


def _is_revoked(tokens: dict) -> bool:
    return _row(tokens)["revoked_at"] is not None


def _claims(token: str):
    return decode_token(token, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
                        issuer=settings.jwt_issuer, audience=settings.jwt_audience)


def _assert_reuse_ended_session(response, tokens) -> None:
    assert response.status_code == 401
    # Always the same answer: it never says what was wrong with the operation id.
    assert response.json()["message"] == "Refresh token reuse detected; session revoked"
    assert _is_revoked(tokens)


# --- rotation -------------------------------------------------------------------------------------------------


def test_replay_is_off_by_default():
    assert Settings.model_fields["refresh_replay_enabled"].default is False


def test_a_rotation_is_recorded_as_hashes_and_claims_only(client, tokens):
    operation = uuid.uuid4()
    before = _row(tokens)
    assert [before[c] for c in ("rotated_from_hash", "rotation_operation_hash", "rotation_token_jti",
                                "rotation_issued_at")] == [None] * 4

    answer = _refresh(client, tokens["refresh_token"], operation)
    assert answer.status_code == 200
    new = answer.json()["data"]
    row, claims = _row(tokens), _claims(new["refresh_token"])

    assert new["refresh_token"] != tokens["refresh_token"]
    assert set(new) == {"access_token", "refresh_token", "token_type", "expires_in"}  # unchanged contract
    assert row["refresh_token_hash"] == hash_refresh_token(new["refresh_token"])
    assert row["rotated_from_hash"] == hash_refresh_token(tokens["refresh_token"])
    assert row["rotation_operation_hash"] == hash_operation_id(operation)
    assert row["rotation_token_jti"] == claims.jti
    assert datetime.fromisoformat(row["rotation_issued_at"]) == claims.iat
    # The stored expiry is exactly the token's own.
    assert datetime.fromisoformat(row["expires_at"]) == claims.exp == claims.iat + timedelta(
        days=settings.refresh_token_expire_days)
    assert row["refresh_count"] == before["refresh_count"] + 1
    stored = json.dumps(row)
    for secret in (str(operation), new["refresh_token"], new["access_token"], tokens["refresh_token"]):
        assert secret not in stored


def test_a_client_that_sends_no_operation_id_works_as_before(client, tokens):
    current = tokens["refresh_token"]
    for _ in range(3):
        answer = _refresh(client, current)
        assert answer.status_code == 200
        current = answer.json()["data"]["refresh_token"]
    assert _row(tokens)["rotation_operation_hash"] is None


@pytest.mark.parametrize("bad", ["", "abc", 7, str(uuid.uuid1()), "0" * 32])
def test_an_operation_id_that_is_not_a_uuid4_is_refused_before_the_token_is_used(client, tokens, bad):
    before = _row(tokens)
    answer = client.post(f"{A}/refresh", json={"refresh_token": tokens["refresh_token"], "operation_id": bad})
    assert answer.status_code == 422
    assert tokens["refresh_token"] not in answer.text
    assert _row(tokens) == before
    assert _refresh(client, tokens["refresh_token"], uuid.uuid4()).status_code == 200


# --- repeating the latest rotation ----------------------------------------------------------------------------


def test_the_same_token_and_operation_return_the_same_successor(client, tokens):
    operation = uuid.uuid4()
    first = _refresh(client, tokens["refresh_token"], operation).json()["data"]
    row = _row(tokens)
    for spelling in (str(operation), str(operation).upper()):
        again = _refresh(client, tokens["refresh_token"], spelling)
        assert again.status_code == 200
        data = again.json()["data"]
        assert data["refresh_token"] == first["refresh_token"]  # byte for byte, so the same expiry too
        assert client.get(f"{A}/me", headers=_bearer(data)).status_code == 200
    # Nothing is written: no longer life, no second rotation.
    assert _row(tokens) == row
    # The successor is an ordinary token.
    assert _refresh(client, first["refresh_token"], uuid.uuid4()).status_code == 200


def test_a_different_operation_ends_the_session(client, tokens):
    new = _refresh(client, tokens["refresh_token"], uuid.uuid4()).json()["data"]
    _assert_reuse_ended_session(_refresh(client, tokens["refresh_token"], uuid.uuid4()), tokens)
    assert _refresh(client, new["refresh_token"]).status_code == 401


def test_a_missing_operation_ends_the_session(client, tokens):
    operation = uuid.uuid4()
    _refresh(client, tokens["refresh_token"], operation)
    _assert_reuse_ended_session(_refresh(client, tokens["refresh_token"]), tokens)
    # And the right one is no use any more.
    assert _refresh(client, tokens["refresh_token"], operation).status_code == 401


def test_an_operation_cannot_be_added_to_a_rotation_that_had_none(client, tokens):
    _refresh(client, tokens["refresh_token"])
    _assert_reuse_ended_session(_refresh(client, tokens["refresh_token"], uuid.uuid4()), tokens)


def test_a_refresh_without_an_operation_id_forgets_the_one_before(client, tokens):
    operation = uuid.uuid4()
    t1 = _refresh(client, tokens["refresh_token"], operation).json()["data"]["refresh_token"]
    assert _row(tokens)["rotation_operation_hash"] == hash_operation_id(operation)
    keyless = _refresh(client, t1)
    assert keyless.status_code == 200
    t2 = keyless.json()["data"]["refresh_token"]
    row = _row(tokens)
    assert row["rotation_operation_hash"] is None  # not the earlier refresh's
    assert row["rotated_from_hash"] == hash_refresh_token(t1) and row["refresh_token_hash"] == hash_refresh_token(t2)
    assert row["refresh_count"] == 2 and row["revoked_at"] is None
    # So the earlier id can't stand in for the one this refresh never had.
    _assert_reuse_ended_session(_refresh(client, t1, operation), tokens)
    assert _refresh(client, t2).status_code == 401


def test_a_thief_who_refreshes_first_is_still_detected(client, tokens):
    stolen = _refresh(client, tokens["refresh_token"], uuid.uuid4()).json()["data"]
    _assert_reuse_ended_session(_refresh(client, tokens["refresh_token"], uuid.uuid4()), tokens)
    assert _refresh(client, stolen["refresh_token"], uuid.uuid4()).status_code == 401


def test_a_copied_token_and_operation_give_one_successor_and_the_second_use_of_it_is_detected(client, tokens):
    operation = uuid.uuid4()
    owner = _refresh(client, tokens["refresh_token"], operation).json()["data"]
    thief = _refresh(client, tokens["refresh_token"], operation).json()["data"]
    assert owner["refresh_token"] == thief["refresh_token"]
    assert _refresh(client, owner["refresh_token"], uuid.uuid4()).status_code == 200
    _assert_reuse_ended_session(_refresh(client, thief["refresh_token"], uuid.uuid4()), tokens)


def test_an_older_token_and_a_used_successor_cannot_be_replayed(client, tokens):
    first_op, second_op = uuid.uuid4(), uuid.uuid4()
    t1 = _refresh(client, tokens["refresh_token"], first_op).json()["data"]["refresh_token"]
    assert _refresh(client, t1, second_op).status_code == 200  # t1 is used: the first rotation is over
    _assert_reuse_ended_session(_refresh(client, tokens["refresh_token"], first_op), tokens)


def test_an_operation_id_used_again_does_not_reopen_an_older_rotation(client, tokens):
    operation = uuid.uuid4()
    t1 = _refresh(client, tokens["refresh_token"], operation).json()["data"]["refresh_token"]
    t2 = _refresh(client, t1, operation).json()["data"]["refresh_token"]
    assert _refresh(client, t1, operation).json()["data"]["refresh_token"] == t2
    _assert_reuse_ended_session(_refresh(client, tokens["refresh_token"], operation), tokens)


def test_with_the_switch_off_every_reuse_ends_the_session(client, tokens, monkeypatch):
    monkeypatch.setattr(settings, "refresh_replay_enabled", False)
    operation = uuid.uuid4()
    assert _refresh(client, tokens["refresh_token"], operation).status_code == 200
    _assert_reuse_ended_session(_refresh(client, tokens["refresh_token"], operation), tokens)


def test_an_operation_recorded_while_the_switch_was_off_can_be_repeated_once_it_is_on(client, tokens, monkeypatch):
    operation = uuid.uuid4()
    monkeypatch.setattr(settings, "refresh_replay_enabled", False)
    first = _refresh(client, tokens["refresh_token"], operation).json()["data"]
    monkeypatch.setattr(settings, "refresh_replay_enabled", True)
    assert _refresh(client, tokens["refresh_token"], operation).json()["data"]["refresh_token"] == first["refresh_token"]


@pytest.mark.parametrize("column", ["rotation_token_jti = gen_random_uuid()", "rotation_token_jti = NULL",
                                    "rotation_issued_at = rotation_issued_at + interval '1 second'",
                                    "expires_at = expires_at + interval '1 second'"])
def test_a_successor_that_cannot_be_rebuilt_exactly_is_never_answered(client, tokens, column):
    operation = uuid.uuid4()
    _refresh(client, tokens["refresh_token"], operation)
    _sql(f"UPDATE auth.sessions SET {column} WHERE id = :s", s=uuid.UUID(_sid(tokens)))
    _assert_reuse_ended_session(_refresh(client, tokens["refresh_token"], operation), tokens)


def test_reuse_with_a_wrong_operation_still_announces_the_ended_session(client, captured, redis_sync, events, switch_on):
    tokens = _register_full_via_api(client, captured)[0]
    operation = uuid.uuid4()
    _refresh(client, tokens["refresh_token"], operation)
    _refresh(client, tokens["refresh_token"], operation)
    assert _revoked(events) == []  # a repeat ends nothing
    _refresh(client, tokens["refresh_token"], uuid.uuid4())
    [event] = _revoked(events)
    assert (event.session_id, event.reason, event.all_sessions) == (_sid(tokens), "REFRESH_REUSE", False)


# --- a session or account that is over ------------------------------------------------------------------------


def test_logout_prevents_a_replay(client, tokens):
    operation = uuid.uuid4()
    new = _refresh(client, tokens["refresh_token"], operation).json()["data"]
    assert client.post(f"{A}/logout", headers=_bearer(new)).status_code == 200
    assert _refresh(client, tokens["refresh_token"], operation).status_code == 401
    assert _refresh(client, new["refresh_token"], uuid.uuid4()).status_code == 401


@pytest.mark.parametrize("change", ["is_active = false", "deletion_requested_at = now()", "deleted_at = now()"])
def test_an_account_that_may_not_sign_in_gets_no_replay_even_while_its_session_is_open(client, tokens, change):
    operation = uuid.uuid4()
    _refresh(client, tokens["refresh_token"], operation)
    _sql(f"UPDATE auth.users SET {change} WHERE id = :u", u=uuid.UUID(_uid(tokens)))
    answer = _refresh(client, tokens["refresh_token"], operation)
    assert answer.status_code == 401 and "data" not in {k for k, v in answer.json().items() if v}


def test_an_expired_session_gets_no_replay(client, tokens):
    operation = uuid.uuid4()
    _refresh(client, tokens["refresh_token"], operation)
    _sql("UPDATE auth.sessions SET expires_at = now() - interval '1 second' WHERE id = :s", s=uuid.UUID(_sid(tokens)))
    answer = _refresh(client, tokens["refresh_token"], operation)
    assert answer.status_code == 401 and answer.json()["message"] == "Refresh token has expired"


def test_the_consumed_tokens_own_expiry_ends_the_replay(client, tokens):
    """The successor is still good for 30 days; the token that would fetch it again is not."""
    operation, sid, uid = uuid.uuid4(), _sid(tokens), _uid(tokens)
    now = datetime.now(timezone.utc)

    def old_token(expires_at):
        return create_refresh_token(
            subject=uid, session_id=sid, secret_key=settings.jwt_secret_key, algorithm=settings.jwt_algorithm,
            issuer=settings.jwt_issuer, audience=settings.jwt_audience,
            token_id=str(uuid.uuid4()), issued_at=now - timedelta(days=30), expires_at=expires_at)

    def make_consumed(token):
        _sql("UPDATE auth.sessions SET rotated_from_hash = :h WHERE id = :s", h=hash_refresh_token(token), s=uuid.UUID(sid))

    successor = _refresh(client, tokens["refresh_token"], operation).json()["data"]["refresh_token"]
    valid = old_token(now + timedelta(minutes=5))
    make_consumed(valid)
    assert _refresh(client, valid, operation).json()["data"]["refresh_token"] == successor
    expired = old_token(now - timedelta(seconds=1))
    make_consumed(expired)
    assert _refresh(client, expired, operation).status_code == 401
    assert not _is_revoked(tokens)  # an expired token is refused, not taken for theft
    assert _refresh(client, successor, uuid.uuid4()).status_code == 200


# --- simultaneous requests, commits and lost answers, through HTTP --------------------------------------------


def _at_once(*calls) -> list:
    with ThreadPoolExecutor(len(calls)) as pool:
        return [f.result(timeout=30) for f in [pool.submit(call) for call in calls]]


def test_simultaneous_requests_with_the_same_operation_get_the_same_successor(client, tokens):
    current = tokens["refresh_token"]
    for round_ in range(10):
        operation = uuid.uuid4()
        answers = _at_once(*[lambda: _refresh(client, current, operation)] * 4)
        assert [a.status_code for a in answers] == [200] * 4
        [current] = {a.json()["data"]["refresh_token"] for a in answers}
        assert _row(tokens)["refresh_count"] == round_ + 1


def test_simultaneous_requests_with_different_operations_cannot_both_succeed(client, captured, redis_sync):
    for _ in range(8):
        redis_sync.flushdb()  # the sign-up rate limit
        tokens = _register_full_via_api(client, captured)[0]
        answers = _at_once(*[lambda: _refresh(client, tokens["refresh_token"], uuid.uuid4())] * 2)
        assert sorted(a.status_code for a in answers) == [200, 401]
        assert _is_revoked(tokens) and _row(tokens)["refresh_count"] == 1


def _when_answering(client, monkeypatch, on_start) -> None:
    """`on_start(message)` runs when the app hands over a refresh's status line, before the client gets it."""

    async def wired(scope, receive, send):
        async def watched(message):
            if scope["type"] == "http" and scope["path"].endswith("/refresh") and message["type"] == "http.response.start":
                await on_start(message)
            await send(message)

        await app(scope, receive, watched)

    monkeypatch.setattr(client._transport, "app", wired)


def test_the_rotation_is_committed_before_the_answer_is_sent(client, tokens, monkeypatch):
    seen = []

    async def look(message):
        engine = create_async_engine(settings.database_url)  # another connection sees only committed rows
        async with engine.connect() as conn:
            seen.append((message["status"], await conn.scalar(
                text("SELECT refresh_token_hash FROM auth.sessions WHERE id = :s"), {"s": uuid.UUID(_sid(tokens))})))
        await engine.dispose()

    _when_answering(client, monkeypatch, look)
    new = _refresh(client, tokens["refresh_token"], uuid.uuid4()).json()["data"]
    assert seen == [(200, hash_refresh_token(new["refresh_token"]))]


@pytest.mark.parametrize("replay", [False, True], ids=["rotation", "replay"])
def test_the_session_is_not_locked_while_the_answer_is_sent(client, tokens, monkeypatch, replay):
    operation, seen = uuid.uuid4(), []
    if replay:
        assert _refresh(client, tokens["refresh_token"], operation).status_code == 200

    async def lock(message):
        engine = create_async_engine(settings.database_url)
        async with engine.connect() as conn:  # NOWAIT: an error (55P03) if the request still holds the row
            seen.append((message["status"], await conn.scalar(
                text("SELECT refresh_count FROM auth.sessions WHERE id = :s FOR UPDATE NOWAIT"),
                {"s": uuid.UUID(_sid(tokens))})))
        await engine.dispose()

    _when_answering(client, monkeypatch, lock)
    assert _refresh(client, tokens["refresh_token"], operation).status_code == 200
    assert seen == [(200, 1)]


def test_an_answer_that_cannot_be_built_after_the_commit_is_recovered(client, tokens, monkeypatch):
    real, failed = auth_api.success_response, []

    def broken_once(**kwargs):
        if not failed:
            failed.append(kwargs["data"]["refresh_token"])
            raise RuntimeError("no answer")
        return real(**kwargs)

    monkeypatch.setattr(auth_api, "success_response", broken_once)
    monkeypatch.setattr(client._transport, "raise_server_exceptions", False)
    operation = uuid.uuid4()
    answer = _refresh(client, tokens["refresh_token"], operation)
    assert answer.status_code == 500 and failed[0] not in answer.text
    assert _row(tokens)["refresh_token_hash"] == hash_refresh_token(failed[0])  # committed all the same
    retry = _refresh(client, tokens["refresh_token"], operation)
    assert retry.status_code == 200 and retry.json()["data"]["refresh_token"] == failed[0]
    assert _row(tokens)["refresh_count"] == 1
    assert _refresh(client, failed[0], uuid.uuid4()).status_code == 200


def test_an_answer_lost_after_the_commit_is_recovered(client, tokens, monkeypatch):
    class ConnectionReset(Exception):
        pass

    lost = []

    async def drop(message):
        if not lost:
            lost.append(message["status"])
            raise ConnectionReset

    operation = uuid.uuid4()
    _when_answering(client, monkeypatch, drop)
    with pytest.raises(ConnectionReset):
        _refresh(client, tokens["refresh_token"], operation)
    assert lost == [200]
    committed = _row(tokens)["refresh_token_hash"]
    assert committed != hash_refresh_token(tokens["refresh_token"])
    retry = _refresh(client, tokens["refresh_token"], operation)
    assert retry.status_code == 200
    new = retry.json()["data"]["refresh_token"]
    assert hash_refresh_token(new) == committed
    assert _refresh(client, new, uuid.uuid4()).status_code == 200


@pytest.mark.parametrize("cut", ["before", "after"])
def test_a_commit_that_fails_is_never_a_success_and_the_retry_settles_it(client, tokens, monkeypatch, cut):
    """`before`: Postgres ends the connection before the commit, so nothing is saved. `after`: the commit is done and
    only its confirmation is lost. The client sees the same 500 and does the same thing."""
    real_rotate, cuts = SessionRepository.rotate, []

    async def rotate(self, *args, **kwargs):
        if cuts:
            return await real_rotate(self, *args, **kwargs)
        session, real_commit = self._session, self._session.commit

        async def commit():
            await session.flush()
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            if cut == "after":
                await real_commit()
            cuts.append(pid)
            engine = create_async_engine(settings.database_url)
            async with engine.connect() as conn:
                assert await conn.scalar(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
                while await conn.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE pid = :p"), {"p": pid}):
                    await conn.rollback()  # Postgres repeats the same activity snapshot within a transaction
                    await asyncio.sleep(0.02)
            await engine.dispose()
            if cut == "after":
                raise ConnectionError("no confirmation of the commit")
            await real_commit()

        session.commit = commit
        try:
            return await real_rotate(self, *args, **kwargs)
        finally:
            del session.commit

    monkeypatch.setattr(SessionRepository, "rotate", rotate)
    before, operation = _row(tokens), uuid.uuid4()
    monkeypatch.setattr(client._transport, "raise_server_exceptions", False)
    failed = _refresh(client, tokens["refresh_token"], operation)
    assert cuts and failed.status_code == 500 and "refresh_token" not in failed.text
    assert (_row(tokens) == before) is (cut == "before")
    retry = _refresh(client, tokens["refresh_token"], operation)
    assert retry.status_code == 200 and _row(tokens)["refresh_count"] == 1
    assert _refresh(client, retry.json()["data"]["refresh_token"], uuid.uuid4()).status_code == 200


# --- logs -----------------------------------------------------------------------------------------------------


def test_logs_say_why_without_tokens_ids_or_hashes(client, captured, redis_sync, monkeypatch):
    stream = io.StringIO()
    root = logging.getLogger()
    saved = list(root.handlers), root.level
    configure_logging("auth-service", "DEBUG", protect_credentials=True)
    # Without the redaction filter's help: what is logged must be clean by itself.
    raw = []

    class Raw(logging.Handler):
        def emit(self, record):
            raw.append(repr({**record.__dict__, "text": record.getMessage()}))

    root.handlers[0].setStream(stream)
    logging.getLogger("auth-service.auth").addHandler(handler := Raw())
    secrets, reasons = [], []

    def session():
        redis_sync.flushdb()
        t = _register_full_via_api(client, captured)[0]
        secrets.extend([t["refresh_token"], t["access_token"], hash_refresh_token(t["refresh_token"])])
        return t["refresh_token"]

    def refresh(token, operation):
        if operation is not None:
            secrets.extend([str(operation), operation.hex, hash_operation_id(operation)])
        answer = _refresh(client, token, operation)
        data = answer.json().get("data") or {}
        if data:
            secrets.extend([data["refresh_token"], data["access_token"], hash_refresh_token(data["refresh_token"])])
        return data.get("refresh_token")

    try:
        t0, op = session(), uuid.uuid4()
        refresh(t0, op), refresh(t0, op), refresh(t0, uuid.uuid4())  # replayed, then KEY_MISMATCH
        t0, op = session(), uuid.uuid4()
        refresh(t0, op), refresh(t0, None)  # NO_KEY
        t0, op = session(), uuid.uuid4()
        refresh(refresh(t0, op), uuid.uuid4()), refresh(t0, op)  # NOT_LATEST
        t0, op = session(), uuid.uuid4()
        refresh(t0, op)
        _sql("UPDATE auth.sessions SET rotation_token_jti = gen_random_uuid() WHERE rotation_operation_hash = :o",
             o=hash_operation_id(op))
        refresh(t0, op)  # REBUILD_MISMATCH
        monkeypatch.setattr(settings, "refresh_replay_enabled", False)
        t0, op = session(), uuid.uuid4()
        refresh(t0, op), refresh(t0, op)  # REPLAY_DISABLED
        client.post(f"{A}/refresh", json={"refresh_token": t0, "operation_id": "not-a-uuid"})
    finally:
        logging.getLogger("auth-service.auth").removeHandler(handler)
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])

    lines = [json.loads(line) for line in stream.getvalue().splitlines() if line.startswith("{")]
    reasons = [line["reason"] for line in lines if line["message"] == "auth.refresh_token_reuse_detected"]
    assert reasons == ["KEY_MISMATCH", "NO_KEY", "NOT_LATEST", "REBUILD_MISMATCH", "REPLAY_DISABLED"]
    replayed = [line for line in lines if line["message"] == "auth.refresh_replayed"]
    assert len(replayed) == 1 and uuid.UUID(replayed[0]["session_id"])
    assert raw and len(secrets) > 30
    for output in (stream.getvalue(), "\n".join(raw)):
        assert not [s for s in secrets if s in output]
