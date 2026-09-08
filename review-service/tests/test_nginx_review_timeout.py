"""PH-1-B: guard that the public customer review route
(`/api/v1/r` on the `sendlo.one` vhost) keeps a `proxy_read_timeout` long
enough for the 45s AI generation chain + backend commit — the edge must
not 504 a customer while review-service is still finishing.

Static parse of the checked-in Nginx config (there is no Nginx test
harness in this repo); a follow-up `nginx -t` in CI/verification proves
syntactic validity.
"""

import re
from pathlib import Path

import pytest

_CONF = Path(__file__).resolve().parents[2] / "infra" / "nginx" / "conf.d" / "sendlo.conf"
_MIN_SECONDS = 60


@pytest.mark.filterwarnings("ignore::pytest.PytestWarning")
def test_public_review_route_has_a_long_enough_proxy_read_timeout():
    if not _CONF.is_file():
        pytest.skip(f"nginx config not present in this checkout: {_CONF}")
    text = _CONF.read_text()

    # The customer-facing vhost.
    m = re.search(r"server\s*\{[^}]*?server_name\s+sendlo\.one\s*;(?P<body>.*?)\n\}", text, re.S)
    assert m, "could not locate the `server_name sendlo.one` block"
    body = m.group("body")

    loc = re.search(r"location\s+/api/v1/r\s*\{(?P<blk>.*?)\}", body, re.S)
    assert loc, "no `location /api/v1/r` block on the sendlo.one vhost"
    blk = loc.group("blk")

    t = re.search(r"proxy_read_timeout\s+(\d+)(m?)s\s*;", blk)
    assert t, "`location /api/v1/r` has no explicit proxy_read_timeout (global default is 30s)"
    value = int(t.group(1)) * (60 if t.group(2) == "m" else 1)
    assert value >= _MIN_SECONDS, (
        f"proxy_read_timeout {value}s is below the {_MIN_SECONDS}s floor for the "
        "45s AI generation chain + commit"
    )
