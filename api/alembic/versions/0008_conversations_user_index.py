"""conversations: index user_id for the per-user row cap

Revision ID: 0008_conversations_user_index
Revises: 0007_operator_account
"""

from alembic import op

revision = "0008_conversations_user_index"
down_revision = "0007_operator_account"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX idx_conversations_user ON conversations (user_id)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_conversations_user")
