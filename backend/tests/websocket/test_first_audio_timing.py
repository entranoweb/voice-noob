"""Time to first audio starts when the carrier is there, not when the model is.

A connect that retried for seconds must show in ``first_audio_seconds``: the
caller has been listening to silence for all of it. Runs the real endpoints on
both carriers with a model session whose connect is slow.
"""

from __future__ import annotations

import base64
from typing import Any

import pytest

from app.core.config import settings
from app.monitoring import metrics
from tests.websocket.test_call_bridge_teardown import (
    CARRIERS,
    _LiveSession,
    _session,
    inbound_call_env,  # noqa: F401
    limits,  # noqa: F401
    open_call,  # noqa: F401
    registry,  # noqa: F401
    twilio_env,  # noqa: F401
)

SLOW_CONNECT_S = 0.4


def _sample(suffix: str, provider: str) -> float:
    return (
        metrics.REGISTRY.get_sample_value(
            f"synthiq_realtime_first_audio_seconds_{suffix}",
            {"provider": provider, "tier": "premium"},
        )
        or 0.0
    )


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestFirstAudioIncludesTheModelConnect:
    @pytest.mark.asyncio
    async def test_a_slow_connect_shows_in_the_observed_time(
        self,
        open_call: Any,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "ENABLE_PROMETHEUS_METRICS", True)
        provider = open_call.carrier_name
        before = (_sample("count", provider), _sample("sum", provider))
        _LiveSession.enter_delay_s = SLOW_CONNECT_S
        delta = base64.b64encode(b"\x00" * 160).decode()

        async with open_call.call() as call:
            _session().connection.push("response.output_audio.delta", delta=delta, item_id="i1")
            await call.ws.drain(deadline_s=0.5)

        assert _sample("count", provider) == before[0] + 1
        # Opening the session took SLOW_CONNECT_S after the carrier was there;
        # measured from the bridge loop (after the connect) it would be ~0.
        assert _sample("sum", provider) - before[1] >= SLOW_CONNECT_S * 0.9
