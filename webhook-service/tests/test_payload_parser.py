"""Tests for `parse_comment_events` against a fixture payload shaped like
Meta's documented Instagram webhook format — not real Meta traffic (see
that module's docstring for why).
"""

from app.services.payload_parser import parse_comment_events, parse_message_events, parse_postback_events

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


SINGLE_MESSAGE_PAYLOAD = {
    "object": "instagram",
    "entry": [
        {
            "id": "17841400000000000",
            "time": 1700000000,
            "messaging": [
                {
                    "sender": {"id": "12345678901234567"},
                    "recipient": {"id": "17841400000000000"},
                    "timestamp": 1700000000,
                    "message": {"mid": "mid.123", "text": "yes please"},
                }
            ],
        }
    ],
}

ECHO_MESSAGE_PAYLOAD = {
    "object": "instagram",
    "entry": [
        {
            "id": "17841400000000000",
            "time": 1700000000,
            "messaging": [
                {
                    "sender": {"id": "17841400000000000"},
                    "recipient": {"id": "12345678901234567"},
                    "timestamp": 1700000000,
                    "message": {"mid": "mid.echo", "text": "here's your guide!", "is_echo": True},
                }
            ],
        }
    ],
}


def test_parses_single_message():
    parsed = parse_message_events(SINGLE_MESSAGE_PAYLOAD)

    assert len(parsed) == 1
    message = parsed[0]
    assert message.instagram_user_id == "17841400000000000"
    assert message.sender_instagram_id == "12345678901234567"
    assert message.message_id == "mid.123"
    assert message.message_text == "yes please"
    assert message.meta_field == "messages"


def test_ignores_echo_messages():
    assert parse_message_events(ECHO_MESSAGE_PAYLOAD) == []


READ_RECEIPT_PAYLOAD = {
    "object": "instagram",
    "entry": [
        {
            "id": "17841400000000000",
            "time": 1700000000,
            "messaging": [
                {
                    "sender": {"id": "12345678901234567"},
                    "recipient": {"id": "17841400000000000"},
                    "timestamp": 1700000000,
                    "read": {"mid": "mid.something"},
                }
            ],
        }
    ],
}


def test_ignores_read_receipts():
    """A real live test caught this: a read receipt has no `message` object
    at all (just `read`), and was previously misparsed into a `ParsedMessage`
    with null id/text — which falsely resumed a WAIT_FOR_MESSAGE step that
    was only waiting for an actual reply.
    """
    assert parse_message_events(READ_RECEIPT_PAYLOAD) == []


def test_message_parser_ignores_comment_shaped_payload():
    assert parse_message_events(SINGLE_COMMENT_PAYLOAD) == []


def test_comment_parser_ignores_message_shaped_payload():
    assert parse_comment_events(SINGLE_MESSAGE_PAYLOAD) == []


def test_empty_payload_returns_empty_message_list():
    assert parse_message_events({}) == []


POSTBACK_PAYLOAD = {
    "object": "instagram",
    "entry": [
        {
            "id": "17841400000000000",
            "time": 1700000000,
            "messaging": [
                {
                    "sender": {"id": "12345678901234567"},
                    "recipient": {"id": "17841400000000000"},
                    "timestamp": 1700000000,
                    "postback": {
                        "mid": "mid.postback1",
                        "title": "I've Followed You",
                        "payload": "confirm_follow",
                    },
                }
            ],
        }
    ],
}


def test_parses_single_postback():
    parsed = parse_postback_events(POSTBACK_PAYLOAD)

    assert len(parsed) == 1
    postback = parsed[0]
    assert postback.instagram_user_id == "17841400000000000"
    assert postback.sender_instagram_id == "12345678901234567"
    assert postback.postback_mid == "mid.postback1"
    assert postback.postback_title == "I've Followed You"
    assert postback.postback_payload == "confirm_follow"
    assert postback.meta_field == "messaging_postbacks"


def test_postback_parser_ignores_message_shaped_payload():
    assert parse_postback_events(SINGLE_MESSAGE_PAYLOAD) == []


def test_postback_parser_ignores_read_receipts():
    assert parse_postback_events(READ_RECEIPT_PAYLOAD) == []


def test_message_parser_ignores_postback_shaped_payload():
    assert parse_message_events(POSTBACK_PAYLOAD) == []


def test_empty_payload_returns_empty_postback_list():
    assert parse_postback_events({}) == []
