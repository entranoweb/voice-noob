"""An HTTPException raised in a handler is an answer, not a database error.

``get_db`` sees every exception a handler raises, because the dependency wraps
the request. A 404 or 401 used to be logged as "Database session error", which
fills the error log with client mistakes and hides the real ones.
"""

from __future__ import annotations

import logging
from typing import Any, Self

import pytest
from fastapi import HTTPException

from app.db import session as session_module


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def commit(self) -> None:
        self.calls.append("commit")

    async def rollback(self) -> None:
        self.calls.append("rollback")

    async def close(self) -> None:
        self.calls.append("close")


@pytest.fixture
def fake_session(monkeypatch: pytest.MonkeyPatch) -> _FakeSession:
    fake = _FakeSession()
    monkeypatch.setattr(session_module, "AsyncSessionLocal", lambda: fake)
    return fake


async def _raise_in_handler(exc: BaseException) -> None:
    generator = session_module.get_db()
    await generator.__anext__()
    with pytest.raises(type(exc)):
        await generator.athrow(exc)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 422, 429])
async def test_an_http_exception_is_not_logged_as_a_database_error(
    fake_session: _FakeSession, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    with caplog.at_level(logging.DEBUG, logger=session_module.logger.name):
        await _raise_in_handler(HTTPException(status_code=status, detail="Not allowed"))

    assert [r for r in caplog.records if "Database session error" in r.getMessage()] == []
    # Still rolled back, and the session still closed; never committed.
    assert fake_session.calls == ["rollback", "close"]


@pytest.mark.asyncio
async def test_a_real_failure_is_still_logged_as_a_database_error(
    fake_session: _FakeSession, caplog: pytest.LogCaptureFixture
) -> None:
    class BoomError(Exception):
        pass

    with caplog.at_level(logging.DEBUG, logger=session_module.logger.name):
        await _raise_in_handler(BoomError("connection lost"))

    errors = [r for r in caplog.records if "Database session error" in r.getMessage()]
    assert len(errors) == 1
    assert errors[0].levelno == logging.ERROR
    assert fake_session.calls == ["rollback", "close"]


@pytest.mark.asyncio
async def test_a_handler_that_succeeds_commits(fake_session: _FakeSession) -> None:
    generator: Any = session_module.get_db()
    await generator.__anext__()
    with pytest.raises(StopAsyncIteration):
        await generator.__anext__()

    assert fake_session.calls == ["commit", "close"]


@pytest.mark.asyncio
async def test_a_validation_refusal_from_a_handler_is_not_a_database_error(
    fake_session: _FakeSession, caplog: pytest.LogCaptureFixture
) -> None:
    """A handler that raises RequestValidationError (the password policy does) answers 422."""
    from fastapi.exceptions import RequestValidationError

    refusal = RequestValidationError(
        [{"type": "password_policy", "loc": ("body", "password"), "msg": "too short"}]
    )
    with caplog.at_level(logging.DEBUG, logger=session_module.logger.name):
        await _raise_in_handler(refusal)

    assert [r for r in caplog.records if "Database session error" in r.getMessage()] == []
    assert fake_session.calls == ["rollback", "close"]
