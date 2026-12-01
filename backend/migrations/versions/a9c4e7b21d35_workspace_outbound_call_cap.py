"""workspace outbound call cap

Adds ``workspaces.max_concurrent_outbound_calls`` (NULL: use the default).

Revision ID: a9c4e7b21d35
Revises: f1b8d2c47a93
Create Date: 2026-12-01 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a9c4e7b21d35'
down_revision: Union[str, Sequence[str], None] = 'f1b8d2c47a93'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'workspaces',
        sa.Column(
            'max_concurrent_outbound_calls',
            sa.Integer(),
            nullable=True,
            comment='Per-workspace cap on live outbound calls; NULL uses the default',
        ),
    )


def downgrade() -> None:
    op.drop_column('workspaces', 'max_concurrent_outbound_calls')
