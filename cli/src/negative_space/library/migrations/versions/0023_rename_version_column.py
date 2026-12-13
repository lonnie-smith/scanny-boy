"""Rename `scanny_boy_version` to `negative_space_version` (app rename).

Applies to `rolls` and `rig_profiles`, the two tables that record the app
version that wrote a row. `ALTER TABLE ... RENAME COLUMN` (SQLite 3.25+)
keeps the data and the table's indexes and constraints untouched.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-13

"""

from __future__ import annotations

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None

TABLES = ("rolls", "rig_profiles")


def upgrade() -> None:
    for table in TABLES:
        op.execute(
            f"ALTER TABLE {table} RENAME COLUMN scanny_boy_version TO negative_space_version"
        )


def downgrade() -> None:
    for table in TABLES:
        op.execute(
            f"ALTER TABLE {table} RENAME COLUMN negative_space_version TO scanny_boy_version"
        )
