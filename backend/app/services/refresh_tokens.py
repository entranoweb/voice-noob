"""Issue, rotate and revoke refresh tokens (see ``app.models.refresh_token``)."""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.refresh_token import RefreshToken

logger = structlog.get_logger()


# A token spent this recently, and still the family's most recent spent one, is
# a second tab holding the cookie the first tab just replaced, not a thief.
REFRESH_GRACE_SECONDS = 30


class InvalidRefreshTokenError(Exception):
    """The token is unknown, expired, revoked or was already used."""


class ConcurrentRefreshError(Exception):
    """The token was spent a moment ago by another request of the same browser.

    The family stays alive: the browser now holds the newer cookie and can retry.
    """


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


async def _is_recent_previous(db: AsyncSession, token: RefreshToken, now: datetime) -> bool:
    """Whether ``token`` is the family's latest spent token and was spent within the grace window."""
    await db.refresh(token)
    if token.used_at is None or now - _aware(token.used_at) > timedelta(
        seconds=REFRESH_GRACE_SECONDS
    ):
        return False
    latest = await db.execute(
        select(RefreshToken.id)
        .where(RefreshToken.family_id == token.family_id, RefreshToken.used_at.is_not(None))
        .order_by(RefreshToken.used_at.desc())
        .limit(1)
    )
    return latest.scalar_one() == token.id


async def purge_expired_refresh_tokens(db: AsyncSession, user_id: int) -> None:
    """Delete this user's expired rows (revoked ones included); the caller commits."""
    await db.execute(
        delete(RefreshToken).where(
            RefreshToken.user_id == user_id, RefreshToken.expires_at < datetime.now(UTC)
        )
    )


async def rotate_refresh_token(db: AsyncSession, raw: str) -> tuple[int, str]:
    """Spend ``raw`` and return ``(user_id, next_token)``.

    Raises ``ConcurrentRefreshError`` for the previous token inside the grace window
    (nothing is revoked), else ``InvalidRefreshTokenError``. Presenting a token that was already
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
        if await _is_recent_previous(db, token, now):
            raise ConcurrentRefreshError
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
