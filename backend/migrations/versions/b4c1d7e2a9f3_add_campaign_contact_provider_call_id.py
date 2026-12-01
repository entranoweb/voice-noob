"""Add provider_call_id to campaign_contacts, and campaign links to call_records

Also makes call_records.provider_call_id nullable (a campaign call is recorded
before the carrier names it) and adds call_records.campaign_contact_id.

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
    # A campaign call gets its call record when the dialer claims the contact,
    # before the carrier has named the call.
    op.alter_column('call_records', 'provider_call_id', existing_type=sa.String(length=255), nullable=True)
    op.add_column(
        'call_records',
        sa.Column('campaign_contact_id', sa.Uuid(), nullable=True, comment='Campaign contact this call is an attempt for, if it is a campaign call'),
    )
    op.create_index('ix_call_records_campaign_contact_id', 'call_records', ['campaign_contact_id'])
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
    op.drop_index('ix_call_records_campaign_contact_id', table_name='call_records')
    op.drop_column('call_records', 'campaign_contact_id')
    # Rows still waiting for a carrier id cannot satisfy NOT NULL.
    op.execute("DELETE FROM call_records WHERE provider_call_id IS NULL")
    op.alter_column('call_records', 'provider_call_id', existing_type=sa.String(length=255), nullable=False)
    op.drop_column('campaign_contacts', 'provider_call_id')
