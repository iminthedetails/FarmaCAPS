from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import sleep
from typing import Any

import pytest
from argon2 import PasswordHasher, Type, extract_parameters
from argon2.exceptions import HashingError, VerificationError

from farmacaps.infrastructure.passwords import (
    PasswordCredentials,
    PasswordHashError,
    PasswordPolicyError,
    PasswordVerification,
    validate_password,
)

PASSWORD = "  senha fictícia 🐍 2026  "


@pytest.fixture(scope="module")
def credentials() -> PasswordCredentials:
    return PasswordCredentials()


@pytest.fixture(scope="module")
def encoded(credentials: PasswordCredentials) -> str:
    return credentials.hash_password(PASSWORD)


def test_current_profile(encoded: str) -> None:
    params = extract_parameters(encoded)
    assert params.type is Type.ID
    assert params.version == 19
    assert (params.memory_cost, params.time_cost, params.parallelism) == (65536, 3, 1)
    assert (params.salt_len, params.hash_len) == (16, 32)


def test_random_salt(credentials: PasswordCredentials, encoded: str) -> None:
    another = credentials.hash_password(PASSWORD)
    assert another.split("$")[4] != encoded.split("$")[4]
    assert credentials.verify_password(PASSWORD, another) == PasswordVerification(True)


def test_verify_exact_password(credentials: PasswordCredentials, encoded: str) -> None:
    assert credentials.verify_password(PASSWORD, encoded) == PasswordVerification(True)


@pytest.mark.parametrize("password", [PASSWORD.strip(), PASSWORD.replace("í", "i\u0301"), "x" * 15])
def test_no_normalization_or_trimming(
    credentials: PasswordCredentials, encoded: str, password: str
) -> None:
    assert credentials.verify_password(password, encoded) == PasswordVerification(False)


@pytest.mark.parametrize("password", ["a" * 15, "a" * 128, "🐍" * 128, " " * 15])
def test_password_boundaries(password: str) -> None:
    validate_password(password)


@pytest.mark.parametrize(
    "password", ["", "a" * 14, "a" * 129, "a" * 15 + "\0", "a" * 15 + "\ud800", None, b"a" * 15]
)
def test_reject_invalid_password(credentials: PasswordCredentials, password: Any) -> None:
    with pytest.raises(PasswordPolicyError):
        credentials.hash_password(password)
    assert credentials.verify_password(password, "invalid") == PasswordVerification(False)


@pytest.mark.parametrize(
    "transform",
    [
        lambda h: h.replace("argon2id", "argon2i"),
        lambda h: h.replace("v=19", "v=16"),
        lambda h: h.replace("m=65536", "m=999999"),
        lambda h: h.replace("m=65536", "m=19455"),
        lambda h: h.replace("t=3", "t=99"),
        lambda h: h.replace("t=3", "t=1"),
        lambda h: h.replace("p=1", "p=2"),
        lambda h: h.replace("p=1", "p=1,p=1"),
        lambda h: h + "\0",
        lambda h: h + "x" * 512,
        lambda h: h.replace("$v=19$", "$v=19$é"),
        lambda h: "invalid",
        lambda h: h.rsplit("$", 1)[0] + "$x",
    ],
)
def test_reject_unsupported_hash_before_kdf(
    credentials: PasswordCredentials, encoded: str, transform: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("KDF must not execute for unsupported hash")

    monkeypatch.setattr(PasswordHasher, "verify", forbidden)
    assert credentials.verify_password(PASSWORD, transform(encoded)) == PasswordVerification(False)


def test_non_text_hash(credentials: PasswordCredentials) -> None:
    result = credentials.verify_password(PASSWORD, None)  # type: ignore[arg-type]
    assert result == PasswordVerification(False)


def test_rehash_only_after_valid_password(credentials: PasswordCredentials) -> None:
    old = PasswordHasher(
        type=Type.ID, memory_cost=19456, time_cost=2, parallelism=1,
        hash_len=16, salt_len=16,
    ).hash(PASSWORD)
    assert credentials.verify_password("x" * 15, old) == PasswordVerification(False)
    assert credentials.verify_password(PASSWORD, old) == PasswordVerification(True, True)
    new_hash = credentials.hash_password(PASSWORD)
    assert credentials.verify_password(PASSWORD, new_hash) == PasswordVerification(True)


def test_malformed_payload_fails_closed(credentials: PasswordCredentials, encoded: str) -> None:
    malformed = encoded.rsplit("$", 1)[0] + "$" + "A" * 43
    assert credentials.verify_password(PASSWORD, malformed) == PasswordVerification(False)


def test_backend_hash_failure(
    credentials: PasswordCredentials, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise HashingError("synthetic secret")

    monkeypatch.setattr(PasswordHasher, "hash", fail)
    with pytest.raises(PasswordHashError, match="^Password hashing failed\\.$"):
        credentials.hash_password(PASSWORD)


def test_backend_verify_failure(
    credentials: PasswordCredentials, encoded: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any, **kwargs: Any) -> Any:
        raise VerificationError("synthetic secret")

    monkeypatch.setattr(PasswordHasher, "verify", fail)
    assert credentials.verify_password(PASSWORD, encoded) == PasswordVerification(False)


def test_kdf_serialized_across_instances(monkeypatch: pytest.MonkeyPatch, encoded: str) -> None:
    active = 0
    peak = 0
    guard = Lock()

    def fake_verify(*args: Any, **kwargs: Any) -> bool:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        sleep(0.02)
        with guard:
            active -= 1
        return True

    monkeypatch.setattr(PasswordHasher, "verify", fake_verify)
    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [
            executor.submit(PasswordCredentials().verify_password, PASSWORD, encoded)
            for _ in range(4)
        ]
        assert all(future.result() == PasswordVerification(True) for future in futures)
    assert peak == 1


def test_verification_truthiness() -> None:
    assert not PasswordVerification(False)
    assert PasswordVerification(True)
    assert PasswordVerification(True, True)
