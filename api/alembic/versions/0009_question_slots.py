"""question_slots: one in-flight question per user without holding a connection

Revision ID: 0009_question_slots
Revises: 0008_conversations_user_index
"""

from alembic import op

revision = "0009_question_slots"
down_revision = "0008_conversations_user_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE question_slots (
          user_id UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
          token UUID NOT NULL,
          started_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS question_slots")
