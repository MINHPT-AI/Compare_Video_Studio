"""Token encryption at rest — Fernet symmetric encryption for Fanpage access tokens.

The key is generated once and stored locally; it never leaves this machine and
is never logged. Decrypted tokens must only ever be used in-process right
before a Graph API call, never returned to the frontend or written to logs.
"""
from cryptography.fernet import Fernet, InvalidToken

from api.paths import SECRET_KEY_FILE


def _get_fernet() -> Fernet:
    if not SECRET_KEY_FILE.exists():
        SECRET_KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        SECRET_KEY_FILE.write_bytes(Fernet.generate_key())
        try:
            import os
            os.chmod(SECRET_KEY_FILE, 0o600)
        except Exception:
            pass  # best-effort on platforms without POSIX chmod (e.g. Windows)
    return Fernet(SECRET_KEY_FILE.read_bytes())


def encrypt_token(plain: str) -> str:
    if not plain:
        return ""
    return _get_fernet().encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt_token(encrypted: str) -> str:
    if not encrypted:
        return ""
    try:
        return _get_fernet().decrypt(encrypted.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        return ""


def mask_token(plain: str) -> str:
    """Build a display-safe masked string like '•••• 8f3a' from a plaintext token."""
    if not plain:
        return ""
    return f"•••• {plain[-4:]}"
