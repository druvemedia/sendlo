import asyncio

import pytest
import redis.exceptions
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.services.transient_errors import is_transient_error


class _Driver(Exception):
    def __init__(self, sqlstate=None):
        super().__init__("driver error")
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    "exc",
    [
        *(DBAPIError("q", {}, _Driver(state)) for state in ("08006", "40P01", "40001", "53300", "57P01", "57P03", "55P03")),
        DBAPIError("q", {}, _Driver(), connection_invalidated=True),
        OperationalError("q", {}, _Driver()),
        InterfaceError("q", {}, _Driver()),
        PoolTimeoutError("pool"),
        redis.exceptions.ConnectionError("x"),
        redis.exceptions.TimeoutError("x"),
        ConnectionRefusedError(),
        asyncio.TimeoutError(),
    ],
)
def test_infrastructure_failures_are_transient(exc):
    assert is_transient_error(exc) is True


@pytest.mark.parametrize(
    "exc",
    [
        IntegrityError("q", {}, _Driver("23505")),
        DBAPIError("q", {}, _Driver("22001")),
        ProgrammingError("q", {}, _Driver("42P01")),
        ValueError("bad uuid"),
        KeyError("x"),
        AssertionError(),
        RuntimeError("bug"),
    ],
)
def test_data_errors_and_bugs_are_permanent(exc):
    assert is_transient_error(exc) is False
