"""People count history: one row per camera, count model and minute, plus an hourly rollup.

Written by app/services/people_count.py from count-only store models
(people_count). Nothing is written per frame: the inference loop keeps the
current minute in memory and writes it when the minute rolls over.

- people_count_minutes  kept 90 days (people_count_minute_retention_days).
- people_count_hours    kept 2 years (people_count_hour_retention_days). Kept
                        up to date as minutes are written, so it never lags
                        and the daily job only purges.

Location is stamped at write time, like violations: ``area`` is the manway
the camera was at (VAS placement, else the device row; NULL when it had
none), ``in_out`` its role there (IN / OUT) and ``camera_name`` its display
name, so a camera moved to another
manway keeps its history with the old one.

``project_id`` comes from the same database default as violations.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.project_tag import ProjectTagMixin


class PeopleCountMinute(ProjectTagMixin, Base):
    __tablename__ = "people_count_minutes"

    device_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True
    )
    model_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: UTC, whole minute.
    minute_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    max_count: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Mean of the minute's counts.
    avg_count: Mapped[float] = mapped_column(Float, nullable=False)
    #: Results the minute is made of (about fps x 60).
    samples: Mapped[int] = mapped_column(Integer, nullable=False)
    area: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The camera's role at the manway: IN (shown "Inside") or OUT ("At entrance").
    in_out: Mapped[str | None] = mapped_column(String(8), nullable=True)
    camera_name: Mapped[str] = mapped_column(String(255), nullable=False)

    __table_args__ = (
        Index("ix_people_count_minutes_minute_start", "minute_start"),
        Index("ix_people_count_minutes_project_minute", "project_id", "minute_start"),
    )


class PeopleCountHour(ProjectTagMixin, Base):
    __tablename__ = "people_count_hours"

    device_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("devices.id", ondelete="CASCADE"), primary_key=True
    )
    model_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    #: Start of the site-local hour, in UTC (07:00 IST is 01:30 UTC), so
    #: shift boundaries on the hour fall between rows.
    hour_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    max_count: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The minute the hour's peak was first reached.
    max_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Sum of the minutes' avg_count; average = avg_sum / minutes.
    avg_sum: Mapped[float] = mapped_column(Float, nullable=False)
    minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    samples: Mapped[int] = mapped_column(Integer, nullable=False)
    area: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: The camera's role at the manway: IN (shown "Inside") or OUT ("At entrance").
    in_out: Mapped[str | None] = mapped_column(String(8), nullable=True)
    camera_name: Mapped[str] = mapped_column(String(255), nullable=False)

    __table_args__ = (
        Index("ix_people_count_hours_hour_start", "hour_start"),
        Index("ix_people_count_hours_project_hour", "project_id", "hour_start"),
    )
