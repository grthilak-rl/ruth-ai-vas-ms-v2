"""projects: customer report branding per project

Until now the customer name and logo on reports were one global setting
(``app_settings`` key ``report_branding``), so a report for a past project
printed the current client's branding. Each project now keeps its own.

Adds four nullable columns to ``projects`` and copies the global setting
into the site's project (the current one, or the latest between End and
the next Start). Other projects start with no branding; an admin sets
them under Settings -> Project. The global row is left in place, unused,
so the previous release still finds it after a rollback.

Revision ID: project_report_branding
Revises: device_retired_at
Create Date: 2026-12-07
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "project_report_branding"
down_revision: Union[str, None] = "device_retired_at"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("projects", sa.Column("customer_name", sa.String(120), nullable=True))
    op.add_column("projects", sa.Column("logo_file_name", sa.String(200), nullable=True))
    op.add_column("projects", sa.Column("branding_updated_by", sa.String(255), nullable=True))
    op.add_column(
        "projects", sa.Column("branding_updated_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.get_bind().execute(
        sa.text(
            """
            UPDATE projects p
               SET customer_name = NULLIF(s.value->>'customer_name', ''),
                   logo_file_name = NULLIF(s.value->>'logo_file_name', ''),
                   branding_updated_by = s.updated_by,
                   branding_updated_at = s.updated_at
              FROM app_settings s
             WHERE s.key = 'report_branding'
               AND p.id = (
                   SELECT id FROM projects
                    ORDER BY (state IN ('active', 'stopping', 'stopped', 'resuming')) DESC,
                             started_at DESC
                    LIMIT 1)
            """
        )
    )


def downgrade() -> None:
    # Logo files stay in report_branding_dir; the global row still names
    # the one that was current at upgrade.
    op.drop_column("projects", "branding_updated_at")
    op.drop_column("projects", "branding_updated_by")
    op.drop_column("projects", "logo_file_name")
    op.drop_column("projects", "customer_name")
