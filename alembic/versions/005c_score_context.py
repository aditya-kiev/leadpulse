"""score_context

Revision ID: 005c_score_context
Revises: 005b_chat_contact
Create Date: 2026-12-21 00:57:17.861223

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "005c_score_context"
down_revision: Union[str, None] = "005b_chat_contact"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("lead_conversations", sa.Column("budget_original", sa.Text(), nullable=True))
    op.add_column("lead_conversations", sa.Column("score_breakdown", sa.JSON(), nullable=True))
    op.add_column(
        "lead_conversations", sa.Column("needs_human_context", sa.Boolean(), nullable=True)
    )
    op.add_column("lead_conversations", sa.Column("negative_turns", sa.Integer(), nullable=True))
    op.add_column("lead_conversations", sa.Column("language_notice", sa.Boolean(), nullable=True))
    op.add_column(
        "lead_conversations", sa.Column("guardrail_violations", sa.Integer(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("lead_conversations", "guardrail_violations")
    op.drop_column("lead_conversations", "language_notice")
    op.drop_column("lead_conversations", "negative_turns")
    op.drop_column("lead_conversations", "needs_human_context")
    op.drop_column("lead_conversations", "score_breakdown")
    op.drop_column("lead_conversations", "budget_original")
