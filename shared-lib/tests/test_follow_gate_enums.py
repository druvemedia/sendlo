"""Pins `FollowCheckStatus`'s exact member set. `FOLLOWING` is the only
value a caller may ever treat as "deliver gated content" — a new member
added here without updating every caller's allow-list logic is exactly the
bug class `sendlo_shared.enums.follow_gate`'s module docstring warns about,
so this test exists to force a conscious review of `resume_follow_gate`
(instagram-service) whenever the member set changes.
"""

from sendlo_shared.enums import FollowCheckStatus


def test_follow_check_status_has_the_expected_members():
    assert {member.value for member in FollowCheckStatus} == {
        "FOLLOWING",
        "NOT_FOLLOWING",
        "CONSENT_REQUIRED",
        "RATE_LIMITED",
        "TEMPORARY_ERROR",
        "UNKNOWN",
    }


def test_step_type_includes_follow_gate():
    from sendlo_shared.enums import StepType

    assert StepType.FOLLOW_GATE == "FOLLOW_GATE"
