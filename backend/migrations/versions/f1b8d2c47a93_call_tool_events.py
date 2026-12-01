"""call tool events

One row per tool execution during a call, so a call's tool results can be read
back through the API instead of living only in OpenTelemetry spans.

Revision ID: f1b8d2c47a93
Revises: b4c1d7e2a9f3
Create Date: 2026-12-01 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'f1b8d2c47a93'
down_revision: Union[str, Sequence[str], None] = 'b4c1d7e2a9f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'call_tool_events',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('call_record_id', sa.Uuid(), nullable=False),
        sa.Column('tool_name', sa.String(length=100), nullable=False),
        sa.Column(
            'arguments',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            comment='Arguments the model passed, secrets masked and size-capped',
        ),
        sa.Column(
            'result_summary',
            sa.Text(),
            nullable=True,
            comment="The tool's result as JSON text, secrets masked, capped",
        ),
        sa.Column(
            'ok', sa.Boolean(), nullable=False, comment='True only if the tool reported success'
        ),
        sa.Column('error', sa.Text(), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            'offset_ms',
            sa.Integer(),
            nullable=False,
            comment='Milliseconds from call_records.started_at to when the tool started',
        ),
        sa.Column('duration_ms', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['call_record_id'], ['call_records.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_call_tool_events_call_record_id', 'call_tool_events', ['call_record_id']
    )
    op.create_index(
        'ix_call_tool_events_call_started',
        'call_tool_events',
        ['call_record_id', 'started_at'],
    )


def downgrade() -> None:
    op.drop_index('ix_call_tool_events_call_started', table_name='call_tool_events')
    op.drop_index('ix_call_tool_events_call_record_id', table_name='call_tool_events')
    op.drop_table('call_tool_events')
