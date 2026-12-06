"""Customer report branding per project (real Postgres).

- A report prints its own project's customer name and logo: an HPCL report
  built while BPCL is current shows HPCL, a BPCL report shows BPCL.
- Settings -> Reports (/admin/report-branding) edits the current project,
  even while the portal views a past one; /admin/projects/{slug}/branding
  edits that project.
- Logo files are per project: replacing or removing one project's logo
  deletes only its own old files. A file from before branding was per
  project goes only when no project names it any more.
- Starting the next project copies the previous project's branding, the
  logo as a file of its own; a given customer name replaces the copied one.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import CustomerReport, Device, Project, Violation, ViolationStatus, ViolationType
from app.models.project import PROJECT_STATE_ACTIVE, PROJECT_STATE_ENDED
from app.services.report import branding as svc
from app.services.report import pdf
from tests.projects.test_project_jobs_db import GUARD_S, START, load, queue, run, site  # noqa: F401

pytestmark = pytest.mark.skipif(
    not os.environ.get("PROJECT_TEST_DATABASE_URL"), reason="PROJECT_TEST_DATABASE_URL not set"
)

NOW = datetime.now(timezone.utc)


def png(colour: str) -> bytes:
    from PIL import Image

    out = BytesIO()
    Image.new("RGBA", (40, 20), colour).save(out, "PNG")
    return svc.prepare_logo(out.getvalue())


@pytest.fixture
def factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "report_branding_dir", str(tmp_path / "branding"))
    monkeypatch.setattr(settings, "customer_report_dir", str(tmp_path / "reports"))
    return tmp_path


@pytest.fixture
async def world(factory, dirs):
    """HPCL ended, BPCL current; each with a violation, a name and a logo."""
    async with factory() as db:
        await db.execute(text("UPDATE projects SET state = 'ended'"))
        hpcl = Project(name="HPCL", slug="hpcl", state=PROJECT_STATE_ENDED, started_by="t",
                       started_at=NOW - timedelta(days=30), ended_at=NOW - timedelta(days=10))
        bpcl = Project(name="BPCL", slug="bpcl", state=PROJECT_STATE_ACTIVE, started_by="t",
                       started_at=NOW - timedelta(days=3))
        db.add_all([hpcl, bpcl])
        device = Device(vas_device_id=f"vas-{uuid.uuid4()}", name="CAM", is_active=True, enabled=True)
        db.add(device)
        await db.flush()
        for project, when in ((hpcl, NOW - timedelta(days=20)), (bpcl, NOW - timedelta(days=1))):
            db.add(Violation(project_id=project.id, device_id=device.id, type=ViolationType.PPE_VIOLATION,
                             status=ViolationStatus.OPEN, confidence=0.9, timestamp=when,
                             camera_name="CAM", model_id="ppe", model_version="1"))
        await db.commit()
        for project, name, colour in ((hpcl, "HPCL", "blue"), (bpcl, "BPCL", "yellow")):
            await svc.set_customer_name(db, project, name, "t")
            await svc.set_logo(db, project, png(colour), "t")
    return {"hpcl": hpcl, "bpcl": bpcl}


def logos(dirs) -> set[str]:
    return {p.name for p in (dirs / "branding").glob("*.png")}


# --- the report ---------------------------------------------------------------


async def test_each_report_cover_shows_its_own_projects_branding(factory, world, monkeypatch) -> None:
    from app.services.report import job

    covers: dict[str, dict] = {}
    real_cover, real_image = pdf._cover, pdf._draw_image

    def spy_cover(c, r):
        seen = covers.setdefault(r.project_name, {"text": [], "images": []})
        real_draw = c.drawString

        def draw(x, y, s, *a, **k):
            seen["text"].append(s)
            return real_draw(x, y, s, *a, **k)

        def image(canvas, path, *a, **k):
            seen["images"].append(str(path))
            return real_image(canvas, path, *a, **k)

        c.drawString = draw
        monkeypatch.setattr(pdf, "_draw_image", image)
        try:
            real_cover(c, r)
        finally:
            c.drawString = real_draw
            monkeypatch.setattr(pdf, "_draw_image", real_image)

    monkeypatch.setattr(pdf, "_cover", spy_cover)
    ids = {}
    async with factory() as db:
        for key in ("hpcl", "bpcl"):
            row = CustomerReport(
                project_id=world[key].id, preset="custom", mode="all",
                period_start=NOW - timedelta(days=29), period_end=NOW, period_label="x",
                options={"gallery": False}, created_at=NOW, updated_at=NOW,
            )
            db.add(row)
            await db.flush()
            ids[key] = row.id
        await db.commit()
    for rid in ids.values():
        await job.run_report_job(rid, factory)

    async with factory() as db:
        rows = {k: await db.get(CustomerReport, rid) for k, rid in ids.items()}
        projects = {k: await db.get(Project, world[k].id) for k in ids}
    for key, other in (("hpcl", "bpcl"), ("bpcl", "hpcl")):
        name, cover = projects[key].customer_name, covers[projects[key].name]
        assert rows[key].status == "ready", rows[key].error
        assert open(rows[key].file_path, "rb").read(4) == b"%PDF"
        assert name in cover["text"] and projects[other].customer_name not in cover["text"]
        assert [os.path.basename(p) for p in cover["images"]][:1] == [projects[key].logo_file_name]
        assert rows[key].filename.startswith(name)


# --- the API ------------------------------------------------------------------


@pytest.fixture
async def client(factory, world, monkeypatch):
    import app.deps.db as deps_db
    from app.core import database
    from app.core.admin_auth import AdminPrincipal, require_admin
    from app.main import create_application

    async def sessions():
        async with factory() as s:
            yield s

    monkeypatch.setattr(deps_db, "get_db_session", sessions)
    monkeypatch.setattr(database, "get_session_factory", lambda: factory)
    app = create_application()
    app.dependency_overrides[require_admin] = lambda: AdminPrincipal("admin", "admin", NOW + timedelta(hours=1))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_settings_reports_edits_the_current_project(client, factory, world) -> None:
    viewing_hpcl = {"X-Ruth-Project": "hpcl"}
    got = (await client.get("/api/v1/admin/report-branding", headers=viewing_hpcl)).json()
    assert (got["project_slug"], got["is_current"], got["customer_name"], got["has_logo"]) == (
        "bpcl", True, "BPCL", True)

    r = await client.put("/api/v1/admin/report-branding", json={"customer_name": " BPCL Ltd "},
                         headers=viewing_hpcl)
    assert r.status_code == 200 and r.json()["customer_name"] == "BPCL Ltd"
    async with factory() as db:
        names = dict((await db.execute(select(Project.slug, Project.customer_name))).all())
    assert names["bpcl"] == "BPCL Ltd" and names["hpcl"] == "HPCL"


async def test_edit_branding_of_a_past_project(client, factory, world, dirs) -> None:
    base = "/api/v1/admin/projects/hpcl/branding"
    got = (await client.get(base)).json()
    assert (got["project_name"], got["is_current"], got["customer_name"]) == ("HPCL", False, "HPCL")

    assert (await client.put(base, json={"customer_name": "HPCL Mumbai"})).json()["customer_name"] == "HPCL Mumbai"
    up = await client.put(f"{base}/logo", content=png("red"), headers={"Content-Type": "image/png"})
    assert up.status_code == 200 and up.json()["has_logo"]
    assert (await client.get(f"{base}/logo")).status_code == 200
    bad = await client.put(f"{base}/logo", content=b"not an image", headers={"Content-Type": "image/png"})
    assert bad.status_code == 422

    async with factory() as db:
        hpcl = await db.get(Project, world["hpcl"].id)
        bpcl = await db.get(Project, world["bpcl"].id)
    assert hpcl.customer_name == "HPCL Mumbai" and hpcl.branding_updated_by == "admin"
    assert bpcl.customer_name == "BPCL" and bpcl.logo_file_name in logos(dirs)

    gone = await client.delete(f"{base}/logo")
    assert gone.json()["has_logo"] is False
    assert (await client.get("/api/v1/admin/projects/nope/branding")).status_code == 404


# --- logo files ---------------------------------------------------------------


async def test_replacing_a_logo_deletes_only_that_projects_old_files(factory, world, dirs) -> None:
    async with factory() as db:
        hpcl = await db.get(Project, world["hpcl"].id)
        bpcl = await db.get(Project, world["bpcl"].id)
        bpcl_logo = bpcl.logo_file_name
        assert bpcl_logo.startswith(f"logo-{bpcl.id}-")

        await svc.set_logo(db, hpcl, png("green"), "t")
        assert logos(dirs) == {hpcl.logo_file_name, bpcl_logo}

        await svc.clear_logo(db, hpcl, "t")
        assert logos(dirs) == {bpcl_logo}


async def test_a_pre_per_project_logo_goes_only_when_unused(factory, world, dirs) -> None:
    legacy = "logo-20261104T125818-6db32f3e.png"
    (dirs / "branding" / legacy).write_bytes(png("blue"))
    async with factory() as db:
        hpcl = await db.get(Project, world["hpcl"].id)
        bpcl = await db.get(Project, world["bpcl"].id)
        for p in (hpcl, bpcl):
            p.logo_file_name = legacy
        await db.commit()
        for stale in (dirs / "branding").glob("logo-*-*-*.png"):
            stale.unlink()

        await svc.set_logo(db, hpcl, png("green"), "t")
        assert legacy in logos(dirs), "BPCL still names it"
        await svc.set_logo(db, bpcl, png("yellow"), "t")
        assert legacy not in logos(dirs)
        assert logos(dirs) == {hpcl.logo_file_name, bpcl.logo_file_name}


async def test_a_logo_outside_the_branding_dir_is_ignored(factory, world, dirs) -> None:
    async with factory() as db:
        hpcl = await db.get(Project, world["hpcl"].id)
        hpcl.logo_file_name = "../reports/x.png"
        await db.commit()
        assert svc.branding_of(hpcl).logo_file() is None
        await svc.clear_logo(db, hpcl, "t")  # must not unlink outside the dir


# --- Start --------------------------------------------------------------------


async def _brand_hpcl(factory, dirs) -> Project:
    async with factory() as db:
        hpcl = (await db.execute(select(Project).where(Project.slug == "hpcl"))).scalar_one()
        await svc.set_customer_name(db, hpcl, "HPCL", "t")
        await svc.set_logo(db, hpcl, png("blue"), "t")
        return hpcl


async def test_start_copies_the_previous_projects_branding(factory, site, dirs) -> None:  # noqa: F811
    hpcl = await _brand_hpcl(factory, dirs)
    job = await queue(factory, "start", START)
    await asyncio.wait_for(run(job.id, factory, site), GUARD_S)
    done = await load(factory, job.id)
    assert done.state == "succeeded", done.error_message
    async with factory() as db:
        new = await db.get(Project, done.project_id)
    assert new.customer_name == "HPCL"
    assert new.logo_file_name.startswith(f"logo-{new.id}-") and new.logo_file_name != hpcl.logo_file_name
    assert {hpcl.logo_file_name, new.logo_file_name} <= logos(dirs)
    assert (dirs / "branding" / new.logo_file_name).read_bytes() == (
        dirs / "branding" / hpcl.logo_file_name).read_bytes()


async def test_start_with_a_new_customer_name(factory, site, dirs) -> None:  # noqa: F811
    await _brand_hpcl(factory, dirs)
    job = await queue(factory, "start", {**START, "customer_name": "BPCL"})
    await asyncio.wait_for(run(job.id, factory, site), GUARD_S)
    done = await load(factory, job.id)
    assert done.state == "succeeded", done.error_message
    async with factory() as db:
        new = await db.get(Project, done.project_id)
    assert new.customer_name == "BPCL" and new.logo_file_name  # logo still copied
