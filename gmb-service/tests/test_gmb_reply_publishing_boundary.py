"""Static guard confirming the Google review-reply publishing boundary.

GMB-4 established: no Google reply-WRITE capability exists at all.
GMB-5 adds exactly one — `update_review_reply` — and this guard now
verifies the NARROWER, still-critical invariant: that capability is used
from exactly one place (`GmbReplyGenerationService.publish`), and nowhere
else in this codebase (in particular, never from GMB-3's review-sync code,
and never from GMB-4's generation/edit/approve code, which must remain
Google-write-free). `delete_review_reply` remains entirely unimplemented —
reserved for a possible future phase, not GMB-5's job.

Deliberately synchronous and in its own file — `test_gmb_reply_generation_
service.py`/`test_gmb_reply_publishing_service.py` set
`pytestmark = pytest.mark.asyncio` module-wide for their many async tests,
which pytest-asyncio would warn about on a sync test.
"""

import pathlib

from app.services.google_client import GoogleBusinessProfileClient

_APP_DIR = pathlib.Path(__file__).resolve().parent.parent / "app"


def test_delete_review_reply_does_not_exist():
    for name in dir(GoogleBusinessProfileClient):
        assert "delete_reply" not in name.lower()
        assert "deletereply" not in name.lower()


def test_update_review_reply_exists_exactly_once_and_is_google_business_profile_client_owned():
    assert hasattr(GoogleBusinessProfileClient, "update_review_reply")
    # Not, say, duplicated onto some other ad-hoc client class anywhere.
    matches = [p for p in _APP_DIR.rglob("*.py") if "def update_review_reply" in p.read_text(encoding="utf-8")]
    assert [m.relative_to(_APP_DIR).as_posix() for m in matches] == ["services/google_client.py"]


def test_update_review_reply_is_only_called_from_the_publishing_service():
    callers = [
        p.relative_to(_APP_DIR).as_posix()
        for p in _APP_DIR.rglob("*.py")
        if "update_review_reply(" in p.read_text(encoding="utf-8")
        and "def update_review_reply" not in p.read_text(encoding="utf-8")
    ]
    assert callers == ["services/gmb_reply_generation_service.py"]


def test_review_sync_service_never_calls_update_review_reply():
    review_sync = _APP_DIR / "services" / "review_sync_service.py"
    assert "update_review_reply" not in review_sync.read_text(encoding="utf-8")


def test_review_sync_worker_never_calls_update_review_reply():
    worker = _APP_DIR / "workers" / "review_sync_worker.py"
    assert "update_review_reply" not in worker.read_text(encoding="utf-8")
