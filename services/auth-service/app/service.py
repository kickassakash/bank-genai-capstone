"""Auth business logic: registration, login (with lockout), token validation, admin seeding."""
import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.common.errors import APIError
from app.common.logging import log_fields
from app.common.security import CurrentUser
from app.lockout import LoginLockout
from app.models import ROLE_ADMIN, ROLE_CUSTOMER, User, utcnow
from app.passwords import PasswordHasher
from app.schemas import USERNAME_RE, normalize_username
from app.tokens import TokenIssuer

log = logging.getLogger("auth")


class AuthService:
    def __init__(self, hasher: PasswordHasher, issuer: TokenIssuer, lockout: LoginLockout):
        self.hasher = hasher
        self.issuer = issuer
        self.lockout = lockout

    # ------------------------------------------------------------------ registration
    def register(self, db: Session, username: str, password: str, email: str | None) -> User:
        if db.scalar(select(User.id).where(User.username == username)) is not None:
            raise APIError(409, "USERNAME_TAKEN", "That username is already taken")
        user = User(username=username, email=email, password_hash=self.hasher.hash(password),
                    role=ROLE_CUSTOMER, is_active=True)
        db.add(user)
        try:
            db.commit()
        except IntegrityError:  # concurrent registration of the same username
            db.rollback()
            raise APIError(409, "USERNAME_TAKEN", "That username is already taken")
        db.refresh(user)
        log_fields(log, "user registered", user_id=user.id, role=user.role)
        return user

    # ------------------------------------------------------------------ login
    def login(self, db: Session, username: str, password: str) -> tuple[User, str]:
        retry_after = self.lockout.retry_after(username)
        if retry_after:
            log_fields(log, "login blocked: too many failed attempts", logging.WARNING, retry_after_s=retry_after)
            raise APIError(429, "TOO_MANY_ATTEMPTS",
                           "Too many failed login attempts. Try again later.",
                           details={"retry_after_seconds": retry_after},
                           headers={"Retry-After": str(retry_after)})

        user = db.scalar(select(User).where(User.username == username))
        # Always run exactly one bcrypt verification, whether or not the user exists.
        password_ok = self.hasher.verify(password, user.password_hash if user else None)
        if user is None or not password_ok or not user.is_active:
            locked = self.lockout.register_failure(username)
            log_fields(log, "login failed", logging.WARNING,
                       reason="unknown_user" if user is None else ("inactive" if password_ok else "bad_password"),
                       user_id=user.id if user else None, locked=locked)
            raise APIError(401, "INVALID_CREDENTIALS", "Invalid username or password",
                           headers={"WWW-Authenticate": "Bearer"})

        self.lockout.reset(username)
        user.last_login_at = utcnow()
        db.commit()
        db.refresh(user)
        token = self.issuer.issue(user)
        log_fields(log, "login succeeded", user_id=user.id, role=user.role)
        return user, token

    # ------------------------------------------------------------------ token -> live user
    @staticmethod
    def active_user(db: Session, caller: CurrentUser) -> User:
        """Resolve a verified token to a user that still exists, is active and has the same role."""
        user = db.get(User, caller.user_id)
        if user is None:
            raise APIError(401, "INVALID_TOKEN", "User no longer exists",
                           headers={"WWW-Authenticate": "Bearer"})
        if not user.is_active:
            raise APIError(401, "USER_DISABLED", "User account is disabled",
                           headers={"WWW-Authenticate": "Bearer"})
        if user.role != caller.role:
            # Role changed since the token was issued: force a fresh login.
            raise APIError(401, "INVALID_TOKEN", "Token is stale, please log in again",
                           headers={"WWW-Authenticate": "Bearer"})
        return user

    # ------------------------------------------------------------------ admin seed
    def seed_admin(self, db: Session, username: str | None, password: str | None) -> None:
        if not username or not password:
            log_fields(log, "admin seed skipped: ADMIN_USERNAME/ADMIN_PASSWORD not set", logging.WARNING)
            return
        username = normalize_username(username)
        if not USERNAME_RE.fullmatch(username):
            log_fields(log, "admin seed skipped: ADMIN_USERNAME is not a valid username", logging.ERROR)
            return
        existing = db.scalar(select(User).where(User.username == username))
        if existing is not None:
            if existing.role != ROLE_ADMIN:
                log_fields(log, "admin seed skipped: username exists with a non-admin role", logging.WARNING,
                           user_id=existing.id)
            else:
                log_fields(log, "admin user already present", user_id=existing.id)
            return
        try:
            admin = User(username=username, password_hash=self.hasher.hash(password), role=ROLE_ADMIN,
                         is_active=True)
        except ValueError:
            log_fields(log, "admin seed skipped: ADMIN_PASSWORD longer than 72 bytes", logging.ERROR)
            return
        db.add(admin)
        try:
            db.commit()
        except IntegrityError:  # another replica seeded it first
            db.rollback()
            return
        log_fields(log, "admin user seeded", user_id=admin.id, username=username)
