"""server-side sessions so sign-out revokes the cookie

Revision ID: 0004_user_sessions
Revises: 0003_local_embeddings
"""

from alembic import op

revision = "0004_user_sessions"
down_revision = "0003_local_embeddings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE user_sessions (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
          user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
          expires_at TIMESTAMPTZ NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX idx_user_sessions_user ON user_sessions(user_id)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS user_sessions")
