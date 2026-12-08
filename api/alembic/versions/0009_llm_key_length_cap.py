"""user_llm_settings: cap stored provider key ciphertext length

Revision ID: 0009_llm_key_length_cap
Revises: 0008_conversations_user_index
"""

from alembic import op

revision = "0009_llm_key_length_cap"
down_revision = "0008_conversations_user_index"
branch_labels = None
depends_on = None

MAX_CIPHERTEXT_CHARS = 4096
COLUMNS = ("openai_key_enc", "xai_key_enc", "anthropic_key_enc")


def upgrade() -> None:
    for column in COLUMNS:
        # Ciphertext this long cannot hold a real provider key, so it is cleared
        # rather than kept as unaccounted storage.
        op.execute(
            f"UPDATE user_llm_settings SET {column} = NULL "
            f"WHERE char_length({column}) > {MAX_CIPHERTEXT_CHARS}"
        )
        op.execute(
            f"ALTER TABLE user_llm_settings ADD CONSTRAINT "
            f"user_llm_settings_{column}_length_check "
            f"CHECK (char_length({column}) <= {MAX_CIPHERTEXT_CHARS})"
        )


def downgrade() -> None:
    for column in COLUMNS:
        op.execute(
            f"ALTER TABLE user_llm_settings DROP CONSTRAINT IF EXISTS "
            f"user_llm_settings_{column}_length_check"
        )
