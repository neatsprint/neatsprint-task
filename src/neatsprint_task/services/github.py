"""GitHub webhook helpers: key extraction, signature checks, PR state (P2-T12)."""

from __future__ import annotations

import hashlib
import hmac
import re

SIGNATURE_HEADER = "X-Hub-Signature-256"
SHORT_SHA = 7


def valid_repository(repository: str) -> bool:
    value = repository.strip()
    if value.count("/") != 1:
        return False
    owner, name = value.split("/", 1)
    return bool(owner and name) and " " not in value


def extract_keys(text: str | None, project_key: str) -> set[str]:
    """Return the item keys referenced in a message/PR/branch for one project."""
    if not text or not project_key:
        return set()
    pattern = re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(project_key)}-(\d+)(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    return {f"{project_key.upper()}-{match.group(1)}" for match in pattern.finditer(text)}


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header.removeprefix("sha256="), expected)


def pr_state(pull_request: dict[str, object]) -> str:
    if pull_request.get("merged_at") or pull_request.get("merged"):
        return "MERGED"
    if pull_request.get("state") == "closed":
        return "CLOSED"
    return "OPEN"


def short_sha(sha: str) -> str:
    return sha[:SHORT_SHA]


def first_line(message: str) -> str:
    return (message.strip().splitlines() or [""])[0][:300]
