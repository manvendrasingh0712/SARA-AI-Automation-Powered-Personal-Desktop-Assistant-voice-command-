"""
Unit tests for sara.core.security.password
"""
import pytest
from sara.core.security.password import (
    hash_password,
    verify_password,
    generate_session_token,
    SecurityContext,
)


def test_password_hashing_and_verification():
    pwd = "CorrectHorseBatteryStaple123!"
    hashed = hash_password(pwd, iterations=100_000)
    assert hashed.startswith("$pbkdf2-sha256$100000$")
    assert verify_password(pwd, hashed) is True
    assert verify_password("WrongPassword", hashed) is False
    assert verify_password("", hashed) is False
    assert verify_password(pwd, "") is False


def test_unique_salts():
    pwd = "SamePassword123"
    h1 = hash_password(pwd, iterations=100_000)
    h2 = hash_password(pwd, iterations=100_000)
    assert h1 != h2
    assert verify_password(pwd, h1) is True
    assert verify_password(pwd, h2) is True


def test_session_token_entropy():
    t1 = generate_session_token(32)
    t2 = generate_session_token(32)
    assert len(t1) >= 40
    assert t1 != t2


def test_rbac_authorization():
    assert SecurityContext.is_authorized("open_calculator", "guest") is True
    assert SecurityContext.is_authorized("shutdown_pc", "guest") is False
    assert SecurityContext.is_authorized("wipe_all_memory", "user") is False
    assert SecurityContext.is_authorized("shutdown_pc", "admin") is True
    assert SecurityContext.is_authorized("wipe_all_memory", "admin") is True
