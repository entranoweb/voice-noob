"""Which Realtime model a session uses, and how a browser key is minted.

Model names live in `app.core.config.settings` and nowhere else. A tier picks
the model at session start, so a stored row naming a model OpenAI has retired
(`agents.llm_model`, a workspace's Azure deployment name) is only a label: it is
never sent to the provider, and needs no migration.

Browser keys use the GA endpoint, `POST /v1/realtime/client_secrets`, with the
session wrapped as `{"session": {"type": "realtime", ...}}`, and the response
carries the key as `value`. The old beta sessions endpoint, which put the key under
`client_secret.value`, is gone.
"""

from __future__ import annotations

from typing import Any

import httpx

from app.core.config import settings

CLIENT_SECRETS_URL = "https://api.openai.com/v1/realtime/client_secrets"


def realtime_model_for_tier(pricing_tier: str) -> str:
    """The Realtime model for an agent's pricing tier."""
    if pricing_tier == "premium-mini":
        return settings.OPENAI_REALTIME_MODEL_PREMIUM_MINI
    return settings.OPENAI_REALTIME_MODEL_PREMIUM


# Models that take `languages` (a list) in place of `language`, and `keywords`.
# The realtime-transcription guide: "`gpt-live-transcribe` uses `languages`
# instead of the singular `language` field. Don't send both."
_LANGUAGES_LIST_MODELS = frozenset({"gpt-transcribe", "gpt-live-transcribe"})
# `prompt` is only sent where the guide shows it ("Use `prompt` to describe the recording").
_PROMPT_MODELS = frozenset({"gpt-live-transcribe"})


def input_transcription(
    *,
    webrtc: bool = False,
    language: str | None = None,
    prompt: str | None = None,
    keywords: list[str] | None = None,
) -> dict[str, Any] | None:
    """The `audio.input.transcription` block, or None when none is configured.

    `webrtc` picks the model for a session the browser connects to over WebRTC;
    the phone bridge (WebSocket) uses the other setting. Only fields the chosen
    model accepts are sent: `languages` (never also `language`) and `keywords`
    for the models that take them, `language` for the rest, and `prompt` only
    for a model whose documentation shows it.
    """
    setting = (
        settings.OPENAI_REALTIME_WEBRTC_INPUT_TRANSCRIPTION_MODEL
        if webrtc
        else settings.OPENAI_REALTIME_INPUT_TRANSCRIPTION_MODEL
    )
    model = setting.strip()
    if not model:
        return None
    block: dict[str, Any] = {"model": model}
    if language:
        if model in _LANGUAGES_LIST_MODELS:
            block["languages"] = [language]
        else:
            block["language"] = language
    if keywords and model in _LANGUAGES_LIST_MODELS:
        block["keywords"] = keywords
    if prompt and model in _PROMPT_MODELS:
        block["prompt"] = prompt
    return block


def build_client_secret_body(
    session: dict[str, Any], *, expires_after_seconds: int | None = None
) -> dict[str, Any]:
    """The request body for a browser key, refused here if it is not GA-shaped.

    `expires_after_seconds` becomes `expires_after: {anchor: created_at, seconds}`,
    how long the key may be used to start a session. Left out, OpenAI's default
    of ten minutes applies.
    """
    # Imported here because gpt_realtime imports this module for the model names.
    from app.services.gpt_realtime import _assert_ga_session

    _assert_ga_session(session)
    body: dict[str, Any] = {"session": session}
    if expires_after_seconds is not None:
        body["expires_after"] = {"anchor": "created_at", "seconds": expires_after_seconds}
    return body


def provider_error_message(response: httpx.Response, limit: int = 300) -> str:
    """The provider's own `error.message` for a refused request, for the log only.

    A 4xx from OpenAI says why (an unsupported transcription model, a bad
    session field); the log used to carry only the status code, which left a
    refused mint undiagnosable. Never returned to the client: it can quote the
    request back. Phone numbers and emails are masked and the text is cut at `limit`.
    """
    from app.core.log_redaction import scrub_text

    try:
        data = response.json()
    except ValueError:
        return scrub_text(response.text)[:limit]
    error = data.get("error") if isinstance(data, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return scrub_text(message if isinstance(message, str) else response.text)[:limit]


class ClientSecretError(Exception):
    """The provider answered, but not with a usable key."""


def parse_client_secret(response: httpx.Response) -> dict[str, Any]:
    """`{"value", "expires_at"}` from a GA response; raises if there is no key."""
    try:
        data = response.json()
    except ValueError as exc:
        raise ClientSecretError("response was not JSON") from exc
    value = data.get("value") if isinstance(data, dict) else None
    if not isinstance(value, str) or not value:
        raise ClientSecretError("response carried no `value`")
    return {"value": value, "expires_at": data.get("expires_at")}


async def post_client_secret(
    api_key: str,
    session: dict[str, Any],
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    expires_after_seconds: int | None = None,
) -> httpx.Response:
    """Ask OpenAI for a short-lived browser key for `session`.

    `transport` exists so tests can supply a fake; nothing here is reached in
    tests without one.
    """
    body = build_client_secret_body(session, expires_after_seconds=expires_after_seconds)
    async with httpx.AsyncClient(transport=transport) as client:
        return await client.post(
            CLIENT_SECRETS_URL,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=body,
            timeout=30.0,
        )
