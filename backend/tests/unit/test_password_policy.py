"""Password policy on the endpoints that set a password (register, admin create).

The server is the authority: a weak password is a 422 whose message says which
rule it broke. Existing accounts with short passwords must still sign in.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from app.api.auth import create_access_token, get_password_hash
from app.core.config import settings
from app.models.user import User

if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

GOOD = "correct horse battery staple"


@pytest.fixture(autouse=True)
def open_signup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ALLOW_PUBLIC_SIGNUP", True)


def _body(password: str, email: str = "newuser@example.com") -> dict[str, str]:
    return {"email": email, "username": "New User", "password": password}


def _message(response_json: dict[str, object]) -> str:
    return " ".join(str(item["msg"]) for item in response_json["detail"])  # type: ignore[attr-defined]


class TestRegisterPolicy:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("password", "fragment"),
        [
            ("abc123", "at least 12"),
            ("Sh0rt!pass", "at least 12"),
            ("password1234", "too common"),
            ("Password123456", "too common"),
            ("qwertyuiop", "at least 12"),
            ("iloveyou12345!", "too common"),
            ("newuser-is-me-99", "email"),
            ("NEWUSER123456789", "email"),
            ("x" * 73, "at most 72"),
            ("é" * 40, "at most 72"),
        ],
    )
    async def test_weak_passwords_are_422_with_the_rule(
        self, test_client: AsyncClient, password: str, fragment: str
    ) -> None:
        response = await test_client.post("/api/v1/auth/register", json=_body(password))

        assert response.status_code == 422
        assert fragment in _message(response.json())

    @pytest.mark.asyncio
    async def test_a_weak_password_creates_no_account(
        self, test_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        await test_client.post("/api/v1/auth/register", json=_body("password1234"))

        found = await test_session.execute(select(User).where(User.email == "newuser@example.com"))
        assert found.scalars().first() is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("password", [GOOD, "x7Qm-2vLp9-Rt4w", "ü" * 36, "a" * 12 + "Zq9!"])
    async def test_a_good_password_registers(self, test_client: AsyncClient, password: str) -> None:
        response = await test_client.post("/api/v1/auth/register", json=_body(password))

        assert response.status_code == 200, response.text

    @pytest.mark.asyncio
    async def test_a_short_local_part_is_not_used_to_reject(self, test_client: AsyncClient) -> None:
        # "a@..." must not reject every password containing the letter a.
        response = await test_client.post(
            "/api/v1/auth/register", json=_body(GOOD, email="a@example.com")
        )

        assert response.status_code == 200, response.text


class TestAdminCreatePolicy:
    @pytest.mark.asyncio
    async def test_the_admin_endpoint_enforces_the_same_policy(
        self, test_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        admin = User(
            email="root@example.com",
            full_name="Root",
            hashed_password=get_password_hash(GOOD),
            is_superuser=True,
        )
        test_session.add(admin)
        await test_session.commit()
        superuser_headers = {"Authorization": f"Bearer {create_access_token(admin.id)}"}

        response = await test_client.post(
            "/api/v1/auth/users", headers=superuser_headers, json=_body("password1234")
        )

        assert response.status_code == 422


class TestExistingUsersStillSignIn:
    @pytest.mark.asyncio
    async def test_a_short_stored_password_still_logs_in(
        self, test_client: AsyncClient, test_session: AsyncSession
    ) -> None:
        test_session.add(
            User(email="old@example.com", full_name="Old", hashed_password=get_password_hash("abc"))
        )
        await test_session.commit()

        response = await test_client.post(
            "/api/v1/auth/login", data={"username": "old@example.com", "password": "abc"}
        )

        assert response.status_code == 200, response.text
        assert "access_token" in response.json()
