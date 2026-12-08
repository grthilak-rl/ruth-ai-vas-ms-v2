"""scripts/backfill_violation_locations.py restamp: correct stamped violations
from a corrected VAS location history (e.g. the side typed into a manway name).

Preview changes nothing; --expect guards the count; --apply writes every
change in one transaction and only area / side / display name change.
"""

import importlib.util
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import Device, Project, Violation
from app.models.violation import ViolationStatus, ViolationType

_spec = importlib.util.spec_from_file_location(
    "backfill_violation_locations",
    Path(__file__).resolve().parents[2] / "scripts" / "backfill_violation_locations.py",
)
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)

T0 = datetime(2026, 12, 3, 14, 54, 41, tzinfo=timezone.utc)  # name entered
START = datetime(2026, 12, 3, 20, 20, 31, tzinfo=timezone.utc)  # project start
FIXED = datetime(2026, 12, 8, 13, 29, 4, tzinfo=timezone.utc)
GOOD, BAD = "001 - SRU CBD V 852", "001 - SRU CBD V 852 - OUT"


def placement(location, start, end=None, verified=True):
    return {"location": location, "in_out": "OUT", "valid_from": start.isoformat(),
            "valid_to": end.isoformat() if end else None, "source": "edit" if verified else "seed",
            "verified": verified, "display_name": f"{location}_OUT_75098"}


#: VAS after the correction.
CORRECTED = [placement("MW04 PF COLUMN", T0 - timedelta(days=50), T0), placement(GOOD, T0)]


class FakeVAS:
    def __init__(self, history):
        self.history = history

    async def get_placements(self, vas_device_id):
        return self.history


async def _seed(db):
    project = (await db.execute(select(Project))).scalars().first()
    cam = Device(vas_device_id=f"vas-{uuid.uuid4()}", name="75098", manway=GOOD, in_out="OUT",
                 is_active=True, enabled=True)
    other = Device(vas_device_id=f"vas-{uuid.uuid4()}", name="75130", manway=GOOD, in_out="IN",
                   is_active=True, enabled=True)
    db.add_all([cam, other])
    await db.flush()

    def v(device, when, area, name, in_out="OUT"):
        db.add(Violation(project_id=project.id, device_id=device.id, type=ViolationType.PPE_VIOLATION,
                         status=ViolationStatus.OPEN, confidence=0.9, timestamp=when, camera_name=device.name,
                         model_id="ppe", model_version="1", area=area, in_out=in_out,
                         camera_display_name=name, location_source="vas", location_stamped_at=when))

    for h in range(5):  # the wrong name, during the project
        v(cam, START + timedelta(days=1, hours=h), BAD, f"{BAD}_OUT_75098")
    v(cam, FIXED + timedelta(hours=1), GOOD, f"{GOOD}_OUT_75098")  # already right
    v(cam, T0 - timedelta(days=10), "MW04 PF COLUMN", "MW04 PF COLUMN_OUT_75098")  # before: untouched
    v(other, START + timedelta(days=1), GOOD, f"{GOOD}_IN_75130", in_out="IN")  # other camera
    await db.commit()
    return project, cam.id


async def _rows(db, cam_id):
    db.expire_all()
    return (await db.execute(select(Violation).where(Violation.device_id == cam_id)
                             .order_by(Violation.timestamp))).scalars().all()


def _sessions(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


async def test_preview_then_apply_restamps_only_the_wrong_rows(engine, db, capsys):
    project, cam = await _seed(db)
    args = dict(camera="75098", start=START, end=None, project=str(project.id))

    assert await bf.restamp(_sessions(engine), FakeVAS(CORRECTED), **args, expect=5, do_apply=False) == 0
    out = capsys.readouterr().out
    assert "5 would change" in out and "Preview only" in out
    assert sum(r.area == BAD for r in await _rows(db, cam)) == 5  # preview wrote nothing

    # Wrong count: aborts, nothing written.
    assert await bf.restamp(_sessions(engine), FakeVAS(CORRECTED), **args, expect=4, do_apply=True) == 3
    assert sum(r.area == BAD for r in await _rows(db, cam)) == 5

    assert await bf.restamp(_sessions(engine), FakeVAS(CORRECTED), **args, expect=5, do_apply=True) == 0
    rows = await _rows(db, cam)
    assert [r.area for r in rows] == ["MW04 PF COLUMN"] + [GOOD] * 6
    assert all(r.in_out == "OUT" for r in rows)
    fixed = [r for r in rows if r.location_source == "backfill"]
    assert len(fixed) == 5 and all(r.camera_display_name == f"{GOOD}_OUT_75098" for r in fixed)
    assert rows[0].location_source == "vas"  # before the range: untouched

    # Re-running finds nothing to change.
    assert await bf.restamp(_sessions(engine), FakeVAS(CORRECTED), **args, expect=0, do_apply=True) == 0


async def test_refuses_unconfirmed_history_or_rows_outside_every_placement(engine, db, capsys):
    _project, cam = await _seed(db)
    unconfirmed = [placement(GOOD, T0, verified=False)]
    assert await bf.restamp(_sessions(engine), FakeVAS(unconfirmed), "75098", START, None, None, None, True) == 2
    gap = [placement(GOOD, START + timedelta(days=2))]  # rows on day 1 are outside
    assert await bf.restamp(_sessions(engine), FakeVAS(gap), "75098", START, None, None, None, True) == 2
    assert "outside every placement" in capsys.readouterr().out
    assert sum(r.area == BAD for r in await _rows(db, cam)) == 5


def test_plan_restamp_lists_only_differences():
    windows = bf.windows_from_placements(CORRECTED)
    rows = [
        (1, START + timedelta(hours=1), BAD, "OUT", f"{BAD}_OUT_75098"),
        (2, START + timedelta(hours=2), GOOD, "OUT", f"{GOOD}_OUT_75098"),
    ]
    changes = bf.plan_restamp(rows, windows, "75098")
    assert changes == [(1, (BAD, "OUT", f"{BAD}_OUT_75098"), (GOOD, "OUT", f"{GOOD}_OUT_75098"))]
    assert bf.summarize(changes) == [((BAD, "OUT", f"{BAD}_OUT_75098"), (GOOD, "OUT", f"{GOOD}_OUT_75098"), 1)]
    with pytest.raises(bf.RestampError):
        bf.plan_restamp([(3, T0 - timedelta(days=60), "X", "OUT", "X")], windows, "75098")
