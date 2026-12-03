"""per-user chat provider usage budget

Revision ID: 0004_llm_usage
Revises: 0003_local_embeddings
"""

from alembic import op

revision = "0004_llm_usage"
down_revision = "0003_local_embeddings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE llm_usage (
          user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          window_start TIMESTAMPTZ NOT NULL,
          requests INTEGER NOT NULL DEFAULT 0,
          tokens BIGINT NOT NULL DEFAULT 0,
          PRIMARY KEY (user_id, window_start)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS llm_usage")
