"""Pure unit tests for `compute_content_hash` — no DB/Redis/RabbitMQ."""

from app.services.workflow_service import compute_content_hash


def test_deterministic_regardless_of_dict_key_order():
    a = compute_content_hash(automation_id="a1", version=1, steps=[{"step_order": 0, "step_type": "SEND_DM"}])
    b = compute_content_hash(automation_id="a1", version=1, steps=[{"step_type": "SEND_DM", "step_order": 0}])
    assert a == b


def test_changes_when_steps_change():
    a = compute_content_hash(automation_id="a1", version=1, steps=[{"step_order": 0}])
    b = compute_content_hash(automation_id="a1", version=1, steps=[{"step_order": 1}])
    assert a != b


def test_changes_when_version_changes():
    a = compute_content_hash(automation_id="a1", version=1, steps=[{"step_order": 0}])
    b = compute_content_hash(automation_id="a1", version=2, steps=[{"step_order": 0}])
    assert a != b


def test_changes_when_automation_id_changes():
    a = compute_content_hash(automation_id="a1", version=1, steps=[{"step_order": 0}])
    b = compute_content_hash(automation_id="a2", version=1, steps=[{"step_order": 0}])
    assert a != b


def test_is_a_sha256_hex_digest():
    result = compute_content_hash(automation_id="a1", version=1, steps=[])
    assert len(result) == 64
    int(result, 16)  # raises ValueError if not valid hex
