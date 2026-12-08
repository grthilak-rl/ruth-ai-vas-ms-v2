"""add people_count_minutes and people_count_hours (people count history)

Purely additive: two new tables and their indexes. No existing table,
column or row is touched; downgrade drops only what this creates.

- people_count_minutes  one row per camera, count model and minute: the
                        minute's max and average count and how many results
                        it is made of, with the manway and camera name
                        stamped at write time, and the camera's role
                        there (in_out: IN / OUT). Kept 90 days.
- people_count_hours    the same per site-local hour, kept up to date as
                        minutes are written. Kept 2 years.

Both are project-tagged like violations: ``project_id`` defaults to
ruth_current_project_id() (created by projects_as_tags).

Revision ID: people_count_history
Revises: project_report_branding
Create Date: 2026-12-08
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "people_count_history"
down_revision: Union[str, None] = "project_report_branding"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _common(table: str) -> list:
    return [
        sa.Column(
            "device_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("devices.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("model_id", sa.String(64), primary_key=True),
    ]


def _tail(table: str) -> list:
    return [
        sa.Column("area", sa.String(64), nullable=True),
        sa.Column("in_out", sa.String(8), nullable=True),
        sa.Column("camera_name", sa.String(255), nullable=False),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("projects.id", name=f"fk_{table}_project_id"),
            nullable=False,
            server_default=sa.text("ruth_current_project_id()"),
        ),
    ]


def upgrade() -> None:
    t = "people_count_minutes"
    op.create_table(
        t,
        *_common(t),
        sa.Column("minute_start", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("max_count", sa.Integer(), nullable=False),
        sa.Column("avg_count", sa.Float(), nullable=False),
        sa.Column("samples", sa.Integer(), nullable=False),
        *_tail(t),
    )
    op.create_index(f"ix_{t}_project_id", t, ["project_id"])
    op.create_index(f"ix_{t}_minute_start", t, ["minute_start"])
    op.create_index(f"ix_{t}_project_minute", t, ["project_id", "minute_start"])

    t = "people_count_hours"
    op.create_table(
        t,
        *_common(t),
        sa.Column("hour_start", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("max_count", sa.Integer(), nullable=False),
        sa.Column("max_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("avg_sum", sa.Float(), nullable=False),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("samples", sa.Integer(), nullable=False),
        *_tail(t),
    )
    op.create_index(f"ix_{t}_project_id", t, ["project_id"])
    op.create_index(f"ix_{t}_hour_start", t, ["hour_start"])
    op.create_index(f"ix_{t}_project_hour", t, ["project_id", "hour_start"])


def downgrade() -> None:
    for t, col, short in (
        ("people_count_hours", "hour_start", "hour"),
        ("people_count_minutes", "minute_start", "minute"),
    ):
        op.drop_index(f"ix_{t}_project_{short}", table_name=t)
        op.drop_index(f"ix_{t}_{col}", table_name=t)
        op.drop_index(f"ix_{t}_project_id", table_name=t)
        op.drop_table(t)
