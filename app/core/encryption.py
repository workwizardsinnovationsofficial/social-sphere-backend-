from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.core.config import Settings, get_settings
from app.core.exceptions import UnauthorizedException


class TokenEncryptor:
    """Fernet-based symmetric encryptor with MultiFernet key rotation support."""

    def __init__(self, settings: Settings | None = None) -> None:
        cfg = settings or get_settings()
        keys: list[Fernet] = [Fernet(cfg.TOKEN_ENCRYPTION_KEY.encode("utf-8"))]
        if cfg.TOKEN_ENCRYPTION_PREVIOUS_KEYS:
            for raw_key in cfg.TOKEN_ENCRYPTION_PREVIOUS_KEYS.split(","):
                cleaned = raw_key.strip()
                if cleaned:
                    keys.append(Fernet(cleaned.encode("utf-8")))
        self._fernet = MultiFernet(keys)
        self._primary = keys[0]

    def encrypt(self, plaintext: str) -> str:
        """Encrypt sensitive token string using the primary active key."""
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        """Decrypt token using any configured key (primary or rotated previous keys)."""
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise UnauthorizedException(
                message="Stored social credential could not be decrypted. Please reconnect the account."
            ) from exc

    def rotate(self, ciphertext: str) -> str:
        """Re-encrypt ciphertext under the latest primary encryption key."""
        try:
            return self._fernet.rotate(ciphertext.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise UnauthorizedException(
                message="Credential rotation failed due to invalid ciphertext."
            ) from exc

    def is_encrypted_with_primary(self, ciphertext: str) -> bool:
        try:
            self._primary.decrypt(ciphertext.encode("utf-8"))
            return True
        except InvalidToken:
            return False


def get_token_encryptor() -> TokenEncryptor:
    return TokenEncryptor()
