"""per-workspace Telnyx account and TeXML application ids

Workspaces that bring their own Telnyx account need their own account UUID and
TeXML application for outbound dialling; the global TELNYX_ACCOUNT_SID and
TELNYX_TEXML_APPLICATION_ID remain the fallback. Identifiers, not secrets.

Revision ID: c7a3e9d15b24
Revises: a9c4e7b21d35
Create Date: 2026-12-01 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c7a3e9d15b24'
down_revision: Union[str, Sequence[str], None] = 'a9c4e7b21d35'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'user_settings',
        sa.Column(
            'telnyx_account_sid',
            sa.String(length=255),
            nullable=True,
            comment='Telnyx account UUID that owns the API key (outbound dialling); falls back to TELNYX_ACCOUNT_SID',
        ),
    )
    op.add_column(
        'user_settings',
        sa.Column(
            'telnyx_texml_application_id',
            sa.String(length=255),
            nullable=True,
            comment='TeXML application outbound calls run under; falls back to TELNYX_TEXML_APPLICATION_ID',
        ),
    )


def downgrade() -> None:
    op.drop_column('user_settings', 'telnyx_texml_application_id')
    op.drop_column('user_settings', 'telnyx_account_sid')
