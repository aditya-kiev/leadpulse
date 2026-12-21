"""Keep historical booking flags separate from provider evidence."""

from alembic import op
import sqlalchemy as sa

revision = "004b_meeting_evidence"
down_revision = "004_password_reset_tokens"


def upgrade():
    op.add_column(
        "lead_conversations",
        sa.Column("meeting_status", sa.String(24), nullable=False, server_default="none"),
    )
    op.add_column(
        "lead_conversations", sa.Column("provider_event_id", sa.String(255), nullable=True)
    )


def downgrade():
    op.drop_column("lead_conversations", "provider_event_id")
    op.drop_column("lead_conversations", "meeting_status")
