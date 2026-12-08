"""people_count_history migration, against a real migrated Postgres.

The writer, rollup, purge and reader run on the migrated tables (not
create_all), so the migration matches what the models declare: columns,
the composite primary keys the upserts conflict on, the project_id default
and the indexes. Needs SCHEMA_TEST_DATABASE_URL; rolled back.
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

URL = os.environ.get("SCHEMA_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="SCHEMA_TEST_DATABASE_URL not set")


async def test_people_count_tables_on_the_migrated_schema():
    from sqlalchemy import select, text
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.models import Device, PeopleCountHour, PeopleCountMinute
    from app.services import people_count as pc
    from app.services.shift_schedule import ShiftDefinition, ShiftSchedule

    schedule = ShiftSchedule(mode="shifts", timezone="Asia/Kolkata", shifts=[
        ShiftDefinition(name="Shift 1", start="07:00", end="19:00"),
        ShiftDefinition(name="Shift 2", start="19:00", end="07:00"),
    ])
    t = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(hours=3)

    engine = create_async_engine(URL)
    try:
        async with engine.connect() as conn:
            trans = await conn.begin()
            try:
                db = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
                cam = Device(vas_device_id=f"vas-{uuid.uuid4()}", name="MW01_IN", manway="MW01", in_out="IN",
                             is_active=True, enabled=True)
                db.add(cam)
                await db.flush()
                rows = [pc.MinuteRow(cam.id, "people_count", t + timedelta(minutes=i), 2 + i, 60, 30) for i in range(3)]
                assert await pc.write_minutes(db, rows, schedule) == 3
                # Same minute again: merged by the upsert on the primary key.
                assert await pc.write_minutes(db, rows[:1], schedule) == 1
                await db.flush()

                minutes = (await db.execute(select(PeopleCountMinute).order_by(PeopleCountMinute.minute_start))).scalars().all()
                assert [m.samples for m in minutes] == [60, 30, 30]
                assert all(m.project_id is not None and (m.area, m.in_out) == ("MW01", "IN") for m in minutes)
                hours = (await db.execute(select(PeopleCountHour))).scalars().all()
                assert sum(h.samples for h in hours) == 120 and max(h.max_count for h in hours) == 4

                got = await pc.aggregate(db, start=t - timedelta(hours=1), end=t + timedelta(hours=1),
                                         by=pc.BY_ALL, group=pc.GROUP_AREA, schedule=schedule,
                                         source=pc.SOURCE_MINUTES)
                assert [(r["max_count"], r["in_out"]) for r in got] == [(4, "IN")]
                assert await pc.purge(db, now=t + timedelta(days=91)) == {"minutes": 3, "hours": 0}

                indexes = {r[0] for r in await conn.execute(text(
                    "SELECT indexname FROM pg_indexes WHERE tablename IN ('people_count_minutes', 'people_count_hours')"
                ))}
                assert {
                    "people_count_minutes_pkey", "ix_people_count_minutes_project_id",
                    "ix_people_count_minutes_minute_start", "ix_people_count_minutes_project_minute",
                    "people_count_hours_pkey", "ix_people_count_hours_project_id",
                    "ix_people_count_hours_hour_start", "ix_people_count_hours_project_hour",
                } <= indexes
            finally:
                await trans.rollback()
    finally:
        await engine.dispose()
