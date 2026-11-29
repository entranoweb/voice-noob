"""The embed socket offers and runs exactly the tools the owner selected.

The owner's granular selection (``enabled_tool_ids``) applies on a phone call.
The public widget must honour it too: a visitor's speech can steer the model to
any name, so the allow-list the session enforces has to be the owner's.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.gpt_realtime import GPTRealtimeSession
from app.services.tools.registry import ToolRegistry
from tests.websocket.test_browser_socket_auth import env  # noqa: F401
from tests.websocket.test_embed_db_session_scope import _connect, fake_model  # noqa: F401


@pytest.mark.asyncio
async def test_embed_session_gets_the_owners_granular_tool_selection(
    env: dict[str, Any],  # noqa: F811
    fake_model: Any,  # noqa: F811
    test_engine: Any,
) -> None:
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        agent = await session.get(type(env["agent"]), env["agent"].id)
        assert agent is not None
        agent.embed_settings = {"allow_tools": True}
        agent.enabled_tools = ["crm"]
        agent.enabled_tool_ids = {"crm": ["check_availability"]}
        await session.commit()

    async with _connect(env) as ws:
        assert (await ws.receive_json() or {}).get("type") == "session.ready"

    config = fake_model.kwargs[0]["agent_config"]
    assert config["enabled_tool_ids"] == {"crm": ["check_availability"]}


@pytest.mark.asyncio
async def test_a_tool_the_owner_did_not_select_is_refused_and_nothing_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[str] = []

    async def _execute(self: ToolRegistry, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(name)
        return {"success": True}

    monkeypatch.setattr(ToolRegistry, "execute_tool", _execute)

    session = GPTRealtimeSession.__new__(GPTRealtimeSession)
    session.agent_config = {
        "enabled_tools": ["crm"],
        "enabled_tool_ids": {"crm": ["check_availability"]},
    }
    session._allowed_tool_names = None
    session.tool_registry = ToolRegistry(db=None, user_id=1)  # type: ignore[arg-type]
    import structlog

    session.logger = structlog.get_logger()

    result = await asyncio.wait_for(
        session.handle_tool_call({"name": "create_contact", "arguments": {}}), timeout=5
    )
    assert result["success"] is False
    assert ran == []
