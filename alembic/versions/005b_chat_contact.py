"""chat_contact

Revision ID: 005b_chat_contact
Revises: 005_callback_requests
Create Date: 2026-12-21 00:24:07.090067

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "005b_chat_contact"
down_revision: Union[str, None] = "005_callback_requests"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "lead_conversations", sa.Column("contact_email", sa.String(length=254), nullable=True)
    )
    op.add_column(
        "lead_conversations", sa.Column("contact_phone", sa.String(length=16), nullable=True)
    )
    op.add_column(
        "lead_conversations", sa.Column("contact_permission", sa.Boolean(), nullable=True)
    )
    op.add_column(
        "lead_conversations", sa.Column("contact_step", sa.String(length=16), nullable=True)
    )
    op.add_column(
        "lead_conversations",
        sa.Column("contact_retries", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("lead_conversations", "contact_retries")
    op.drop_column("lead_conversations", "contact_step")
    op.drop_column("lead_conversations", "contact_permission")
    op.drop_column("lead_conversations", "contact_phone")
    op.drop_column("lead_conversations", "contact_email")
