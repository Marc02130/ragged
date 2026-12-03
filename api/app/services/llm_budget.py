from __future__ import annotations

import time
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import text

from app import db
from app.config import settings

_PRUNE = text(
    "DELETE FROM llm_usage WHERE user_id = :user_id AND window_start < :window_start"
)
_RESERVE = text(
    """
    INSERT INTO llm_usage AS u (user_id, window_start, requests, tokens)
    SELECT :user_id, :window_start, 1, CAST(:tokens AS BIGINT)
    WHERE 1 <= CAST(:request_limit AS BIGINT)
      AND CAST(:tokens AS BIGINT) <= CAST(:token_limit AS BIGINT)
    ON CONFLICT (user_id, window_start) DO UPDATE
    SET requests = u.requests + 1,
        tokens = u.tokens + EXCLUDED.tokens
    WHERE u.requests + 1 <= CAST(:request_limit AS BIGINT)
      AND u.tokens + EXCLUDED.tokens <= CAST(:token_limit AS BIGINT)
    RETURNING u.requests
    """
)


class LlmBudgetExceeded(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("Chat budget for this account is spent; try again later")
        self.retry_after = retry_after


def reserve(user_id: UUID, max_tokens: int) -> None:
    """Count one provider call and its max_tokens against the user's window, or refuse.

    Commits on its own connection so the charge stands even if the request rolls back.
    """
    window = max(1, int(settings.LLM_BUDGET_WINDOW_SECONDS))
    now = int(time.time())
    start = now - now % window
    window_start = datetime.fromtimestamp(start, tz=timezone.utc)
    with db.usage_engine.begin() as connection:
        connection.execute(_PRUNE, {"user_id": user_id, "window_start": window_start})
        reserved = connection.execute(
            _RESERVE,
            {
                "user_id": user_id,
                "window_start": window_start,
                "tokens": int(max_tokens),
                "request_limit": int(settings.LLM_REQUEST_BUDGET_PER_USER),
                "token_limit": int(settings.LLM_TOKEN_BUDGET_PER_USER),
            },
        ).first()
    if reserved is None:
        raise LlmBudgetExceeded(retry_after=start + window - now)
