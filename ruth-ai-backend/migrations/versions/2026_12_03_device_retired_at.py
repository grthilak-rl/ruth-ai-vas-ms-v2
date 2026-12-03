"""devices.retired_at: mirror of VAS's retired state

VAS can now retire a camera (out of service for good, footage and history
kept). Ruth mirrors the timestamp on device sync and hides retired cameras
from every camera list and from project camera lists. Nothing is deleted:
violations, events and stream sessions keep resolving their device.

Purely additive: one nullable column (NULL = not retired) and its index.

Revision ID: device_retired_at
Revises: model_notes
Create Date: 2026-12-03
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "device_retired_at"
down_revision: Union[str, None] = "model_notes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "devices", sa.Column("retired_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index("ix_devices_retired_at", "devices", ["retired_at"])


def downgrade() -> None:
    op.drop_index("ix_devices_retired_at", table_name="devices")
    op.drop_column("devices", "retired_at")
