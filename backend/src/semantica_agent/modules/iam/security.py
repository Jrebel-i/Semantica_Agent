"""Cryptographic primitives for password hashing and HS256 session JWTs."""

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime

from semantica_agent.core.errors import AppError

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_MIN_PASSWORD_LEN = 12
_TRIVIAL_PASSWORDS = frozenset(
    {
        "admin123",
        "admin123456",
        "admin@123456",
        "password1234",
        "123456789012",
        "semantica123",
    }
)
_JWT_ISSUER = "semantica-agent"
_JWT_AUDIENCE = "web-session"


@dataclass(frozen=True)
class VerifiedJwtClaims:
    """Validated claims extracted from a signed web session JWT."""

    user_id: str
    session_id: str
    issued_at: int
    expires_at: int


def validate_admin_password_strength(password: str) -> None:
    """Enforce non-trivial administrator password length and reject default/common values."""
    if not password or password.strip() != password:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Administrator password must not be empty or have leading/trailing spaces",
        )
    if len(password) < _MIN_PASSWORD_LEN:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message=f"Administrator password must be at least {_MIN_PASSWORD_LEN} characters",
        )
    if password.lower() in _TRIVIAL_PASSWORDS:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Administrator password is too common; choose a stronger passphrase",
        )


def hash_password(password: str) -> str:
    """Hash a password with a fresh random salt using scrypt."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str | None) -> bool:
    """Verify password against stored scrypt hash in constant time."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    if n <= 1 or r <= 0 or p <= 0 or len(salt) < 8 or not expected:
        return False
    candidate = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
    )
    return hmac.compare_digest(candidate, expected)


def derive_jwt_signing_key(master_secret: str) -> bytes:
    """Derive a dedicated HS256 signing subkey from the master secret."""
    return hmac.new(
        master_secret.encode("utf-8"),
        b"semantica-web-jwt-v1",
        hashlib.sha256,
    ).digest()


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode((segment + padding).encode("ascii"))


def issue_session_jwt(
    *,
    secret: str,
    user_id: str,
    session_id: str,
    issued_at: datetime,
    expires_at: datetime,
) -> str:
    """Sign an HS256 session JWT for an authenticated web session."""
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": user_id,
        "sid": session_id,
        "iss": _JWT_ISSUER,
        "aud": _JWT_AUDIENCE,
        "iat": int(issued_at.astimezone(UTC).timestamp()),
        "exp": int(expires_at.astimezone(UTC).timestamp()),
    }
    signing_input = (
        f"{_b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
        f"{_b64url_encode(json.dumps(payload, separators=(',', ':')).encode('utf-8'))}"
    )
    sig = hmac.new(
        derive_jwt_signing_key(secret),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{signing_input}.{_b64url_encode(sig)}"


def decode_and_verify_session_jwt(
    token: str,
    *,
    secret: str,
    now: datetime,
) -> VerifiedJwtClaims:
    """Validate HS256 JWT signature, algorithm, audience, issuer, and expiration."""
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise AppError(
            status_code=401,
            code="AUTH_TOKEN_EXPIRED",
            message="Authentication token is invalid or expired",
        )
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        provided_sig = _b64url_decode(sig_b64)
    except Exception as exc:
        raise AppError(
            status_code=401,
            code="AUTH_TOKEN_EXPIRED",
            message="Authentication token is invalid or expired",
        ) from exc

    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise AppError(
            status_code=401,
            code="AUTH_TOKEN_EXPIRED",
            message="Authentication token is invalid or expired",
        )

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(
        derive_jwt_signing_key(secret),
        signing_input,
        hashlib.sha256,
    ).digest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise AppError(
            status_code=401,
            code="AUTH_TOKEN_EXPIRED",
            message="Authentication token is invalid or expired",
        )

    if not isinstance(payload, dict):
        raise AppError(
            status_code=401,
            code="AUTH_TOKEN_EXPIRED",
            message="Authentication token is invalid or expired",
        )

    sub = payload.get("sub")
    sid = payload.get("sid")
    iss = payload.get("iss")
    aud = payload.get("aud")
    iat = payload.get("iat")
    exp = payload.get("exp")
    now_ts = int(now.astimezone(UTC).timestamp())

    if (
        not isinstance(sub, str)
        or not sub
        or not isinstance(sid, str)
        or not sid
        or iss != _JWT_ISSUER
        or aud != _JWT_AUDIENCE
        or not isinstance(iat, int)
        or not isinstance(exp, int)
        or exp <= now_ts
    ):
        raise AppError(
            status_code=401,
            code="AUTH_TOKEN_EXPIRED",
            message="Authentication token is invalid or expired",
        )

    return VerifiedJwtClaims(user_id=sub, session_id=sid, issued_at=iat, expires_at=exp)
