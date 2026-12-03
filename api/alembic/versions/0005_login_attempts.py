"""login_attempts: per-email password check budget

Revision ID: 0005_login_attempts
Revises: 0004_user_sessions
"""

from alembic import op

revision = "0005_login_attempts"
down_revision = "0004_user_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE login_attempts (
          id BIGSERIAL PRIMARY KEY,
          email TEXT NOT NULL,
          attempted_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX idx_login_attempts_email ON login_attempts (email, attempted_at)")
    op.execute("CREATE INDEX ix_login_attempts_attempted_at ON login_attempts (attempted_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS login_attempts")
