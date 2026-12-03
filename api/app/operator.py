"""The operator account: the one user allowed to fall back to the server's provider keys.

The grant is a user id written by `python -m app.bootstrap_operator`, which only
someone with shell access to the API container can run. Matching
OPERATOR_ACCOUNT_EMAIL alone never grants anything; the setting only names the
address that the bootstrap step uses and that public registration refuses.
"""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.auth_utils import hash_password
from app.config import settings
from app.models import OperatorAccount, User, UserSession


class OperatorBootstrapError(Exception):
    pass


def operator_email() -> str:
    return settings.OPERATOR_ACCOUNT_EMAIL.strip().lower()


def is_reserved_email(email: str) -> bool:
    reserved = operator_email()
    return bool(reserved) and email.strip().lower() == reserved


def is_operator(session: Session, user: User) -> bool:
    if not is_reserved_email(user.email):
        return False
    bound = session.scalar(select(OperatorAccount.user_id))
    return bound is not None and bound == user.id


def bootstrap(session: Session, password: str, *, adopt_existing: bool = False) -> User:
    """Create (or, with adopt_existing, take over) the operator user and bind its id."""
    email = operator_email()
    if not email:
        raise OperatorBootstrapError("OPERATOR_ACCOUNT_EMAIL is not set")
    if len(password) < 8:
        raise OperatorBootstrapError("password must be at least 8 characters")
    password_hash = hash_password(password)
    user = session.scalar(select(User).where(User.email == email).with_for_update())
    if user is None:
        user = User(email=email, password_hash=password_hash)
        session.add(user)
        session.flush()
    elif not adopt_existing:
        raise OperatorBootstrapError(
            f"an account for {email} already exists; it may not be yours. "
            "Re-run with --adopt-existing to reset its password, end its sessions, "
            "and bind it as the operator, or delete it first."
        )
    else:
        user.password_hash = password_hash
        session.execute(delete(UserSession).where(UserSession.user_id == user.id))
    session.execute(
        insert(OperatorAccount)
        .values(id=1, user_id=user.id)
        .on_conflict_do_update(index_elements=[OperatorAccount.id], set_={"user_id": user.id})
    )
    session.commit()
    session.refresh(user)
    return user
