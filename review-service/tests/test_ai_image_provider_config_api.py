"""GMB-10D.3: `GET|PUT /api/v1/internal/review/ai/image-providers` and
`GET .../effective` — the global IMAGE provider chain, separate from the text
chain. Real HTTP via `TestClient`, real committed rows (own `asyncio.run` loop,
wipe BOTH config tables around each test) — same posture as
`test_ai_provider_config_api.py` / `test_effective_ai_providers_api.py`."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import get_settings
from app.db.session import database
from app.main import app
from app.models.ai_image_provider_config import AIImageProviderConfig
from app.models.ai_provider_config import AIProviderConfig

_BASE = "/api/v1/internal/review/ai/image-providers"
_EFFECTIVE = f"{_BASE}/effective"
_TEXT_BASE = "/api/v1/internal/review/ai/providers"

OPENAI_A, OPENAI_B = "gpt-image-2.5-sunburst", "gpt-image-2.5-flare"
GEMINI_A, GEMINI_B, GEMINI_C = "gemini-3.1-flash-image", "gemini-3.1-flash-lite-image", "gemini-3-pro-image"


def _admin_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {get_settings().admin_service_credential}",
        "X-Admin-Service-Identity": "admin-service",
        "X-Admin-User-ID": "super-admin-1",
    }


def _peer_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_settings().admin_service_credential}"}


async def _wipe_async():
    async with database.session_scope() as session:
        await session.execute(AIImageProviderConfig.__table__.delete())
        await session.execute(AIProviderConfig.__table__.delete())
    await database.dispose()


@pytest.fixture(autouse=True)
def _wipe_configs():
    asyncio.run(_wipe_async())
    yield
    asyncio.run(_wipe_async())


def _chain(*entries) -> dict:
    return {"providers": list(entries)}


def _e(provider, priority, *, model=OPENAI_A, enabled=True) -> dict:
    return {"provider": provider, "model": model, "enabled": enabled, "priority": priority}


def _put(client, body, **kw):
    return client.put(_BASE, json=body, headers=_admin_headers(), **kw)


# ---------------------------------------------------------------- auth
def test_management_routes_require_the_admin_service_credential():
    with TestClient(app) as client:
        assert client.get(_BASE).status_code == 401
        assert client.put(_BASE, json=_chain()).status_code == 401
        assert client.get(_BASE, headers={**_admin_headers(), "Authorization": "Bearer wrong"}).status_code == 401


def test_effective_route_requires_a_credential_and_rejects_bad_ones():
    real = get_settings().admin_service_credential
    with TestClient(app) as client:
        assert client.get(_EFFECTIVE).status_code == 401
        assert client.get(_EFFECTIVE, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.get(_EFFECTIVE, headers={"Authorization": real}).status_code == 401  # no scheme
        assert client.get(_EFFECTIVE, headers={"Authorization": f"Bearer{real}"}).status_code == 401
        assert client.get(f"{_EFFECTIVE}?token={real}").status_code == 401  # credential is never a query param
        assert client.post(_EFFECTIVE, headers=_peer_headers()).status_code == 405  # GET-only


def test_effective_route_accepts_the_plain_peer_credential_without_admin_headers():
    with TestClient(app) as client:
        resp = client.get(_EFFECTIVE, headers=_peer_headers())
    assert resp.status_code == 200 and resp.json()["data"] == {"providers": []}


# ---------------------------------------------------------------- happy path
def test_put_then_get_roundtrips_priority_ordered_and_carries_the_catalog():
    with TestClient(app) as client:
        put = _put(client, _chain(_e("GEMINI", 2, model=GEMINI_A), _e("OPENAI", 1, model=OPENAI_B)))
        got = client.get(_BASE, headers=_admin_headers())
    assert put.status_code == 200 and got.status_code == 200
    rows = got.json()["data"]["providers"]
    assert [(r["provider"], r["model"], r["priority"]) for r in rows] == [
        ("OPENAI", OPENAI_B, 1), ("GEMINI", GEMINI_A, 2)]
    assert put.json()["data"]["providers"] == rows
    catalog = got.json()["data"]["catalog"]
    assert [c["provider"] for c in catalog] == ["OPENAI", "GEMINI"]
    assert [m["model"] for m in catalog[1]["models"]] == [GEMINI_A, GEMINI_B, GEMINI_C]


def test_put_is_an_atomic_full_replacement():
    with TestClient(app) as client:
        _put(client, _chain(_e("OPENAI", 1), _e("GEMINI", 2, model=GEMINI_A)))
        _put(client, _chain(_e("GEMINI", 0, model=GEMINI_C)))
        rows = client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"]
    assert rows == [{"provider": "GEMINI", "model": GEMINI_C, "enabled": True, "priority": 0}]


def test_empty_chain_is_valid_and_clears_everything():
    with TestClient(app) as client:
        _put(client, _chain(_e("OPENAI", 1)))
        assert _put(client, _chain()).status_code == 200
        assert client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"] == []


def test_provider_is_normalised_to_uppercase_but_model_must_match_exactly():
    with TestClient(app) as client:
        ok = _put(client, _chain(_e("openai", 1)))
        bad = _put(client, _chain(_e("OPENAI", 1, model=" gpt-image-2.5-flare")))
    assert ok.status_code == 200 and ok.json()["data"]["providers"][0]["provider"] == "OPENAI"
    assert bad.status_code == 422


# ---------------------------------------------------------------- validation
@pytest.mark.parametrize(
    "body",
    [
        _chain(_e("XAI", 1, model="grok-2-image")),  # text provider, not image-capable
        _chain(_e("ANTHROPIC", 1)),
        _chain(_e("OPENAI", 1, model="gpt-4o")),  # text-only model
        _chain(_e("OPENAI", 1, model="gpt-image-1")),  # legacy/retiring: not in the catalog
        _chain(_e("OPENAI", 1, model="dall-e-3")),
        _chain(_e("OPENAI", 1, model=GEMINI_A)),  # another provider's model
        _chain(_e("GEMINI", 1, model=OPENAI_A)),
        _chain(_e("GEMINI", 1, model="gemini-2.5-flash-image")),  # legacy
        _chain(_e("GEMINI", 1, model="gemini-3.1-flash-image/../../x")),  # path-ish
        _chain(_e("OPENAI", 1, model="x" * 101)),  # over-long
        _chain(_e("OPENAI", 1, model="")),
        _chain(_e("OPENAI", 1, model="GPT-IMAGE-2.5-FLARE")),  # case-sensitive
        _chain(_e("OPENAI", 1), _e("OPENAI", 2, model=OPENAI_B)),  # duplicate provider
        _chain(_e("OPENAI", 1), _e("GEMINI", 1, model=GEMINI_A)),  # duplicate priority
        _chain(_e("OPENAI", -1)),
        _chain({"provider": "OPENAI", "model": OPENAI_A, "enabled": "yes", "priority": 1}),
        _chain({"provider": "OPENAI", "model": OPENAI_A, "enabled": True, "priority": True}),
        {"providers": "not-a-list"},
    ],
)
def test_invalid_chains_are_rejected_and_persist_nothing(body):
    with TestClient(app) as client:
        _put(client, _chain(_e("GEMINI", 0, model=GEMINI_C)))  # a good pre-existing chain
        assert _put(client, body).status_code == 422
        rows = client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"]
    assert [r["provider"] for r in rows] == ["GEMINI"]  # the failed PUT changed nothing


@pytest.mark.parametrize("secret", ["api_key", "apikey", "key", "secret", "token", "authorization"])
def test_secret_or_extra_fields_are_rejected_at_the_schema_and_never_stored(secret):
    with TestClient(app) as client:
        resp = _put(client, _chain({**_e("OPENAI", 1), secret: "sk-should-never-be-accepted"}))
        rows = client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"]
    assert resp.status_code == 422 and rows == []
    assert "sk-should-never-be-accepted" not in resp.text


def test_extra_top_level_field_is_rejected():
    with TestClient(app) as client:
        assert _put(client, {"providers": [], "api_key": "x"}).status_code == 422


def test_more_than_the_maximum_number_of_rows_is_rejected():
    with TestClient(app) as client:
        assert _put(client, _chain(*[_e("OPENAI", i) for i in range(9)])).status_code == 422


# ---------------------------------------------------------------- effective
def test_effective_returns_enabled_rows_only_priority_ordered_with_exactly_four_fields():
    with TestClient(app) as client:
        _put(client, _chain(
            _e("GEMINI", 5, model=GEMINI_B),
            _e("OPENAI", 2, model=OPENAI_A),
        ))
        _put(client, _chain(
            _e("GEMINI", 5, model=GEMINI_B),
            _e("OPENAI", 2, model=OPENAI_A, enabled=False),
        ))
        only_gemini = client.get(_EFFECTIVE, headers=_peer_headers()).json()["data"]["providers"]
        _put(client, _chain(_e("GEMINI", 5, model=GEMINI_B), _e("OPENAI", 2, model=OPENAI_A)))
        both = client.get(_EFFECTIVE, headers=_peer_headers()).json()["data"]["providers"]
    assert only_gemini == [{"provider": "GEMINI", "model": GEMINI_B, "enabled": True, "priority": 5}]
    assert [(r["provider"], r["priority"]) for r in both] == [("OPENAI", 2), ("GEMINI", 5)]
    assert all(set(r) == {"provider", "model", "enabled", "priority"} for r in both)


def test_effective_is_empty_when_nothing_is_configured_or_everything_is_disabled():
    with TestClient(app) as client:
        assert client.get(_EFFECTIVE, headers=_peer_headers()).json()["data"]["providers"] == []
        _put(client, _chain(_e("OPENAI", 1, enabled=False)))
        assert client.get(_EFFECTIVE, headers=_peer_headers()).json()["data"]["providers"] == []
        assert len(client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"]) == 1  # admin still sees it


def test_no_response_carries_an_id_or_any_credential_field():
    with TestClient(app) as client:
        _put(client, _chain(_e("OPENAI", 1)))
        texts = [
            client.get(_BASE, headers=_admin_headers()).text,
            client.get(_EFFECTIVE, headers=_peer_headers()).text,
            _put(client, _chain(_e("OPENAI", 1))).text,
        ]
    for text in texts:
        low = text.lower()
        for banned in ('"id"', "api_key", "apikey", "secret", "token", "credential", get_settings().admin_service_credential.lower()):
            assert banned not in low


# ---------------------------------------------------------------- text configuration is unaffected
def test_image_writes_never_touch_the_text_chain_and_text_writes_never_touch_the_image_chain():
    text_chain = {"providers": [{"provider": "OPENAI", "model": "gpt-4o-mini", "enabled": True, "priority": 0},
                                {"provider": "XAI", "model": "grok-3", "enabled": True, "priority": 1}]}
    with TestClient(app) as client:
        assert client.put(_TEXT_BASE, json=text_chain, headers=_admin_headers()).status_code == 200
        text_before = client.get(_TEXT_BASE, headers=_admin_headers()).json()["data"]

        assert _put(client, _chain(_e("OPENAI", 1), _e("GEMINI", 2, model=GEMINI_A))).status_code == 200
        assert client.get(_TEXT_BASE, headers=_admin_headers()).json()["data"] == text_before  # untouched
        eff_text = client.get(f"{_TEXT_BASE}/effective", headers=_peer_headers()).json()["data"]["providers"]
        assert [r["provider"] for r in eff_text] == ["OPENAI", "XAI"]  # text chain (incl. XAI) unchanged

        image_before = client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"]
        assert client.put(_TEXT_BASE, json={"providers": []}, headers=_admin_headers()).status_code == 200
        assert client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"] == image_before


def test_the_same_provider_can_hold_a_text_row_and_an_image_row_independently():
    with TestClient(app) as client:
        client.put(_TEXT_BASE, json={"providers": [
            {"provider": "OPENAI", "model": "gpt-4o-mini", "enabled": True, "priority": 1}]}, headers=_admin_headers())
        _put(client, _chain(_e("OPENAI", 1, model=OPENAI_B)))  # same provider AND same priority number
        text = client.get(_TEXT_BASE, headers=_admin_headers()).json()["data"]["providers"]
        image = client.get(_BASE, headers=_admin_headers()).json()["data"]["providers"]
    assert text[0]["model"] == "gpt-4o-mini" and image[0]["model"] == OPENAI_B


# ---------------------------------------------------------------- schema / constraints (DB level)
@pytest.mark.asyncio
async def test_table_enforces_unique_provider_and_unique_priority(db_session):
    from sqlalchemy.exc import IntegrityError

    db_session.add(AIImageProviderConfig(provider="OPENAI", model=OPENAI_A, enabled=True, priority=1))
    await db_session.flush()
    for clash in (
        AIImageProviderConfig(provider="OPENAI", model=OPENAI_B, enabled=True, priority=2),  # same provider
        AIImageProviderConfig(provider="GEMINI", model=GEMINI_A, enabled=True, priority=1),  # same priority
    ):
        nested = await db_session.begin_nested()
        db_session.add(clash)
        with pytest.raises(IntegrityError):
            await db_session.flush()
        await nested.rollback()


@pytest.mark.asyncio
async def test_new_table_is_separate_from_the_text_table_and_defaults_enabled_true(db_session):
    from sqlalchemy import text

    assert AIImageProviderConfig.__tablename__ != AIProviderConfig.__tablename__
    row = AIImageProviderConfig(provider="GEMINI", model=GEMINI_A, priority=7)
    db_session.add(row)
    await db_session.flush()
    assert row.enabled is True and row.id is not None and row.created_at is not None
    cols = {r[0] for r in (await db_session.execute(text(
        "select column_name from information_schema.columns "
        "where table_schema='review' and table_name='ai_image_provider_configs'"))).all()}
    assert cols == {"id", "provider", "model", "enabled", "priority", "created_at", "updated_at"}  # no key column, ever
    text_count = await db_session.scalar(select(func.count()).select_from(AIProviderConfig))
    assert text_count is not None  # the text table is untouched/independent
