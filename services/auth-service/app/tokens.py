"""JWT issuing (HS256). Verification is done by app.common.security in every service."""
import datetime
import uuid

import jwt

from app.common.security import JWT_ALGORITHM, JWT_ISSUER
from app.models import User


class TokenIssuer:
    def __init__(self, secret: str, expires_minutes: int):
        self._secret = secret
        self.expires_in = expires_minutes * 60

    def issue(self, user: User, now: datetime.datetime | None = None) -> str:
        now = now or datetime.datetime.now(datetime.timezone.utc)
        claims = {
            "sub": user.id,
            "username": user.username,
            "role": user.role,
            "iat": int(now.timestamp()),
            "exp": int(now.timestamp()) + self.expires_in,
            "iss": JWT_ISSUER,
            "jti": uuid.uuid4().hex,
        }
        return jwt.encode(claims, self._secret, algorithm=JWT_ALGORITHM)
