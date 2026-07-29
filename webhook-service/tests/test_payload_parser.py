"""Tests for `parse_comment_events` against a fixture payload shaped like
Meta's documented Instagram webhook format — not real Meta traffic (see
that module's docstring for why).
"""

from app.services.payload_parser import parse_comment_events

SINGLE_COMMENT_PAYLOAD = {
    "object": "instagram",
    "entry": [
        {
            "id": "17841400000000000",
            "time": 1700000000,
            "changes": [
                {
                    "field": "comments",
                    "value": {
                        "id": "17865799348089123",
                        "text": "link",
                        "from": {"id": "12345678901234567", "username": "a_fan"},
                        "media": {"id": "17900000000000000", "media_product_type": "FEED"},
                    },
                }
            ],
        }
    ],
}

BATCHED_PAYLOAD = {
    "object": "instagram",
    "entry": [
        {
            "id": "page-1",
            "time": 1700000000,
            "changes": [
                {
                    "field": "comments",
                    "value": {"id": "comment-a", "text": "link", "from": {"id": "user-a"}, "media": {"id": "media-a"}},
                },
                {
                    "field": "comments",
                    "value": {"id": "comment-b", "text": "LINK please", "from": {"id": "user-b"}, "media": {"id": "media-a"}},
                },
            ],
        },
        {
            "id": "page-2",
            "time": 1700000001,
            "changes": [
                {
                    "field": "comments",
                    "value": {"id": "comment-c", "text": "nice post", "from": {"id": "user-c"}, "media": {"id": "media-b"}},
                }
            ],
        },
    ],
}

IGNORED_FIELD_PAYLOAD = {
    "object": "instagram",
    "entry": [
        {
            "id": "page-1",
            "time": 1700000000,
            "changes": [{"field": "mentions", "value": {"comment_id": "irrelevant"}}],
        }
    ],
}


def test_parses_single_comment():
    parsed = parse_comment_events(SINGLE_COMMENT_PAYLOAD)

    assert len(parsed) == 1
    comment = parsed[0]
    assert comment.instagram_user_id == "17841400000000000"
    assert comment.comment_id == "17865799348089123"
    assert comment.media_id == "17900000000000000"
    assert comment.commenter_instagram_id == "12345678901234567"
    assert comment.comment_text == "link"
    assert comment.meta_field == "comments"


def test_parses_multiple_entries_and_changes_in_one_batch():
    parsed = parse_comment_events(BATCHED_PAYLOAD)

    assert len(parsed) == 3
    assert [c.comment_id for c in parsed] == ["comment-a", "comment-b", "comment-c"]
    assert [c.instagram_user_id for c in parsed] == ["page-1", "page-1", "page-2"]


def test_ignores_non_comment_fields():
    parsed = parse_comment_events(IGNORED_FIELD_PAYLOAD)
    assert parsed == []


def test_empty_payload_returns_empty_list():
    assert parse_comment_events({}) == []
