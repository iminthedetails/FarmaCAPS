"""Local password credential primitive; no authentication or persistence."""

import re
from dataclasses import dataclass
from threading import Lock

from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import HashingError, InvalidHashError, VerificationError

MIN_PASSWORD_LENGTH = 15
MAX_PASSWORD_LENGTH = 128
MAX_PASSWORD_BYTES = 512
MEMORY_COST = 65536
TIME_COST = 3
PARALLELISM = 1
HASH_LENGTH = 32
SALT_LENGTH = 16

# Bound input before parsing; accept only the canonical Argon2id v19 layout.
_PHC = re.compile(
    r"\$argon2id\$v=19\$m=[1-9][0-9]{0,5},t=[1-9][0-9]?,p=[1-9][0-9]?"
    r"\$[A-Za-z0-9+/]{1,44}\$[A-Za-z0-9+/]{1,44}"
)
# One KDF at a time across instances in this process, not across processes.
_KDF_LOCK = Lock()


class PasswordPolicyError(ValueError):
    """Password does not satisfy the local creation policy."""


class PasswordHashError(RuntimeError):
    """Credential hashing could not be completed."""


@dataclass(frozen=True, slots=True)
class PasswordVerification:
    matches: bool
    needs_rehash: bool = False

    def __bool__(self) -> bool:
        return self.matches


def validate_password(password: str) -> None:
    """Validate without trimming, normalizing, truncating or logging input."""
    if not isinstance(password, str):
        raise PasswordPolicyError("Password must be text.")
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise PasswordPolicyError("Password must contain 15 to 128 characters.")
    if "\x00" in password:
        raise PasswordPolicyError("Password contains a prohibited character.")
    try:
        size = len(password.encode("utf-8"))
    except UnicodeEncodeError:
        raise PasswordPolicyError("Password must be valid Unicode text.") from None
    if size > MAX_PASSWORD_BYTES:
        raise PasswordPolicyError("Password exceeds the UTF-8 size limit.")


def _is_supported_hash(encoded_hash: str) -> bool:
    if not isinstance(encoded_hash, str) or len(encoded_hash) > 512:
        return False
    if _PHC.fullmatch(encoded_hash) is None:
        return False
    try:
        params = extract_parameters(encoded_hash)
    except InvalidHashError:
        return False
    # Permit a bounded older profile, never below the chosen OWASP floor.
    # Reject stronger/out-of-policy profiles instead of silently downgrading.
    return (
        params.type is Type.ID
        and params.version == 19
        and 19456 <= params.memory_cost <= MEMORY_COST
        and 2 <= params.time_cost <= TIME_COST
        and params.parallelism == PARALLELISM
        and params.salt_len == SALT_LENGTH
        and 16 <= params.hash_len <= HASH_LENGTH
    )


class PasswordCredentials:
    """Hash and verify credentials; callers own account checks and transactions."""

    def __init__(self) -> None:
        self._hasher = PasswordHasher(
            type=Type.ID,
            memory_cost=MEMORY_COST,
            time_cost=TIME_COST,
            parallelism=PARALLELISM,
            hash_len=HASH_LENGTH,
            salt_len=SALT_LENGTH,
        )

    def hash_password(self, password: str) -> str:
        validate_password(password)
        try:
            with _KDF_LOCK:
                return self._hasher.hash(password)
        except HashingError:
            raise PasswordHashError("Password hashing failed.") from None

    def verify_password(self, password: str, encoded_hash: str) -> PasswordVerification:
        """Fail closed; indicate rehash only after a successful verification."""
        try:
            validate_password(password)
        except PasswordPolicyError:
            return PasswordVerification(False)
        if not _is_supported_hash(encoded_hash):
            return PasswordVerification(False)
        try:
            with _KDF_LOCK:
                self._hasher.verify(encoded_hash, password)
            return PasswordVerification(True, self._hasher.check_needs_rehash(encoded_hash))
        except (InvalidHashError, VerificationError):
            return PasswordVerification(False)
