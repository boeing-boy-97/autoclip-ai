"""Dashboard, workspace, and job-inspection endpoints."""

from __future__ import annotations

import logging
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import (
    ApiError,
    AuthContext,
    AuthDep,
    DbDep,
    Role,
    WorkspaceContext,
    current_auth,
    template_keys,
    workspace_access,
)
from app.api.schemas import DashboardSummary, ProjectOut, TemplateOut, WorkspaceOut
from app.core.config import get_settings
from app.db.repositories import (
    DashboardRepository,
    NotFoundError,
    WorkspaceRepository,
)
from app.services.render import Template

router = APIRouter(tags=["Dashboard"])
logger = logging.getLogger(__name__)


def _ws(min_role: Role):  # noqa: ANN202
    def _resolver(
        workspace_id: uuid.UUID,
        auth_ctx: Annotated[AuthContext, Depends(current_auth)],
        db: DbDep,
    ) -> WorkspaceContext:
        try:
            return workspace_access(workspace_id, auth_ctx, db, min_role=min_role)
        except NotFoundError as exc:
            raise ApiError("workspace_not_found", str(exc), status_code=404) from exc

    return _resolver


WorkspaceViewer = Annotated[WorkspaceContext, Depends(_ws("viewer"))]


@router.get(
    "/templates",
    response_model=list[TemplateOut],
    tags=["Templates"],
    summary="List Editing Templates",
)
def list_templates(auth_ctx: AuthDep) -> list[TemplateOut]:  # noqa: ARG001 - auth required
    """The editing templates a project may be created with, read from disk.

    The picker in the UI used to hard-code the list, which silently drifted from the templates
    that actually exist — and creating a project with a key that has no file behind it is now
    rejected (422 `invalid_template`). Serving the catalogue keeps the two in step: the names the
    UI offers are exactly the names the API accepts.
    """
    settings = get_settings()
    out: list[TemplateOut] = []
    for key in sorted(template_keys(settings)):
        try:
            template = Template.load(key, settings.template_dir)
        except Exception as exc:  # noqa: BLE001 - one broken file must not hide the rest
            logger.warning(
                "template could not be loaded",
                extra={"template_key": key, "error": type(exc).__name__},
            )
            continue
        out.append(
            TemplateOut(
                key=key,
                label=template.label,
                description=template.description,
                width=template.width,
                height=template.height,
                max_words_per_cue=template.max_words_per_cue,
            )
        )
    return out


@router.get(
    "/workspaces", response_model=list[WorkspaceOut], tags=["Workspaces"], summary="List Workspaces"
)
def list_workspaces(auth_ctx: AuthDep, db: DbDep) -> list[WorkspaceOut]:
    pairs = WorkspaceRepository(db).list_for_user(user_id=auth_ctx.user.id)
    return [
        WorkspaceOut(
            id=ws.id,
            name=ws.name,
            slug=ws.slug,
            default_language=ws.default_language,
            role=role,
            created_at=ws.created_at,
        )
        for ws, role in pairs
    ]


@router.get(
    "/workspaces/{workspace_id}/dashboard",
    response_model=DashboardSummary,
    tags=["Dashboard"],
    summary="Get Dashboard Summary",
)
def dashboard_summary(ctx: WorkspaceViewer, db: DbDep) -> DashboardSummary:
    """Every value is a real query result. An empty workspace returns zeros and `is_empty`."""
    data = DashboardRepository(db).summary(workspace_id=ctx.workspace.id)
    return DashboardSummary(
        projects_total=data["projects_total"],
        projects_by_status=data["projects_by_status"],
        sources_processed=data["sources_processed"],
        failed_jobs=data["failed_jobs"],
        queue_depth=data["queue_depth"],
        storage_mb=data["storage_mb"],
        unread_notifications=data["unread_notifications"],
        recent_projects=[ProjectOut.from_model(p) for p in data["recent_projects"]],
        recent_activity=data["recent_activity"],
        is_empty=data["is_empty"],
    )
