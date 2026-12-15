"""Index permitted task text for the assistant (`P3-T08`, ADR-043).

The AI service owns the vector library but never reads our database, so we push documents to it.
Two rules keep this safe and boring:

* **Best effort.** Indexing runs after the response is sent, catches every error and logs it. If the
  AI service is down, creating or deleting an item still succeeds (NFR-REL-05).
* **Deletion is immediate.** Removing an item or comment purges the document and its vectors, so a
  deleted record can never be cited afterwards (FR-AI-05).

The document carries the single permission a reader needs (``task:item:view``); the AI service
filters retrieval on the intersection of that and the caller's own permissions.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import httpx

from neatsprint_task.settings import Settings

logger = logging.getLogger(__name__)

ITEM_SOURCE = "task.item"
COMMENT_SOURCE = "task.comment"
PROJECT_SOURCE = "task.project"
SPRINT_SOURCE = "task.sprint"
ITEM_PERMISSION = "task:item:view"
PROJECT_PERMISSION = "task:project:view"
SPRINT_PERMISSION = "task:sprint:view"


def item_document(item: Any) -> dict[str, Any]:
    """The document body for one item; pure so the shape is unit-tested."""
    lines = [
        f"{item.key} · {item.title}",
        f"Status: {item.status}",
        f"Priority: {item.priority}",
        f"Type: {item.type}",
    ]
    if item.estimate_points is not None:
        lines.append(f"Estimate: {item.estimate_points} points")
    if item.assignee_id:
        lines.append(f"Assignee: {item.assignee_id}")
    if getattr(item, "due_date", None):
        lines.append(f"Due: {item.due_date}")
    description = (item.description or "").strip()
    lines.append("")
    lines.append(description if description else "(no description)")
    return {
        "source": ITEM_SOURCE,
        "source_id": str(item.id),
        "title": f"{item.key} {item.title}",
        "content": "\n".join(lines),
        "required_permission": ITEM_PERMISSION,
        "project_id": str(item.project_id),
        # Visibility is the project permission, not the assignee: an item must stay searchable
        # for every member of the project (owner-scoped documents are personal text only).
        "owner_id": None,
    }


def comment_document(comment: Any, *, item_key: str, project_id: UUID) -> dict[str, Any]:
    """One comment as its own document, so an item's text does not grow without bound."""
    return {
        "source": COMMENT_SOURCE,
        "source_id": str(comment.id),
        "title": f"Comment on {item_key}",
        "content": (comment.body or "").strip() or "(empty comment)",
        "required_permission": ITEM_PERMISSION,
        "project_id": str(project_id),
        "owner_id": None,
    }


def _headers(settings: Settings) -> dict[str, str]:
    token = settings.service_token or settings.bootstrap_token
    return {"X-Service-Token": token} if token else {}


async def _push(settings: Settings, body: dict[str, Any], tenant_id: UUID) -> None:
    if not settings.ai_index_enabled:
        return
    token = settings.service_token or settings.bootstrap_token
    if not token:
        logger.info("ai_index_skipped", extra={"reason": "no_service_token"})
        return
    try:
        async with httpx.AsyncClient(timeout=settings.ai_index_timeout_seconds) as client:
            await client.post(
                f"{settings.ai_internal_url}/internal/documents",
                json={"tenant_id": str(tenant_id), **body},
                headers=_headers(settings),
            )
    except httpx.HTTPError:
        # Indexing is a projection, not the source of truth: a failure here must not fail the
        # write that triggered it.
        logger.warning("ai_index_failed", extra={"source": body.get("source")})


async def _remove(settings: Settings, source: str, source_id: UUID, tenant_id: UUID) -> None:
    if not settings.ai_index_enabled:
        return
    if not (settings.service_token or settings.bootstrap_token):
        return
    try:
        async with httpx.AsyncClient(timeout=settings.ai_index_timeout_seconds) as client:
            await client.delete(
                f"{settings.ai_internal_url}/internal/documents/{source}/{source_id}",
                params={"tenant_id": str(tenant_id)},
                headers=_headers(settings),
            )
    except httpx.HTTPError:
        logger.warning("ai_index_delete_failed", extra={"source": source})


async def index_item(settings: Settings, *, tenant_id: UUID, item: Any) -> None:
    await _push(settings, item_document(item), tenant_id)


async def remove_item(settings: Settings, *, tenant_id: UUID, item_id: UUID) -> None:
    await _remove(settings, ITEM_SOURCE, item_id, tenant_id)


async def index_comment(
    settings: Settings, *, tenant_id: UUID, comment: Any, item_key: str, project_id: UUID
) -> None:
    await _push(
        settings,
        comment_document(comment, item_key=item_key, project_id=project_id),
        tenant_id,
    )


async def remove_comment(settings: Settings, *, tenant_id: UUID, comment_id: UUID) -> None:
    await _remove(settings, COMMENT_SOURCE, comment_id, tenant_id)


async def index_project(settings: Settings, *, tenant_id: UUID, project: Any) -> None:
    await _push(settings, project_document(project), tenant_id)


async def index_sprint(
    settings: Settings,
    *,
    tenant_id: UUID,
    sprint: Any,
    project_key: str,
    project_name: str = "",
) -> None:
    await _push(
        settings,
        sprint_document(sprint, project_key=project_key, project_name=project_name),
        tenant_id,
    )


def project_document(project: Any) -> dict[str, Any]:
    """A project's own description, so the assistant can explain what a project is for."""
    lines = [f"{project.key} · {project.name}", f"Status: {project.status}"]
    if getattr(project, "start_date", None):
        lines.append(f"Starts: {project.start_date}")
    if getattr(project, "end_date", None):
        lines.append(f"Ends: {project.end_date}")
    description = (project.description or "").strip()
    lines.append("")
    lines.append(description if description else "(no description)")
    return {
        "source": PROJECT_SOURCE,
        "source_id": str(project.id),
        "title": f"Project {project.key} {project.name}",
        "content": "\n".join(lines),
        "required_permission": PROJECT_PERMISSION,
        "project_id": str(project.id),
        "owner_id": None,
    }


def sprint_document(
    sprint: Any, *, project_key: str, project_name: str = ""
) -> dict[str, Any]:
    """A sprint's goal, dates and committed scope.

    The project name is part of the text on purpose: retrieval is lexical for the stub embedder,
    and "the sprint in <project>" must match a document that actually names <project>.
    """
    title = f"Sprint {sprint.name} ({project_key})"
    lines = [f"{project_key} · {sprint.name}"]
    if project_name.strip():
        lines.append(f"Project: {project_key} · {project_name.strip()}")
        title = f"Sprint {sprint.name} ({project_key} · {project_name.strip()})"
    lines.extend([f"State: {sprint.state}"])
    if getattr(sprint, "start_date", None):
        lines.append(f"Starts: {sprint.start_date}")
    if getattr(sprint, "end_date", None):
        lines.append(f"Ends: {sprint.end_date}")
    if getattr(sprint, "committed_points", None) is not None:
        lines.append(f"Committed: {sprint.committed_points} points")
    goal = (sprint.goal or "").strip()
    lines.append("")
    lines.append(goal if goal else "(no goal recorded)")
    return {
        "source": SPRINT_SOURCE,
        "source_id": str(sprint.id),
        "title": title,
        "content": "\n".join(lines),
        "required_permission": SPRINT_PERMISSION,
        "project_id": str(sprint.project_id),
        "owner_id": None,
    }