"""Decides whether a failed inbound message is worth retrying: only when the *infrastructure* failed, never when the
message itself (or our code) did. Anything unrecognised is permanent: it goes to the dead-letter queue, where it is
kept and can be replayed, instead of being retried for no reason.
"""

import asyncio

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

# PostgreSQL SQLSTATE classes that mean "try again later". Needed besides the exception types because SQLAlchemy's
# asyncpg dialect reports several of these (server starting, too many connections, deadlock) as a bare `DBAPIError`.
_TRANSIENT_SQLSTATE_CLASSES = {
    "08",  # connection exception
    "40",  # transaction rollback: serialization failure, deadlock
    "53",  # insufficient resources: too many connections, disk full, out of memory
    "57",  # operator intervention: admin shutdown, cannot connect now, statement timeout
    "58",  # system error
}
_TRANSIENT_SQLSTATES = {"55P03"}  # lock_not_available


def is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, DBAPIError):
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if sqlstate:
            return sqlstate[:2] in _TRANSIENT_SQLSTATE_CLASSES or sqlstate in _TRANSIENT_SQLSTATES
        return exc.connection_invalidated or isinstance(exc, (OperationalError, InterfaceError))
    # OSError covers a refused or dropped connection that asyncpg raises before SQLAlchemy can wrap it.
    return isinstance(
        exc, (PoolTimeoutError, RedisConnectionError, RedisTimeoutError, OSError, asyncio.TimeoutError)
    )
