"""Argon2id password hashing and password policy."""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# Upper bound protects the server from hashing megabyte-sized "passwords" (DoS).
MAX_PASSWORD_LENGTH = 128

_COMMON = {
    "password", "password1", "password123", "passw0rd", "qwerty", "qwerty123", "letmein", "welcome",
    "welcome1", "admin", "administrator", "changeme", "iloveyou", "123456", "12345678", "123456789",
    "1234567890", "abc123", "monkey", "dragon", "football", "baseball", "sunshine", "master", "secret",
}


class PasswordPolicyError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def password_problems(password: str, *, min_length: int, username: str | None = None) -> list[str]:
    problems: list[str] = []
    if len(password) < min_length:
        problems.append(f"must be at least {min_length} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        problems.append(f"must be at most {MAX_PASSWORD_LENGTH} characters")
    classes = sum(
        [
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        ]
    )
    if classes < 3:
        problems.append("must contain at least three of: lowercase, uppercase, digit, symbol")
    lowered = password.lower()
    if lowered in _COMMON or any(lowered.startswith(w) and lowered[len(w):].isdigit() for w in _COMMON):
        problems.append("is too common")
    if username and len(username) >= 3 and username.lower() in lowered:
        problems.append("must not contain the username")
    return problems


def validate_password(password: str, *, min_length: int, username: str | None = None) -> None:
    problems = password_problems(password, min_length=min_length, username=username)
    if problems:
        raise PasswordPolicyError(problems)


class PasswordService:
    """Argon2id with argon2-cffi's RFC 9106 low-memory defaults."""

    def __init__(self, hasher: PasswordHasher | None = None) -> None:
        self._hasher = hasher or PasswordHasher()
        # Used to equalise timing when the username does not exist.
        self._dummy_hash = self._hasher.hash("dummy-password-for-timing-only")

    def hash(self, password: str) -> str:
        if len(password) > MAX_PASSWORD_LENGTH:
            raise PasswordPolicyError([f"must be at most {MAX_PASSWORD_LENGTH} characters"])
        return self._hasher.hash(password)

    def verify(self, password_hash: str | None, password: str) -> bool:
        if len(password) > MAX_PASSWORD_LENGTH:
            return False
        try:
            return self._hasher.verify(password_hash or self._dummy_hash, password) and password_hash is not None
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    def needs_rehash(self, password_hash: str) -> bool:
        return self._hasher.check_needs_rehash(password_hash)
