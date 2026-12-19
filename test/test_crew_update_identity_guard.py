"""Identity guards for binding-only updates and avatar staging."""

import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from kiro_crew.config.loader import KiroCrewAgentConfig, KiroCrewConfig
from kiro_crew.dashboard.handlers.undo_identity_guard import (
    REQ_CARD_UNDO_CREWMATE_EXPECT,
    UNDO_IDENTITY_CHANGED_CODE,
    UNDO_IDENTITY_CHANGED_MESSAGE,
)

_MEMBER_ID = "live-member"
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64 + b"\x00\x00\x00\x00IEND\xaeB`\x82"
_CASES = [
    pytest.param(_MEMBER_ID, 200, id="matching"),
    pytest.param("previous-member", 409, id="mismatch"),
    pytest.param(None, 200, id="absent"),
    pytest.param("", 200, id="empty"),
]


@pytest.fixture(autouse=True)
def _seed_owner(_floor_monkeypatch):
    _floor_monkeypatch.setattr(
        "kiro_crew.dashboard.handlers.source_providers.is_owner_dashboard_request",
        lambda request: True,
    )
    cfg = KiroCrewConfig.load()
    cfg.agents["existing"] = KiroCrewAgentConfig(kiro_agent="kirocrew", member_id=_MEMBER_ID)
    cfg.default_agent = "existing"
    cfg.save()


def _app(expected):
    from kiro_crew.dashboard.handlers import (
        api_kirocrew_agent_avatar_upload,
        api_kirocrew_agent_update,
    )

    @web.middleware
    async def arm_identity(request, handler):
        if expected is not None:
            request[REQ_CARD_UNDO_CREWMATE_EXPECT] = expected
        return await handler(request)

    app = web.Application(middlewares=[arm_identity])
    app.router.add_put("/api/agents/{name}", api_kirocrew_agent_update)
    app.router.add_post("/api/agents/{name}/avatar", api_kirocrew_agent_avatar_upload)
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("expected,status", _CASES)
async def test_binding_identity_guard(expected, status):
    async with TestClient(TestServer(_app(expected))) as client:
        response = await client.put("/api/agents/existing", json={"kiro_agent": "oncall"})
        assert response.status == status, await response.text()
        body = await response.json()
    if status == 409:
        assert body == {
            "error": UNDO_IDENTITY_CHANGED_MESSAGE,
            "code": UNDO_IDENTITY_CHANGED_CODE,
        }
    else:
        assert body["ok"] is True
    saved = KiroCrewConfig.load().agents["existing"]
    assert saved.kiro_agent == ("kirocrew" if status == 409 else "oncall")
    assert saved.member_id == _MEMBER_ID


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expected,status",
    [
        pytest.param(_MEMBER_ID, 409, id="armed"),
        pytest.param(None, 200, id="absent"),
        pytest.param("", 200, id="empty"),
    ],
)
async def test_binding_identity_is_checked_under_the_rebind_lock(monkeypatch, expected, status):
    """A crew recreated under the same name after the handler's own checks, but
    before the rebind takes its cross-process lock, is refused, not rebound."""
    from kiro_crew.dashboard.handlers import agents as facade

    original = facade._rebind_crew_locked

    def recreated_first(*args, **kwargs):
        cfg = KiroCrewConfig.load()
        cfg.agents["existing"] = KiroCrewAgentConfig(kiro_agent="kirocrew", member_id="replacement")
        cfg.save()
        return original(*args, **kwargs)

    monkeypatch.setattr(facade, "_rebind_crew_locked", recreated_first)
    async with TestClient(TestServer(_app(expected))) as client:
        response = await client.put("/api/agents/existing", json={"kiro_agent": "oncall"})
        assert response.status == status, await response.text()
        body = await response.json()
    if status == 409:
        assert body == {
            "error": UNDO_IDENTITY_CHANGED_MESSAGE,
            "code": UNDO_IDENTITY_CHANGED_CODE,
        }
    saved = KiroCrewConfig.load().agents["existing"]
    assert saved.kiro_agent == ("kirocrew" if status == 409 else "oncall")
    assert saved.member_id == "replacement"


@pytest.mark.asyncio
@pytest.mark.parametrize("expected,status", _CASES)
async def test_avatar_identity_guard(expected, status):
    from kiro_crew.dashboard.handlers.agents import _pending_avatar_path

    form = FormData()
    form.add_field("file", _PNG, filename="face.png", content_type="image/png")
    async with TestClient(TestServer(_app(expected))) as client:
        response = await client.post("/api/agents/existing/avatar", data=form)
        assert response.status == status, await response.text()
        body = await response.json()
    pending = _pending_avatar_path("existing")
    if status == 409:
        assert body == {
            "error": UNDO_IDENTITY_CHANGED_MESSAGE,
            "code": UNDO_IDENTITY_CHANGED_CODE,
        }
        assert pending is None
    else:
        assert body["ok"] is True and body["staged"] is True
        assert pending is not None
        assert pending.read_bytes() == _PNG
    saved = KiroCrewConfig.load().agents["existing"]
    assert saved.avatar == {}
    assert saved.member_id == _MEMBER_ID
