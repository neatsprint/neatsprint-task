from __future__ import annotations

import hashlib
import hmac

from neatsprint_task.services.github import (
    extract_keys,
    first_line,
    pr_state,
    short_sha,
    valid_repository,
    verify_signature,
)


def test_extract_keys_finds_project_keys_once() -> None:
    text = "Fix AUTH-12 and auth-7; ignore AUTHX-1, MFA-3 and AUTH-12 again."

    assert extract_keys(text, "AUTH") == {"AUTH-12", "AUTH-7"}
    assert extract_keys(None, "AUTH") == set()
    assert extract_keys("AUTH-1", "") == set()


def test_extract_keys_respects_key_boundaries() -> None:
    assert extract_keys("MYAUTH-1", "AUTH") == set()
    assert extract_keys("AUTH-1A", "AUTH") == set()
    assert extract_keys("(AUTH-1)", "AUTH") == {"AUTH-1"}


def test_valid_repository() -> None:
    assert valid_repository("acme/shop")
    assert not valid_repository("acme")
    assert not valid_repository("acme/shop/extra")
    assert not valid_repository("acme /shop")


def test_verify_signature_accepts_only_the_hmac() -> None:
    body = b'{"zen": "keep it simple"}'
    secret = "top-secret"
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    assert verify_signature(secret, body, f"sha256={digest}")
    assert not verify_signature(secret, body, f"sha256={digest[:-1]}0")
    assert not verify_signature(secret, body, digest)
    assert not verify_signature(secret, body, None)


def test_pr_state_and_helpers() -> None:
    assert pr_state({"merged_at": "2026-12-08T00:00:00Z", "state": "closed"}) == "MERGED"
    assert pr_state({"state": "closed"}) == "CLOSED"
    assert pr_state({"state": "open"}) == "OPEN"
    assert short_sha("0123456789abcdef") == "0123456"
    assert first_line("  first line\nsecond line") == "first line"
