"""operator_account: the one user id bound to the server's provider keys

Revision ID: 0007_operator_account
Revises: 0006_llm_usage
"""

from alembic import op

revision = "0007_operator_account"
down_revision = "0006_llm_usage"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE operator_account (
          id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
          user_id UUID NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
          created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS operator_account")
