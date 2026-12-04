from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth_throttle import clear_login_attempts, password_hash_slot, reserve_login_attempt
from app.auth_utils import (
    end_session,
    hash_password,
    set_session_cookie,
    clear_session_cookie,
    start_session,
    verify_password,
)
from app.config import settings
from app.db import get_db
from app.deps import get_current_user
from app.models import User
from app.operator import is_reserved_email
from app.schemas import AuthCredentials, UserOut

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def register(
    body: AuthCredentials,
    request: Request,
    response: Response,
    session: Session = Depends(get_db),
) -> User:
    with password_hash_slot(request):
        password_hash = hash_password(body.password)
    if is_reserved_email(body.email):
        raise HTTPException(status_code=409, detail="Email already registered")
    user = User(email=body.email.lower(), password_hash=password_hash)
    session.add(user)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status_code=409, detail="Email already registered") from None
    session.refresh(user)
    set_session_cookie(response, start_session(session, user))
    return user


@router.post("/login", response_model=UserOut)
def login(
    body: AuthCredentials,
    request: Request,
    response: Response,
    session: Session = Depends(get_db),
) -> User:
    email = body.email.lower()
    with password_hash_slot(request):
        reserve_login_attempt(session, email)
        user = session.scalar(select(User).where(User.email == email))
        if not verify_password(body.password, user.password_hash if user else None) or user is None:
            raise HTTPException(status_code=401, detail="Invalid email or password")
    clear_login_attempts(session, email)
    set_session_cookie(response, start_session(session, user))
    return user


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(request: Request, response: Response, session: Session = Depends(get_db)) -> None:
    end_session(session, request.cookies.get(settings.COOKIE_NAME))
    clear_session_cookie(response)


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)) -> User:
    return user
