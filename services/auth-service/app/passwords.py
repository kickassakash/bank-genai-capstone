"""bcrypt password hashing with a constant-time path for unknown users."""
import bcrypt

# bcrypt only uses the first 72 bytes of input (bcrypt>=5 raises instead of silently truncating).
BCRYPT_MAX_BYTES = 72


class PasswordHasher:
    def __init__(self, rounds: int = 12):
        self.rounds = rounds
        # Hash of a random value, verified against when the user does not exist so that
        # "unknown user" and "wrong password" take the same time (no username enumeration).
        self._dummy_hash = bcrypt.hashpw(b"kestrel-dummy-password", bcrypt.gensalt(rounds))

    def hash(self, password: str) -> str:
        raw = password.encode("utf-8")
        if len(raw) > BCRYPT_MAX_BYTES:
            raise ValueError("password too long for bcrypt")
        return bcrypt.hashpw(raw, bcrypt.gensalt(self.rounds)).decode("ascii")

    def verify(self, password: str, password_hash: str | None) -> bool:
        """Return True if the password matches. Always performs one bcrypt check."""
        raw = password.encode("utf-8")
        too_long = len(raw) > BCRYPT_MAX_BYTES
        candidate = raw[:BCRYPT_MAX_BYTES]
        target = password_hash.encode("ascii") if password_hash else self._dummy_hash
        try:
            ok = bcrypt.checkpw(candidate, target)
        except ValueError:  # malformed stored hash
            ok = False
        return ok and password_hash is not None and not too_long
