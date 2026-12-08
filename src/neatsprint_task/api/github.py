"""GitHub webhook linking for backlog items (P2-T12).

A repository is mapped to a project by an admin; GitHub then posts `push` and
`pull_request` events to a per-mapping URL signed with the mapping's secret. Item keys
in commit messages, PR titles/bodies and branch names are linked to the item, and an
opt-in `auto_done_on_merge` moves the item to DONE when its PR merges.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import JSONResponse
from neatsprint_lib.auth import Principal, require_permission
from neatsprint_lib.db import get_session, get_tenant_session
from neatsprint_lib.errors import ApiError
from neatsprint_lib.events import enqueue
from neatsprint_lib.ids import new_id
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from neatsprint_task.api.router import TRANSITIONS, envelope
from neatsprint_task.api.schemas import (
    GithubLinkCreate,
    GithubLinkOut,
    GithubLinkUpdate,
    ItemLinkOut,
)
from neatsprint_task.db.models import (
    BacklogItem,
    GithubRepository,
    ItemHistory,
    ItemLink,
    Project,
)
from neatsprint_task.services.access import accessible_item, accessible_project
from neatsprint_task.services.github import (
    extract_keys,
    first_line,
    pr_state,
    short_sha,
    valid_repository,
    verify_signature,
)
from neatsprint_task.services.integrations_crypto import seal_secret, unseal_secret
from neatsprint_task.settings import settings

router = APIRouter(prefix="/tasks", tags=["github"])

SessionDep = Annotated[AsyncSession, Depends(get_tenant_session)]
AdminSessionDep = Annotated[AsyncSession, Depends(get_session)]
ProjectView = Annotated[Principal, Depends(require_permission("task:project:view"))]
ProjectEdit = Annotated[Principal, Depends(require_permission("task:project:edit"))]
ItemView = Annotated[Principal, Depends(require_permission("task:item:view"))]


def _webhook_url(link_id: UUID) -> str:
    return f"{settings.public_api_base_url}/api/v1/tasks/github/webhook/{link_id}"


def _link_out(mapping: GithubRepository, secret: str | None = None) -> dict[str, object]:
    return GithubLinkOut(
        id=mapping.id,
        project_id=mapping.project_id,
        repository=mapping.repository,
        auto_done_on_merge=mapping.auto_done_on_merge,
        webhook_url=_webhook_url(mapping.id),
        created_at=mapping.created_at,
        secret=secret,
    ).model_dump(mode="json")


def _item_link_out(link: ItemLink) -> dict[str, object]:
    return ItemLinkOut(
        id=link.id,
        item_id=link.item_id,
        kind=link.kind,
        external_id=link.external_id,
        title=link.title,
        url=link.url,
        state=link.state,
        author=link.author,
        created_at=link.created_at,
        updated_at=link.updated_at,
    ).model_dump(mode="json")


async def _mapping_for_project(
    session: AsyncSession, tenant_id: UUID, project_id: UUID, link_id: UUID
) -> GithubRepository:
    mapping = await session.get(GithubRepository, link_id)
    if (
        mapping is None
        or mapping.tenant_id != tenant_id
        or mapping.project_id != project_id
    ):
        raise ApiError(404, "not_found", "GitHub repository link not found.")
    return mapping


@router.get("/projects/{project_id}/github", summary="List GitHub repository links")
async def list_github_links(
    project_id: UUID,
    principal: ProjectView,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    rows = (
        await session.execute(
            select(GithubRepository)
            .where(
                GithubRepository.tenant_id == principal.tenant_id,
                GithubRepository.project_id == project_id,
            )
            .order_by(GithubRepository.created_at)
        )
    ).scalars()
    return JSONResponse(envelope(request, [_link_out(row) for row in rows]))


@router.post(
    "/projects/{project_id}/github",
    status_code=status.HTTP_201_CREATED,
    summary="Map a GitHub repository to a project",
)
async def create_github_link(
    project_id: UUID,
    payload: GithubLinkCreate,
    principal: ProjectEdit,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    repository = payload.repository.strip().lower()
    if not valid_repository(repository):
        raise ApiError(
            422, "validation_failed", "Use the owner/repository form, for example acme/shop."
        )
    existing = (
        await session.execute(
            select(GithubRepository.id).where(
                GithubRepository.tenant_id == principal.tenant_id,
                GithubRepository.repository == repository,
            )
        )
    ).first()
    if existing is not None:
        raise ApiError(
            409,
            "repository_already_linked",
            "That repository is already linked in this workspace.",
        )
    secret = secrets.token_hex(32)
    ciphertext, nonce = seal_secret(secret, settings.integration_encryption_key)
    mapping = GithubRepository(
        id=new_id(),
        tenant_id=principal.tenant_id,
        project_id=project_id,
        repository=repository,
        webhook_secret_ciphertext=ciphertext,
        webhook_secret_nonce=nonce,
        auto_done_on_merge=payload.auto_done_on_merge,
        created_by=principal.user_id,
    )
    session.add(mapping)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise ApiError(
            409,
            "repository_already_linked",
            "That repository is already linked in this workspace.",
        ) from exc
    return JSONResponse(
        envelope(request, _link_out(mapping, secret=secret)),
        status_code=status.HTTP_201_CREATED,
    )


@router.patch(
    "/projects/{project_id}/github/{link_id}",
    summary="Update a GitHub repository link",
)
async def update_github_link(
    project_id: UUID,
    link_id: UUID,
    payload: GithubLinkUpdate,
    principal: ProjectEdit,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    mapping = await _mapping_for_project(
        session, principal.tenant_id, project_id, link_id
    )
    if payload.auto_done_on_merge is not None:
        mapping.auto_done_on_merge = payload.auto_done_on_merge
        mapping.updated_by = principal.user_id
    await session.commit()
    return JSONResponse(envelope(request, _link_out(mapping)))


@router.delete(
    "/projects/{project_id}/github/{link_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a GitHub repository link",
)
async def delete_github_link(
    project_id: UUID,
    link_id: UUID,
    principal: ProjectEdit,
    request: Request,
    session: SessionDep,
) -> Response:
    await accessible_project(session, request, principal, project_id)
    mapping = await _mapping_for_project(
        session, principal.tenant_id, project_id, link_id
    )
    await session.delete(mapping)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/backlog/{item_id}/links", summary="Commits and PRs linked to an item")
async def list_item_links(
    item_id: UUID,
    principal: ItemView,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    await accessible_item(session, request, principal, item_id)
    rows = (
        await session.execute(
            select(ItemLink)
            .where(
                ItemLink.tenant_id == principal.tenant_id,
                ItemLink.item_id == item_id,
            )
            .order_by(ItemLink.created_at.desc())
        )
    ).scalars()
    return JSONResponse(envelope(request, [_item_link_out(row) for row in rows]))


async def _item_by_key(
    session: AsyncSession, tenant_id: UUID, project_id: UUID, key: str
) -> BacklogItem | None:
    return (
        await session.execute(
            select(BacklogItem).where(
                BacklogItem.tenant_id == tenant_id,
                BacklogItem.project_id == project_id,
                BacklogItem.key == key,
                BacklogItem.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def _upsert_link(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    item: BacklogItem,
    kind: str,
    external_id: str,
    title: str,
    url: str,
    state: str,
    author: str | None,
) -> None:
    existing = (
        await session.execute(
            select(ItemLink).where(
                ItemLink.item_id == item.id,
                ItemLink.kind == kind,
                ItemLink.external_id == external_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        existing.title = title
        existing.url = url
        existing.state = state
        existing.author = author
        return
    session.add(
        ItemLink(
            id=new_id(),
            tenant_id=tenant_id,
            item_id=item.id,
            kind=kind,
            external_id=external_id,
            title=title,
            url=url,
            state=state,
            author=author,
        )
    )


def _auto_done(session: AsyncSession, item: BacklogItem, actor_id: UUID) -> None:
    if "DONE" not in TRANSITIONS.get(item.status, set()):
        return
    before = item.status
    item.status = "DONE"
    item.version = item.version + 1
    item.completed_at = datetime.now(tz=UTC)
    session.add(
        ItemHistory(
            tenant_id=item.tenant_id,
            item_id=item.id,
            actor_id=actor_id,
            field="status",
            from_value=before,
            to_value="DONE",
        )
    )
    enqueue(
        session,
        event_type="item.transitioned",
        tenant_id=item.tenant_id,
        actor_id=actor_id,
        payload={
            "item_id": str(item.id),
            "project_id": str(item.project_id),
            "from": before,
            "to": "DONE",
        },
    )


@router.post(
    "/github/webhook/{link_id}",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Receive a GitHub webhook for a repository mapping",
)
async def github_webhook(
    link_id: UUID,
    request: Request,
    session: AdminSessionDep,
    x_github_event: str | None = Header(default=None, alias="X-GitHub-Event"),
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
) -> JSONResponse:
    mapping = await session.get(GithubRepository, link_id)
    if mapping is None:
        raise ApiError(404, "not_found", "GitHub repository link not found.")
    body = await request.body()
    secret = unseal_secret(
        mapping.webhook_secret_ciphertext,
        mapping.webhook_secret_nonce,
        settings.integration_encryption_key,
    )
    if not verify_signature(secret, body, x_hub_signature_256):
        raise ApiError(401, "invalid_signature", "The webhook signature is not valid.")
    try:
        payload = json.loads(body or b"{}")
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "malformed_request", "The webhook body is not JSON.") from exc
    project = await session.get(Project, mapping.project_id)
    if project is None or project.tenant_id != mapping.tenant_id:
        raise ApiError(404, "not_found", "GitHub repository link not found.")

    event = (x_github_event or "").lower()
    linked = 0
    if event == "push":
        for commit in payload.get("commits") or []:
            message = str(commit.get("message") or "")
            author = (commit.get("author") or {}).get("name") or (
                commit.get("author") or {}
            ).get("username")
            for key in extract_keys(message, project.key):
                item = await _item_by_key(
                    session, mapping.tenant_id, project.id, key
                )
                if item is None:
                    continue
                await _upsert_link(
                    session,
                    tenant_id=mapping.tenant_id,
                    item=item,
                    kind="COMMIT",
                    external_id=short_sha(str(commit.get("id") or "")),
                    title=first_line(message) or "(no commit message)",
                    url=str(commit.get("url") or ""),
                    state="COMMIT",
                    author=str(author) if author else None,
                )
                linked += 1
    elif event == "pull_request":
        pull_request = payload.get("pull_request") or {}
        text = "\n".join(
            str(pull_request.get(field) or "") for field in ("title", "body")
        )
        text += "\n" + str((pull_request.get("head") or {}).get("ref") or "")
        state = pr_state(pull_request)
        author = (pull_request.get("user") or {}).get("login")
        for key in extract_keys(text, project.key):
            item = await _item_by_key(session, mapping.tenant_id, project.id, key)
            if item is None:
                continue
            await _upsert_link(
                session,
                tenant_id=mapping.tenant_id,
                item=item,
                kind="PR",
                external_id=str(pull_request.get("number") or ""),
                title=str(pull_request.get("title") or "(no title)")[:300],
                url=str(pull_request.get("html_url") or ""),
                state=state,
                author=str(author) if author else None,
            )
            linked += 1
            if (
                state == "MERGED"
                and mapping.auto_done_on_merge
                and mapping.created_by is not None
            ):
                _auto_done(session, item, mapping.created_by)
    else:
        await session.commit()
        return JSONResponse(
            envelope(request, {"ignored": True, "event": event}),
            status_code=status.HTTP_202_ACCEPTED,
        )

    await session.commit()
    return JSONResponse(
        envelope(request, {"linked": linked, "event": event}),
        status_code=status.HTTP_202_ACCEPTED,
    )
