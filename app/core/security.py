import base64
import hashlib
import hmac
import re
import secrets
from datetime import timedelta
from typing import Any

import jwt
from jwt import InvalidTokenError
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher

from app.core.config import Settings, get_settings
from app.core.constants import ErrorCode
from app.core.exceptions import UnauthorizedException, ValidationException
from app.utils.time import utc_now

_password_hash = PasswordHash((Argon2Hasher(),))
_PASSWORD_UPPER_RE = re.compile(r"[A-Z]")
_PASSWORD_LOWER_RE = re.compile(r"[a-z]")
_PASSWORD_DIGIT_OR_SYMBOL_RE = re.compile(r"[\d\W_]")

_COMMON_COMPROMISED_PASSWORDS = frozenset(
    {
        "123456789012",
        "1234567890123",
        "password1234",
        "password123!",
        "password12345",
        "qwertyuiop12",
        "qwerty123456",
        "admin1234567",
        "welcome12345",
        "welcome1234!",
        "letmein12345",
        "changeme1234",
        "socialsphere",
        "socialsphere1",
        "socialsphere123",
        "iloveyou1234",
        "abc123456789",
        "football1234",
        "baseball1234",
        "monkey123456",
        "dragon123456",
        "master123456",
        "sunshine1234",
        "princess1234",
        "trustno11234",
        "passw0rd1234",
        "p@ssword1234",
        "p@ssw0rd1234",
    }
)


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2."""
    return _password_hash.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """Verify plaintext password against stored Argon2 hash."""
    try:
        return _password_hash.verify(password, password_hash)
    except Exception:
        return False


def validate_signup_password(password: str) -> None:
    """Allow any user-chosen non-empty signup password up to 128 characters."""
    if len(password) < 1 or len(password) > 128:
        raise ValidationException(
            message="Password must be between 1 and 128 characters long.",
            details={"field": "password"},
        )


def is_common_or_compromised_password(password: str, *, email: str | None = None) -> bool:
    """Detect commonly breached passwords, trivial repeats, or email-derived passwords."""
    lowered = password.strip().lower()
    if not lowered:
        return True
    if lowered in _COMMON_COMPROMISED_PASSWORDS:
        return True
    if len(set(lowered)) <= 3:
        return True
    compact = re.sub(r"[^a-z0-9]", "", lowered)
    if compact in _COMMON_COMPROMISED_PASSWORDS:
        return True
    if email and "@" in email:
        local = email.strip().lower().split("@", 1)[0]
        if len(local) >= 4 and local in lowered:
            return True
    return False


def validate_password_strength(password: str, *, email: str | None = None) -> None:
    """Enforce production password reset policy (12+ chars, mixed case, digit/symbol, no breached defaults)."""
    if len(password) < 12 or len(password) > 256:
        raise ValidationException(
            message="Password must be between 12 and 256 characters long.",
            details={"field": "new_password"},
        )
    if not _PASSWORD_UPPER_RE.search(password) or not _PASSWORD_LOWER_RE.search(password):
        raise ValidationException(
            message="Password must include both uppercase and lowercase letters.",
            details={"field": "new_password"},
        )
    if not _PASSWORD_DIGIT_OR_SYMBOL_RE.search(password):
        raise ValidationException(
            message="Password must include at least one number or special character.",
            details={"field": "new_password"},
        )
    if is_common_or_compromised_password(password, email=email):
        raise ValidationException(
            message="This password is too common or easily guessed. Please choose a stronger, unique password.",
            details={"field": "new_password"},
        )


def generate_numeric_otp(length: int = 6) -> str:
    """Generate a cryptographically secure zero-padded numeric OTP."""
    upper = 10**length
    return f"{secrets.randbelow(upper):0{length}d}"


def _otp_hmac_key(settings: Settings | None = None) -> bytes:
    cfg = settings or get_settings()
    base_secret = cfg.OTP_SECRET.strip() or cfg.JWT_SECRET
    return hashlib.sha256(f"socialsphere-otp-v1:{base_secret}".encode()).digest()


def compute_otp_digest(
    *,
    challenge_id: str,
    purpose: str,
    otp: str,
    settings: Settings | None = None,
) -> str:
    """Compute a purpose- and challenge-bound keyed HMAC-SHA256 digest for an OTP."""
    key = _otp_hmac_key(settings)
    msg = f"{purpose}:{challenge_id}:{otp}".encode()
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def verify_otp_digest(
    *,
    challenge_id: str,
    purpose: str,
    otp: str,
    expected_digest: str,
    settings: Settings | None = None,
) -> bool:
    """Constant-time verification of a 6-digit OTP against its stored keyed digest."""
    candidate = compute_otp_digest(
        challenge_id=challenge_id,
        purpose=purpose,
        otp=otp,
        settings=settings,
    )
    return hmac.compare_digest(candidate, expected_digest)


def generate_opaque_token(nbytes: int = 48) -> str:
    """Generate a high-entropy URL-safe random token."""
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    """Hash opaque tokens (refresh, verification, password reset) with SHA-256."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    """Generate a random CSRF double-submit token."""
    return secrets.token_urlsafe(32)


def verify_csrf_token(cookie_token: str | None, header_token: str | None) -> bool:
    """Constant-time validation of double-submit CSRF cookie vs header."""
    if not cookie_token or not header_token:
        return False
    return secrets.compare_digest(cookie_token, header_token)


def generate_pkce_pair() -> tuple[str, str]:
    """Generate OAuth 2.0 PKCE code_verifier and S256 code_challenge."""
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


def create_access_token(
    *,
    user_id: str,
    session_id: str,
    role: str,
    is_verified: bool,
    settings: Settings | None = None,
    expires_delta: timedelta | None = None,
) -> tuple[str, str]:
    """Create a short-lived signed JWT access token and return (token, jti)."""
    cfg = settings or get_settings()
    now = utc_now()
    delta = expires_delta or timedelta(minutes=cfg.ACCESS_TOKEN_EXPIRE_MINUTES)
    jti = secrets.token_hex(16)
    payload: dict[str, Any] = {
        "sub": user_id,
        "sid": session_id,
        "role": role,
        "ver": is_verified,
        "type": "access",
        "jti": jti,
        "iss": cfg.JWT_ISSUER,
        "aud": cfg.JWT_AUDIENCE,
        "iat": int(now.timestamp()),
        "exp": int((now + delta).timestamp()),
    }
    token = jwt.encode(payload, cfg.JWT_SECRET, algorithm=cfg.JWT_ALGORITHM)
    return token, jti


def decode_access_token(token: str, settings: Settings | None = None) -> dict[str, Any]:
    """Verify JWT signature, issuer, audience, expiration, and required claims."""
    cfg = settings or get_settings()
    try:
        payload = jwt.decode(
            token,
            cfg.JWT_SECRET,
            algorithms=[cfg.JWT_ALGORITHM],
            issuer=cfg.JWT_ISSUER,
            audience=cfg.JWT_AUDIENCE,
            options={"require": ["sub", "sid", "exp", "iat", "iss", "aud", "type", "jti"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedException(
            message="Access token has expired.",
            code=ErrorCode.TOKEN_EXPIRED,
        ) from exc
    except InvalidTokenError as exc:
        raise UnauthorizedException(
            message="Invalid access token.",
            code=ErrorCode.TOKEN_INVALID,
        ) from exc

    if payload.get("type") != "access":
        raise UnauthorizedException(
            message="Invalid token type.",
            code=ErrorCode.TOKEN_INVALID,
        )
    return dict(payload)
