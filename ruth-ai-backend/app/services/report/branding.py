"""Who a report is for: customer name and logo, per project.

Each project keeps its own (columns on ``projects``), so a report for a
past project prints that project's customer, not the current one's. The
current project's branding is edited under Settings -> Reports, a past
project's under Settings -> Project. Starting the next project copies the
previous project's branding (the logo as a new file).

The logo is a file in ``report_branding_dir``; the project holds only its
name, so a restored database never points outside that directory. Files
are named per project (``logo-<project id>-<time>-<hex>.png``) and
replacing or removing one project's logo deletes only that project's old
files. Before 7 Dec 2026 branding was global and an upload deleted every
other logo; files from then keep their old names and are deleted only
when no project names them any more.
"""

import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.logging import get_logger

if TYPE_CHECKING:
    from app.models import Project

logger = get_logger(__name__)

MAX_LOGO_BYTES = 1024 * 1024
#: Uploaded logos are scaled down to fit this box; the cover draws at most
#: 170 × 64 pt, so this is ample for print.
LOGO_MAX_PX = (600, 300)
ACCEPTED_FORMATS = {"PNG", "JPEG"}


class LogoError(ValueError):
    """An upload that is not a usable logo; the message is for the admin."""


class ReportBranding(BaseModel):
    customer_name: str | None = Field(default=None, max_length=120)
    #: File name inside report_branding_dir.
    logo_file_name: str | None = None

    def logo_file(self) -> Path | None:
        """The logo, when it is a readable file inside the branding dir."""
        if not self.logo_file_name:
            return None
        root = Path(get_settings().report_branding_dir).resolve()
        path = (root / self.logo_file_name).resolve()
        if path.is_relative_to(root) and path.is_file():
            return path
        logger.warning("Report logo not found, cover shows the name only", path=str(path))
        return None


def branding_of(project: "Project | None") -> ReportBranding:
    """The project's branding; none without a project."""
    if project is None:
        return ReportBranding()
    return ReportBranding(customer_name=project.customer_name, logo_file_name=project.logo_file_name)


async def get_branding(db: AsyncSession, project: "Project | None" = None) -> ReportBranding:
    """`project`'s branding, or the site project's (current, or the latest)."""
    if project is None:
        from app.core.project_scope import site_project

        project = await site_project(db)
    return branding_of(project)


def _stamp(project: "Project", by: str | None) -> None:
    project.branding_updated_by = by
    project.branding_updated_at = datetime.now(timezone.utc)


async def set_customer_name(db: AsyncSession, project: "Project", name: str | None, by: str | None) -> None:
    project.customer_name = (name or "").strip() or None
    _stamp(project, by)
    await db.commit()


async def set_logo(db: AsyncSession, project: "Project", png: bytes, by: str | None) -> str:
    """Store a prepared logo as `project`'s; its old file goes. Returns the file name."""
    old = project.logo_file_name
    name = await run_in_threadpool(write_logo_file, png, project.id)
    project.logo_file_name = name
    _stamp(project, by)
    await db.commit()
    await _remove_old(db, project, old)
    return name


async def clear_logo(db: AsyncSession, project: "Project", by: str | None) -> None:
    old = project.logo_file_name
    project.logo_file_name = None
    _stamp(project, by)
    await db.commit()
    await _remove_old(db, project, old)


async def copy_branding(source: "Project | None", target: "Project", by: str | None) -> None:
    """Give `target` the branding of `source` (Start). The logo is copied to
    a file of its own, so changing either project later leaves the other.
    Does not commit: the caller's transaction creates `target`."""
    if source is None:
        return
    target.customer_name = source.customer_name
    path = branding_of(source).logo_file()
    if path is not None:
        target.logo_file_name = await run_in_threadpool(write_logo_file, path.read_bytes(), target.id)
    if target.customer_name or target.logo_file_name:
        _stamp(target, by)


def _root() -> Path:
    return Path(get_settings().report_branding_dir)


def write_logo_file(png: bytes, project_id: uuid.UUID) -> str:
    """Write a prepared logo for a project; returns its file name."""
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    name = f"logo-{project_id}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}.png"
    tmp = root / f".{name}.tmp"
    tmp.write_bytes(png)
    tmp.replace(root / name)
    return name


async def _remove_old(db: AsyncSession, project: "Project", old: str | None) -> None:
    """Delete `project`'s logo files except the one it names now.

    Its per-project files, and `old` (a pre-7-Dec name) when no project
    names it any more. Other projects' files are never touched.
    """
    from app.core.project_scope import ALL_PROJECTS
    from app.models import Project

    keep = project.logo_file_name
    candidates = {p.name for p in _root().glob(f"logo-{project.id}-*.png")} if _root().is_dir() else set()
    if old and old != keep:
        in_use = (
            await db.execute(
                select(Project.id).where(Project.logo_file_name == old),
                execution_options={ALL_PROJECTS: True},
            )
        ).first()
        if in_use is None:
            candidates.add(old)
    candidates.discard(keep)
    await run_in_threadpool(_unlink_all, candidates)


def _unlink_all(names: set[str]) -> None:
    root = _root().resolve()
    for name in names:
        path = (root / name).resolve()
        if path.is_relative_to(root):
            path.unlink(missing_ok=True)


def open_upload(data: bytes, what: str = "logo"):
    """Check an upload is a PNG or JPEG of at most 1 MB; returns it opened.

    The caller owns the returned image (use it as a context manager).
    """
    from PIL import Image, UnidentifiedImageError

    if len(data) > MAX_LOGO_BYTES:
        raise LogoError(f"The {what} must be 1 MB or smaller.")
    try:
        with Image.open(BytesIO(data)) as probe:
            fmt = probe.format
            probe.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise LogoError("The file is not a readable image.") from exc
    if fmt not in ACCEPTED_FORMATS:
        raise LogoError(f"The {what} must be a PNG or JPEG image.")
    return Image.open(BytesIO(data))


def encode_png(image, max_px: tuple[int, int]) -> bytes:
    """Re-encode as a PNG that fits ``max_px``; transparency survives."""
    from PIL import Image

    image = image.convert("RGBA" if image.mode in ("RGBA", "LA", "P") else "RGB")
    image.thumbnail(max_px, Image.LANCZOS)
    out = BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


def prepare_logo(data: bytes) -> bytes:
    """Validate an upload and re-encode it as a bounded PNG.

    Re-encoding means what is stored is always a plain image Pillow wrote,
    whatever the upload carried; transparency survives.
    """
    with open_upload(data) as image:
        return encode_png(image, LOGO_MAX_PX)
