"""Passwords and tokens for the demo login (S1-R61, stack.md: seeded users + PyJWT carrying the role)."""

import base64
import hashlib
import hmac
import math
import secrets
import time
from collections import deque
from datetime import UTC, datetime, timedelta

import jwt

from .config import Settings

_N, _R, _P = 2**14, 8, 1  # scrypt cost: ~16 MB, a few ms per check

JWT_ISSUER = "medx-backend"
JWT_AUDIENCE = "medx-dashboard"
JWT_LEEWAY_SECONDS = 30
"""Allowed clock difference between machines when checking exp and iat."""

SERVICE_TOKEN_PREFIX = "mxs_"
"""Service tokens start with this, so they are easy to spot in logs and secret scanners. Login tokens never do."""


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P)
    return f"scrypt${_N}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt_b64), n=int(n), r=int(r), p=int(p)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, base64.b64decode(digest_b64))


def issue_token(user_id: str, role: str, settings: Settings) -> tuple[str, datetime]:
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=settings.jwt_ttl_minutes)
    claims = {"iss": JWT_ISSUER, "aud": JWT_AUDIENCE, "sub": user_id, "role": role, "iat": now, "exp": expires_at}
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256"), expires_at


def read_token(token: str, settings: Settings) -> str:
    """Return the user id in a valid login token. Raises jwt.InvalidTokenError otherwise."""
    return read_claims(token, settings)["sub"]


def read_claims(token: str, settings: Settings) -> dict:
    """All claims of a valid login token (`sub`, `role`, `exp`, ...). Raises jwt.InvalidTokenError otherwise."""
    return jwt.decode(
        token,
        settings.jwt_secret,
        algorithms=["HS256"],
        audience=JWT_AUDIENCE,
        issuer=JWT_ISSUER,
        leeway=JWT_LEEWAY_SECONDS,
        options={"require": ["iss", "aud", "sub", "role", "iat", "exp"]},
    )


def new_service_token() -> str:
    """A random service token (256 bits). Shown once; store only service_token_hash() of it."""
    return SERVICE_TOKEN_PREFIX + secrets.token_urlsafe(32)


def is_service_token(token: str) -> bool:
    return token.startswith(SERVICE_TOKEN_PREFIX)


def service_token_hash(token: str) -> str:
    """sha256 is enough here: the token is random, so there is nothing to guess with a dictionary."""
    return hashlib.sha256(token.encode()).hexdigest()


class LoginLimiter:
    """Counts failed logins per (username, client IP) in memory (S2-R48).

    After `max_failures` failures within `window` seconds, further tries for that pair are refused
    until the oldest failure is `window` seconds old. A successful login clears the count. The counts
    live in one process: with several workers each counts on its own, and a restart clears them.
    """

    MAX_KEYS = 10_000
    """At most this many pairs are tracked; above it the pair that failed least recently is dropped."""

    def __init__(self, max_failures: int, window: float, clock=time.monotonic) -> None:
        self.max_failures = max_failures
        self.window = window
        self._clock = clock
        self._failures: dict[tuple[str, str], deque[float]] = {}

    def _recent(self, key: tuple[str, str]) -> deque[float]:
        times = self._failures.get(key, deque())
        cutoff = self._clock() - self.window
        while times and times[0] <= cutoff:
            times.popleft()
        return times

    def retry_after(self, username: str, ip: str) -> int:
        """Seconds until this pair may try again; 0 if it may try now."""
        times = self._recent((username, ip))
        if len(times) < self.max_failures:
            return 0
        return max(1, math.ceil(times[-self.max_failures] + self.window - self._clock()))

    def failed(self, username: str, ip: str) -> None:
        key = (username, ip)
        times = self._recent(key)
        times.append(self._clock())
        self._failures.pop(key, None)
        self._failures[key] = times  # dicts keep insertion order: the first key failed least recently
        while len(self._failures) > self.MAX_KEYS:
            del self._failures[next(iter(self._failures))]

    def succeeded(self, username: str, ip: str) -> None:
        self._failures.pop((username, ip), None)
