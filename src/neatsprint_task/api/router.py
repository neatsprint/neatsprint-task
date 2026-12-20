from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Request
from fastapi.responses import JSONResponse, Response
from neatsprint_lib.auth import Principal, require_permission
from neatsprint_lib.db import bind_tenant, get_session, get_tenant_session
from neatsprint_lib.errors import ApiError
from neatsprint_lib.events import enqueue
from neatsprint_lib.idempotency import (
    fingerprint_payload,
    remember_response,
    replay_if_seen,
)
from neatsprint_lib.ids import new_id
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from neatsprint_task.api.schemas import (
    AssignRequest,
    AttachmentConfirm,
    AttachmentPresign,
    CommentCreate,
    CommentUpdate,
    ItemCreate,
    ItemUpdate,
    ProjectCreate,
    ProjectTeamsRequest,
    ProjectUpdate,
    RankRequest,
    SavedViewCreate,
    SprintCreate,
    SprintItemsRequest,
    SprintUpdate,
    TransitionRequest,
)
from neatsprint_task.db.models import (
    ITEM_STATUSES,
    BacklogItem,
    ItemAttachment,
    ItemComment,
    ItemHistory,
    Project,
    ProjectTeam,
    SavedView,
    Sprint,
)
from neatsprint_task.services.access import (
    accessible_item,
    accessible_project,
    accessible_projects,
    accessible_sprint,
)
from neatsprint_task.services.ai_index import (
    index_comment,
    index_item,
    index_project,
    index_sprint,
    remove_comment,
    remove_item,
)
from neatsprint_task.services.assignment import ensure_assignable
from neatsprint_task.services.storage import (
    ALLOWED_TYPES,
    attachment_key,
    delete_object,
    get_object,
    presign_get,
    presign_put,
)
from neatsprint_task.services.upload_guard import validate_upload, virus_scan

router = APIRouter(prefix="/tasks", tags=["tasks"])
internal_router = APIRouter(prefix="/internal", tags=["internal"])

SessionDep = Annotated[AsyncSession, Depends(get_tenant_session)]
AdminSessionDep = Annotated[AsyncSession, Depends(get_session)]
ProjectView = Annotated[Principal, Depends(require_permission("task:project:view"))]
ProjectCreatePerm = Annotated[Principal, Depends(require_permission("task:project:create"))]
ProjectEdit = Annotated[Principal, Depends(require_permission("task:project:edit"))]
ProjectArchive = Annotated[Principal, Depends(require_permission("task:project:archive"))]
ItemView = Annotated[Principal, Depends(require_permission("task:item:view"))]
ItemCreatePerm = Annotated[Principal, Depends(require_permission("task:item:create"))]
ItemEdit = Annotated[Principal, Depends(require_permission("task:item:edit"))]
ItemDelete = Annotated[Principal, Depends(require_permission("task:item:delete"))]
ItemTransition = Annotated[Principal, Depends(require_permission("task:item:transition"))]
ItemAssign = Annotated[Principal, Depends(require_permission("task:item:assign"))]
ItemCommentPerm = Annotated[Principal, Depends(require_permission("task:item:comment"))]
SprintView = Annotated[Principal, Depends(require_permission("task:sprint:view"))]
SprintManage = Annotated[Principal, Depends(require_permission("task:sprint:manage"))]

TRANSITIONS: dict[str, set[str]] = {
    "TODO": {"IN_PROGRESS", "BLOCKED"},
    "IN_PROGRESS": {"TODO", "IN_REVIEW", "BLOCKED", "DONE"},
    "IN_REVIEW": {"IN_PROGRESS", "DONE", "BLOCKED"},
    "BLOCKED": {"TODO", "IN_PROGRESS"},
    "DONE": {"IN_PROGRESS"},
}


def envelope(request: Request, data: object, **meta: object) -> dict[str, object]:
    return {
        "data": data,
        "meta": {"request_id": getattr(request.state, "request_id", None), **meta},
    }


def project_payload(project: Project) -> dict[str, object]:
    return {
        "id": str(project.id),
        "key": project.key,
        "name": project.name,
        "description": project.description,
        "status": project.status,
        "start_date": project.start_date.isoformat() if project.start_date else None,
        "end_date": project.end_date.isoformat() if project.end_date else None,
    }


def item_payload(item: BacklogItem) -> dict[str, object]:    return {
        "id": str(item.id),
        "key": item.key,
        "project_id": str(item.project_id),
        "type": item.type,
        "title": item.title,
        "description": item.description,
        "status": item.status,
        "priority": item.priority,
        "estimate_points": (
            float(item.estimate_points) if item.estimate_points is not None else None
        ),
        "assignee_id": str(item.assignee_id) if item.assignee_id else None,
        "sprint_id": str(item.sprint_id) if item.sprint_id else None,
        "rank": item.rank,
        "due_date": item.due_date.isoformat() if item.due_date else None,
        "reporter_id": str(item.reporter_id) if item.reporter_id else None,
        "version": item.version,
        "completed_at": item.completed_at.isoformat() if item.completed_at else None,
    }


def item_etag(item: BacklogItem) -> str:
    """Strong validator for optimistic concurrency on a backlog item."""
    return f'"{item.version}"'


def if_match_version(value: str | None) -> int | None:
    """Parse an If-Match header into a version number; ``None`` when unusable."""
    if not value:
        return None
    token = value.strip()
    if token.startswith("W/"):
        token = token[2:].strip()
    try:
        return int(token.strip('"'))
    except ValueError:
        return None


ASSIGNED_STATUS_ORDER = {"IN_PROGRESS": 0, "TODO": 1, "IN_REVIEW": 2, "BLOCKED": 3, "DONE": 4}


def order_assigned(items: list[BacklogItem], user_id: UUID) -> list[BacklogItem]:
    """The caller's items, active work first; Python's sort keeps backlog rank inside a status."""
    return sorted(
        (item for item in items if item.assignee_id == user_id),
        key=lambda item: ASSIGNED_STATUS_ORDER.get(item.status, 5),
    )


def sprint_payload(sprint: Sprint) -> dict[str, object]:    return {
        "id": str(sprint.id),
        "project_id": str(sprint.project_id),
        "name": sprint.name,
        "goal": sprint.goal,
        "state": sprint.state,
        "start_date": sprint.start_date.isoformat() if sprint.start_date else None,
        "end_date": sprint.end_date.isoformat() if sprint.end_date else None,
        "committed_points": float(sprint.committed_points)
        if sprint.committed_points is not None
        else None,
    }


def saved_view_payload(view: SavedView) -> dict[str, object]:
    return {
        "id": str(view.id),
        "project_id": str(view.project_id),
        "name": view.name,
        "view_type": view.view_type,
        "filters": view.filters,
        "created_at": view.created_at.isoformat(),
    }


def comment_payload(comment: ItemComment) -> dict[str, object]:
    return {
        "id": str(comment.id),
        "item_id": str(comment.item_id),
        "author_id": str(comment.author_id),
        "body": comment.body,
        "created_at": comment.created_at.isoformat(),
        "edited_at": comment.edited_at.isoformat() if comment.edited_at else None,
    }


def history(
    session: AsyncSession,
    *,
    item: BacklogItem,
    actor_id: UUID,
    field: str,
    before: str | None,
    after: str | None,
) -> None:
    session.add(
        ItemHistory(
            tenant_id=item.tenant_id,
            item_id=item.id,
            actor_id=actor_id,
            field=field,
            from_value=before,
            to_value=after,
        )
    )


async def enqueue_assignment(
    session: AsyncSession,
    *,
    item: BacklogItem,
    actor_id: UUID,
    assignee_id: UUID | None,
) -> None:
    """Emit ``item.assigned`` unless the change is empty or self-assignment."""
    if assignee_id is None or assignee_id == actor_id:
        return
    project_name = (
        await session.execute(select(Project.name).where(Project.id == item.project_id))
    ).scalar_one_or_none()
    enqueue(
        session,
        event_type="item.assigned",
        tenant_id=item.tenant_id,
        actor_id=actor_id,
        payload={
            "item_id": str(item.id),
            "project_id": str(item.project_id),
            "project_name": project_name or "Project",
            "key": item.key,
            "title": item.title,
            "assignee_id": str(assignee_id),
        },
    )


@router.get("/projects", summary="List projects")
async def list_projects(
    principal: ProjectView, request: Request, session: SessionDep
) -> JSONResponse:
    projects = await accessible_projects(session, request, principal)
    return JSONResponse(envelope(request, [project_payload(project) for project in projects]))


@router.get("/my-day", summary="Dashboard aggregate for the signed-in user")
async def my_day(principal: ItemView, request: Request, session: SessionDep) -> JSONResponse:
    """One call for the dashboard: projects, active sprints with their committed items,
    the caller's assigned items and today's completions. UX-W-08. Rows stay tenant-scoped
    and project access goes through the same helper as the projects list."""
    projects = await accessible_projects(session, request, principal)
    project_ids = [project.id for project in projects]
    sprints: list[Sprint] = []
    if project_ids:
        sprints = list(
            (
                await session.execute(
                    select(Sprint).where(
                        Sprint.tenant_id == principal.tenant_id,
                        Sprint.project_id.in_(project_ids),
                        Sprint.state == "ACTIVE",
                    )
                )
            ).scalars()
        )
    sprint_ids = [sprint.id for sprint in sprints]
    items: list[BacklogItem] = []
    if sprint_ids:
        items = list(
            (
                await session.execute(
                    select(BacklogItem)
                    .where(
                        BacklogItem.tenant_id == principal.tenant_id,
                        BacklogItem.sprint_id.in_(sprint_ids),
                        BacklogItem.deleted_at.is_(None),
                    )
                    .order_by(BacklogItem.rank)
                )
            ).scalars()
        )
    by_sprint: dict[UUID, list[BacklogItem]] = {sprint_id: [] for sprint_id in sprint_ids}
    for item in items:
        if item.sprint_id in by_sprint:
            by_sprint[item.sprint_id].append(item)

    assigned = order_assigned(items, principal.user_id)
    day_start = datetime.now(tz=UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    completed_today = 0
    if project_ids:
        completed_today = (
            await session.execute(
                select(func.count())
                .select_from(BacklogItem)
                .where(
                    BacklogItem.tenant_id == principal.tenant_id,
                    BacklogItem.project_id.in_(project_ids),
                    BacklogItem.deleted_at.is_(None),
                    BacklogItem.completed_at.is_not(None),
                    BacklogItem.completed_at >= day_start,
                )
            )
        ).scalar_one()

    return JSONResponse(
        envelope(
            request,
            {
                "projects": [project_payload(project) for project in projects],
                "sprints": [
                    {
                        **sprint_payload(sprint),
                        "items": [item_payload(item) for item in by_sprint[sprint.id]],
                    }
                    for sprint in sprints
                ],
                "assigned_items": [item_payload(item) for item in assigned],
                "completed_today": completed_today,
            },
        )
    )


def _sync_since(value: datetime | None) -> datetime | None:
    """Normalise the desktop delta cursor to UTC (naive timestamps mean UTC)."""

    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@router.get("/sync", summary="Task delta for the desktop cache")
async def sync_delta(
    principal: ItemView,
    request: Request,
    session: SessionDep,
    since: datetime | None = Query(default=None),
) -> JSONResponse:
    """Return accessible projects, sprints and items changed since ``since``.

    Without ``since`` this is a full snapshot of non-deleted items; with ``since`` it is a
    delta of rows whose ``updated_at`` (or ``deleted_at`` for soft-deleted items) is later
    than the cursor. Deleted item ids are listed separately so clients can evict them.
    """
    cursor = _sync_since(since)
    projects = await accessible_projects(session, request, principal)
    project_ids = [project.id for project in projects]
    if cursor is not None:
        changed_projects = [
            project for project in projects if project.updated_at > cursor
        ]
    else:
        changed_projects = projects

    sprints: list[Sprint] = []
    items: list[BacklogItem] = []
    deleted_ids: list[str] = []
    if project_ids:
        sprint_query = select(Sprint).where(
            Sprint.tenant_id == principal.tenant_id,
            Sprint.project_id.in_(project_ids),
        )
        item_query = select(BacklogItem).where(
            BacklogItem.tenant_id == principal.tenant_id,
            BacklogItem.project_id.in_(project_ids),
        )
        if cursor is not None:
            sprint_query = sprint_query.where(Sprint.updated_at > cursor)
            item_query = item_query.where(
                or_(
                    BacklogItem.updated_at > cursor,
                    BacklogItem.deleted_at > cursor,
                )
            )
        else:
            item_query = item_query.where(BacklogItem.deleted_at.is_(None))
        sprints = list(
            (await session.execute(sprint_query.order_by(Sprint.updated_at))).scalars()
        )
        rows = list(
            (await session.execute(item_query.order_by(BacklogItem.updated_at))).scalars()
        )
        for row in rows:
            if row.deleted_at is not None:
                deleted_ids.append(str(row.id))
            else:
                items.append(row)

    now = datetime.now(tz=UTC)
    return JSONResponse(
        envelope(
            request,
            {
                "since": cursor.isoformat() if cursor is not None else None,
                "server_time": now.isoformat(),
                "projects": [project_payload(project) for project in changed_projects],
                "sprints": [sprint_payload(sprint) for sprint in sprints],
                "items": [item_payload(item) for item in items],
                "deleted_item_ids": deleted_ids,
            },
        )
    )


@router.get("/search", summary="Search projects and backlog items")
async def search(
    principal: ItemView,
    request: Request,
    session: SessionDep,
    q: str = Query(min_length=1, max_length=120),
) -> JSONResponse:
    projects = await accessible_projects(session, request, principal)
    term = q.strip().lower()
    matching_projects = [
        project
        for project in projects
        if term in project.name.lower() or term in project.key.lower()
    ][:10]
    items: list[BacklogItem] = []
    if projects:
        rows = (
            await session.execute(
                select(BacklogItem)
                .where(
                    BacklogItem.tenant_id == principal.tenant_id,
                    BacklogItem.project_id.in_([project.id for project in projects]),
                    BacklogItem.deleted_at.is_(None),
                    or_(
                        func.lower(BacklogItem.title).like(f"%{term}%"),
                        func.lower(BacklogItem.key).like(f"%{term}%"),
                    ),
                )
                .order_by(BacklogItem.rank)
                .limit(20)
            )
        ).scalars()
        items = list(rows)
    return JSONResponse(
        envelope(
            request,
            {
                "projects": [project_payload(project) for project in matching_projects],
                "items": [item_payload(item) for item in items],
            },
        )
    )


@router.post("/projects", status_code=201, summary="Create a project")
async def create_project(
    payload: ProjectCreate,
    principal: ProjectCreatePerm,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    existing = (
        await session.execute(
            select(Project.id).where(
                Project.tenant_id == principal.tenant_id, Project.key == payload.key
            )
        )
    ).first()
    if existing is not None:
        raise ApiError(409, "duplicate_key", "That project key is already in use.")
    project = Project(
        id=new_id(),
        tenant_id=principal.tenant_id,
        key=payload.key,
        name=payload.name,
        description=payload.description,
        start_date=payload.start_date,
        end_date=payload.end_date,
        created_by=principal.user_id,
    )
    session.add(project)
    enqueue(
        session,
        event_type="project.created",
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        payload={"project_id": str(project.id), "key": project.key, "name": project.name},
    )
    await session.commit()
    background.add_task(
        index_project, request.app.state.settings, tenant_id=principal.tenant_id, project=project
    )
    return JSONResponse(envelope(request, project_payload(project)), status_code=201)


@router.get("/projects/{project_id}", summary="Read a project")
async def read_project(
    project_id: UUID, principal: ProjectView, request: Request, session: SessionDep
) -> JSONResponse:
    project = await accessible_project(session, request, principal, project_id)
    return JSONResponse(envelope(request, project_payload(project)))


@router.patch("/projects/{project_id}", summary="Update a project")
async def update_project(
    project_id: UUID,
    payload: ProjectUpdate,
    principal: ProjectEdit,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    project = await accessible_project(session, request, principal, project_id)
    if payload.name is not None:
        project.name = payload.name
    if payload.description is not None:
        project.description = payload.description
    if payload.start_date is not None:
        project.start_date = payload.start_date
    if payload.end_date is not None:
        project.end_date = payload.end_date
    await session.commit()
    background.add_task(
        index_project, request.app.state.settings, tenant_id=principal.tenant_id, project=project
    )
    return JSONResponse(envelope(request, project_payload(project)))


@router.get("/projects/{project_id}/teams", summary="Teams linked to a project")
async def project_teams(
    project_id: UUID, principal: ItemView, request: Request, session: SessionDep
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    rows = (
        await session.execute(
            select(ProjectTeam.team_id).where(
                ProjectTeam.project_id == project_id,
                ProjectTeam.tenant_id == principal.tenant_id,
            )
        )
    ).scalars()
    return JSONResponse(envelope(request, [str(item) for item in rows]))


@router.put("/projects/{project_id}/teams", summary="Replace a project's teams")
async def set_project_teams(
    project_id: UUID,
    payload: ProjectTeamsRequest,
    principal: ProjectEdit,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    await session.execute(
        delete(ProjectTeam).where(
            ProjectTeam.project_id == project_id,
            ProjectTeam.tenant_id == principal.tenant_id,
        )
    )
    for team_id in sorted(set(payload.team_ids), key=str):
        session.add(
            ProjectTeam(
                tenant_id=principal.tenant_id,
                project_id=project_id,
                team_id=team_id,
            )
        )
    await session.commit()
    return JSONResponse(envelope(request, {"team_ids": [str(item) for item in payload.team_ids]}))


@router.get("/projects/{project_id}/views", summary="List saved views")
async def list_saved_views(
    project_id: UUID,
    principal: ItemView,
    request: Request,
    session: SessionDep,
    view_type: str | None = Query(default=None, pattern="^(BACKLOG|BOARD)$"),
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    query = select(SavedView).where(
        SavedView.tenant_id == principal.tenant_id,
        SavedView.user_id == principal.user_id,
        SavedView.project_id == project_id,
    )
    if view_type:
        query = query.where(SavedView.view_type == view_type)
    rows = (
        await session.execute(query.order_by(SavedView.created_at))
    ).scalars()
    return JSONResponse(envelope(request, [saved_view_payload(view) for view in rows]))


@router.post("/projects/{project_id}/views", status_code=201, summary="Save a view")
async def create_saved_view(
    project_id: UUID,
    payload: SavedViewCreate,
    principal: ItemView,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    name = payload.name.strip()
    existing = (
        await session.execute(
            select(SavedView.id).where(
                SavedView.tenant_id == principal.tenant_id,
                SavedView.user_id == principal.user_id,
                SavedView.project_id == project_id,
                SavedView.name == name,
            )
        )
    ).first()
    if existing is not None:
        raise ApiError(409, "duplicate_name", "A saved view with that name already exists.")
    view = SavedView(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        project_id=project_id,
        name=name,
        view_type=payload.view_type,
        filters=payload.filters,
    )
    session.add(view)
    await session.commit()
    return JSONResponse(envelope(request, saved_view_payload(view)), status_code=201)


@router.delete(
    "/projects/{project_id}/views/{view_id}",
    status_code=204,
    summary="Delete a saved view",
)
async def delete_saved_view(
    project_id: UUID,
    view_id: UUID,
    principal: ItemView,
    request: Request,
    session: SessionDep,
) -> Response:
    await accessible_project(session, request, principal, project_id)
    view = await session.get(SavedView, view_id)
    if (
        view is None
        or view.tenant_id != principal.tenant_id
        or view.user_id != principal.user_id
        or view.project_id != project_id
    ):
        raise ApiError(404, "not_found", "Saved view not found.")
    await session.delete(view)
    await session.commit()
    return Response(status_code=204)


@router.post("/projects/{project_id}/archive", summary="Archive a project")
async def archive_project(
    project_id: UUID,
    principal: ProjectArchive,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    project = await accessible_project(session, request, principal, project_id)
    project.status = "ARCHIVED"
    await session.commit()
    background.add_task(
        index_project, request.app.state.settings, tenant_id=principal.tenant_id, project=project
    )
    return JSONResponse(envelope(request, project_payload(project)))


@router.get("/projects/{project_id}/backlog", summary="Project backlog")
async def project_backlog(
    project_id: UUID,
    principal: ItemView,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    rows = (
        await session.execute(
            select(BacklogItem)
            .where(
                BacklogItem.tenant_id == principal.tenant_id,
                BacklogItem.project_id == project_id,
                BacklogItem.deleted_at.is_(None),
            )
            .order_by(BacklogItem.rank)
        )
    ).scalars()
    return JSONResponse(envelope(request, [item_payload(item) for item in rows]))


@router.get("/projects/{project_id}/board", summary="Board columns")
async def project_board(
    project_id: UUID,
    principal: ItemView,
    request: Request,
    session: SessionDep,
    sprint_id: UUID | None = Query(default=None),
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    query = select(BacklogItem).where(
        BacklogItem.tenant_id == principal.tenant_id,
        BacklogItem.project_id == project_id,
        BacklogItem.deleted_at.is_(None),
    )
    if sprint_id:
        query = query.where(BacklogItem.sprint_id == sprint_id)
    rows = list((await session.execute(query.order_by(BacklogItem.rank))).scalars())
    columns: dict[str, list[dict[str, object]]] = {
        status: [] for status in ITEM_STATUSES
    }
    for item in rows:
        columns.setdefault(item.status, []).append(item_payload(item))
    return JSONResponse(
        envelope(
            request,
            {"columns": [{"status": key, "items": value} for key, value in columns.items()]},
        )
    )


@router.post("/backlog", status_code=201, summary="Create a backlog item")
async def create_item(
    payload: ItemCreate,
    principal: ItemCreatePerm,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> Response:
    replay = await replay_if_seen(
        request, principal, fingerprint=fingerprint_payload(payload)
    )
    if replay is not None:
        return replay
    project = await accessible_project(session, request, principal, payload.project_id)
    if project.status != "ACTIVE":
        raise ApiError(422, "project_archived", "Archived projects are read-only.")
    await ensure_assignable(
        session, request, principal.tenant_id, project.id, payload.assignee_id
    )

    sequence = (
        await session.execute(
            update(Project)
            .where(Project.id == project.id)
            .values(next_item_sequence=Project.next_item_sequence + 1)
            .returning(Project.next_item_sequence)
        )
    ).scalar_one()
    max_rank = (
        await session.execute(
            select(func.coalesce(func.max(BacklogItem.rank), 0)).where(
                BacklogItem.project_id == project.id
            )
        )
    ).scalar_one()

    item = BacklogItem(
        id=new_id(),
        tenant_id=principal.tenant_id,
        project_id=project.id,
        key=f"{project.key}-{sequence}",
        sequence=sequence,
        type=payload.type,
        title=payload.title,
        description=payload.description,
        priority=payload.priority,
        estimate_points=payload.estimate_points,
        assignee_id=payload.assignee_id,
        sprint_id=payload.sprint_id,
        rank=int(max_rank) + 1024,
        due_date=payload.due_date,
        reporter_id=principal.user_id,
        created_by=principal.user_id,
    )
    session.add(item)
    enqueue(
        session,
        event_type="item.created",
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        payload={
            "item_id": str(item.id),
            "project_id": str(item.project_id),
            "key": item.key,
            "title": item.title,
            "status": item.status,
            "estimate_points": (
                float(item.estimate_points) if item.estimate_points is not None else None
            ),
            "sprint_id": str(item.sprint_id) if item.sprint_id else None,
            "assignee_id": str(item.assignee_id) if item.assignee_id else None,
        },
    )
    await enqueue_assignment(
        session,
        item=item,
        actor_id=principal.user_id,
        assignee_id=item.assignee_id,
    )
    await session.commit()
    background.add_task(
        index_item, request.app.state.settings, tenant_id=principal.tenant_id, item=item
    )
    response = JSONResponse(
        envelope(request, item_payload(item)),
        status_code=201,
        headers={"ETag": item_etag(item)},
    )
    await remember_response(request, response)
    return response


@router.get("/backlog/{item_id}", summary="Read an item")
async def read_item(
    item_id: UUID, principal: ItemView, request: Request, session: SessionDep
) -> JSONResponse:
    item = await accessible_item(session, request, principal, item_id)
    return JSONResponse(
        envelope(request, item_payload(item)), headers={"ETag": item_etag(item)}
    )


@router.get("/backlog/{item_id}/history", summary="Item change history")
async def item_history(
    item_id: UUID, principal: ItemView, request: Request, session: SessionDep
) -> JSONResponse:
    item = await accessible_item(session, request, principal, item_id)
    rows = (
        await session.execute(
            select(ItemHistory)
            .where(
                ItemHistory.tenant_id == principal.tenant_id,
                ItemHistory.item_id == item.id,
            )
            .order_by(ItemHistory.created_at.desc())
            .limit(100)
        )
    ).scalars()
    return JSONResponse(
        envelope(
            request,
            [
                {
                    "id": str(row.id),
                    "actor_id": str(row.actor_id) if row.actor_id else None,
                    "field": row.field,
                    "from_value": row.from_value,
                    "to_value": row.to_value,
                    "created_at": row.created_at.isoformat(),
                }
                for row in rows
            ],
        )
    )


@router.patch("/backlog/{item_id}", summary="Update an item")
async def update_item(
    item_id: UUID,
    payload: ItemUpdate,
    principal: ItemEdit,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
    if_match: Annotated[str | None, Header(alias="If-Match")] = None,
) -> Response:
    replay = await replay_if_seen(
        request, principal, fingerprint=fingerprint_payload(payload)
    )
    if replay is not None:
        return replay
    item = await accessible_item(session, request, principal, item_id)
    if if_match and if_match.strip() != "*":
        if if_match_version(if_match) != item.version:
            raise ApiError(
                409,
                "version_conflict",
                "That item changed since you loaded it. Refresh and retry.",
                headers={"ETag": item_etag(item)},
            )
    data = payload.model_dump(exclude_unset=True)
    previous_assignee = item.assignee_id
    for field in ("title", "description", "priority", "estimate_points", "due_date", "sprint_id"):
        if field in data:
            setattr(item, field, data[field])
    if "assignee_id" in data:
        await ensure_assignable(
            session, request, principal.tenant_id, item.project_id, data["assignee_id"]
        )
        item.assignee_id = data["assignee_id"]
        history(
            session,
            item=item,
            actor_id=principal.user_id,
            field="assignee",
            before=str(previous_assignee) if previous_assignee else None,
            after=str(data["assignee_id"]) if data["assignee_id"] else None,
        )
        if data["assignee_id"] != previous_assignee:
            await enqueue_assignment(
                session,
                item=item,
                actor_id=principal.user_id,
                assignee_id=data["assignee_id"],
            )
    if data:
        item.version = item.version + 1
    enqueue(
        session,
        event_type="item.updated",
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        payload={
            "item_id": str(item.id),
            "project_id": str(item.project_id),
            "title": item.title,
            "status": item.status,
            "sprint_id": str(item.sprint_id) if item.sprint_id else None,
            "assignee_id": str(item.assignee_id) if item.assignee_id else None,
            "estimate_points": (
                float(item.estimate_points) if item.estimate_points is not None else None
            ),
        },
    )
    await session.commit()
    background.add_task(
        index_item, request.app.state.settings, tenant_id=principal.tenant_id, item=item
    )
    response = JSONResponse(
        envelope(request, item_payload(item)), headers={"ETag": item_etag(item)}
    )
    await remember_response(request, response)
    return response


@router.delete("/backlog/{item_id}", status_code=204, summary="Delete an item")
async def delete_item(
    item_id: UUID,
    principal: ItemDelete,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> Response:
    item = await accessible_item(session, request, principal, item_id)
    item.deleted_at = datetime.now(tz=UTC)
    enqueue(
        session,
        event_type="item.deleted",
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        payload={
            "item_id": str(item.id),
            "project_id": str(item.project_id),
        },
    )
    await session.commit()
    background.add_task(
        remove_item, request.app.state.settings, tenant_id=principal.tenant_id, item_id=item.id
    )
    return Response(status_code=204)


@router.post("/backlog/{item_id}/transition", summary="Change item status")
async def transition_item(
    item_id: UUID,
    payload: TransitionRequest,
    principal: ItemTransition,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    item = await accessible_item(session, request, principal, item_id)
    if payload.status == item.status:
        return JSONResponse(
            envelope(request, item_payload(item)), headers={"ETag": item_etag(item)}
        )
    if payload.status not in TRANSITIONS.get(item.status, set()):
        raise ApiError(
            422, "invalid_transition", f"Cannot move from {item.status} to {payload.status}."
        )
    before = item.status
    item.status = payload.status
    item.version = item.version + 1
    item.completed_at = datetime.now(tz=UTC) if payload.status == "DONE" else None
    history(
        session,
        item=item,
        actor_id=principal.user_id,
        field="status",
        before=before,
        after=payload.status,
    )
    enqueue(
        session,
        event_type="item.transitioned",
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        payload={
            "item_id": str(item.id),
            "project_id": str(item.project_id),
            "from": before,
            "to": payload.status,
        },
    )
    await session.commit()
    return JSONResponse(
        envelope(request, item_payload(item)), headers={"ETag": item_etag(item)}
    )


@router.post("/backlog/{item_id}/assign", summary="Assign or unassign")
async def assign_item(
    item_id: UUID,
    payload: AssignRequest,
    principal: ItemAssign,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    item = await accessible_item(session, request, principal, item_id)
    await ensure_assignable(
        session, request, principal.tenant_id, item.project_id, payload.assignee_id
    )
    previous_assignee = item.assignee_id
    before = str(previous_assignee) if previous_assignee else None
    item.assignee_id = payload.assignee_id
    item.version = item.version + 1
    history(
        session,
        item=item,
        actor_id=principal.user_id,
        field="assignee",
        before=before,
        after=str(payload.assignee_id) if payload.assignee_id else None,
    )
    if payload.assignee_id != previous_assignee:
        await enqueue_assignment(
            session,
            item=item,
            actor_id=principal.user_id,
            assignee_id=payload.assignee_id,
        )
    await session.commit()
    return JSONResponse(
        envelope(request, item_payload(item)), headers={"ETag": item_etag(item)}
    )


@router.post("/backlog/{item_id}/rank", summary="Move an item in the backlog")
async def rank_item(
    item_id: UUID,
    payload: RankRequest,
    principal: ItemEdit,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    item = await accessible_item(session, request, principal, item_id)
    before_item = (
        await accessible_item(session, request, principal, payload.before_item_id)
        if payload.before_item_id
        else None
    )
    after_item = (
        await accessible_item(session, request, principal, payload.after_item_id)
        if payload.after_item_id
        else None
    )

    low = before_item.rank if before_item else 0
    high = after_item.rank if after_item else low + 2048
    if high - low < 2:
        rows = list(
            (
                await session.execute(
                    select(BacklogItem)
                    .where(
                        BacklogItem.project_id == item.project_id,
                        BacklogItem.deleted_at.is_(None),
                    )
                    .order_by(BacklogItem.rank)
                )
            ).scalars()
        )
        for index, row in enumerate(rows):
            if row.id != item.id:
                row.rank = (index + 1) * 1024
        low, high = 0, 1024 * (len(rows) + 1)
    item.rank = (low + high) // 2
    item.version = item.version + 1
    await session.commit()
    return JSONResponse(
        envelope(request, item_payload(item)), headers={"ETag": item_etag(item)}
    )


@router.get("/backlog/{item_id}/comments", summary="List comments")
async def list_comments(
    item_id: UUID, principal: ItemView, request: Request, session: SessionDep
) -> JSONResponse:
    await accessible_item(session, request, principal, item_id)
    rows = (
        await session.execute(
            select(ItemComment)
            .where(ItemComment.item_id == item_id, ItemComment.deleted_at.is_(None))
            .order_by(ItemComment.created_at)
        )
    ).scalars()
    return JSONResponse(
        envelope(request, [comment_payload(row) for row in rows])
    )


@router.post("/backlog/{item_id}/comments", status_code=201, summary="Add a comment")
async def add_comment(
    item_id: UUID,
    payload: CommentCreate,
    principal: ItemCommentPerm,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    item = await accessible_item(session, request, principal, item_id)
    comment = ItemComment(
        id=new_id(),
        tenant_id=principal.tenant_id,
        item_id=item_id,
        author_id=principal.user_id,
        body=payload.body.strip(),
    )
    session.add(comment)
    await session.commit()
    background.add_task(
        index_comment,
        request.app.state.settings,
        tenant_id=principal.tenant_id,
        comment=comment,
        item_key=item.key,
        project_id=item.project_id,
    )
    return JSONResponse(envelope(request, comment_payload(comment)), status_code=201)


@router.patch("/comments/{comment_id}", summary="Edit a comment")
async def edit_comment(
    comment_id: UUID,
    payload: CommentUpdate,
    principal: ItemCommentPerm,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    comment = await session.get(ItemComment, comment_id)
    if (
        comment is None
        or comment.tenant_id != principal.tenant_id
        or comment.deleted_at is not None
    ):
        raise ApiError(404, "not_found", "Comment not found.")
    item = await accessible_item(session, request, principal, comment.item_id)
    if comment.author_id != principal.user_id and not principal.can("task:item:moderate"):
        raise ApiError(403, "permission_denied", "You cannot edit that comment.")
    comment.body = payload.body.strip()
    comment.edited_at = datetime.now(tz=UTC)
    await session.commit()
    background.add_task(
        index_comment,
        request.app.state.settings,
        tenant_id=principal.tenant_id,
        comment=comment,
        item_key=item.key,
        project_id=item.project_id,
    )
    return JSONResponse(envelope(request, comment_payload(comment)))


@router.delete("/comments/{comment_id}", status_code=204, summary="Delete a comment")
async def delete_comment(
    comment_id: UUID,
    principal: ItemCommentPerm,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> Response:
    comment = await session.get(ItemComment, comment_id)
    if (
        comment is None
        or comment.tenant_id != principal.tenant_id
        or comment.deleted_at is not None
    ):
        raise ApiError(404, "not_found", "Comment not found.")
    await accessible_item(session, request, principal, comment.item_id)
    if comment.author_id != principal.user_id and not principal.can("task:item:moderate"):
        raise ApiError(403, "permission_denied", "You cannot delete that comment.")
    comment.deleted_at = datetime.now(tz=UTC)
    await session.commit()
    background.add_task(
        remove_comment,
        request.app.state.settings,
        tenant_id=principal.tenant_id,
        comment_id=comment.id,
    )
    return Response(status_code=204)


@router.get("/sprints", summary="List sprints")
async def list_sprints(
    principal: SprintView,
    request: Request,
    session: SessionDep,
    project_id: UUID = Query(...),
) -> JSONResponse:
    await accessible_project(session, request, principal, project_id)
    rows = (
        await session.execute(
            select(Sprint).where(Sprint.project_id == project_id).order_by(Sprint.created_at)
        )
    ).scalars()
    return JSONResponse(envelope(request, [sprint_payload(sprint) for sprint in rows]))


async def project_identity_of(session: AsyncSession, project_id: UUID) -> tuple[str, str]:
    """Project key and name for document text; falls back to the id when the row is gone."""
    row = (
        await session.execute(
            select(Project.key, Project.name).where(Project.id == project_id)
        )
    ).first()
    if row is None:
        return str(project_id), ""
    return str(row[0]), str(row[1])


@router.post("/sprints", status_code=201, summary="Create a sprint")
async def create_sprint(
    payload: SprintCreate,
    principal: SprintManage,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    project = await accessible_project(session, request, principal, payload.project_id)
    sprint = Sprint(
        id=new_id(),
        tenant_id=principal.tenant_id,
        project_id=payload.project_id,
        name=payload.name,
        goal=payload.goal,
        start_date=payload.start_date,
        end_date=payload.end_date,
    )
    session.add(sprint)
    await session.commit()
    background.add_task(
        index_sprint,
        request.app.state.settings,
        tenant_id=principal.tenant_id,
        sprint=sprint,
        project_key=project.key,
        project_name=project.name,
    )
    return JSONResponse(envelope(request, sprint_payload(sprint)), status_code=201)


@router.patch("/sprints/{sprint_id}", summary="Update a sprint")
async def update_sprint(
    sprint_id: UUID,
    payload: SprintUpdate,
    principal: SprintManage,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    sprint = await accessible_sprint(session, request, principal, sprint_id)
    fields = payload.model_dump(exclude_unset=True)
    if fields.get("name") is None:
        fields.pop("name", None)
    elif "name" in fields:
        fields["name"] = str(fields["name"]).strip()
    start = fields.get("start_date", sprint.start_date)
    end = fields.get("end_date", sprint.end_date)
    if start is not None and end is not None and start > end:
        raise ApiError(422, "validation_failed", "The start date must precede the end date.")
    for key, value in fields.items():
        setattr(sprint, key, value)
    await session.commit()
    project_key, project_name = await project_identity_of(session, sprint.project_id)
    background.add_task(
        index_sprint,
        request.app.state.settings,
        tenant_id=principal.tenant_id,
        sprint=sprint,
        project_key=project_key,
        project_name=project_name,
    )
    return JSONResponse(envelope(request, sprint_payload(sprint)))


@router.get("/sprints/{sprint_id}/items", summary="Items committed to a sprint")
async def sprint_items(
    sprint_id: UUID, principal: SprintView, request: Request, session: SessionDep
) -> JSONResponse:
    await accessible_sprint(session, request, principal, sprint_id)
    rows = (
        await session.execute(
            select(BacklogItem)
            .where(
                BacklogItem.sprint_id == sprint_id,
                BacklogItem.tenant_id == principal.tenant_id,
                BacklogItem.deleted_at.is_(None),
            )
            .order_by(BacklogItem.rank)
        )
    ).scalars()
    return JSONResponse(envelope(request, [item_payload(item) for item in rows]))


@router.post("/sprints/{sprint_id}/start", summary="Start a sprint")
async def start_sprint(
    sprint_id: UUID,
    principal: SprintManage,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    sprint = await accessible_sprint(session, request, principal, sprint_id)
    active = (
        await session.execute(
            select(Sprint.id).where(
                Sprint.project_id == sprint.project_id, Sprint.state == "ACTIVE"
            )
        )
    ).first()
    if active is not None:
        raise ApiError(409, "active_sprint_exists", "A sprint is already active.")
    total = (
        await session.execute(
            select(func.coalesce(func.sum(BacklogItem.estimate_points), 0)).where(
                BacklogItem.sprint_id == sprint.id, BacklogItem.deleted_at.is_(None)
            )
        )
    ).scalar_one()
    sprint.state = "ACTIVE"
    sprint.started_at = datetime.now(tz=UTC)
    sprint.committed_points = total
    enqueue(
        session,
        event_type="sprint.started",
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        payload={"sprint_id": str(sprint.id), "project_id": str(sprint.project_id)},
    )
    await session.commit()
    project_key, project_name = await project_identity_of(session, sprint.project_id)
    background.add_task(
        index_sprint,
        request.app.state.settings,
        tenant_id=principal.tenant_id,
        sprint=sprint,
        project_key=project_key,
        project_name=project_name,
    )
    return JSONResponse(envelope(request, sprint_payload(sprint)))


@router.post("/sprints/{sprint_id}/complete", summary="Complete a sprint")
async def complete_sprint(
    sprint_id: UUID,
    principal: SprintManage,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    sprint = await accessible_sprint(session, request, principal, sprint_id)
    sprint.state = "COMPLETED"
    sprint.completed_at = datetime.now(tz=UTC)
    carried = (
        await session.execute(
            update(BacklogItem)
            .where(BacklogItem.sprint_id == sprint.id, BacklogItem.status != "DONE")
            .values(sprint_id=None)
        )
    ).rowcount  # type: ignore[attr-defined]
    enqueue(
        session,
        event_type="sprint.completed",
        tenant_id=principal.tenant_id,
        actor_id=principal.user_id,
        payload={"sprint_id": str(sprint.id), "carried_over": carried},
    )
    await session.commit()
    project_key, project_name = await project_identity_of(session, sprint.project_id)
    background.add_task(
        index_sprint,
        request.app.state.settings,
        tenant_id=principal.tenant_id,
        sprint=sprint,
        project_key=project_key,
        project_name=project_name,
    )
    return JSONResponse(
        envelope(request, {**sprint_payload(sprint), "carried_over": carried})
    )


@router.post("/sprints/{sprint_id}/items", summary="Add items to a sprint")
async def add_sprint_items(
    sprint_id: UUID,
    payload: SprintItemsRequest,
    principal: SprintManage,
    request: Request,
    session: SessionDep,
    background: BackgroundTasks,
) -> JSONResponse:
    sprint = await accessible_sprint(session, request, principal, sprint_id)
    updated = (
        await session.execute(
            update(BacklogItem)
            .where(
                BacklogItem.id.in_(payload.item_ids),
                BacklogItem.project_id == sprint.project_id,
                BacklogItem.deleted_at.is_(None),
            )
            .values(sprint_id=sprint.id)
        )
    ).rowcount  # type: ignore[attr-defined]
    await session.commit()
    project_key, project_name = await project_identity_of(session, sprint.project_id)
    background.add_task(
        index_sprint,
        request.app.state.settings,
        tenant_id=principal.tenant_id,
        sprint=sprint,
        project_key=project_key,
        project_name=project_name,
    )
    return JSONResponse(envelope(request, {"updated": updated}))


@router.delete("/sprints/{sprint_id}/items/{item_id}", status_code=204, summary="Remove an item")
async def remove_sprint_item(
    sprint_id: UUID,
    item_id: UUID,
    principal: SprintManage,
    request: Request,
    session: SessionDep,
) -> Response:
    item = await accessible_item(session, request, principal, item_id)
    if item.sprint_id == sprint_id:
        item.sprint_id = None
        await session.commit()
    return Response(status_code=204)


@router.post(
    "/backlog/{item_id}/attachments/presign",
    summary="Prepare an attachment upload",
)
async def presign_attachment(
    item_id: UUID,
    payload: AttachmentPresign,
    principal: ItemEdit,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    item = await accessible_item(session, request, principal, item_id)
    if payload.content_type not in ALLOWED_TYPES:
        raise ApiError(422, "validation_failed", "That file type is not allowed.")
    key = attachment_key(str(principal.tenant_id), str(item.id), payload.file_name)
    return JSONResponse(
        envelope(
            request,
            {
                "upload_url": presign_put(request, key, payload.content_type),
                "object_key": key,
                "expires_in": 300,
            },
        )
    )


@router.post(
    "/backlog/{item_id}/attachments",
    status_code=201,
    summary="Confirm an attachment upload",
)
async def confirm_attachment(
    item_id: UUID,
    payload: AttachmentConfirm,
    principal: ItemEdit,
    request: Request,
    session: SessionDep,
) -> JSONResponse:
    item = await accessible_item(session, request, principal, item_id)
    prefix = f"tenant/{principal.tenant_id}/items/{item.id}/"
    if not payload.object_key.startswith(prefix):
        raise ApiError(422, "validation_failed", "Invalid object key.")
    body = get_object(request, payload.object_key)
    try:
        validate_upload(
            body,
            payload.content_type,
            allowed=ALLOWED_TYPES,
            max_bytes=25 * 1024 * 1024,
        )
        await virus_scan(request.app.state.settings, body)
    except ApiError:
        delete_object(request, payload.object_key)
        raise
    attachment = ItemAttachment(
        tenant_id=principal.tenant_id,
        item_id=item.id,
        file_name=payload.file_name,
        content_type=payload.content_type,
        size_bytes=payload.size_bytes,
        storage_key=payload.object_key,
        uploaded_by=principal.user_id,
    )
    session.add(attachment)
    await session.commit()
    return JSONResponse(
        envelope(
            request,
            {
                "id": str(attachment.id),
                "file_name": attachment.file_name,
                "content_type": attachment.content_type,
                "size_bytes": attachment.size_bytes,
            },
        ),
        status_code=201,
    )


@router.get("/backlog/{item_id}/attachments", summary="List attachments")
async def list_attachments(
    item_id: UUID, principal: ItemView, request: Request, session: SessionDep
) -> JSONResponse:
    await accessible_item(session, request, principal, item_id)
    rows = (
        await session.execute(
            select(ItemAttachment)
            .where(
                ItemAttachment.item_id == item_id,
                ItemAttachment.tenant_id == principal.tenant_id,
            )
            .order_by(ItemAttachment.created_at)
        )
    ).scalars()
    return JSONResponse(
        envelope(
            request,
            [
                {
                    "id": str(row.id),
                    "file_name": row.file_name,
                    "content_type": row.content_type,
                    "size_bytes": row.size_bytes,
                }
                for row in rows
            ],
        )
    )


@router.get("/attachments/{attachment_id}/url", summary="Attachment download link")
async def attachment_url(
    attachment_id: UUID, principal: ItemView, request: Request, session: SessionDep
) -> JSONResponse:
    attachment = await session.get(ItemAttachment, attachment_id)
    if attachment is None or attachment.tenant_id != principal.tenant_id:
        raise ApiError(404, "not_found", "Attachment not found.")
    await accessible_item(session, request, principal, attachment.item_id)
    return JSONResponse(
        envelope(request, {"download_url": presign_get(request, attachment.storage_key)})
    )


async def _service_guard(
    request: Request, x_service_token: Annotated[str | None, Header()] = None
) -> None:
    expected = request.app.state.settings.bootstrap_token
    if not expected or not x_service_token or not secrets.compare_digest(
        x_service_token, expected
    ):
        raise ApiError(403, "permission_denied", "Invalid service token.")


ServiceDep = Annotated[None, Depends(_service_guard)]


@internal_router.get("/items/{item_id}", summary="Internal item lookup")
async def internal_item(
    item_id: UUID,
    tenant_id: UUID,
    _: ServiceDep,
    request: Request,
    session: AdminSessionDep,
) -> JSONResponse:
    bind_tenant(session, tenant_id)
    item = await session.get(BacklogItem, item_id)
    if item is None or item.tenant_id != tenant_id or item.deleted_at is not None:
        raise ApiError(404, "not_found", "Item not found.")
    return JSONResponse(
        envelope(
            request,
            {
                "id": str(item.id),
                "key": item.key,
                "project_id": str(item.project_id),
                "sprint_id": str(item.sprint_id) if item.sprint_id else None,
                "title": item.title,
                "status": item.status,
                "assignee_id": str(item.assignee_id) if item.assignee_id else None,
            },
        )
    )


@internal_router.get("/projects/{project_id}", summary="Internal project lookup")
async def internal_project(
    project_id: UUID,
    tenant_id: UUID,
    _: ServiceDep,
    request: Request,
    session: AdminSessionDep,
) -> JSONResponse:
    bind_tenant(session, tenant_id)
    project = await session.get(Project, project_id)
    if project is None or project.tenant_id != tenant_id:
        raise ApiError(404, "not_found", "Project not found.")
    return JSONResponse(
        envelope(
            request,
            {
                "id": str(project.id),
                "key": project.key,
                "name": project.name,
                "status": project.status,
            },
        )
    )


@internal_router.get("/sprints/{sprint_id}", summary="Internal sprint lookup")
async def internal_sprint(
    sprint_id: UUID,
    tenant_id: UUID,
    _: ServiceDep,
    request: Request,
    session: AdminSessionDep,
) -> JSONResponse:
    bind_tenant(session, tenant_id)
    sprint = await session.get(Sprint, sprint_id)
    if sprint is None or sprint.tenant_id != tenant_id:
        raise ApiError(404, "not_found", "Sprint not found.")
    return JSONResponse(
        envelope(
            request,
            {
                "id": str(sprint.id),
                "project_id": str(sprint.project_id),
                "name": sprint.name,
                "state": sprint.state,
            },
        )
    )


@internal_router.get("/projects", summary="Internal paginated project facts")
async def internal_projects(
    tenant_id: UUID,
    _: ServiceDep,
    request: Request,
    session: AdminSessionDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
) -> JSONResponse:
    bind_tenant(session, tenant_id)
    rows = (
        await session.execute(
            select(Project)
            .where(Project.tenant_id == tenant_id)
            .order_by(Project.created_at, Project.id)
            .offset(offset)
            .limit(limit)
        )
    ).scalars()
    return JSONResponse(
        envelope(
            request,
            [
                {
                    "project_id": str(row.id),
                    "key": row.key,
                    "name": row.name,
                    "description": row.description,
                    "status": row.status,
                    "start_date": row.start_date.isoformat() if row.start_date else None,
                    "end_date": row.end_date.isoformat() if row.end_date else None,
                }
                for row in rows
            ],
        )
    )


@internal_router.get("/sprints", summary="Internal paginated sprint facts")
async def internal_sprints(
    tenant_id: UUID,
    _: ServiceDep,
    request: Request,
    session: AdminSessionDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
) -> JSONResponse:
    bind_tenant(session, tenant_id)
    rows = (
        await session.execute(
            select(Sprint, Project.key)
            .join(Project, Project.id == Sprint.project_id)
            .where(Sprint.tenant_id == tenant_id, Project.tenant_id == tenant_id)
            .order_by(Sprint.created_at, Sprint.id)
            .offset(offset)
            .limit(limit)
        )
    ).all()
    return JSONResponse(
        envelope(
            request,
            [
                {
                    "sprint_id": str(row[0].id),
                    "project_id": str(row[0].project_id),
                    "project_key": row[1],
                    "name": row[0].name,
                    "goal": row[0].goal,
                    "state": row[0].state,
                    "start_date": row[0].start_date.isoformat() if row[0].start_date else None,
                    "end_date": row[0].end_date.isoformat() if row[0].end_date else None,
                    "committed_points": (
                        float(row[0].committed_points)
                        if row[0].committed_points is not None
                        else None
                    ),
                }
                for row in rows
            ],
        )
    )


@internal_router.get("/items", summary="Internal paginated item facts")
async def internal_items(
    tenant_id: UUID,
    _: ServiceDep,
    request: Request,
    session: AdminSessionDep,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
) -> JSONResponse:
    bind_tenant(session, tenant_id)
    rows = (
        await session.execute(
            select(BacklogItem)
            .where(
                BacklogItem.tenant_id == tenant_id,
                BacklogItem.deleted_at.is_(None),
            )
            .order_by(BacklogItem.created_at, BacklogItem.id)
            .offset(offset)
            .limit(limit)
        )
    ).scalars()
    return JSONResponse(
        envelope(
            request,
            [
                {
                    "item_id": str(row.id),
                    "project_id": str(row.project_id),
                    "key": row.key,
                    "title": row.title,
                    "description": row.description,
                    "type": row.type,
                    "priority": row.priority,
                    "status": row.status,
                    "sprint_id": str(row.sprint_id) if row.sprint_id else None,
                    "assignee_id": str(row.assignee_id) if row.assignee_id else None,
                    "estimate_points": (
                        float(row.estimate_points)
                        if row.estimate_points is not None
                        else None
                    ),
                    "created_at": row.created_at.isoformat(),
                    "completed_at": (
                        row.completed_at.isoformat() if row.completed_at else None
                    ),
                }
                for row in rows
            ],
        )
    )


@internal_router.post("/ai/reindex", summary="Rebuild project and sprint AI documents")
async def reindex_ai(
    tenant_id: UUID,
    _: ServiceDep,
    request: Request,
    session: AdminSessionDep,
) -> JSONResponse:
    """Re-push every project and sprint after an AI document format change.

    The assistant indexes declarations on write; a deployment that changes what a sprint document
    contains needs this one-shot backfill. Content hashes make unchanged projects a no-op.
    """
    bind_tenant(session, tenant_id)
    projects = list(
        (
            await session.execute(
                select(Project)
                .where(Project.tenant_id == tenant_id)
                .order_by(Project.created_at, Project.id)
            )
        ).scalars()
    )
    by_id = {project.id: project for project in projects}
    for project in projects:
        await index_project(
            request.app.state.settings, tenant_id=tenant_id, project=project
        )
    sprints = list(
        (
            await session.execute(
                select(Sprint)
                .where(Sprint.tenant_id == tenant_id)
                .order_by(Sprint.created_at, Sprint.id)
            )
        ).scalars()
    )
    for sprint in sprints:
        owner_project = by_id.get(sprint.project_id)
        await index_sprint(
            request.app.state.settings,
            tenant_id=tenant_id,
            sprint=sprint,
            project_key=(
                owner_project.key if owner_project is not None else str(sprint.project_id)
            ),
            project_name=owner_project.name if owner_project is not None else "",
        )
    return JSONResponse(
        envelope(request, {"projects": len(projects), "sprints": len(sprints)})
    )
