"""HTTP routes for /auth/*."""
from typing import Iterator

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from sqlalchemy.orm import Session

from app.common.security import CurrentUser, get_current_user
from app.events import AuthEvents
from app.models import as_utc
from app.schemas import (ErrorResponse, LoginRequest, LoginResponse, RegisterRequest, RegisterResponse, UserResponse,
                         ValidateResponse)
from app.service import AuthService

router = APIRouter(prefix="/auth", tags=["auth"])

_ERR = {"model": ErrorResponse}


def get_db(request: Request) -> Iterator[Session]:
    db = request.app.state.session_factory()
    try:
        yield db
    finally:
        db.close()


def get_service(request: Request) -> AuthService:
    return request.app.state.auth_service


def get_events(request: Request) -> AuthEvents:
    return request.app.state.events


@router.post("/register", response_model=RegisterResponse, status_code=201, summary="Register a customer user",
             responses={409: _ERR, 422: _ERR})
def register(body: RegisterRequest, background: BackgroundTasks, db: Session = Depends(get_db),
             svc: AuthService = Depends(get_service), events: AuthEvents = Depends(get_events)):
    user = svc.register(db, body.username, body.password, body.email)
    background.add_task(events.publish, events.user_event("user.registered", user))
    return RegisterResponse(user_id=user.id, username=user.username, role=user.role,
                            created_at=as_utc(user.created_at))


@router.post("/login", response_model=LoginResponse, summary="Exchange credentials for a JWT",
             responses={401: _ERR, 429: _ERR})
def login(body: LoginRequest, background: BackgroundTasks, db: Session = Depends(get_db),
          svc: AuthService = Depends(get_service), events: AuthEvents = Depends(get_events)):
    user, token = svc.login(db, body.username, body.password)
    background.add_task(events.publish, events.user_event("user.login", user))
    return LoginResponse(access_token=token, expires_in=svc.issuer.expires_in, user_id=user.id,
                         username=user.username, role=user.role)


@router.get("/validate", response_model=ValidateResponse, summary="Validate a bearer token (used by the gateway)",
            responses={401: _ERR})
def validate(caller: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    user = AuthService.active_user(db, caller)
    return ValidateResponse(user_id=user.id, username=user.username, role=user.role)


@router.get("/me", response_model=UserResponse, summary="The authenticated user's record", responses={401: _ERR})
def me(caller: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)):
    user = AuthService.active_user(db, caller)
    return UserResponse(user_id=user.id, username=user.username, email=user.email, role=user.role,
                        is_active=user.is_active, created_at=as_utc(user.created_at),
                        last_login_at=as_utc(user.last_login_at))
