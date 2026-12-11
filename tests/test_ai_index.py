"""Indexing documents for the assistant (`P3-T08`).

The body builder is the part that decides what the assistant can say about an item, so it is a pure
function with its own test. The HTTP side is best effort and covered live.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from uuid import uuid4

from neatsprint_task.services.ai_index import (
    COMMENT_SOURCE,
    ITEM_PERMISSION,
    ITEM_SOURCE,
    comment_document,
    item_document,
)


def _item(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": uuid4(),
        "project_id": uuid4(),
        "key": "AUTH-12",
        "title": "SSO login fails",
        "status": "BLOCKED",
        "priority": "HIGH",
        "type": "BUG",
        "estimate_points": 3,
        "assignee_id": uuid4(),
        "due_date": date(2026, 12, 20),
        "description": "Users on the acme IdP cannot sign in.",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_item_document_carries_the_facts_a_reader_needs() -> None:
    document = item_document(_item())
    assert document["source"] == ITEM_SOURCE
    assert document["title"] == "AUTH-12 SSO login fails"
    assert document["required_permission"] == ITEM_PERMISSION
    content = document["content"]
    assert "Status: BLOCKED" in content
    assert "Priority: HIGH" in content
    assert "Estimate: 3 points" in content
    assert "Due: 2026-12-20" in content
    assert "IdP cannot sign in" in content
    assert document["project_id"] is not None


def test_item_document_is_honest_about_a_missing_description() -> None:
    document = item_document(_item(description=None, estimate_points=None))
    assert "(no description)" in document["content"]
    assert "Estimate:" not in document["content"]


def test_comment_document_names_its_item_and_permission() -> None:
    comment = SimpleNamespace(
        id=uuid4(), author_id=uuid4(), body="  Retested with the IdP team  "
    )
    document = comment_document(comment, item_key="AUTH-12", project_id=uuid4())
    assert document["source"] == COMMENT_SOURCE
    assert document["title"] == "Comment on AUTH-12"
    assert document["content"] == "Retested with the IdP team"
    assert document["required_permission"] == ITEM_PERMISSION


def test_an_empty_comment_still_produces_a_valid_document() -> None:
    comment = SimpleNamespace(id=uuid4(), author_id=None, body=None)
    document = comment_document(comment, item_key="AUTH-12", project_id=uuid4())
    assert document["content"] == "(empty comment)"
    assert document["owner_id"] is None


def test_documents_never_carry_a_deleted_flag_or_timestamp() -> None:
    document = item_document(_item(deleted_at=datetime.now(tz=UTC)))
    assert "deleted_at" not in document
