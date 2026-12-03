"""conversations: index user_id for the per-user row cap

Revision ID: 0007_conversations_user_index
Revises: 0006_llm_usage
"""

from alembic import op

revision = "0007_conversations_user_index"
down_revision = "0006_llm_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX idx_conversations_user ON conversations (user_id)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_conversations_user")
