"""Redis test isolation.

Every test file that calls `flushdb()` was pointing at
`get_settings().redis_url` directly — in this environment that resolves to
the exact same Redis database (`db=0`) the live dev containers use, since
there is no dedicated test Redis instance or DB index. Running the test
suite wiped real, live account-cache mappings this way at least twice
during development, causing a production-shaped incident (webhook events
permanently unresolvable — see `app/workers/rebuild_instagram_account_cache.py`
and its docstring for the full story).

`isolated_redis_url()` rewrites the configured URL to use DB index 15
(Redis's conventional "not DB 0" test index) instead, so `flushdb()` in
tests can never again touch whatever the live containers are using.

Named `isolated_redis_url`, not `test_redis_url` — pytest auto-collects
any imported module-level function matching `test_*` as a test case in
whatever file imports it, which silently ran this as a bogus test
("returned a str instead of None") the first time it was named that way.
"""

import re

from app.core.config import get_settings

_DB_INDEX_RE = re.compile(r"(/)(\d+)$")


def isolated_redis_url() -> str:
    url = get_settings().redis_url
    return _DB_INDEX_RE.sub(r"\g<1>15", url) if _DB_INDEX_RE.search(url) else f"{url.rstrip('/')}/15"
