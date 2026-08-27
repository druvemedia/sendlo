"""Redis test isolation.

Mirrors `instagram-service/tests/redis_test_utils.py` exactly (see that
file's docstring for the original incident this pattern exists to prevent:
a test suite's `flushdb()` wiping the same Redis database the live
containers use, since there is no dedicated test Redis instance or DB
index by default).

`isolated_redis_url()` rewrites the configured URL to use DB index 15
(Redis's conventional "not DB 0" test index) instead, so `flushdb()` in
these tests can never touch whatever a live/dev Redis on the same host is
using — regardless of how `REDIS_URL` happens to be set in the environment
this suite runs in.

Named `isolated_redis_url`, not `test_redis_url` — pytest auto-collects any
imported module-level function matching `test_*` as a test case in
whatever file imports it.
"""

import re

from sendlo_shared.config import get_base_settings

_DB_INDEX_RE = re.compile(r"(/)(\d+)$")


def isolated_redis_url() -> str:
    url = get_base_settings().redis_url
    return _DB_INDEX_RE.sub(r"\g<1>15", url) if _DB_INDEX_RE.search(url) else f"{url.rstrip('/')}/15"
