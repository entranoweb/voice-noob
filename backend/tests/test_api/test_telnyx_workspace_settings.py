"""The per-workspace Telnyx account and TeXML application ids round-trip the settings API."""

from typing import Any

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.auth import user_id_to_uuid
from app.models.user import User
from app.models.user_settings import UserSettings
from app.models.workspace import Workspace

ACCOUNT = "11111111-1111-1111-1111-111111111111"
APPLICATION = "2222222222222222222"


async def _workspaces(engine: Any, user: User) -> tuple[str, str]:
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as session:
        first = Workspace(user_id=user.id, name="first")
        second = Workspace(user_id=user.id, name="second")
        session.add_all([first, second])
        await session.commit()
        return str(first.id), str(second.id)


@pytest.mark.asyncio
async def test_ids_save_read_back_as_set_and_stay_in_their_workspace(
    authenticated_test_client: tuple[AsyncClient, User], test_engine: Any
) -> None:
    client, user = authenticated_test_client
    mine, other = await _workspaces(test_engine, user)

    saved = await client.post(
        "/api/v1/settings",
        params={"workspace_id": mine},
        json={
            "telnyx_api_key": "KEY-test",
            "telnyx_account_sid": f"  {ACCOUNT} ",
            "telnyx_texml_application_id": APPLICATION,
        },
    )
    assert saved.status_code == 200, saved.text

    shown = (await client.get("/api/v1/settings", params={"workspace_id": mine})).json()
    assert shown["telnyx_account_sid_set"] is True
    assert shown["telnyx_texml_application_id_set"] is True
    assert ACCOUNT not in str(shown), "the response carries flags, not values"

    async with async_sessionmaker(test_engine, class_=AsyncSession)() as session:
        row = (
            await session.execute(
                sa.select(UserSettings).where(
                    UserSettings.user_id == user_id_to_uuid(user.id),
                    UserSettings.workspace_id == sa.cast(mine, sa.Uuid()),
                )
            )
        ).scalar_one()
        assert row.telnyx_account_sid == ACCOUNT, "stored trimmed"
        assert row.telnyx_texml_application_id == APPLICATION

    elsewhere = (await client.get("/api/v1/settings", params={"workspace_id": other})).json()
    assert elsewhere["telnyx_account_sid_set"] is False
    assert elsewhere["telnyx_texml_application_id_set"] is False
    user_level = (await client.get("/api/v1/settings")).json()
    assert user_level["telnyx_account_sid_set"] is False


@pytest.mark.asyncio
async def test_an_empty_value_clears_one_id_and_leaves_the_other(
    authenticated_test_client: tuple[AsyncClient, User], test_engine: Any
) -> None:
    client, user = authenticated_test_client
    mine, _ = await _workspaces(test_engine, user)
    await client.post(
        "/api/v1/settings",
        params={"workspace_id": mine},
        json={"telnyx_account_sid": ACCOUNT, "telnyx_texml_application_id": APPLICATION},
    )

    cleared = await client.post(
        "/api/v1/settings", params={"workspace_id": mine}, json={"telnyx_account_sid": ""}
    )
    assert cleared.status_code == 200

    shown = (await client.get("/api/v1/settings", params={"workspace_id": mine})).json()
    assert shown["telnyx_account_sid_set"] is False
    assert shown["telnyx_texml_application_id_set"] is True
