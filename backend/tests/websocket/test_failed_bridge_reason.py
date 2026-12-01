"""A call whose model could not be reached says why on its record.

The row used to end ``failed`` with an empty ``termination_reason``: the cause
(a refused key, a provider outage) was in the log and nowhere a person looks.
The embed widget got a bare "Internal error" for the same failures. The
reasons recorded are short, fixed words; the provider's body and the key are
never copied anywhere.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, ClassVar, Self
from unittest.mock import AsyncMock

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from app.api import embed
from app.core.embed_session import DIRECT, mint_embed_session
from app.main import app
from app.models.call_record import CallStatus
from app.services.gpt_realtime import RealtimeConnectError
from tests.unit.test_realtime_handshake_retry import _FakeConnect, _session
from tests.websocket.asgi_ws import ASGIWebSocketClient
from tests.websocket.test_browser_socket_auth import env  # noqa: F401
from tests.websocket.test_call_bridge_teardown import (
    CARRIERS,
    _carrier_closed,
    _LiveSession,
    inbound_call_env,  # noqa: F401
    limits,  # noqa: F401
    open_call,  # noqa: F401
    registry,  # noqa: F401
    twilio_env,  # noqa: F401
)
from tests.websocket.test_call_record_on_stream_end import qa_triggers  # noqa: F401

if TYPE_CHECKING:
    import uuid


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestAFailedBridgeRecordsItsReason:
    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (RealtimeConnectError("invalid_api_key", 401), "provider_auth_failed"),
            (RealtimeConnectError("handshake_http_403", 403), "provider_auth_failed"),
            (RealtimeConnectError("rate_limit_exceeded", 429), "provider_unavailable"),
            (RealtimeConnectError("connect_error", None), "provider_unavailable"),
            (RuntimeError("sk-secret-do-not-record"), "pipeline_error"),
        ],
    )
    @pytest.mark.asyncio
    async def test_the_reason_is_on_the_row(
        self,
        open_call: Any,  # noqa: F811
        qa_triggers: list[uuid.UUID],  # noqa: F811
        error: Exception,
        reason: str,
    ) -> None:
        _LiveSession.fail_on_enter = True
        _LiveSession.enter_error = error
        async with open_call.call() as call:
            await _carrier_closed(call, deadline_s=3.0)
        await asyncio.sleep(0.2)

        record = await open_call.record()
        assert record.status == CallStatus.FAILED.value
        assert record.termination_reason == reason
        assert qa_triggers == []


class _RejectingSession:
    """A model session whose provider refuses the workspace's key."""

    error: ClassVar[Exception]

    def __init__(self, **_: Any) -> None:
        return None

    async def __aenter__(self) -> Self:
        raise type(self).error

    async def __aexit__(self, *_: object) -> None:
        return None


async def _embed_error(env: dict[str, Any], error: Exception) -> dict[str, Any]:  # noqa: F811
    _RejectingSession.error = error
    token = mint_embed_session(agent_id=str(env["agent"].id), site=DIRECT).token
    async with ASGIWebSocketClient(
        app, f"/ws/public/embed/{env['agent'].public_id}", query_string=f"session={token}"
    ) as ws:
        message = await asyncio.wait_for(ws.receive_json(), timeout=3.0)
    assert message is not None
    return message


class TestEmbedTellsTheBrowserWhyInASafeWay:
    @pytest.mark.parametrize(
        ("error", "text"),
        [
            (
                RealtimeConnectError("invalid_api_key", 401),
                "The voice provider refused this workspace's API key",
            ),
            (
                RealtimeConnectError("rate_limit_exceeded", 429),
                "The voice provider is unavailable right now",
            ),
            (RuntimeError("sk-secret-do-not-send"), "Internal error"),
        ],
    )
    @pytest.mark.asyncio
    async def test_the_error_is_a_fixed_class_never_the_provider_text(
        self,
        env: dict[str, Any],  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        error: Exception,
        text: str,
    ) -> None:
        monkeypatch.setattr(embed, "GPTRealtimeSession", _RejectingSession)
        message = await _embed_error(env, error)
        assert message == {"type": "error", "error": text}


class TestAKeyRefusedAfterTheUpgradeIsAConnectError:
    """What OpenAI really does with a bad key.

    The handshake succeeds; the provider then closes the socket with 3000 and
    ``invalid_request_error.invalid_api_key`` while the session is configured.
    That used to escape as a bare ``ConnectionClosedError``, which no handler
    recognised and which was recorded as nothing.
    """

    @staticmethod
    def _closed(code: int, reason: str) -> ConnectionClosedError:
        return ConnectionClosedError(Close(code, reason), Close(code, reason), True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("reason", "code", "key_refused"),
        [
            ("invalid_request_error.invalid_api_key", "invalid_api_key", True),
            ("server_error.overloaded", "overloaded", False),
            ("not a word", "ws_closed_during_setup", False),
            ("", "ws_closed_during_setup", False),
        ],
    )
    async def test_the_close_becomes_a_realtime_connect_error(
        self, reason: str, code: str, key_refused: bool
    ) -> None:
        session = _session(_FakeConnect(["ok"]))
        session._configure_session = AsyncMock(  # type: ignore[method-assign]
            side_effect=self._closed(3000, reason)
        )

        with pytest.raises(RealtimeConnectError) as raised:
            await session._connect_realtime_api()

        assert raised.value.code == code
        assert raised.value.key_refused is key_refused
