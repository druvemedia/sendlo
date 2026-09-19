"""GMB-4: static guard confirming the Google publishing boundary — no
`updateReply`/`deleteReply` (or any other Google reply-write capability)
exists anywhere in `GoogleBusinessProfileClient`. Publishing an approved
reply to Google is GMB-5's job, not GMB-4's.

Deliberately synchronous and in its own file — `test_gmb_reply_generation_
service.py` sets `pytestmark = pytest.mark.asyncio` module-wide for its
many async tests, which pytest-asyncio would warn about on a sync test.
"""

from app.services.google_client import GoogleBusinessProfileClient


def test_no_google_reply_write_methods_exist_anywhere_in_the_client():
    for name in dir(GoogleBusinessProfileClient):
        assert "update_reply" not in name.lower()
        assert "delete_reply" not in name.lower()
        assert "updatereply" not in name.lower()
        assert "deletereply" not in name.lower()
