"""Let a QA run's CRM tools act as a caller on a line.

A scripted QA run has no carrier call, so CRM tools that touch the caller's own
records refuse in a bare run (tests/unit/test_crm_caller_bound.py covers that
refusal). Tests about the runner, not the refusal, play the caller with this.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from app.models.workspace import Workspace
from app.services.call_context import CallContext
from app.services.qa.tool_binding import bind_agent_tools

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def caller_workspace(db: AsyncSession, user_id: int) -> uuid.UUID:
    workspace = Workspace(id=uuid.uuid4(), user_id=user_id, name="QA line")
    db.add(workspace)
    await db.commit()
    return workspace.id


def as_caller(number: str, workspace_id: uuid.UUID) -> Any:
    async def bind(**kwargs: Any) -> Any:
        bound = await bind_agent_tools(**kwargs)
        bound._registry.set_call_context(
            CallContext(
                provider="twilio",
                call_id="CAqa",
                direction="inbound",
                caller_number=number,
                workspace_id=workspace_id,
            )
        )
        return bound

    return patch("app.services.qa.test_runner.bind_agent_tools", bind)
