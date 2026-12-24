"""Tests for `parse_comment_events` against a fixture payload shaped like
Meta's documented Instagram webhook format — not real Meta traffic (see
that module's docstring for why).
"""

import pytest

from app.services.payload_parser import (
    parse_comment_events,
    parse_message_events,
    parse_postback_events,
    parse_whatsapp_message_events,
    parse_whatsapp_status_events,
)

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


WHATSAPP_TEXT_MESSAGE_PAYLOAD = {
    "object": "whatsapp_business_account",
    "entry": [
        {
            "id": "waba-123",
            "changes": [
                {
                    "field": "messages",
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550001111", "phone_number_id": "phone-abc"},
                        "contacts": [{"profile": {"name": "Jane Doe"}, "wa_id": "15559998888"}],
                        "messages": [
                            {
                                "from": "15559998888",
                                "id": "wamid.HBg=text1",
                                "timestamp": "1700000000",
                                "type": "text",
                                "text": {"body": "Hi, is this available?"},
                            }
                        ],
                    },
                }
            ],
        }
    ],
}

WHATSAPP_IMAGE_MESSAGE_PAYLOAD = {
    "object": "whatsapp_business_account",
    "entry": [
        {
            "id": "waba-123",
            "changes": [
                {
                    "field": "messages",
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550001111", "phone_number_id": "phone-abc"},
                        "contacts": [{"profile": {"name": "Jane Doe"}, "wa_id": "15559998888"}],
                        "messages": [
                            {
                                "from": "15559998888",
                                "id": "wamid.HBg=image1",
                                "timestamp": "1700000001",
                                "type": "image",
                                "image": {"id": "media-id-1", "mime_type": "image/jpeg"},
                            }
                        ],
                    },
                }
            ],
        }
    ],
}

WHATSAPP_STATUS_ONLY_PAYLOAD = {
    "object": "whatsapp_business_account",
    "entry": [
        {
            "id": "waba-123",
            "changes": [
                {
                    "field": "messages",
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550001111", "phone_number_id": "phone-abc"},
                        "statuses": [
                            {"id": "wamid.HBg=text1", "status": "delivered", "timestamp": "1700000005", "recipient_id": "15559998888"}
                        ],
                    },
                }
            ],
        }
    ],
}

WHATSAPP_MALFORMED_TIMESTAMP_PAYLOAD = {
    "object": "whatsapp_business_account",
    "entry": [
        {
            "id": "waba-123",
            "changes": [
                {
                    "field": "messages",
                    "value": {
                        "metadata": {"phone_number_id": "phone-abc"},
                        "messages": [
                            {
                                "from": "15559998888",
                                "id": "wamid.HBg=bad-ts",
                                "timestamp": "not-a-number",
                                "type": "text",
                                "text": {"body": "hello"},
                            }
                        ],
                    },
                }
            ],
        }
    ],
}


def test_parses_single_whatsapp_text_message():
    parsed = parse_whatsapp_message_events(WHATSAPP_TEXT_MESSAGE_PAYLOAD)

    assert len(parsed) == 1
    message = parsed[0]
    assert message.meta_field == "whatsapp_messages"
    assert message.phone_number_id == "phone-abc"
    assert message.contact_wa_id == "15559998888"
    assert message.contact_name == "Jane Doe"
    assert message.wa_message_id == "wamid.HBg=text1"
    assert message.message_type == "text"
    assert message.message_text == "Hi, is this available?"
    assert message.message_timestamp is not None
    assert message.message_timestamp.year == 2023


def test_non_text_message_type_is_recorded_without_text_body():
    """Unsupported/rich-media types must not fail the whole webhook — they
    are still recorded (id, sender, type) with `message_text=None`, per the
    'ignore unsupported event types safely' requirement.
    """
    parsed = parse_whatsapp_message_events(WHATSAPP_IMAGE_MESSAGE_PAYLOAD)

    assert len(parsed) == 1
    message = parsed[0]
    assert message.message_type == "image"
    assert message.message_text is None
    assert message.wa_message_id == "wamid.HBg=image1"


def test_status_only_change_is_not_parsed_as_a_message():
    """`value.statuses[]` (delivery/read receipts) is a later phase's scope
    — a change carrying only `statuses`, no `messages`, must not be
    misparsed into a message with null fields."""
    assert parse_whatsapp_message_events(WHATSAPP_STATUS_ONLY_PAYLOAD) == []


def test_malformed_timestamp_does_not_raise_and_yields_none_timestamp():
    parsed = parse_whatsapp_message_events(WHATSAPP_MALFORMED_TIMESTAMP_PAYLOAD)

    assert len(parsed) == 1
    assert parsed[0].message_timestamp is None
    assert parsed[0].message_text == "hello"


def test_whatsapp_parser_ignores_instagram_comment_shaped_payload():
    """No `object`-field branching exists in the parser — it's structurally
    impossible for an Instagram comment payload to be misparsed as a
    WhatsApp message, since Instagram comments use `field=='comments'`."""
    assert parse_whatsapp_message_events(SINGLE_COMMENT_PAYLOAD) == []


def test_whatsapp_parser_ignores_instagram_message_shaped_payload():
    """Instagram DMs live at `entry[].messaging[]`, not
    `entry[].changes[].value.messages[]` — structurally disjoint."""
    assert parse_whatsapp_message_events(SINGLE_MESSAGE_PAYLOAD) == []


def test_empty_payload_returns_empty_whatsapp_message_list():
    assert parse_whatsapp_message_events({}) == []


# ----------------------------------------------------------------------
# WhatsApp delivery/read/failure status events (Phase 1C)
# ----------------------------------------------------------------------

WHATSAPP_DELIVERED_STATUS_PAYLOAD = {
    "object": "whatsapp_business_account",
    "entry": [
        {
            "id": "waba-123",
            "changes": [
                {
                    "field": "messages",
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"phone_number_id": "phone-abc"},
                        "statuses": [
                            {
                                "id": "wamid.outbound-1",
                                "status": "delivered",
                                "timestamp": "1700000010",
                                "recipient_id": "15559998888",
                            }
                        ],
                    },
                }
            ],
        }
    ],
}

WHATSAPP_FAILED_STATUS_PAYLOAD = {
    "object": "whatsapp_business_account",
    "entry": [
        {
            "id": "waba-123",
            "changes": [
                {
                    "field": "messages",
                    "value": {
                        "metadata": {"phone_number_id": "phone-abc"},
                        "statuses": [
                            {
                                "id": "wamid.outbound-2",
                                "status": "failed",
                                "timestamp": "1700000020",
                                "recipient_id": "15559998888",
                                "errors": [{"code": 131047, "title": "Re-engagement message"}],
                            }
                        ],
                    },
                }
            ],
        }
    ],
}


def test_parses_single_delivered_status():
    parsed = parse_whatsapp_status_events(WHATSAPP_DELIVERED_STATUS_PAYLOAD)

    assert len(parsed) == 1
    status = parsed[0]
    assert status.meta_field == "whatsapp_statuses"
    assert status.phone_number_id == "phone-abc"
    assert status.wa_message_id == "wamid.outbound-1"
    assert status.status == "delivered"
    assert status.status_timestamp is not None
    assert status.failed_reason is None


def test_parses_failed_status_with_error_reason():
    parsed = parse_whatsapp_status_events(WHATSAPP_FAILED_STATUS_PAYLOAD)

    assert len(parsed) == 1
    status = parsed[0]
    assert status.status == "failed"
    assert status.failed_reason == "Re-engagement message"


def test_status_parser_ignores_message_only_change():
    """The mirror image of `test_status_only_change_is_not_parsed_as_a_message`
    — a `changes[]` item carrying only `messages`, no `statuses`, must not
    be misparsed into a status."""
    assert parse_whatsapp_status_events(WHATSAPP_TEXT_MESSAGE_PAYLOAD) == []


def test_status_parser_ignores_instagram_shaped_payloads():
    assert parse_whatsapp_status_events(SINGLE_COMMENT_PAYLOAD) == []
    assert parse_whatsapp_status_events(SINGLE_MESSAGE_PAYLOAD) == []


def test_empty_payload_returns_empty_whatsapp_status_list():
    assert parse_whatsapp_status_events({}) == []


def test_multiple_statuses_in_one_batch():
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba-123",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "metadata": {"phone_number_id": "phone-abc"},
                            "statuses": [
                                {"id": "wamid.a", "status": "sent", "timestamp": "1700000001"},
                                {"id": "wamid.a", "status": "delivered", "timestamp": "1700000002"},
                            ],
                        },
                    }
                ],
            }
        ],
    }

    parsed = parse_whatsapp_status_events(payload)

    assert [(s.wa_message_id, s.status) for s in parsed] == [("wamid.a", "sent"), ("wamid.a", "delivered")]


def _identities(messages: list, contacts: list) -> list[tuple]:
    value = {"metadata": {"phone_number_id": "phone-abc"}, "contacts": contacts, "messages": messages}
    payload = {"entry": [{"id": "waba", "changes": [{"field": "messages", "value": value}]}]}
    return [
        (m.contact_user_id, m.contact_wa_id, m.contact_username, m.contact_name)
        for m in parse_whatsapp_message_events(payload)
    ]


@pytest.mark.parametrize(
    "message, contact, expected",
    [
        ({"from": "1555", "from_user_id": "US.1"}, {"wa_id": "1555", "user_id": "US.1", "profile": {"name": "Jane"}},
         ("US.1", "1555", None, "Jane")),
        ({"from_user_id": "US.1"}, {"user_id": "US.1", "profile": {"name": "Jane", "username": "jane.d"}},
         ("US.1", None, "jane.d", "Jane")),
        ({"from_user_id": "US.1"}, {"user_id": "US.1", "wa_id": "1555"}, ("US.1", "1555", None, None)),
        ({"from": "1555"}, {"wa_id": "1555", "user_id": "US.1"}, ("US.1", "1555", None, None)),
        ({"from": "1555", "from_user_id": "US.1"}, {"wa_id": "1555", "profile": {"name": "Jane"}},
         ("US.1", "1555", None, "Jane")),
        # Somebody else's entry is never used, whatever it is missing.
        ({"from": "1555", "from_user_id": "US.1"}, {"wa_id": "1555", "user_id": "US.2", "profile": {"name": "Eve"}},
         ("US.1", "1555", None, None)),
        ({"from_user_id": "US.1"}, {"profile": {"name": "Eve"}}, ("US.1", None, None, None)),
        ({}, {"user_id": "US.2", "wa_id": "1555", "profile": {"name": "Eve"}}, (None, None, None, None)),
        ({"from": "", "from_user_id": " "}, {"wa_id": "", "user_id": ""}, (None, None, None, None)),
        ({"from_user_id": "US.1"}, {"user_id": "US.1", "profile": None}, ("US.1", None, None, None)),
    ],
)
def test_who_sent_a_whatsapp_message(message, contact, expected):
    assert _identities([{"id": "wamid.1", "type": "text", "text": {"body": "hi"}, **message}], [contact]) == [expected]


def test_customers_without_a_number_in_one_webhook_are_told_apart():
    users = ("US.1", "US.2")
    assert _identities(
        [{"id": f"wamid.{user}", "from_user_id": user, "type": "image"} for user in users],
        [{"user_id": user, "profile": {"username": f"name.{user}"}} for user in reversed(users)],
    ) == [(user, None, f"name.{user}", None) for user in users]
