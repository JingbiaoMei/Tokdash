"""Opt-in shared secret that readers outside this machine must present.

Tokdash serves every read unauthenticated by default, which is the right default for a
loopback bind and the wrong one for ``--bind 0.0.0.0``. An operator who sets an access
token gets a gate in front of the page and every API route for any request that does not
come from this machine (``api.AccessGateMiddleware`` decides what counts as local):

- API clients send ``Authorization: Bearer <token>``.
- Browsers POST the token once to ``/api/access/login`` and get an ``HttpOnly``,
  ``SameSite=Strict`` cookie. The cookie never holds the token: it holds an expiry and a
  nonce signed with a key derived from the token, so rotating the token signs every
  browser out and nothing a cookie jar leaks can be replayed as the token itself.

The token grants reads only. It is never an input to the write gate, the write-token
endpoint, or the update plane; those keep their own rules, and the access gate is an
extra requirement on top of them, never a substitute.

Pure stdlib, no FastAPI import: ``tokdash tui`` and ``tokdash report`` resolve the same
settings as clients, and the headless report path must stay importable without the web
stack. Nothing here ever logs, prints, or formats the token value.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import stat
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

TOKEN_ENV = "TOKDASH_ACCESS_TOKEN"
TOKEN_FILE_ENV = "TOKDASH_ACCESS_TOKEN_FILE"
LOOPBACK_ENV = "TOKDASH_ACCESS_TOKEN_LOOPBACK"

MIN_TOKEN_LENGTH = 16
MAX_TOKEN_LENGTH = 512
_MAX_FILE_BYTES = 4096

COOKIE_NAME = "tokdash_access"
COOKIE_TTL_SECONDS = 30 * 24 * 3600
_COOKIE_VERSION = "v1"
_COOKIE_KEY_LABEL = b"tokdash access cookie v1"

# Failed attempts per client address inside the window lock that address out until the
# oldest one ages out. Each failure is also answered only after a short pause.
FAILURE_WINDOW_SECONDS = 10 * 60
MAX_FAILURES = 20
FAILURE_DELAY_SECONDS = 1.0

# Stable codes for the JSON error body, so clients (the dashboard, the TUI, and later the
# companions) can say "needs a token" instead of "unreachable".
ERROR_REQUIRED = "access_token_required"
ERROR_INVALID = "access_token_invalid"
ERROR_RATE_LIMITED = "access_token_rate_limited"
ERROR_MISCONFIGURED = "access_token_misconfigured"
ERROR_NOT_CONFIGURED = "access_token_not_configured"

GENERATE_HINT = "python3 -c 'import secrets; print(secrets.token_urlsafe(32))'"


class AccessTokenError(ValueError):
    """The configured access token is unusable. The server must not start without it."""


@dataclass(frozen=True)
class AccessConfig:
    # repr=False: a config that lands in a traceback or a debug log must not carry the secret.
    token: str = field(repr=False)
    source: str  # where it came from, for messages: an env var name or "file <path>"
    loopback_exempt: bool = True
    warnings: tuple = ()


def _validate(raw: str, where: str) -> str:
    token = (raw or "").strip()
    if not token:
        raise AccessTokenError(f"{where} is empty")
    if len(token) < MIN_TOKEN_LENGTH:
        raise AccessTokenError(
            f"{where} is shorter than {MIN_TOKEN_LENGTH} characters. Generate one with: {GENERATE_HINT}"
        )
    if len(token) > MAX_TOKEN_LENGTH:
        raise AccessTokenError(f"{where} is longer than {MAX_TOKEN_LENGTH} characters")
    if any(not (0x21 <= ord(ch) <= 0x7E) for ch in token):
        # Printable ASCII without spaces: it has to survive an HTTP header and a shell.
        raise AccessTokenError(f"{where} must be printable ASCII with no spaces or line breaks")
    return token


def read_token_file(path: str) -> tuple[str, tuple[str, ...]]:
    """Read and validate a token file. Returns ``(token, warnings)``."""
    p = Path(path).expanduser()
    try:
        st = p.stat()
        if not stat.S_ISREG(st.st_mode):
            raise AccessTokenError(f"access token file {p} is not a regular file")
        with p.open("rb") as handle:
            data = handle.read(_MAX_FILE_BYTES + 1)
    except AccessTokenError:
        raise
    except OSError as exc:
        raise AccessTokenError(f"cannot read access token file {p}: {exc.strerror or type(exc).__name__}") from None
    if len(data) > _MAX_FILE_BYTES:
        raise AccessTokenError(f"access token file {p} is larger than {_MAX_FILE_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise AccessTokenError(f"access token file {p} is not UTF-8 text") from None
    token = _validate(text, f"access token file {p}")
    warnings: list[str] = []
    if os.name == "posix" and st.st_mode & 0o077:
        warnings.append(f"access token file {p} is readable by other users; run: chmod 600 {p}")
    return token, tuple(warnings)


def _loopback_exempt(raw: Optional[str]) -> bool:
    value = (raw or "").strip().lower()
    if value in ("", "exempt"):
        return True
    if value == "require":
        return False
    raise AccessTokenError(f"{LOOPBACK_ENV} must be 'exempt' or 'require', not {raw!r}")


def _resolve_token(
    token_file: Optional[str], environ: Mapping[str, str]
) -> Optional[tuple[str, str, tuple[str, ...]]]:
    """``(token, source, warnings)`` from the flag, the file env var, or the inline env var.

    The first one set wins, in that order: a file named on the command line, then
    ``TOKDASH_ACCESS_TOKEN_FILE``, then ``TOKDASH_ACCESS_TOKEN``. An empty env var counts
    as unset, so ``TOKDASH_ACCESS_TOKEN=`` in a unit file switches the gate off.
    """
    if token_file is not None:
        if not str(token_file).strip():
            raise AccessTokenError("--access-token-file was given an empty path")
        token, warnings = read_token_file(str(token_file))
        return token, f"file {Path(str(token_file)).expanduser()}", warnings
    env_file = (environ.get(TOKEN_FILE_ENV) or "").strip()
    if env_file:
        token, warnings = read_token_file(env_file)
        return token, f"file {Path(env_file).expanduser()}", warnings
    raw = environ.get(TOKEN_ENV)
    if raw is None or not raw.strip():
        return None
    return _validate(raw, TOKEN_ENV), TOKEN_ENV, ()


def server_config(
    *, token_file: Optional[str] = None, environ: Optional[Mapping[str, str]] = None
) -> Optional[AccessConfig]:
    """The server's gate settings, or ``None`` when no token is configured (no gate).

    Raises :class:`AccessTokenError` for anything set but unusable, including
    ``TOKDASH_ACCESS_TOKEN_LOOPBACK=require`` with no token: an operator who asked for a
    gate must never get an open server because a file went missing.
    """
    env = os.environ if environ is None else environ
    exempt = _loopback_exempt(env.get(LOOPBACK_ENV))
    resolved = _resolve_token(token_file, env)
    if resolved is None:
        if not exempt:
            raise AccessTokenError(
                f"{LOOPBACK_ENV}=require is set but no access token is configured "
                f"(set {TOKEN_FILE_ENV} or {TOKEN_ENV})"
            )
        return None
    token, source, warnings = resolved
    return AccessConfig(token=token, source=source, loopback_exempt=exempt, warnings=warnings)


def client_token(
    *, token_file: Optional[str] = None, environ: Optional[Mapping[str, str]] = None
) -> Optional[str]:
    """The token a client (``tokdash tui`` / ``report``) should send, or ``None``."""
    resolved = _resolve_token(token_file, os.environ if environ is None else environ)
    return resolved[0] if resolved else None


# --- comparison -------------------------------------------------------------------


def token_matches(presented: Optional[str], token: str) -> bool:
    """Constant-time comparison of a presented token against the configured one.

    Both sides are hashed first so the comparison runs over equal-length digests and
    the length of the secret does not leak through timing either.
    """
    if not presented or not token:
        return False
    a = hashlib.sha256(str(presented).encode("utf-8", "replace")).digest()
    b = hashlib.sha256(token.encode("utf-8")).digest()
    return hmac.compare_digest(a, b)


def bearer_token(headers: Mapping[str, str]) -> Optional[str]:
    """The ``Authorization: Bearer`` credential, or ``None`` when none was sent.

    Other schemes are ignored rather than treated as a wrong token: a basic-auth proxy in
    front of Tokdash may pass its own ``Authorization: Basic`` header through, and that
    must neither count as a failed attempt nor lock the proxy's users out.
    """
    raw = headers.get("authorization")
    if not raw:
        return None
    scheme, _, value = raw.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip()


# --- browser session cookie ---------------------------------------------------------


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _cookie_key(token: str) -> bytes:
    return hmac.new(token.encode("utf-8"), _COOKIE_KEY_LABEL, hashlib.sha256).digest()


def _cookie_signature(token: str, payload: str) -> str:
    return _b64(hmac.new(_cookie_key(token), payload.encode("ascii"), hashlib.sha256).digest())


class _Revocations:
    """Nonces of cookies signed out with ``/api/access/logout``, until they expire.

    Kept in memory: after a restart a signed-out cookie someone copied is valid again until
    it expires. Rotating the token is the way to invalidate every cookie for good.
    """

    def __init__(self, cap: int = 10_000) -> None:
        self._lock = threading.Lock()
        self._expiry: "OrderedDict[str, int]" = OrderedDict()
        self._cap = cap

    def add(self, nonce: str, expires_at: int) -> None:
        with self._lock:
            self._prune(int(time.time()))
            self._expiry[nonce] = expires_at
            while len(self._expiry) > self._cap:
                self._expiry.popitem(last=False)

    def __contains__(self, nonce: str) -> bool:
        with self._lock:
            return nonce in self._expiry

    def _prune(self, now: int) -> None:
        for nonce in [n for n, exp in self._expiry.items() if exp <= now]:
            del self._expiry[nonce]

    def clear(self) -> None:
        with self._lock:
            self._expiry.clear()


REVOKED = _Revocations()


def mint_cookie(token: str, *, now: Optional[float] = None, ttl: int = COOKIE_TTL_SECONDS) -> tuple[str, int]:
    """A fresh signed session value and its expiry (unix seconds)."""
    expires_at = int(time.time() if now is None else now) + int(ttl)
    payload = f"{_COOKIE_VERSION}.{expires_at}.{secrets.token_urlsafe(12)}"
    return f"{payload}.{_cookie_signature(token, payload)}", expires_at


def _parse_cookie(value: Optional[str]) -> Optional[tuple[str, int, str, str]]:
    if not value or len(value) > 256:
        return None
    parts = value.split(".")
    if len(parts) != 4 or parts[0] != _COOKIE_VERSION or not parts[2]:
        return None
    try:
        expires_at = int(parts[1])
    except ValueError:
        return None
    return ".".join(parts[:3]), expires_at, parts[2], parts[3]


def verify_cookie(token: str, value: Optional[str], *, now: Optional[float] = None) -> bool:
    parsed = _parse_cookie(value)
    if parsed is None or not token:
        return False
    payload, expires_at, nonce, signature = parsed
    current = time.time() if now is None else now
    if expires_at <= current or expires_at > current + COOKIE_TTL_SECONDS + 60:
        return False
    expected = _cookie_signature(token, payload)
    if not hmac.compare_digest(signature.encode("utf-8", "replace"), expected.encode("ascii")):
        return False
    return nonce not in REVOKED


def revoke_cookie(token: str, value: Optional[str]) -> bool:
    """Sign one browser session out. Only a genuine cookie can revoke anything."""
    if not verify_cookie(token, value):
        return False
    parsed = _parse_cookie(value)
    assert parsed is not None
    REVOKED.add(parsed[2], parsed[1])
    return True


# --- failed-attempt limiter ----------------------------------------------------------


class FailureLimiter:
    """Per-client-address failure counter with a sliding window.

    A locked-out address is refused before its token is even compared, so a correct guess
    made during the lockout learns nothing. The table is bounded: the least recently seen
    addresses fall out first.
    """

    def __init__(self, *, max_clients: int = 4096, clock=time.monotonic) -> None:
        self._lock = threading.Lock()
        self._hits: "OrderedDict[str, deque]" = OrderedDict()
        self._max_clients = max_clients
        self._clock = clock

    def _window(self, key: str, now: float) -> deque:
        hits = self._hits.get(key)
        if hits is None:
            hits = deque()
            self._hits[key] = hits
        else:
            self._hits.move_to_end(key)
        cutoff = now - FAILURE_WINDOW_SECONDS
        while hits and hits[0] <= cutoff:
            hits.popleft()
        return hits

    def retry_after(self, key: str) -> float:
        """Seconds until ``key`` may try again, or 0 when it is not locked out."""
        with self._lock:
            now = self._clock()
            if key not in self._hits:
                return 0.0
            hits = self._window(key, now)
            if len(hits) < MAX_FAILURES:
                return 0.0
            return max(1.0, hits[0] + FAILURE_WINDOW_SECONDS - now)

    def record(self, key: str) -> None:
        with self._lock:
            now = self._clock()
            self._window(key, now).append(now)
            while len(self._hits) > self._max_clients:
                self._hits.popitem(last=False)

    def forget(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


LIMITER = FailureLimiter()
