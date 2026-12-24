"""No Meta credential ever reaches the logs, an error message or a worker's
crash output.

Meta is replaced by a real local HTTP server and the real `httpx` client talks
to it with the production logging setup at DEBUG, because it was the HTTP
library itself that logged the tokens. The stand-in quotes everything it was
sent in its errors, as Meta does with "Malformed access token ...". Every
credential here is made up and no request leaves this machine.
"""

import http.server
import io
import json
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import Settings, get_settings
from app.db.session import database
from app.models.instagram_account import InstagramAccount
from app.repositories.instagram_account_repository import InstagramAccountRepository
from app.services.graph_client import InstagramGraphClient
from app.workers import token_refresh_worker
from sendlo_shared.exceptions import ExternalServiceException
from sendlo_shared.logging import configure_logging
from sendlo_shared.redis import RedisClient
from sendlo_shared.utils import utcnow

SERVICE_ROOT = Path(__file__).resolve().parents[1]
WORKERS = sorted(p.stem for p in (SERVICE_ROOT / "app" / "workers").glob("*.py") if p.stem != "__init__")

# Recognisable by shape, like real tokens ...
TOKEN = "IGAAFakeAccessTokenForTests0123456789abcdefZAZB"
NEW_TOKEN = "IGAAFakeRenewedTokenForTests9876543210fedcbaZCZD"
# ... and not: only the client knows that these are credentials.
PLAIN_TOKEN = "opaque/fake+token=="
APP_SECRET = "fake-app-secret-value"
AUTH_CODE = "fake-authorization-code"
SECRETS = (TOKEN, NEW_TOKEN, PLAIN_TOKEN, "opaque%2Ffake%2Btoken%3D%3D", APP_SECRET, AUTH_CODE)

TOUCHED = ("", "httpx", "httpcore", "h2", "hpack", "uvicorn.access", "aio_pika", "aiormq")


def assert_clean(text: str) -> None:
    assert [secret for secret in SECRETS if secret in text] == []


@pytest.fixture
def logs():
    loggers = [logging.getLogger(name) for name in TOUCHED]
    saved = [(list(log.handlers), log.level) for log in loggers]
    excepthook, stream = sys.excepthook, io.StringIO()
    configure_logging("instagram-service.test-worker", "DEBUG", protect_credentials=True)
    logging.getLogger().handlers[0].setStream(stream)
    yield stream
    sys.excepthook = excepthook
    for log, (handlers, level) in zip(loggers, saved):
        log.handlers[:] = handlers
        log.setLevel(level)


def events(logs: io.StringIO, name: str) -> list[dict]:
    return [line for line in map(json.loads, logs.getvalue().splitlines()) if line["message"] == name]


@pytest.fixture
def meta():
    """`status`/`body`/`behaviour` decide the answer; `seen` is what arrived."""
    state = SimpleNamespace(status=200, body=None, behaviour="answer", seen=[])

    class Handler(http.server.BaseHTTPRequestHandler):
        def _answer(self):
            form = self.rfile.read(int(self.headers.get("content-length") or 0)).decode()
            state.seen.append(f"{self.path} {form}")
            if state.behaviour == "hang up":
                self.close_connection = True
                return
            if state.behaviour == "time out":
                time.sleep(1)
            if state.body is not None:
                payload = state.body
            elif state.status == 200:
                payload = json.dumps({"access_token": NEW_TOKEN, "user_id": 1, "expires_in": 5_184_000, "success": True})
            else:
                query = dict(httpx.URL(self.path).params)
                sent = f"{query.get('access_token')} {self.path} {form}"
                payload = json.dumps(
                    {
                        "error": {
                            "message": f"Malformed access token {sent}",
                            "type": "OAuthException", "code": 190, "fbtrace_id": "AbCdEfGhIjK",
                        },
                        "request": {**query, "headers": {"Authorization": f"OAuth {query.get('access_token')}"}},
                    }
                )
            self.send_response(state.status)
            self.send_header("content-length", str(len(payload.encode())))
            self.end_headers()
            self.wfile.write(payload.encode())

        do_GET = do_POST = do_DELETE = _answer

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
        META_APP_ID="1234567890123456", META_APP_SECRET=APP_SECRET, META_REDIRECT_URI="http://localhost/callback",
        META_TOKEN_EXCHANGE_BASE_URL=url, META_GRAPH_API_BASE_URL=f"{url}/v25.0", META_GRAPH_API_HOST=url,
    )
    http_client = httpx.AsyncClient(base_url=settings.meta_graph_api_base_url, timeout=0.5, trust_env=False)
    return InstagramGraphClient(settings, http_client=http_client)


# Every call the client can make.
OPERATIONS = {
    "exchange code": lambda c, t: c.exchange_code_for_short_lived_token(code=AUTH_CODE),
    "long-lived token": lambda c, t: c.exchange_for_long_lived_token(short_lived_token=t),
    "refresh token": lambda c, t: c.refresh_long_lived_token(current_token=t),
    "account details": lambda c, t: c.get_instagram_account_details(access_token=t),
    "follow status": lambda c, t: c.get_user_follow_status(instagram_scoped_id="17841400000000000", access_token=t),
    "subscribe": lambda c, t: c.subscribe_account_webhooks(access_token=t),
    "unsubscribe": lambda c, t: c.unsubscribe_account_webhooks(access_token=t),
    "private reply": lambda c, t: c.send_dm(instagram_user_id="1", comment_id="2", message="Hi", access_token=t),
    "message": lambda c, t: c.send_message(instagram_user_id="1", recipient_id="2", message="Hi", access_token=t),
    "public reply": lambda c, t: c.reply_to_comment(comment_id="2", message="Hi", access_token=t),
    "hide comment": lambda c, t: c.hide_comment(comment_id="2", access_token=t),
    "media": lambda c, t: c.get_media(access_token=t),
    "media url": lambda c, t: c.get_media_url_fields(media_id="3", access_token=t),
}


def test_every_client_operation_is_covered():
    public = {
        name for name, member in vars(InstagramGraphClient).items()
        if callable(member) and not name.startswith("_") and name not in ("close", "build_authorization_url")
    }
    assert len(public) == len(OPERATIONS), public


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [TOKEN, PLAIN_TOKEN])
@pytest.mark.parametrize("operation", OPERATIONS)
async def test_successful_calls_log_the_outcome_only(logs, meta, operation, token):
    client = make_client(meta.url)
    await OPERATIONS[operation](client, token)
    await client.close()

    assert "fake" in meta.seen[0].lower()  # the credential really was sent
    (line,) = events(logs, "graph_api.request")
    assert line["status_code"] == 200 and line["latency_ms"] >= 0 and line["method"] and line["path"]
    assert line["service"] == "instagram-service.test-worker"
    assert_clean(logs.getvalue())


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [TOKEN, PLAIN_TOKEN])
@pytest.mark.parametrize("status", [400, 401, 403, 500])
@pytest.mark.parametrize("operation", OPERATIONS)
async def test_rejected_calls_expose_nothing(logs, meta, operation, status, token):
    meta.status = status
    client = make_client(meta.url)
    with pytest.raises(ExternalServiceException) as excinfo:
        await OPERATIONS[operation](client, token)
    await client.close()

    # The message is stored in `last_error`, published in events and returned
    # by the API, so it must be clean without any help from the log formatter.
    error = excinfo.value
    assert_clean(error.message)
    assert_clean("".join(traceback.format_exception(error)))
    assert error.__cause__ is None and error.__context__ is None

    (line,) = events(logs, "graph_api.error")
    detail = line["graph_error"]
    assert detail["status"] == status and detail["error_code"] == 190 and detail["fbtrace_id"] == "AbCdEfGhIjK"
    if operation in ("private reply", "message", "public reply"):  # `meta` repeats the whole request, so also the text
        assert detail["message"] == "<redacted>"
    else:
        assert detail["message"].startswith("Malformed access token")
    assert detail["latency_ms"] >= 0
    assert "<redacted>" in detail["url"] and "<redacted>" in json.dumps(detail["payload"]["params"])
    assert_clean(logs.getvalue())


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [TOKEN, PLAIN_TOKEN])
@pytest.mark.parametrize("behaviour", ["hang up", "time out", "refused", "not json"])
async def test_connection_failures_and_odd_answers_expose_nothing(logs, meta, behaviour, token):
    meta.behaviour = behaviour
    if behaviour == "not json":
        meta.status, meta.body = 502, f"<html>GET /refresh_access_token?access_token={token}</html>"
    client = make_client("http://127.0.0.1:9" if behaviour == "refused" else meta.url)
    with pytest.raises(ExternalServiceException) as excinfo:
        await client.refresh_long_lived_token(current_token=token)
    await client.close()

    if behaviour == "not json":
        assert events(logs, "graph_api.error")[0]["graph_error"]["status"] == 502
    else:
        (line,) = events(logs, "graph_api.transport_error")
        expected = {
            "hang up": ["RemoteProtocolError"],
            "time out": ["ReadTimeout"],
            "refused": ["ConnectError", "ConnectTimeout"],  # Windows is slow to refuse
        }
        assert line["error_type"] in expected[behaviour] and line["latency_ms"] >= 0
    assert_clean("".join(traceback.format_exception(excinfo.value)))
    assert excinfo.value.__context__ is None
    assert_clean(logs.getvalue())


# ---------------------------------------------------------------------------
# Token renewal
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400])
async def test_token_renewal_logs_neither_the_old_nor_the_new_token(logs, meta, monkeypatch, status):
    meta.status = status
    client = make_client(meta.url)
    monkeypatch.setattr(token_refresh_worker, "graph_client", client)
    monkeypatch.setattr(token_refresh_worker, "event_publisher", AsyncMock())
    monkeypatch.setattr(token_refresh_worker, "cache_account_mapping", AsyncMock())
    redis = RedisClient(get_settings().redis_url)
    monkeypatch.setattr(token_refresh_worker, "redis_client", redis)
    async with database.session_scope() as session:
        account = await InstagramAccountRepository(session).upsert_by_instagram_user_id(
            user_id=uuid.uuid4(), instagram_user_id=f"log-privacy-{uuid.uuid4().hex}", access_token=TOKEN,
            token_expires_at=utcnow() + timedelta(days=1),
        )
    await token_refresh_worker._refresh_one(
        account.id, cutoff=utcnow() + timedelta(days=10), settings=get_settings()
    )
    async with database.session_scope() as session:
        account = await session.get(InstagramAccount, account.id)
        await session.delete(account)
    await client.close()
    await redis.close()
    await database.dispose()

    if status == 200:
        assert account.access_token == NEW_TOKEN  # renewal still works
        (line,) = events(logs, "token_refresh.succeeded")
    else:
        (line,) = events(logs, "token_refresh.failed")
        assert "status=400" in line["error"]
    assert line["instagram_account_id"] == str(account.id)
    assert_clean(logs.getvalue())


# ---------------------------------------------------------------------------
# Whole processes
# ---------------------------------------------------------------------------
# Runs a module exactly as the container does (`python -m <module>`). The
# first thing it needs (RabbitMQ or the database) fails with an httpx error
# that quotes a token URL, which nothing catches.
_CRASH = """
import runpy, sys, httpx
from sendlo_shared.database import Database
from sendlo_shared.rabbitmq import RabbitMQClient

def fail(*args, **kwargs):
    request = httpx.Request("GET", "https://graph.instagram.invalid/refresh_access_token?access_token={token}")
    httpx.Response(400, request=request).raise_for_status()

async def fail_async(*args, **kwargs):
    fail()

RabbitMQClient.connect = fail_async
Database.session_scope = fail
runpy.run_module({module!r}, run_name="__main__", alter_sys=True)
"""


def _run(code: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "LOG_LEVEL": "DEBUG", "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, "-c", code], cwd=SERVICE_ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", timeout=60,
    )


@pytest.mark.parametrize("worker", WORKERS)
def test_a_crashing_worker_reports_the_crash_without_the_token(worker):
    result = _run(_CRASH.format(token=TOKEN, module=f"app.workers.{worker}"))
    output = result.stdout + result.stderr
    assert_clean(output)

    assert result.returncode == 1  # the container still restarts
    (crash,) = [
        line for line in map(json.loads, filter(lambda x: x.startswith("{"), output.splitlines()))
        if line["message"] == "process.crashed"
    ]
    assert crash["service"].startswith("instagram-service.") and crash["level"] == "CRITICAL"
    assert crash["error_type"] == "HTTPStatusError"
    # the class, Meta's status and the place stay; the text, which holds the URL, does not
    assert "HTTPStatusError: status_code=400" in crash["exc_info"] and f"{worker}.py" in crash["exc_info"]


def test_the_api_process_is_protected():
    """httpx and an unhandled error, in a process that only imports the app."""
    result = _run(
        "import logging, app.main\n"
        f"url = 'https://graph.instagram.invalid/me?access_token={TOKEN}'\n"
        "assert not logging.getLogger('httpx').isEnabledFor(logging.INFO)\n"
        "assert not logging.getLogger('httpcore').isEnabledFor(logging.DEBUG)\n"
        "try:\n    raise RuntimeError(url)\n"
        "except RuntimeError:\n    logging.getLogger('sendlo.http').exception('http.request.failed')\n"
        "raise RuntimeError(url)\n"
    )
    output = result.stdout + result.stderr
    assert "http.request.failed" in output and "process.crashed" in output and "AssertionError" not in output
    assert_clean(output)


def test_every_process_turns_the_protection_on():
    """A new worker or script that logs must not forget it."""
    unprotected = [
        str(path.relative_to(SERVICE_ROOT))
        for path in (SERVICE_ROOT / "app").rglob("*.py")
        if 'if __name__ == "__main__"' in (source := path.read_text(encoding="utf-8")) or path.name == "main.py"
        if "protect_credentials=True" not in source and "install_log_privacy()" not in source
    ]
    assert unprotected == []
