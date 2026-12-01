"""Refresh tokens: a short access token, a rotating refresh cookie, reuse detection."""

from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from typing import Any

import jwt
import pytest
import sqlalchemy as sa
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.auth import get_password_hash
from app.core.config import settings
from app.models.user import User

REFRESH_GRACE_SECONDS = 30
PASSWORD = "correct-horse-battery-1"
REFRESH_COOKIE = "synthiq_refresh"
MARKER_COOKIE = "synthiq_session"
REFRESH_PATH = "/api/v1/auth/refresh"


def _cookies(response: Response) -> dict[str, SimpleCookie]:
    """Every Set-Cookie of a response, by cookie name."""
    found: dict[str, SimpleCookie] = {}
    for header in response.headers.get_list("set-cookie"):
        cookie: SimpleCookie = SimpleCookie()
        cookie.load(header)
        for name in cookie:
            found[name] = cookie
    return found


def _refresh_value(response: Response) -> str:
    return _cookies(response)[REFRESH_COOKIE][REFRESH_COOKIE].value


def _send(token: str) -> dict[str, str]:
    return {"Cookie": f"{REFRESH_COOKIE}={token}"}


@pytest.fixture
async def user(test_session: AsyncSession) -> User:
    account = User(
        email="refresh@example.com",
        hashed_password=get_password_hash(PASSWORD),
        full_name="Refresh User",
        is_active=True,
        is_superuser=False,
    )
    test_session.add(account)
    await test_session.commit()
    await test_session.refresh(account)
    return account


async def _login(client: AsyncClient, email: str = "refresh@example.com") -> Response:
    response = await client.post(
        "/api/v1/auth/login", data={"username": email, "password": PASSWORD}
    )
    assert response.status_code == 200, response.text
    return response


async def _stored_hashes(engine: Any) -> list[str]:
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        result = await session.execute(sa.text("SELECT token_hash FROM refresh_tokens"))
        return [row[0] for row in result.all()]


@pytest.mark.asyncio
async def test_access_token_is_short_lived(test_client: AsyncClient, user: User) -> None:
    response = await _login(test_client)
    claims = jwt.decode(
        response.json()["access_token"], settings.SECRET_KEY, algorithms=[settings.ALGORITHM]
    )
    lifetime = datetime.fromtimestamp(claims["exp"], UTC) - datetime.now(UTC)
    assert lifetime <= timedelta(minutes=15)


@pytest.mark.asyncio
async def test_login_sets_a_scoped_httponly_refresh_cookie(
    test_client: AsyncClient, user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "COOKIE_SECURE", True)
    monkeypatch.setattr(settings, "COOKIE_DOMAIN", "example.test")
    response = await _login(test_client)

    cookies = _cookies(response)
    refresh = cookies[REFRESH_COOKIE][REFRESH_COOKIE]
    assert refresh.value
    assert refresh["httponly"] is True
    assert refresh["secure"] is True
    assert refresh["samesite"].lower() == "lax"
    assert refresh["path"] == "/api/v1/auth"
    assert refresh["domain"] == "example.test"
    assert int(refresh["max-age"]) == settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400

    # The presence marker is what the frontend server can see; it holds no secret.
    marker = cookies[MARKER_COOKIE][MARKER_COOKIE]
    assert marker["path"] == "/"
    assert marker["httponly"] == ""
    assert marker.value != refresh.value


@pytest.mark.asyncio
async def test_refresh_mints_a_working_access_token_and_rotates(
    test_client: AsyncClient, user: User
) -> None:
    first = _refresh_value(await _login(test_client))

    response = await test_client.post(REFRESH_PATH, headers=_send(first))

    assert response.status_code == 200, response.text
    second = _refresh_value(response)
    assert second != first
    me = await test_client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {response.json()['access_token']}"}
    )
    assert me.status_code == 200
    assert me.json()["email"] == user.email


@pytest.mark.asyncio
async def test_only_a_hash_is_stored(
    test_client: AsyncClient, test_engine: Any, user: User
) -> None:
    raw = _refresh_value(await _login(test_client))
    hashes = await _stored_hashes(test_engine)
    assert len(hashes) == 1
    assert raw not in hashes[0]
    assert len(hashes[0]) == 64


async def _age_rotations(engine: Any, seconds: int) -> None:
    """Pretend every rotation happened ``seconds`` ago."""
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        await session.execute(
            sa.text("UPDATE refresh_tokens SET used_at = :then WHERE used_at IS NOT NULL"),
            {"then": datetime.now(UTC) - timedelta(seconds=seconds)},
        )
        await session.commit()


@pytest.mark.asyncio
async def test_reusing_a_rotated_token_revokes_the_whole_family(
    test_client: AsyncClient, test_engine: Any, user: User
) -> None:
    first = _refresh_value(await _login(test_client))
    rotated = await test_client.post(REFRESH_PATH, headers=_send(first))
    second = _refresh_value(rotated)
    await _age_rotations(test_engine, 3600)

    replay = await test_client.post(REFRESH_PATH, headers=_send(first))
    assert replay.status_code == 401

    # The thief or the victim: whoever holds the newest token is out as well.
    after = await test_client.post(REFRESH_PATH, headers=_send(second))
    assert after.status_code == 401


@pytest.mark.asyncio
async def test_reuse_in_one_session_leaves_another_session_alone(
    test_client: AsyncClient, test_engine: Any, user: User
) -> None:
    laptop = _refresh_value(await _login(test_client))
    phone = _refresh_value(await _login(test_client))
    rotated = await test_client.post(REFRESH_PATH, headers=_send(laptop))
    assert rotated.status_code == 200
    await _age_rotations(test_engine, 3600)
    await test_client.post(REFRESH_PATH, headers=_send(laptop))  # replay

    still_ok = await test_client.post(REFRESH_PATH, headers=_send(phone))
    assert still_ok.status_code == 200


@pytest.mark.asyncio
async def test_an_expired_refresh_token_is_refused(
    test_client: AsyncClient, test_engine: Any, user: User
) -> None:
    raw = _refresh_value(await _login(test_client))
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        await session.execute(
            sa.text("UPDATE refresh_tokens SET expires_at = :past"),
            {"past": datetime.now(UTC) - timedelta(seconds=1)},
        )
        await session.commit()

    response = await test_client.post(REFRESH_PATH, headers=_send(raw))
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_logout_revokes_the_family_and_clears_the_cookies(
    test_client: AsyncClient, user: User
) -> None:
    raw = _refresh_value(await _login(test_client))

    response = await test_client.post("/api/v1/auth/logout", headers=_send(raw))

    assert response.status_code == 204
    cookies = _cookies(response)
    assert cookies[REFRESH_COOKIE][REFRESH_COOKIE]["max-age"] == "0"
    assert cookies[MARKER_COOKIE][MARKER_COOKIE]["max-age"] == "0"
    refused = await test_client.post(REFRESH_PATH, headers=_send(raw))
    assert refused.status_code == 401


@pytest.mark.asyncio
async def test_logout_without_a_cookie_is_harmless(test_client: AsyncClient) -> None:
    response = await test_client.post("/api/v1/auth/logout")
    assert response.status_code == 204


@pytest.mark.asyncio
async def test_missing_or_unknown_token_is_refused(test_client: AsyncClient, user: User) -> None:
    assert (await test_client.post(REFRESH_PATH)).status_code == 401
    assert (await test_client.post(REFRESH_PATH, headers=_send("nope"))).status_code == 401


@pytest.mark.asyncio
async def test_a_disabled_account_cannot_refresh(
    test_client: AsyncClient, test_session: AsyncSession, user: User
) -> None:
    raw = _refresh_value(await _login(test_client))
    user.is_active = False
    await test_session.commit()

    response = await test_client.post(REFRESH_PATH, headers=_send(raw))
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_the_previous_token_just_after_rotation_is_a_race_not_a_theft(
    test_client: AsyncClient, user: User
) -> None:
    """Two tabs sent the same cookie: the loser gets 409 and the session survives."""
    first = _refresh_value(await _login(test_client))
    winner = await test_client.post(REFRESH_PATH, headers=_send(first))
    second = _refresh_value(winner)

    loser = await test_client.post(REFRESH_PATH, headers=_send(first))

    assert loser.status_code == 409
    assert REFRESH_COOKIE not in _cookies(loser)  # does not clear the winner's new cookie
    still_ok = await test_client.post(REFRESH_PATH, headers=_send(second))
    assert still_ok.status_code == 200


@pytest.mark.asyncio
async def test_the_previous_token_after_the_grace_window_is_reuse(
    test_client: AsyncClient, test_engine: Any, user: User
) -> None:
    first = _refresh_value(await _login(test_client))
    second = _refresh_value(await test_client.post(REFRESH_PATH, headers=_send(first)))
    await _age_rotations(test_engine, REFRESH_GRACE_SECONDS + 5)

    assert (await test_client.post(REFRESH_PATH, headers=_send(first))).status_code == 401
    assert (await test_client.post(REFRESH_PATH, headers=_send(second))).status_code == 401


@pytest.mark.asyncio
async def test_an_older_token_inside_the_window_is_still_reuse(
    test_client: AsyncClient, user: User
) -> None:
    first = _refresh_value(await _login(test_client))
    second = _refresh_value(await test_client.post(REFRESH_PATH, headers=_send(first)))
    third = _refresh_value(await test_client.post(REFRESH_PATH, headers=_send(second)))

    assert (await test_client.post(REFRESH_PATH, headers=_send(first))).status_code == 401
    assert (await test_client.post(REFRESH_PATH, headers=_send(third))).status_code == 401


@pytest.mark.asyncio
async def test_refresh_is_rate_limited_per_address(test_client: AsyncClient, user: User) -> None:
    statuses = [(await test_client.post(REFRESH_PATH)).status_code for _ in range(31)]
    assert statuses[:30] == [401] * 30
    assert statuses[30] == 429


@pytest.mark.asyncio
async def test_login_removes_this_users_expired_rows_only(
    test_client: AsyncClient, test_engine: Any, test_session: AsyncSession, user: User
) -> None:
    other = User(
        email="other@example.com",
        hashed_password=get_password_hash(PASSWORD),
        is_active=True,
        is_superuser=False,
    )
    test_session.add(other)
    await test_session.commit()
    await _login(test_client)
    await _login(test_client, "other@example.com")
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        await session.execute(
            sa.text("UPDATE refresh_tokens SET expires_at = :past"),
            {"past": datetime.now(UTC) - timedelta(days=1)},
        )
        await session.commit()

    await _login(test_client)

    async with maker() as session:
        rows = (
            await session.execute(sa.text("SELECT user_id, expires_at FROM refresh_tokens"))
        ).all()
    by_user = sorted(row[0] for row in rows)
    assert by_user == sorted([user.id, other.id])  # mine: old one gone, new one; theirs kept
    assert len([r for r in rows if r[0] == user.id]) == 1
