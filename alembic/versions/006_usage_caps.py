"""usage_caps

Revision ID: 006_usage_caps
Revises: 005c_score_context
Create Date: 2026-12-21 01:07:50.689940

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "006_usage_caps"
down_revision: Union[str, None] = "005c_score_context"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("organizations", sa.Column("daily_message_cap", sa.Integer(), nullable=True))
    op.add_column("organizations", sa.Column("daily_llm_call_cap", sa.Integer(), nullable=True))
    op.add_column("usage_logs", sa.Column("llm_calls", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("usage_logs", "llm_calls")
    op.drop_column("organizations", "daily_llm_call_cap")
    op.drop_column("organizations", "daily_message_cap")
