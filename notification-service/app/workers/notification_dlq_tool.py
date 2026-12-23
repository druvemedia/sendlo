"""Unified Notifications Phase 2 (E3): operator CLI for `notification_events.dlq`.

Not deployed as a service: run one command at a time inside the
notification-service container (docs/operations/runbook.md §5.8):

    python -m app.workers.notification_dlq_tool inspect [--limit N] [--offset N] [--max-scan N]
    python -m app.workers.notification_dlq_tool status --event-id <uuid>
    python -m app.workers.notification_dlq_tool replay --event-id <uuid> --operator <name>
        [--allow-repeat] [--confirm-device-token-invalidation] [--max-scan N]

`inspect` and `status` acknowledge, reject, publish and delete nothing. All
three take the same lock in Redis while they hold messages, so they never run
at the same time.
`replay` moves exactly one message. There is deliberately no purge, no
bulk replay and no "replay all" command.

The result is printed as one JSON object on the last line of stdout and the
process exits with its `exit_code` (see `ExitCode`). No payload, user id,
address, phone number, token or raw exception text is ever printed or logged.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from collections.abc import AsyncIterator, Sequence

import aio_pika
from aio_pika.exceptions import PublishError

from app.core.config import get_settings
from app.services.notification_dlq_replay import (
    DEFAULT_MAX_SCAN,
    DEFAULT_PAGE_LIMIT,
    MAX_MAX_SCAN,
    MAX_PAGE_LIMIT,
    DlqBroker,
    DlqMessage,
    ExitCode,
    PublishRejected,
    ReplayLedger,
    inspect_dlq,
    replay_one,
    replay_status,
)
from app.workers.notification_event_consumer import ROUTING_KEYS, SESSION_ENDING_SECURITY_ACTIONS
from sendlo_shared.logging import configure_logging

CONNECT_TIMEOUT_SECONDS = 10
GET_TIMEOUT_SECONDS = 5
PUBLISH_TIMEOUT_SECONDS = 15
SETTLE_TIMEOUT_SECONDS = 10
LEDGER_KEY_PREFIX = "notification:dlq_replay"
LEDGER_RECORD_TTL_SECONDS = 90 * 24 * 3600

# Compare-and-delete in one step on the Redis server: the lock is removed only
# if it still holds this operation's token. A read-then-delete could remove a
# newer operator's lock taken after ours expired.
_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


# ---------------------------------------------------------------- RabbitMQ


class _AioPikaSession:
    def __init__(
        self, channel: aio_pika.abc.AbstractChannel, connection: aio_pika.abc.AbstractConnection | None = None
    ) -> None:
        self._channel = channel
        self._connection = connection
        self._queues: dict[str, aio_pika.abc.AbstractQueue] = {}
        self.closed_cleanly: bool | None = None

    async def settle(self) -> bool:
        """The session's last synchronous round-trip, made just before the connection is closed.

        aio-pika and aiormq swallow errors while closing, so a returning `close()`
        proves nothing. Instead, a passive declare of every queue this session
        used is sent on the same channel. RabbitMQ handles a channel's frames in
        order, so an answer means it has processed everything sent before it
        (including an acknowledgement) and the connection was alive. If the
        broker had closed the channel itself (a channel error such as a missing
        queue), it already returned that channel's messages; opening a second
        channel then proves the connection is still alive.
        """
        try:
            if self._channel.is_closed:
                if self._connection is None:
                    return False
                probe = await asyncio.wait_for(self._connection.channel(), SETTLE_TIMEOUT_SECONDS)
                with contextlib.suppress(Exception):
                    await probe.close()
                return True
            for name in list(self._queues):
                await asyncio.wait_for(self._channel.declare_queue(name, passive=True), SETTLE_TIMEOUT_SECONDS)
            return True
        except Exception:  # noqa: BLE001 - anything but an answer means "not clean"
            return False

    async def ready_count(self, queue: str) -> int:
        # passive=True: fails if the queue does not exist, never creates it.
        declared = await self._channel.declare_queue(queue, passive=True)
        self._queues[queue] = declared
        return declared.declaration_result.message_count or 0

    async def get(self, queue: str) -> DlqMessage | None:
        declared = self._queues.get(queue)
        if declared is None:
            await self.ready_count(queue)
            declared = self._queues[queue]
        message = await declared.get(no_ack=False, fail=False, timeout=GET_TIMEOUT_SECONDS)
        if message is None:
            return None
        return DlqMessage(
            body=message.body,
            headers=dict(message.headers or {}),
            content_type=message.content_type,
            correlation_id=message.correlation_id,
            handle=message,
        )

    async def publish_to_queue(
        self, queue: str, *, body: bytes, content_type: str | None, correlation_id: str | None, headers: dict
    ) -> None:
        message = aio_pika.Message(
            body=body,
            content_type=content_type,
            correlation_id=correlation_id,
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            headers=headers,
        )
        try:
            # Default exchange: routing key = queue name, so only this one queue
            # receives the copy. mandatory + on_return_raises: an unroutable copy
            # raises instead of vanishing; publisher confirms: returns only once
            # the broker has taken responsibility for it.
            await self._channel.default_exchange.publish(
                message, routing_key=queue, mandatory=True, timeout=PUBLISH_TIMEOUT_SECONDS
            )
        except PublishError:
            # basic.return: no queue matched the routing key, so nothing was enqueued.
            raise PublishRejected("PublishError") from None
        # Everything else propagates and is reported as an unknown outcome. That
        # includes DeliveryError (basic.nack): RabbitMQ nacks after an internal
        # queue error, when whether the copy was stored is uncertain.

    async def ack(self, message: DlqMessage) -> None:
        await message.handle.ack()


class AioPikaDlqBroker:
    """A dedicated, non-robust connection per session: never shares the
    consumer's channel and never reconnects (a reconnect would silently
    re-run nothing, but it would also hide that held messages were returned)."""

    def __init__(self, amqp_url: str) -> None:
        self._amqp_url = amqp_url

    @contextlib.asynccontextmanager
    async def session(self) -> AsyncIterator[_AioPikaSession]:
        connection = await aio_pika.connect(self._amqp_url, timeout=CONNECT_TIMEOUT_SECONDS)
        session = None
        try:
            channel = await connection.channel(publisher_confirms=True, on_return_raises=True)
            session = _AioPikaSession(channel, connection)
            yield session
        finally:
            try:
                if session is not None:
                    session.closed_cleanly = await session.settle()
            finally:
                # Closing returns every message this session still holds to the DLQ.
                with contextlib.suppress(Exception):
                    await connection.close()


# ---------------------------------------------------------------- Redis ledger


class RedisReplayLedger:
    """Replay records and the one-operation-at-a-time lock, in the service's Redis."""

    def __init__(self, redis, *, dlq: str) -> None:
        self._redis = redis
        self._lock_key = f"{LEDGER_KEY_PREFIX}:lock:{dlq}"
        self._record_prefix = f"{LEDGER_KEY_PREFIX}:{dlq}:"

    async def acquire_lock(self, token: str, ttl_seconds: int) -> bool:
        return bool(await self._redis.set(self._lock_key, token, nx=True, ex=ttl_seconds))

    async def release_lock(self, token: str) -> None:
        await self._redis.eval(_RELEASE_LOCK_LUA, 1, self._lock_key, token)

    async def get(self, event_id: str) -> dict | None:
        raw = await self._redis.get(self._record_prefix + event_id)
        if raw is None:
            return None
        record = json.loads(raw)
        if not isinstance(record, dict):
            # Never read a damaged record as "no record": that would allow a second replay.
            raise ValueError("ledger record is not a JSON object")
        return record

    async def put(self, event_id: str, record: dict) -> None:
        await self._redis.set(self._record_prefix + event_id, json.dumps(record), ex=LEDGER_RECORD_TTL_SECONDS)


# ---------------------------------------------------------------- CLI


class _Once(argparse.Action):
    """Refuses a repeated option, e.g. two `--event-id` values (argparse would keep the last)."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{option_string} may be given only once")
        setattr(namespace, self.dest, values)


def _bounded_int(low: int, high: int):
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise argparse.ArgumentTypeError("must be a whole number") from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be between {low} and {high}")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.workers.notification_dlq_tool",
        description="Inspect notification_events.dlq, or replay ONE message from it. No purge, no bulk replay.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    inspect = commands.add_parser("inspect", help="read-only listing of DLQ messages (no payload)")
    inspect.add_argument("--limit", type=_bounded_int(1, MAX_PAGE_LIMIT), default=DEFAULT_PAGE_LIMIT)
    inspect.add_argument("--offset", type=_bounded_int(0, MAX_MAX_SCAN), default=0)
    inspect.add_argument("--max-scan", type=_bounded_int(1, MAX_MAX_SCAN), default=DEFAULT_MAX_SCAN)

    status = commands.add_parser("status", help="read-only: ledger record and DLQ copies of one event id")
    status.add_argument("--event-id", action=_Once, required=True)
    status.add_argument("--max-scan", type=_bounded_int(1, MAX_MAX_SCAN), default=DEFAULT_MAX_SCAN)

    replay = commands.add_parser("replay", help="replay exactly one DLQ message, selected by its event id")
    replay.add_argument("--event-id", action=_Once, required=True)
    replay.add_argument("--operator", action=_Once, required=True,
                        help="short operator handle for the audit record (letters, digits, . _ -; no email)")
    replay.add_argument("--allow-repeat", action="store_true",
                        help="only for a copy this tool replayed before that was dead-lettered again")
    replay.add_argument("--confirm-device-token-invalidation", action="store_true",
                        help="required for auth.security_event messages that sign other devices out")
    replay.add_argument("--max-scan", type=_bounded_int(1, MAX_MAX_SCAN), default=DEFAULT_MAX_SCAN)
    return parser


async def run_command(
    args: argparse.Namespace, *, broker: DlqBroker | None = None, ledger: ReplayLedger | None = None
) -> tuple[ExitCode, dict]:
    settings = get_settings()
    source_queue = settings.notification_events_queue
    dlq = f"{source_queue}.dlq"
    broker = broker or AioPikaDlqBroker(settings.rabbitmq_url)

    redis_client = None
    if ledger is None:
        from app.core.redis import get_redis_client

        redis_client = get_redis_client()
        ledger = RedisReplayLedger(redis_client.client, dlq=dlq)
    try:
        if args.command == "inspect":
            return await inspect_dlq(
                broker, ledger, dlq=dlq, source_queue=source_queue, limit=args.limit, offset=args.offset,
                max_scan=args.max_scan, session_ending_actions=SESSION_ENDING_SECURITY_ACTIONS,
            )
        if args.command == "status":
            return await replay_status(
                broker, ledger, dlq=dlq, source_queue=source_queue, event_id=args.event_id, max_scan=args.max_scan
            )
        return await replay_one(
            broker, ledger, dlq=dlq, target_queue=source_queue, event_id=args.event_id, operator=args.operator,
            replayable_event_names=ROUTING_KEYS, session_ending_actions=SESSION_ENDING_SECURITY_ACTIONS,
            allow_repeat=args.allow_repeat,
            confirm_device_token_invalidation=args.confirm_device_token_invalidation,
            max_scan=args.max_scan,
        )
    finally:
        if redis_client is not None:
            with contextlib.suppress(Exception):
                await redis_client.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    configure_logging(f"{settings.service_name}.notification_dlq_tool", settings.log_level)
    code, result = asyncio.run(run_command(args))
    sys.stdout.flush()
    print(json.dumps(result, sort_keys=True, default=str))
    return int(code)


if __name__ == "__main__":
    sys.exit(main())
