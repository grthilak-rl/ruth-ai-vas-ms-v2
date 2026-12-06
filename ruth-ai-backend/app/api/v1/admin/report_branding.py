"""Report branding API (admin protected_router), per project.

Settings -> Reports edits the site's current project:

- GET    /admin/report-branding        customer name, whether a logo is set
- PUT    /admin/report-branding        set the customer name
- PUT    /admin/report-branding/logo   upload the logo (raw PNG/JPEG body, ≤ 1 MB)
- GET    /admin/report-branding/logo   the stored logo, for the preview
- DELETE /admin/report-branding/logo   remove it

Settings -> Project edits any project ("Edit branding" on a past one): the
same five under /admin/projects/{slug}/branding.

"Current" is the site's project (the current one, or the latest between
End and the next Start), whichever project the portal is viewing.

The logo is sent as the request body rather than a multipart form: one
file, no form fields, and no extra dependency. It is validated and
re-encoded before anything is written.
"""

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from app.core.admin_auth import AdminUser
from app.core.logging import get_logger
from app.core.project_scope import find_project, site_project
from app.deps import DBSession
from app.models import CURRENT_PROJECT_STATES, Project
from app.schemas.customer_report import ReportBrandingIn, ReportBrandingOut
from app.services.report.branding import (
    MAX_LOGO_BYTES,
    LogoError,
    branding_of,
    clear_logo,
    prepare_logo,
    set_customer_name,
    set_logo,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/report-branding", tags=["Admin"])
project_router = APIRouter(prefix="/projects/{slug}/branding", tags=["Admin", "Projects"])


async def _current(db) -> Project:
    project = await site_project(db)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"error": "no_project", "message": "Start a project first; branding belongs to a project."},
        )
    return project


async def _by_slug(db, slug: str) -> Project:
    project = await find_project(db, slug)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "unknown_project", "message": f"No project {slug!r}."},
        )
    return project


async def _out(db, project: Project) -> ReportBrandingOut:
    site = await site_project(db)
    return ReportBrandingOut(
        project_name=project.name,
        project_slug=project.slug,
        is_current=site is not None and site.id == project.id and site.state in CURRENT_PROJECT_STATES,
        customer_name=project.customer_name,
        has_logo=branding_of(project).logo_file() is not None,
        updated_by=project.branding_updated_by,
        updated_at=project.branding_updated_at,
    )


async def _set_name(db, project: Project, body: ReportBrandingIn, by: str) -> ReportBrandingOut:
    await set_customer_name(db, project, body.customer_name, by)
    logger.info("Report branding updated", project=project.slug, customer_name=project.customer_name, by=by)
    return await _out(db, project)


async def _upload(request: Request, db, project: Project, by: str) -> ReportBrandingOut:
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_LOGO_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail={"error": "logo_too_large", "message": "The logo must be 1 MB or smaller."},
            )
    try:
        png = await run_in_threadpool(prepare_logo, bytes(data))
    except LogoError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error": "invalid_logo", "message": str(e)},
        ) from e
    await set_logo(db, project, png, by)
    logger.info("Report logo uploaded", project=project.slug, bytes=len(png), by=by)
    return await _out(db, project)


def _logo_file(project: Project) -> FileResponse:
    path = branding_of(project).logo_file()
    if path is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "no_logo", "message": "no logo is set"},
        )
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-store"})


async def _remove(db, project: Project, by: str) -> ReportBrandingOut:
    await clear_logo(db, project, by)
    logger.info("Report logo removed", project=project.slug, by=by)
    return await _out(db, project)


# --- the current project (Settings -> Reports) -------------------------------


@router.get("", response_model=ReportBrandingOut, summary="Report branding of the current project")
async def read_branding(db: DBSession, _admin: AdminUser) -> ReportBrandingOut:
    return await _out(db, await _current(db))


@router.put("", response_model=ReportBrandingOut, summary="Set the current project's customer name")
async def update_branding(body: ReportBrandingIn, db: DBSession, admin: AdminUser) -> ReportBrandingOut:
    return await _set_name(db, await _current(db), body, admin.username)


@router.put("/logo", response_model=ReportBrandingOut, summary="Upload the current project's logo")
async def upload_logo(request: Request, db: DBSession, admin: AdminUser) -> ReportBrandingOut:
    return await _upload(request, db, await _current(db), admin.username)


@router.get("/logo", summary="The current project's logo")
async def read_logo(db: DBSession, _admin: AdminUser) -> FileResponse:
    return _logo_file(await _current(db))


@router.delete("/logo", response_model=ReportBrandingOut, summary="Remove the current project's logo")
async def delete_logo(db: DBSession, admin: AdminUser) -> ReportBrandingOut:
    return await _remove(db, await _current(db), admin.username)


# --- any project by slug (Settings -> Project: Edit branding) ----------------


@project_router.get("", response_model=ReportBrandingOut, summary="A project's report branding")
async def read_project_branding(slug: str, db: DBSession, _admin: AdminUser) -> ReportBrandingOut:
    return await _out(db, await _by_slug(db, slug))


@project_router.put("", response_model=ReportBrandingOut, summary="Set a project's customer name")
async def update_project_branding(
    slug: str, body: ReportBrandingIn, db: DBSession, admin: AdminUser
) -> ReportBrandingOut:
    return await _set_name(db, await _by_slug(db, slug), body, admin.username)


@project_router.put("/logo", response_model=ReportBrandingOut, summary="Upload a project's logo")
async def upload_project_logo(slug: str, request: Request, db: DBSession, admin: AdminUser) -> ReportBrandingOut:
    return await _upload(request, db, await _by_slug(db, slug), admin.username)


@project_router.get("/logo", summary="A project's logo")
async def read_project_logo(slug: str, db: DBSession, _admin: AdminUser) -> FileResponse:
    return _logo_file(await _by_slug(db, slug))


@project_router.delete("/logo", response_model=ReportBrandingOut, summary="Remove a project's logo")
async def delete_project_logo(slug: str, db: DBSession, admin: AdminUser) -> ReportBrandingOut:
    return await _remove(db, await _by_slug(db, slug), admin.username)
