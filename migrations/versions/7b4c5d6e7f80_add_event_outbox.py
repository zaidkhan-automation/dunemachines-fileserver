"""add transactional event outbox

Revision ID: 7b4c5d6e7f80
Revises: f3a91c7e2b04
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "7b4c5d6e7f80"
down_revision = "f3a91c7e2b04"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "event_outbox",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("event_type", sa.String(128), nullable=False),
        sa.Column("payload", postgresql.JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("attempt_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime, nullable=False),
        sa.Column("locked_until", sa.DateTime, nullable=True),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("delivered_at", sa.DateTime, nullable=True),
    )
    op.create_index("idx_event_outbox_pending", "event_outbox", ["next_attempt_at", "locked_until"])
    op.create_index("idx_event_outbox_delivered", "event_outbox", ["delivered_at"])


def downgrade():
    op.drop_index("idx_event_outbox_delivered", table_name="event_outbox")
    op.drop_index("idx_event_outbox_pending", table_name="event_outbox")
    op.drop_table("event_outbox")
