"""Browser (WebRTC) sessions use their own caller-transcription model.

OpenAI documents `gpt-transcribe` for "committed turns in Realtime sessions over
WebSocket" and says that workflow "requires a WebSocket connection", so the
phone bridge keeps it and sessions the browser connects to over WebRTC read
OPENAI_REALTIME_WEBRTC_INPUT_TRANSCRIPTION_MODEL. Which fields a transcription
block may carry depends on the model (`languages` vs `language`; see the
realtime-transcription guide and the SDK's AudioTranscription docstrings).
No network is used.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.api.embed import embed_model_session_config
from app.api.realtime import dashboard_token_session_config
from app.core.config import settings
from app.services.realtime_models import input_transcription, provider_error_message

APP = Path(__file__).resolve().parents[2] / "app"


@pytest.fixture(autouse=True)
def _models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENAI_REALTIME_INPUT_TRANSCRIPTION_MODEL", "phone-model")
    monkeypatch.setattr(settings, "OPENAI_REALTIME_WEBRTC_INPUT_TRANSCRIPTION_MODEL", "web-model")


def test_the_webrtc_setting_exists_and_defaults_to_what_browser_sessions_already_send() -> None:
    """No unverified switch: the browser default stays what main sent before the split.

    OpenAI's guide says `gpt-live-transcribe` "doesn't support `server_vad`", and
    every browser session sets server_vad; changing the model waits for a live check.
    """
    from app.core.config import Settings

    default = Settings.model_fields["OPENAI_REALTIME_WEBRTC_INPUT_TRANSCRIPTION_MODEL"].default
    assert default == "gpt-transcribe"
    assert (
        Settings.model_fields["OPENAI_REALTIME_INPUT_TRANSCRIPTION_MODEL"].default
        == "gpt-transcribe"
    )


def test_phone_and_browser_read_different_settings() -> None:
    assert input_transcription() == {"model": "phone-model"}
    assert input_transcription(webrtc=True) == {"model": "web-model"}


def test_the_dashboard_token_session_uses_the_webrtc_model() -> None:
    session = dashboard_token_session_config("m", "cedar")
    assert session["audio"]["input"]["transcription"] == {"model": "web-model"}


def test_the_embed_token_session_uses_the_webrtc_model() -> None:
    session = embed_model_session_config(model="m", voice="cedar", instructions="x", tools=[])
    assert session["audio"]["input"]["transcription"] == {"model": "web-model"}


def test_an_empty_webrtc_setting_sends_no_transcription(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OPENAI_REALTIME_WEBRTC_INPUT_TRANSCRIPTION_MODEL", " ")
    assert input_transcription(webrtc=True) is None
    assert "transcription" not in dashboard_token_session_config("m", "v")["audio"].get("input", {})


def _transcription_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text())
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "input_transcription"
    ]


@pytest.mark.parametrize("name", ["api/realtime.py", "api/embed.py"])
def test_every_browser_call_site_asks_for_the_webrtc_model(name: str) -> None:
    """Includes the server-side SDP path (`/realtime/calls`), which has no builder to call."""
    calls = _transcription_calls(APP / name)
    assert calls
    for call in calls:
        assert any(
            k.arg == "webrtc" and isinstance(k.value, ast.Constant) and k.value.value is True
            for k in call.keywords
        ), f"{name}:{call.lineno} reads the WebSocket model for a WebRTC session"


def test_the_phone_bridge_keeps_the_websocket_model() -> None:
    calls = _transcription_calls(APP / "services" / "gpt_realtime.py")
    assert calls
    assert all(not c.keywords for c in calls)


class TestFieldsFollowTheModel:
    def test_live_transcribe_takes_languages_never_language(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            settings, "OPENAI_REALTIME_WEBRTC_INPUT_TRANSCRIPTION_MODEL", "gpt-live-transcribe"
        )
        block = input_transcription(webrtc=True, language="en", keywords=["Acme"])
        assert block == {"model": "gpt-live-transcribe", "languages": ["en"], "keywords": ["Acme"]}
        assert "language" not in block

    def test_other_models_take_language_and_no_keywords_or_prompt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            settings, "OPENAI_REALTIME_WEBRTC_INPUT_TRANSCRIPTION_MODEL", "other-model"
        )
        block = input_transcription(webrtc=True, language="en", keywords=["Acme"], prompt="p")
        assert block == {"model": "other-model", "language": "en"}


class TestMintFailureIsDiagnosable:
    def test_the_providers_message_is_what_gets_logged(self) -> None:
        response = httpx.Response(
            400, json={"error": {"message": "Unsupported transcription model", "type": "x"}}
        )
        assert provider_error_message(response) == "Unsupported transcription model"

    def test_a_non_json_body_and_a_long_one_are_cut(self) -> None:
        assert provider_error_message(httpx.Response(502, text="bad gateway")) == "bad gateway"
        long = httpx.Response(400, json={"error": {"message": "x" * 1000}})
        assert len(provider_error_message(long)) == 300

    @pytest.mark.parametrize("name", ["api/realtime.py", "api/embed.py"])
    def test_every_openai_token_error_log_carries_it(self, name: str) -> None:
        tree = ast.parse((APP / name).read_text())
        logs: list[Any] = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and n.args
            and isinstance(n.args[0], ast.Constant)
            and n.args[0].value in ("openai_token_error", "openai_api_error")
        ]
        assert logs
        for call in logs:
            assert "provider_message" in {k.arg for k in call.keywords}, f"{name}:{call.lineno}"
