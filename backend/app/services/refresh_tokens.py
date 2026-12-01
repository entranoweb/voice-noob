"""Issue, rotate and revoke refresh tokens (see ``app.models.refresh_token``)."""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.refresh_token import RefreshToken

logger = structlog.get_logger()


class InvalidRefreshTokenError(Exception):
    """The token is unknown, expired, revoked or was already used."""


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _aware(moment: datetime) -> datetime:
    # SQLite hands back naive datetimes; Postgres keeps the zone.
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


async def issue_refresh_token(
    db: AsyncSession, user_id: int, family_id: uuid.UUID | None = None
) -> str:
    """A new opaque token for ``user_id``; the caller commits."""
    raw = secrets.token_urlsafe(48)
    db.add(
        RefreshToken(
            user_id=user_id,
            family_id=family_id or uuid.uuid4(),
            token_hash=_hash(raw),
            expires_at=datetime.now(UTC) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        )
    )
    await db.flush()
    return raw


async def _revoke_family(db: AsyncSession, family_id: uuid.UUID) -> None:
    await db.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )


async def rotate_refresh_token(db: AsyncSession, raw: str) -> tuple[int, str]:
    """Spend ``raw`` and return ``(user_id, next_token)``.

    Raises ``InvalidRefreshTokenError``. Presenting a token that was already
    spent revokes its whole family before raising.
    """
    result = await db.execute(select(RefreshToken).where(RefreshToken.token_hash == _hash(raw)))
    token = result.scalar_one_or_none()
    now = datetime.now(UTC)
    if token is None or token.revoked_at is not None or _aware(token.expires_at) <= now:
        raise InvalidRefreshTokenError

    # Spend it atomically: of two concurrent requests with the same token only
    # one updates a row, the other is a reuse.
    spent = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.id == token.id, RefreshToken.used_at.is_(None))
        .values(used_at=now)
    )
    if spent.rowcount == 0:  # type: ignore[attr-defined]
        await _revoke_family(db, token.family_id)
        await db.commit()
        logger.warning("refresh_token_reuse", user_id=token.user_id)
        raise InvalidRefreshTokenError

    next_raw = await issue_refresh_token(db, token.user_id, token.family_id)
    return token.user_id, next_raw


async def revoke_refresh_family(db: AsyncSession, raw: str) -> None:
    """Revoke the family ``raw`` belongs to. An unknown token is ignored."""
    result = await db.execute(select(RefreshToken).where(RefreshToken.token_hash == _hash(raw)))
    token = result.scalar_one_or_none()
    if token is not None:
        await _revoke_family(db, token.family_id)
        await db.commit()
