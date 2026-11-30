"""add facility_id to radiology_findings

Revision ID: 20261130_0010
Revises: 20261119_0009
Create Date: 2026-11-30

Tenant scope from Hub JWT facilityId. Nullable for legacy rows; new jobs
always set facility_id. Composite index supports facility-scoped lookups.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261130_0010"
down_revision: Union[str, None] = "20261119_0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "radiology_findings",
        sa.Column("facility_id", sa.String(length=255), nullable=True),
    )
    op.create_index(
        "ix_radiology_findings_facility_id",
        "radiology_findings",
        ["facility_id"],
    )
    op.create_index(
        "ix_radiology_findings_facility_id_id",
        "radiology_findings",
        ["facility_id", "id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_radiology_findings_facility_id_id",
        table_name="radiology_findings",
    )
    op.drop_index(
        "ix_radiology_findings_facility_id",
        table_name="radiology_findings",
    )
    op.drop_column("radiology_findings", "facility_id")
