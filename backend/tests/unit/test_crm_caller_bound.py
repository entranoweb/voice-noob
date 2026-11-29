"""CRM tools act on the person on the line, never on whoever the model names.

The caller's number comes from ``CallContext`` (the signed webhook's call record).
Listing, reading, cancelling and rescheduling reach only contacts in the call's
workspace whose phone matches that number. With no context (browser, embed,
``/tools/execute``, QA) existing records are refused. Creating a contact for the
caller still works and stores the caller's number.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.appointment import Appointment
from app.models.contact import Contact
from app.models.workspace import Workspace
from app.services.call_context import CallContext
from app.services.tools.crm_tools import CRMTools
from app.services.tools.registry import ToolRegistry

CALLER = "+15550001111"
OTHER = "+15550002222"
WHEN = "2030-01-01T10:00:00+00:00"


def _ctx(workspace_id: uuid.UUID | None, number: str | None = CALLER) -> CallContext:
    return CallContext(
        provider="twilio",
        call_id="CAtest",
        direction="inbound",
        caller_number=number,
        workspace_id=workspace_id,
    )


class World:
    """Two workspaces, each with a patient; the caller is the first one's."""

    def __init__(self) -> None:
        self.ws_a = uuid.uuid4()
        self.ws_b = uuid.uuid4()
        self.user_id = 0
        self.mine = 0
        self.others = 0  # same workspace, different number
        self.foreign = 0  # other workspace, SAME number as the caller
        self.mine_apt = 0
        self.others_apt = 0
        self.foreign_apt = 0


async def _appointment(session: AsyncSession, contact: Contact, ws: uuid.UUID) -> int:
    apt = Appointment(
        contact_id=contact.id,
        workspace_id=ws,
        scheduled_at=datetime.now(UTC) + timedelta(days=2),
        duration_minutes=30,
        status="scheduled",
        notes="private",
    )
    session.add(apt)
    await session.commit()
    await session.refresh(apt)
    return apt.id


@pytest.fixture
async def world(test_session: AsyncSession, create_test_user: Any) -> World:
    w = World()
    user = await create_test_user()
    w.user_id = user.id
    test_session.add_all(
        [
            Workspace(id=w.ws_a, user_id=user.id, name="A"),
            Workspace(id=w.ws_b, user_id=user.id, name="B"),
        ]
    )
    await test_session.commit()
    rows = {
        "mine": Contact(
            user_id=user.id,
            workspace_id=w.ws_a,
            first_name="Mine",
            phone_number="+1 (555) 000-1111",  # stored with formatting
        ),
        "others": Contact(
            user_id=user.id, workspace_id=w.ws_a, first_name="Other", phone_number=OTHER
        ),
        "foreign": Contact(
            user_id=user.id, workspace_id=w.ws_b, first_name="Foreign", phone_number=CALLER
        ),
    }
    test_session.add_all(rows.values())
    await test_session.commit()
    for c in rows.values():
        await test_session.refresh(c)
    w.mine, w.others, w.foreign = rows["mine"].id, rows["others"].id, rows["foreign"].id
    w.mine_apt = await _appointment(test_session, rows["mine"], w.ws_a)
    w.others_apt = await _appointment(test_session, rows["others"], w.ws_a)
    w.foreign_apt = await _appointment(test_session, rows["foreign"], w.ws_b)
    return w


def _tools(session: AsyncSession, w: World) -> CRMTools:
    return CRMTools(session, w.user_id, workspace_id=w.ws_a)


async def _status(session: AsyncSession, apt_id: int) -> str:
    session.expire_all()
    apt = await session.get(Appointment, apt_id)
    assert apt is not None
    return apt.status


@pytest.mark.asyncio
class TestWithTheCallersContext:
    async def test_list_returns_only_the_callers_appointments_without_identities(
        self, test_session: AsyncSession, world: World
    ) -> None:
        result = await _tools(test_session, world).list_appointments(call_context=_ctx(world.ws_a))

        assert result["success"] is True
        assert [a["id"] for a in result["appointments"]] == [world.mine_apt]
        assert "phone" not in result["appointments"][0]
        assert "customer_name" not in result["appointments"][0]

    async def test_list_for_someone_elses_number_is_refused(
        self, test_session: AsyncSession, world: World
    ) -> None:
        result = await _tools(test_session, world).list_appointments(
            contact_phone=OTHER, call_context=_ctx(world.ws_a)
        )

        assert result["success"] is False
        assert "appointments" not in result

    async def test_cancel_own_works(self, test_session: AsyncSession, world: World) -> None:
        result = await _tools(test_session, world).cancel_appointment(
            world.mine_apt, call_context=_ctx(world.ws_a)
        )

        assert result["success"] is True
        assert await _status(test_session, world.mine_apt) == "cancelled"

    async def test_cancel_another_patients_id_in_the_same_workspace_is_refused(
        self, test_session: AsyncSession, world: World
    ) -> None:
        result = await _tools(test_session, world).cancel_appointment(
            world.others_apt, call_context=_ctx(world.ws_a)
        )

        assert result["success"] is False
        assert await _status(test_session, world.others_apt) == "scheduled"

    async def test_a_same_number_in_another_workspace_is_not_reachable(
        self, test_session: AsyncSession, world: World
    ) -> None:
        tools = _tools(test_session, world)
        ctx = _ctx(world.ws_a)

        cancelled = await tools.cancel_appointment(world.foreign_apt, call_context=ctx)
        moved = await tools.reschedule_appointment(world.foreign_apt, WHEN, call_context=ctx)

        assert cancelled["success"] is False
        assert moved["success"] is False
        assert await _status(test_session, world.foreign_apt) == "scheduled"

    async def test_the_workspace_comes_from_the_call_not_the_registry(
        self, test_session: AsyncSession, world: World
    ) -> None:
        # Registry says workspace B; the call record says A. The call wins.
        tools = CRMTools(test_session, world.user_id, workspace_id=world.ws_b)

        result = await tools.list_appointments(call_context=_ctx(world.ws_a))

        assert [a["id"] for a in result["appointments"]] == [world.mine_apt]

    async def test_reschedule_own_works_and_another_is_refused(
        self, test_session: AsyncSession, world: World
    ) -> None:
        tools = _tools(test_session, world)
        ctx = _ctx(world.ws_a)

        mine = await tools.reschedule_appointment(world.mine_apt, WHEN, call_context=ctx)
        theirs = await tools.reschedule_appointment(world.others_apt, WHEN, call_context=ctx)

        assert mine["success"] is True
        assert theirs["success"] is False
        test_session.expire_all()
        other = await test_session.get(Appointment, world.others_apt)
        assert other is not None
        assert other.scheduled_at.year != 2030

    async def test_search_finds_only_the_caller(
        self, test_session: AsyncSession, world: World
    ) -> None:
        tools = _tools(test_session, world)
        ctx = _ctx(world.ws_a)

        own = await tools.search_customer("Mine", call_context=ctx)
        other_by_number = await tools.search_customer(OTHER, call_context=ctx)
        other_by_name = await tools.search_customer("Other", call_context=ctx)

        assert own["found"] is True
        assert [c["id"] for c in own["customers"]] == [world.mine]
        for result in (other_by_number, other_by_name):
            assert result["success"] is True
            assert result["found"] is False
            assert "customers" not in result

    async def test_a_withheld_caller_number_gets_no_records(
        self, test_session: AsyncSession, world: World
    ) -> None:
        tools = _tools(test_session, world)
        ctx = _ctx(world.ws_a, number=None)

        for result in (
            await tools.list_appointments(call_context=ctx),
            await tools.search_customer("Mine", call_context=ctx),
            await tools.cancel_appointment(world.mine_apt, call_context=ctx),
        ):
            assert result["success"] is False

    async def test_a_context_without_a_workspace_gets_no_records(
        self, test_session: AsyncSession, world: World
    ) -> None:
        result = await _tools(test_session, world).list_appointments(call_context=_ctx(None))

        assert result["success"] is False

    async def test_create_contact_stores_the_callers_number(
        self, test_session: AsyncSession, world: World
    ) -> None:
        result = await _tools(test_session, world).create_contact(
            "New", "5559998888", call_context=_ctx(world.ws_a, number="+15559998888")
        )

        assert result["success"] is True
        contact = await test_session.get(Contact, result["contact_id"])
        assert contact is not None
        assert contact.phone_number == "+15559998888"
        assert contact.workspace_id == world.ws_a

    async def test_create_contact_for_another_number_is_refused(
        self, test_session: AsyncSession, world: World
    ) -> None:
        before = len((await test_session.execute(select(Contact))).scalars().all())

        result = await _tools(test_session, world).create_contact(
            "New", OTHER, call_context=_ctx(world.ws_a)
        )

        assert result["success"] is False
        assert len((await test_session.execute(select(Contact))).scalars().all()) == before

    async def test_book_for_the_caller_works_and_for_another_number_is_refused(
        self, test_session: AsyncSession, world: World
    ) -> None:
        tools = _tools(test_session, world)
        ctx = _ctx(world.ws_a)

        mine = await tools.book_appointment(CALLER, WHEN, call_context=ctx)
        theirs = await tools.book_appointment(OTHER, WHEN, call_context=ctx)

        assert mine["success"] is True
        assert theirs["success"] is False
        apt = await test_session.get(Appointment, mine["appointment_id"])
        assert apt is not None
        assert apt.contact_id == world.mine
        assert "customer_name" not in mine


@pytest.mark.asyncio
class TestWithoutContext:
    async def test_every_existing_record_tool_refuses_plainly(
        self, test_session: AsyncSession, world: World
    ) -> None:
        tools = _tools(test_session, world)

        results = [
            await tools.search_customer("Mine"),
            await tools.list_appointments(),
            await tools.list_appointments(contact_phone=CALLER),
            await tools.cancel_appointment(world.mine_apt),
            await tools.reschedule_appointment(world.mine_apt, WHEN),
            await tools.book_appointment(CALLER, WHEN),
        ]

        for result in results:
            assert result["success"] is False
            assert "phone call" in result["error"]
            assert "Mine" not in repr(result)
        assert await _status(test_session, world.mine_apt) == "scheduled"

    async def test_creating_a_new_contact_still_works(
        self, test_session: AsyncSession, world: World
    ) -> None:
        result = await _tools(test_session, world).create_contact("New", "5559998888")

        assert result["success"] is True

    async def test_the_registry_passes_its_context_to_the_crm_tools(
        self, test_session: AsyncSession, world: World
    ) -> None:
        registry = ToolRegistry(test_session, world.user_id, workspace_id=world.ws_a)

        refused = await registry.execute_tool("list_appointments", {})
        registry.set_call_context(_ctx(world.ws_a))
        allowed = await registry.execute_tool("list_appointments", {})
        cancel_other = await registry.execute_tool(
            "cancel_appointment", {"appointment_id": world.others_apt}
        )

        assert refused["success"] is False
        assert [a["id"] for a in allowed["appointments"]] == [world.mine_apt]
        assert cancel_other["success"] is False
        assert await _status(test_session, world.others_apt) == "scheduled"


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        ("+15550001111", True),
        ("+1 555-000-1111", True),
        ("15550001111", True),
        ("5550001111", True),  # national format, no country code
        ("0 5550001111", True),
        ("+15550002222", False),
        ("5550002222", False),
        ("1111", False),  # too short to be a number
        ("", False),
        (None, False),
    ],
)
def test_the_spoken_number_must_be_the_callers(spoken: str | None, expected: bool) -> None:
    from app.services.tools.crm_tools import is_callers_number

    assert is_callers_number(spoken, CALLER) is expected


@pytest.mark.asyncio
class TestSearchCustomerByNumber:
    async def test_the_callers_number_spoken_with_dashes_finds_the_record(
        self, test_session: AsyncSession, world: World
    ) -> None:
        result = await _tools(test_session, world).search_customer(
            "555-000-1111", call_context=_ctx(world.ws_a)
        )

        assert result["found"] is True
        assert [c["id"] for c in result["customers"]] == [world.mine]

    async def test_another_number_finds_nothing(
        self, test_session: AsyncSession, world: World
    ) -> None:
        result = await _tools(test_session, world).search_customer(
            "555-000-2222", call_context=_ctx(world.ws_a)
        )

        assert result["found"] is False
