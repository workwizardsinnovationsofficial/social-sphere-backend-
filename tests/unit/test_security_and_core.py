from datetime import timedelta

import pytest
from app.core.config import Settings
from app.core.encryption import TokenEncryptor
from app.core.exceptions import UnauthorizedException, ValidationException
from app.core.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    validate_password_strength,
    validate_signup_password,
    verify_password,
)
from app.enums.media import MediaType
from app.services.media_service import detect_media_signature
from app.utils.validators import (
    assert_no_mongo_operators,
    sanitize_filename,
    validate_external_url,
)
from cryptography.fernet import Fernet


def test_argon2_password_hashing() -> None:
    pw = "MySuperSecret99!"
    hashed = hash_password(pw)
    assert hashed.startswith("$argon2")
    assert verify_password(pw, hashed) is True
    assert verify_password("WrongPassword1!", hashed) is False


def test_password_strength_validation() -> None:
    validate_password_strength("ValidPass123!")
    with pytest.raises(ValidationException):
        validate_password_strength("short1")
    with pytest.raises(ValidationException):
        validate_password_strength("onlylettersonlyletters")


def test_signup_password_allows_any_non_empty_type() -> None:
    validate_signup_password("a")
    validate_signup_password("onlylowercase")
    validate_signup_password("123456")
    validate_signup_password("!@#$%")
    validate_signup_password("ValidPass123!")
    with pytest.raises(ValidationException):
        validate_signup_password("")
    with pytest.raises(ValidationException):
        validate_signup_password("x" * 129)


def test_jwt_creation_and_expiration() -> None:
    settings = Settings(
        APP_ENV="test",
        JWT_SECRET="unit_test_secret_with_sufficient_length_32",
        TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
    )
    token, jti = create_access_token(
        user_id="65f000000000000000000001",
        session_id="65f000000000000000000002",
        role="user",
        is_verified=True,
        settings=settings,
    )
    claims = decode_access_token(token, settings)
    assert claims["sub"] == "65f000000000000000000001"
    assert claims["jti"] == jti

    expired_token, _ = create_access_token(
        user_id="65f000000000000000000001",
        session_id="65f000000000000000000002",
        role="user",
        is_verified=True,
        settings=settings,
        expires_delta=timedelta(seconds=-5),
    )
    with pytest.raises(UnauthorizedException) as exc:
        decode_access_token(expired_token, settings)
    assert exc.value.code == "TOKEN_EXPIRED"


def test_token_encryption_key_rotation() -> None:
    old_key = Fernet.generate_key().decode()
    new_key = Fernet.generate_key().decode()

    old_settings = Settings(APP_ENV="test", TOKEN_ENCRYPTION_KEY=old_key)
    old_enc = TokenEncryptor(old_settings)
    cipher = old_enc.encrypt("super_secret_oauth_token")

    rotated_settings = Settings(
        APP_ENV="test",
        TOKEN_ENCRYPTION_KEY=new_key,
        TOKEN_ENCRYPTION_PREVIOUS_KEYS=old_key,
    )
    rot_enc = TokenEncryptor(rotated_settings)
    assert rot_enc.decrypt(cipher) == "super_secret_oauth_token"
    assert rot_enc.is_encrypted_with_primary(cipher) is False

    new_cipher = rot_enc.rotate(cipher)
    assert rot_enc.is_encrypted_with_primary(new_cipher) is True
    assert rot_enc.decrypt(new_cipher) == "super_secret_oauth_token"


def test_production_config_rejects_weak_secrets() -> None:
    with pytest.raises(ValueError):
        Settings(
            APP_ENV="production",
            JWT_SECRET="changeme",
            TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
            COOKIE_SECURE=True,
        )
    with pytest.raises(ValueError):
        Settings(
            APP_ENV="production",
            JWT_SECRET="a" * 40,
            TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode(),
            ALLOWED_ORIGINS=["*"],
            COOKIE_SECURE=True,
        )


def test_ssrf_protection_blocks_private_and_metadata_urls() -> None:
    assert validate_external_url("https://example.com/image.png", resolve_dns=False).startswith(
        "https://"
    )
    for bad in (
        "http://127.0.0.1/admin",
        "https://127.0.0.1/secret",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/internal",
        "https://192.168.1.1/router",
        "https://localhost/health",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            validate_external_url(bad, resolve_dns=False)


def test_path_traversal_and_nosql_operator_guards() -> None:
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("..\\..\\windows\\system32\\cmd.exe") == "cmd.exe"

    assert_no_mongo_operators({"name": "Alice", "tags": ["a", "b"]})
    with pytest.raises(ValueError):
        assert_no_mongo_operators({"email": {"$ne": ""}})
    with pytest.raises(ValueError):
        assert_no_mongo_operators({"nested": {"a.b": 1}})


def test_media_magic_byte_signature_validation() -> None:
    assert detect_media_signature(b"\xff\xd8\xff\xe0rest", MediaType.IMAGE) == "image/jpeg"
    assert detect_media_signature(b"\x89PNG\r\n\x1a\nrest", MediaType.IMAGE) == "image/png"
    assert detect_media_signature(b"GIF89arest", MediaType.IMAGE) == "image/gif"
    assert detect_media_signature(b"RIFF\x00\x00\x00\x00WEBP", MediaType.IMAGE) == "image/webp"
    assert detect_media_signature(b"#!/bin/sh\nrm -rf /", MediaType.IMAGE) is None
    assert (
        detect_media_signature(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00", MediaType.VIDEO)
        == "video/mp4"
    )
    assert detect_media_signature(b"\x1a\x45\xdf\xa3\x9f", MediaType.VIDEO) == "video/webm"
    assert detect_media_signature(b"MZ\x90\x00executable", MediaType.VIDEO) is None
