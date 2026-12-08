"""Backfill area / side / display name on violations written before
location stamping existed, from VAS's camera location history.

Run inside the Ruth backend container:

    python scripts/backfill_violation_locations.py report
    python scripts/backfill_violation_locations.py apply --confirmed 75129,75096 [--dry-run]
    python scripts/backfill_violation_locations.py apply --all-confirmed [--dry-run]
    python scripts/backfill_violation_locations.py restamp --camera 75098 --from 2026-12-03T20:20:31Z \
        [--to ...] [--project BPCL] [--expect 1107] [--apply]

``report`` changes nothing: per camera, the unstamped violations, their time
range, and VAS's history for that camera (how many placements, whether any
is an unverified seed). VAS seeded each camera's history with its location
at deploy time, starting at the camera's creation; that start is an
ASSUMPTION. Confirm with the site which cameras moved during the project
and correct their history in VAS first (PUT /api/v1/devices/{id}/placements).

``apply`` stamps only rows with location_stamped_at IS NULL (never touches
stamped rows, so it is safe to re-run) and only for cameras whose history is
fully confirmed in VAS, plus the cameras named in --confirmed (= "the site
confirmed this camera did not move; its seeded history is right"), or all
cameras with --all-confirmed. A violation outside every placement window is
stamped with no area (the camera was not placed anywhere then).

``restamp`` corrects violations that WERE stamped, after the camera's
history in VAS has been corrected (e.g. a manway typed wrongly and fixed
later). For one camera and time range it re-reads each violation's location
from VAS's history and changes area / side / display name where they
differ. Without --apply it only previews: the changes, grouped old -> new.
It refuses when the history has an unconfirmed row or a violation falls
outside every placement. With --apply all changes go in one transaction,
marked location_source='backfill'; --expect N aborts unless exactly N
violations would change.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import String, cast, func, select, update  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.integrations.vas.client import VASClient  # noqa: E402
from app.integrations.vas.exceptions import VASNotFoundError  # noqa: E402
from app.models import Device, Violation  # noqa: E402
from app.services.violation_location import unverified, windows_from_placements  # noqa: E402


async def _context():
    settings = get_settings()
    engine = create_async_engine(str(settings.database_url))
    vas = VASClient(
        base_url=settings.vas_base_url,
        client_id=settings.vas_client_id,
        client_secret=settings.vas_client_secret,
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False), vas


async def _unstamped_by_device(db):
    rows = (
        await db.execute(
            select(
                Violation.device_id,
                func.count(),
                func.min(Violation.timestamp),
                func.max(Violation.timestamp),
            )
            .where(Violation.location_stamped_at.is_(None))
            .group_by(Violation.device_id)
        )
    ).all()
    devices = {
        d.id: d
        for d in (
            await db.execute(select(Device).where(Device.id.in_([r[0] for r in rows])))
        ).scalars()
    } if rows else {}
    return [(devices.get(r[0]), r[1], r[2], r[3]) for r in rows]


def _fmt(p: dict) -> str:
    end = p.get("valid_to") or "open"
    flag = "" if p.get("verified", p.get("source") != "seed") else "  [UNVERIFIED seed]"
    return f"{p.get('location') or '-'} {p.get('in_out') or '-'}  {p['valid_from']} .. {end}{flag}"


async def report(sessions, vas) -> int:
    async with sessions() as db:
        groups = await _unstamped_by_device(db)
    if not groups:
        print("No unstamped violations.")
        return 0
    print("Unstamped violations per camera, with VAS location history:\n")
    for device, n, first, last in sorted(groups, key=lambda g: g[0].name if g[0] else ""):
        name = device.name if device else "?"
        print(f"{name}: {n} violations, {first:%Y-%m-%d %H:%M} .. {last:%Y-%m-%d %H:%M} UTC")
        if device is None:
            print("    device missing in Ruth")
            continue
        try:
            history = await vas.get_placements(device.vas_device_id)
        except VASNotFoundError:
            print("    not in VAS (cannot backfill)")
            continue
        if not history:
            print("    no placements in VAS: violations would be stamped with no area")
        for p in history:
            print(f"    {_fmt(p)}")
        if history and first < datetime.fromisoformat(history[0]["valid_from"]):
            print("    ! violations exist before the first placement")
    return 0


async def apply(sessions, vas, confirmed: set[str], all_confirmed: bool, dry_run: bool) -> int:
    async with sessions() as db:
        groups = await _unstamped_by_device(db)
    skipped, total = [], 0
    now = datetime.now(timezone.utc)
    for device, n, _first, _last in groups:
        if device is None:
            continue
        try:
            history = await vas.get_placements(device.vas_device_id)
        except VASNotFoundError:
            skipped.append(f"{device.name} (not in VAS)")
            continue
        if unverified(history) and not (all_confirmed or device.name in confirmed):
            skipped.append(f"{device.name} (history not confirmed)")
            continue
        windows = windows_from_placements(history)
        async with sessions() as db:
            done = 0
            for start, end, stamp in windows:
                cond = [
                    Violation.device_id == device.id,
                    Violation.location_stamped_at.is_(None),
                    Violation.timestamp >= start,
                ]
                if end is not None:
                    cond.append(Violation.timestamp < end)
                res = await db.execute(
                    update(Violation)
                    .where(*cond)
                    .values(
                        area=stamp.area,
                        in_out=stamp.in_out,
                        camera_display_name=stamp.display_name or device.name,
                        location_source="backfill",
                        location_stamped_at=now,
                    )
                )
                done += res.rowcount or 0
            # Outside every window: not placed anywhere at that time.
            res = await db.execute(
                update(Violation)
                .where(
                    Violation.device_id == device.id,
                    Violation.location_stamped_at.is_(None),
                )
                .values(
                    area=None,
                    in_out=None,
                    camera_display_name=device.name,
                    location_source="backfill",
                    location_stamped_at=now,
                )
            )
            outside = res.rowcount or 0
            if dry_run:
                await db.rollback()
            else:
                await db.commit()
        total += done + outside
        print(f"{device.name}: {done} stamped from history, {outside} outside any placement")
    if skipped:
        print("\nSkipped:\n  " + "\n  ".join(skipped))
    print(f"\n{'Would stamp' if dry_run else 'Stamped'} {total} violations.")
    return 0


# ---------------------------------------------------------------------------
# restamp
# ---------------------------------------------------------------------------


class RestampError(RuntimeError):
    pass


def stamp_at(windows, ts: datetime):
    """The window's Stamp covering ``ts`` ([valid_from, valid_to)), or None."""
    for start, end, stamp in windows:
        if start <= ts and (end is None or ts < end):
            return stamp
    return None


def plan_restamp(rows, windows, device_name: str) -> list[tuple]:
    """Changes for stamped violations ``rows`` (id, timestamp, area, in_out, camera_display_name).

    Returns [(id, old, new)] with old/new = (area, in_out, display name),
    only where they differ. Raises RestampError if a row is outside every
    placement window (nothing is guessed).
    """
    changes, outside = [], []
    for vid, ts, area, in_out, name in rows:
        stamp = stamp_at(windows, ts)
        if stamp is None:
            outside.append(vid)
            continue
        new = (stamp.area, stamp.in_out, stamp.display_name or device_name)
        old = (area, in_out, name)
        if new != old:
            changes.append((vid, old, new))
    if outside:
        raise RestampError(f"{len(outside)} violations fall outside every placement; nothing changed")
    return changes


def summarize(changes) -> list[tuple[tuple, tuple, int]]:
    groups: dict[tuple, int] = {}
    for _vid, old, new in changes:
        groups[(old, new)] = groups.get((old, new), 0) + 1
    return [(old, new, n) for (old, new), n in sorted(groups.items(), key=lambda kv: -kv[1])]


async def restamp(sessions, vas, camera: str, start: datetime, end: datetime | None,
                  project: str | None, expect: int | None, do_apply: bool) -> int:
    from app.models import Project

    async with sessions() as db:
        device = (await db.execute(select(Device).where(Device.name == camera))).scalar_one_or_none()
        if device is None:
            print(f"No camera named {camera!r} in Ruth.")
            return 2
        history = await vas.get_placements(device.vas_device_id)
        if not history or unverified(history):
            print(f"{camera}: VAS history is missing or has an unconfirmed row; correct it first.")
            return 2
        print(f"{camera}: VAS history")
        for p in history:
            print(f"    {_fmt(p)}")
        windows = windows_from_placements(history)
        cond = [Violation.device_id == device.id, Violation.location_stamped_at.isnot(None),
                Violation.timestamp >= start]
        if end is not None:
            cond.append(Violation.timestamp < end)
        if project:
            proj = (await db.execute(select(Project).where(
                (Project.name == project) | (cast(Project.id, String) == project)
            ))).scalar_one_or_none()
            if proj is None:
                print(f"No project {project!r}.")
                return 2
            cond.append(Violation.project_id == proj.id)
        rows = (await db.execute(select(
            Violation.id, Violation.timestamp, Violation.area, Violation.in_out, Violation.camera_display_name,
        ).where(*cond))).all()
        try:
            changes = plan_restamp(rows, windows, device.name)
        except RestampError as e:
            print(str(e))
            return 2
        print(f"\n{len(rows)} stamped violations in range; {len(changes)} would change:")
        for old, new, n in summarize(changes):
            print(f"    {n:6d}  {old}\n         -> {new}")
        if expect is not None and len(changes) != expect:
            print(f"\nExpected {expect} changes, found {len(changes)}: nothing changed.")
            return 3
        if not do_apply:
            print("\nPreview only (add --apply to write).")
            return 0
        now = datetime.now(timezone.utc)
        by_new: dict[tuple, list] = {}
        for vid, _old, new in changes:
            by_new.setdefault(new, []).append(vid)
        written = 0
        for (area, in_out, name), ids in by_new.items():
            res = await db.execute(
                update(Violation)
                .where(Violation.id.in_(ids), Violation.location_stamped_at.isnot(None))
                .values(area=area, in_out=in_out, camera_display_name=name,
                        location_source="backfill", location_stamped_at=now)
                .execution_options(synchronize_session=False)
            )
            written += res.rowcount or 0
        if written != len(changes):
            await db.rollback()
            print(f"Wrote {written} of {len(changes)}: rolled back, nothing changed.")
            return 3
        await db.commit()
        print(f"\nRestamped {written} violations (one transaction).")
    return 0


def _ts(v: str) -> datetime:
    dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("report")
    a = sub.add_parser("apply")
    a.add_argument("--confirmed", default="", help="comma-separated camera names confirmed by the site")
    a.add_argument("--all-confirmed", action="store_true", help="site confirmed every camera's history")
    a.add_argument("--dry-run", action="store_true")
    r = sub.add_parser("restamp", help="correct stamped violations from corrected VAS history")
    r.add_argument("--camera", required=True, help="camera name, e.g. 75098")
    r.add_argument("--from", dest="start", required=True, type=_ts, help="ISO 8601 start (inclusive)")
    r.add_argument("--to", dest="end", type=_ts, default=None, help="ISO 8601 end (exclusive)")
    r.add_argument("--project", default=None, help="only this project's violations (name or id)")
    r.add_argument("--expect", type=int, default=None, help="abort unless exactly this many change")
    r.add_argument("--apply", action="store_true", help="write (default: preview only)")
    args = ap.parse_args()

    engine, sessions, vas = await _context()
    await vas.connect()
    try:
        if args.cmd == "report":
            return await report(sessions, vas)
        if args.cmd == "restamp":
            return await restamp(sessions, vas, args.camera, args.start, args.end,
                                 args.project, args.expect, args.apply)
        confirmed = {c.strip() for c in args.confirmed.split(",") if c.strip()}
        return await apply(sessions, vas, confirmed, args.all_confirmed, args.dry_run)
    finally:
        await vas.close()
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
