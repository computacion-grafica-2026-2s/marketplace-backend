"""Argon2id password hashing (argon2-cffi).

Parameters are the library defaults (RFC 9106 low-memory profile: Argon2id, 64 MiB, 3 passes).
The policy asks for about 250 ms per hash on production hardware; measure there and raise
``time_cost`` if needed. ``needs_rehash`` lets a login upgrade old hashes transparently.
"""

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128

_hasher = PasswordHasher()
# Verified when the email is unknown so that both login failures cost about the same.
_DUMMY_HASH = _hasher.hash("dummy-password-for-constant-time-login")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def verify_dummy(password: str) -> None:
    """Spend the same time as a real verification (result ignored)."""
    verify_password(_DUMMY_HASH, password)


def needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)
