"""
sara.core.security.password

Production-grade password and credential security utilities:
- Cryptographic password hashing using PBKDF2-HMAC-SHA256 with 600,000 iterations (OWASP recommended).
- Cryptographically secure 16-byte salt generation via secrets.token_bytes.
- Constant-time hash verification via hmac.compare_digest to prevent side-channel timing attacks.
- Secure session and API authorization token generation.
- Role-Based Access Control (RBAC) / Admin route protection primitives.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from typing import Optional, Tuple

# OWASP Recommended iteration count for PBKDF2-HMAC-SHA256 (2024+)
DEFAULT_ITERATIONS = 600_000
SALT_SIZE_BYTES = 16
HASH_NAME = "sha256"


def hash_password(password: str, iterations: int = DEFAULT_ITERATIONS) -> str:
    """
    Hash a password using PBKDF2-HMAC-SHA256 with a unique random salt.
    Returns format: $pbkdf2-sha256$iterations$salt_hex$hash_hex
    """
    if not isinstance(password, str):
        raise TypeError("Password must be a string")
    if not password:
        raise ValueError("Password cannot be empty")

    salt = secrets.token_bytes(SALT_SIZE_BYTES)
    derived = hashlib.pbkdf2_hmac(
        HASH_NAME,
        password.encode("utf-8"),
        salt,
        iterations,
    )
    return f"$pbkdf2-{HASH_NAME}${iterations}${salt.hex()}${derived.hex()}"


def verify_password(password: str, hashed: str) -> bool:
    """
    Verify a password against a stored PBKDF2-HMAC-SHA256 hash in constant time.
    """
    if not isinstance(password, str) or not isinstance(hashed, str):
        return False
    if not password or not hashed:
        return False

    parts = hashed.split("$")
    # Expected format: ['', 'pbkdf2-sha256', '<iterations>', '<salt_hex>', '<hash_hex>']
    if len(parts) != 5 or parts[1] != f"pbkdf2-{HASH_NAME}":
        return False

    try:
        iterations = int(parts[2])
        salt = bytes.fromhex(parts[3])
        expected_hash = bytes.fromhex(parts[4])
    except (ValueError, TypeError):
        return False

    if iterations < 100_000 or len(salt) < 16:
        return False

    candidate_hash = hashlib.pbkdf2_hmac(
        HASH_NAME,
        password.encode("utf-8"),
        salt,
        iterations,
    )
    return hmac.compare_digest(candidate_hash, expected_hash)


def generate_session_token(length_bytes: int = 32) -> str:
    """Generate a high-entropy URL-safe session or API authentication token."""
    return secrets.token_urlsafe(length_bytes)


class SecurityContext:
    """
    Lightweight Role-Based Access Control (RBAC) guard for sensitive / administrative routes.
    """
    ROLES = {"guest", "user", "admin"}

    ADMIN_ACTIONS = {
        "shutdown_pc",
        "restart_pc",
        "lock_pc",
        "empty_recycle_bin",
        "wipe_all_memory",
        "clear_all_notes",
        "delete_routine",
    }

    @classmethod
    def is_authorized(cls, action_name: str, role: str = "admin") -> bool:
        """Verify whether the requested action is permitted for the given role."""
        if role == "admin":
            return True
        if action_name in cls.ADMIN_ACTIONS:
            return False
        return True
