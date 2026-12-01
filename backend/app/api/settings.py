"""API endpoints for user settings."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import AuditAction, record_audit
from app.core.auth import CurrentUser, user_id_to_uuid
from app.core.safe_http import UnsafeDestinationError, assert_public_url
from app.db.session import get_db
from app.models.user_settings import UserSettings
from app.models.workspace import Workspace

router = APIRouter(prefix="/api/v1/settings", tags=["settings"])


class UpdateSettingsRequest(BaseModel):
    """Request to update user settings."""

    openai_api_key: str | None = None
    deepgram_api_key: str | None = None
    elevenlabs_api_key: str | None = None
    telnyx_api_key: str | None = None
    telnyx_public_key: str | None = None
    telnyx_account_sid: str | None = None
    telnyx_texml_application_id: str | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    # Azure OpenAI fields
    azure_openai_endpoint: str | None = None
    azure_openai_api_key: str | None = None
    azure_openai_deployment_name: str | None = None
    openai_provider: str | None = None  # "openai" or "azure"


class SettingsResponse(BaseModel):
    """Settings response (API keys masked for security)."""

    openai_api_key_set: bool
    deepgram_api_key_set: bool
    elevenlabs_api_key_set: bool
    telnyx_api_key_set: bool
    telnyx_account_sid_set: bool = False
    telnyx_texml_application_id_set: bool = False
    twilio_account_sid_set: bool
    # Azure OpenAI fields
    azure_openai_endpoint_set: bool = False
    azure_openai_api_key_set: bool = False
    azure_openai_deployment_name_set: bool = False
    openai_provider: str = "openai"
    workspace_id: str | None = None


async def _validate_workspace_ownership(
    workspace_id_str: str,
    user_id: int,
    db: AsyncSession,
) -> uuid.UUID:
    """Validate workspace_id and verify ownership."""
    try:
        workspace_uuid = uuid.UUID(workspace_id_str)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid workspace_id format") from e

    ws_result = await db.execute(
        select(Workspace).where(
            Workspace.id == workspace_uuid,
            Workspace.user_id == user_id,
        )
    )
    if not ws_result.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Workspace not found")

    return workspace_uuid


@router.get("", response_model=SettingsResponse)
async def get_settings(
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    workspace_id: str | None = None,
) -> SettingsResponse:
    """Get user settings (API keys masked).

    Args:
        current_user: Authenticated user
        db: Database session
        workspace_id: Optional workspace ID for workspace-specific settings

    Returns:
        Settings with masked API keys
    """
    user_uuid = user_id_to_uuid(current_user.id)

    # Build query conditions
    conditions = [UserSettings.user_id == user_uuid]

    if workspace_id:
        workspace_uuid = await _validate_workspace_ownership(workspace_id, current_user.id, db)
        conditions.append(UserSettings.workspace_id == workspace_uuid)
    else:
        conditions.append(UserSettings.workspace_id.is_(None))

    result = await db.execute(select(UserSettings).where(and_(*conditions)))
    settings = result.scalar_one_or_none()

    if not settings:
        return SettingsResponse(
            openai_api_key_set=False,
            deepgram_api_key_set=False,
            elevenlabs_api_key_set=False,
            telnyx_api_key_set=False,
            twilio_account_sid_set=False,
            azure_openai_endpoint_set=False,
            azure_openai_api_key_set=False,
            azure_openai_deployment_name_set=False,
            openai_provider="openai",
            workspace_id=workspace_id,
        )

    return SettingsResponse(
        openai_api_key_set=bool(settings.openai_api_key),
        deepgram_api_key_set=bool(settings.deepgram_api_key),
        elevenlabs_api_key_set=bool(settings.elevenlabs_api_key),
        telnyx_api_key_set=bool(settings.telnyx_api_key),
        telnyx_account_sid_set=bool(settings.telnyx_account_sid),
        telnyx_texml_application_id_set=bool(settings.telnyx_texml_application_id),
        twilio_account_sid_set=bool(settings.twilio_account_sid),
        azure_openai_endpoint_set=bool(settings.azure_openai_endpoint),
        azure_openai_api_key_set=bool(settings.azure_openai_api_key),
        azure_openai_deployment_name_set=bool(settings.azure_openai_deployment_name),
        openai_provider=settings.openai_provider or "openai",
        workspace_id=str(settings.workspace_id) if settings.workspace_id else None,
    )


@router.post("", status_code=status.HTTP_200_OK)
async def update_settings(  # noqa: PLR0912, PLR0915
    request: UpdateSettingsRequest,
    http_request: Request,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    workspace_id: str | None = None,
) -> dict[str, str]:
    """Update user settings.

    Args:
        request: Settings update request
        current_user: Authenticated user
        db: Database session
        workspace_id: Optional workspace ID for workspace-specific settings

    Returns:
        Success message
    """
    # The Azure endpoint is an address this server will connect to with the
    # workspace's key. Refuse one that leads into a private network here, where
    # the person saving it can see why.
    if request.azure_openai_endpoint:
        try:
            await assert_public_url(request.azure_openai_endpoint)
        except UnsafeDestinationError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Azure OpenAI endpoint: {exc}",
            ) from exc

    user_uuid = user_id_to_uuid(current_user.id)

    # Build query conditions
    conditions = [UserSettings.user_id == user_uuid]
    workspace_uuid: uuid.UUID | None = None

    if workspace_id:
        workspace_uuid = await _validate_workspace_ownership(workspace_id, current_user.id, db)
        conditions.append(UserSettings.workspace_id == workspace_uuid)
    else:
        conditions.append(UserSettings.workspace_id.is_(None))

    result = await db.execute(select(UserSettings).where(and_(*conditions)))
    settings = result.scalar_one_or_none()

    if settings:
        # Update existing
        if request.openai_api_key is not None:
            settings.openai_api_key = request.openai_api_key or None
        if request.deepgram_api_key is not None:
            settings.deepgram_api_key = request.deepgram_api_key or None
        if request.elevenlabs_api_key is not None:
            settings.elevenlabs_api_key = request.elevenlabs_api_key or None
        if request.telnyx_api_key is not None:
            settings.telnyx_api_key = request.telnyx_api_key or None
        if request.telnyx_public_key is not None:
            settings.telnyx_public_key = request.telnyx_public_key or None
        if request.telnyx_account_sid is not None:
            settings.telnyx_account_sid = request.telnyx_account_sid.strip() or None
        if request.telnyx_texml_application_id is not None:
            settings.telnyx_texml_application_id = (
                request.telnyx_texml_application_id.strip() or None
            )
        if request.twilio_account_sid is not None:
            settings.twilio_account_sid = request.twilio_account_sid or None
        if request.twilio_auth_token is not None:
            settings.twilio_auth_token = request.twilio_auth_token or None
        # Azure OpenAI fields
        if request.azure_openai_endpoint is not None:
            settings.azure_openai_endpoint = request.azure_openai_endpoint or None
        if request.azure_openai_api_key is not None:
            settings.azure_openai_api_key = request.azure_openai_api_key or None
        if request.azure_openai_deployment_name is not None:
            settings.azure_openai_deployment_name = request.azure_openai_deployment_name or None
        if request.openai_provider is not None:
            settings.openai_provider = request.openai_provider or "openai"

        db.add(settings)
    else:
        # Create new
        settings = UserSettings(
            user_id=user_uuid,
            workspace_id=workspace_uuid,
            openai_api_key=request.openai_api_key,
            deepgram_api_key=request.deepgram_api_key,
            elevenlabs_api_key=request.elevenlabs_api_key,
            telnyx_api_key=request.telnyx_api_key,
            telnyx_public_key=request.telnyx_public_key,
            telnyx_account_sid=(request.telnyx_account_sid or "").strip() or None,
            telnyx_texml_application_id=(request.telnyx_texml_application_id or "").strip() or None,
            twilio_account_sid=request.twilio_account_sid,
            twilio_auth_token=request.twilio_auth_token,
            azure_openai_endpoint=request.azure_openai_endpoint,
            azure_openai_api_key=request.azure_openai_api_key,
            azure_openai_deployment_name=request.azure_openai_deployment_name,
            openai_provider=request.openai_provider or "openai",
        )
        db.add(settings)

    # Which fields were sent, and whether each was set or cleared. Never a value.
    sent = request.model_dump(exclude_none=True)
    changed = {
        "set": sorted(field for field, value in sent.items() if value),
        "cleared": sorted(field for field, value in sent.items() if not value),
    }
    await record_audit(
        db,
        AuditAction.CREDENTIAL_UPDATE,
        actor_user_id=current_user.id,
        workspace_id=workspace_uuid,
        target_type="provider_settings",
        target_id=str(workspace_uuid) if workspace_uuid else "account",
        details=changed,
        request=http_request,
    )
    await db.commit()

    return {"message": "Settings updated successfully"}


async def get_user_api_keys(
    user_id: uuid.UUID,
    db: AsyncSession,
    workspace_id: uuid.UUID | None = None,
) -> UserSettings | None:
    """Get user API keys for internal use.

    Settings are strictly isolated per workspace - no fallback to user-level settings.
    User-level settings (workspace_id=NULL) are only for admin/default use cases,
    not shared with workspaces.

    Args:
        user_id: User ID (UUID)
        db: Database session
        workspace_id: Optional workspace ID for workspace-specific settings

    Returns:
        UserSettings or None
    """
    # Build conditions based on workspace_id
    conditions = [UserSettings.user_id == user_id]

    if workspace_id:
        # Get workspace-specific settings only - no fallback
        conditions.append(UserSettings.workspace_id == workspace_id)
    else:
        # Get user-level settings (admin/default)
        conditions.append(UserSettings.workspace_id.is_(None))

    result = await db.execute(select(UserSettings).where(and_(*conditions)))
    return result.scalar_one_or_none()
