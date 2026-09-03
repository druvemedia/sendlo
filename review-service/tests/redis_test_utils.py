import re

from app.core.config import get_settings

_DB_INDEX_RE = re.compile(r"(/)(\d+)$")


def isolated_redis_url() -> str:
    url = get_settings().redis_url
    return _DB_INDEX_RE.sub(r"\g<1>15", url) if _DB_INDEX_RE.search(url) else f"{url.rstrip('/')}/15"
