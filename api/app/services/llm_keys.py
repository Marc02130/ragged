from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy.orm import Session

from app.config import settings
from app.crypto import decrypt_secret, encrypt_secret
from app.models import MAX_PROVIDER_KEY_CHARS, User, UserLlmSettings
from app.operator import is_operator

PROVIDERS = ("openai", "xai", "anthropic")
CHAT_MODELS = {
    "openai": settings.OPENAI_CHAT_MODEL,
    "xai": settings.XAI_CHAT_MODEL,
    "anthropic": settings.ANTHROPIC_CHAT_MODEL,
}
_ENV_KEYS = {
    "openai": "OPENAI_API_KEY",
    "xai": "XAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
}


def _is_placeholder(key: str) -> bool:
    return (
        not key
        or key in {"sk-not-set", "sk-replace-me"}
        or key.startswith("sk-test")
        or key.startswith("sk-replace")
    )


def get_or_create_settings(session: Session, user: User) -> UserLlmSettings:
    row = session.get(UserLlmSettings, user.id)
    if row is None:
        row = UserLlmSettings(user_id=user.id, chat_provider="openai")
        session.add(row)
        session.flush()
    return row


def _operator_key(provider: str) -> str | None:
    env = getattr(settings, _ENV_KEYS[provider]) if provider in _ENV_KEYS else ""
    return None if _is_placeholder(env) else env


def operator_fallback_reserved(session: Session, user: User) -> bool:
    """True when an operator key exists that this account is not allowed to use."""
    return not is_operator(session, user) and any(_operator_key(name) for name in PROVIDERS)


def configured_map(
    session: Session, row: UserLlmSettings | None, user: User
) -> dict[str, bool]:
    operator = is_operator(session, user)
    return {
        name: bool(row and getattr(row, f"{name}_key_enc"))
        or (operator and _operator_key(name) is not None)
        for name in PROVIDERS
    }


def resolve_key(
    session: Session, row: UserLlmSettings | None, provider: str, user: User
) -> str | None:
    if provider not in PROVIDERS:
        return None
    enc = getattr(row, f"{provider}_key_enc") if row else None
    if enc:
        plain = decrypt_secret(enc)
        if not _is_placeholder(plain):
            return plain
    if is_operator(session, user):
        return _operator_key(provider)
    return None


@dataclass(frozen=True)
class ChatCredential:
    user_id: UUID
    provider: str
    model: str
    key: str = field(repr=False)


def resolve_chat_credential(session: Session, user: User) -> ChatCredential | None:
    row = get_or_create_settings(session, user)
    provider = row.chat_provider
    key = resolve_key(session, row, provider, user)
    if key is None:
        return None
    return ChatCredential(
        user_id=user.id, provider=provider, model=CHAT_MODELS[provider], key=key
    )


def apply_update(
    session: Session,
    user: User,
    *,
    openai_api_key: str | None = None,
    xai_api_key: str | None = None,
    anthropic_api_key: str | None = None,
    chat_provider: str | None = None,
) -> UserLlmSettings:
    for key in (openai_api_key, xai_api_key, anthropic_api_key):
        if key is not None and len(key) > MAX_PROVIDER_KEY_CHARS:
            raise ValueError(f"API key must be at most {MAX_PROVIDER_KEY_CHARS} characters")
    row = get_or_create_settings(session, user)
    if openai_api_key is not None:
        row.openai_key_enc = encrypt_secret(openai_api_key) if openai_api_key.strip() else None
    if xai_api_key is not None:
        row.xai_key_enc = encrypt_secret(xai_api_key) if xai_api_key.strip() else None
    if anthropic_api_key is not None:
        row.anthropic_key_enc = (
            encrypt_secret(anthropic_api_key) if anthropic_api_key.strip() else None
        )
    if chat_provider is not None:
        if chat_provider not in PROVIDERS:
            raise ValueError("invalid chat_provider")
        row.chat_provider = chat_provider
    flags = configured_map(session, row, user)
    if not flags.get(row.chat_provider):
        if chat_provider is not None:
            raise ValueError(f"no API key configured for {chat_provider}")
        for name in PROVIDERS:
            if flags[name]:
                row.chat_provider = name
                break
    row.updated_at = datetime.now(timezone.utc)
    session.commit()
    session.refresh(row)
    return row
