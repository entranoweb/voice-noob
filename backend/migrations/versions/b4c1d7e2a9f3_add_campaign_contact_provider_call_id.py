"""Add provider_call_id to campaign_contacts

Revision ID: b4c1d7e2a9f3
Revises: e3a7c9d41f68
Create Date: 2026-12-01 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'b4c1d7e2a9f3'
down_revision: Union[str, Sequence[str], None] = 'e3a7c9d41f68'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'campaign_contacts',
        sa.Column(
            'provider_call_id',
            sa.String(length=255),
            nullable=True,
            comment='Carrier call id of the latest attempt; null until the carrier accepts it',
        ),
    )


def downgrade() -> None:
    op.drop_column('campaign_contacts', 'provider_call_id')
