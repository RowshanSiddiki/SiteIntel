"""Preserve generated daily reports as numbered versions.

Revision ID: c3f8a027b164
Revises: b7a1e2c9d410
"""
from alembic import op
import sqlalchemy as sa

revision = "c3f8a027b164"
down_revision = "b7a1e2c9d410"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("documents", sa.Column("report_processing_token", sa.String(32), nullable=True))
    with op.batch_alter_table("daily_construction_reports") as batch:
        batch.drop_constraint("uq_daily_report_project_date", type_="unique")
        batch.add_column(sa.Column("version", sa.Integer(), nullable=False, server_default="1"))
        batch.add_column(sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.true()))
        batch.create_unique_constraint(
            "uq_daily_report_project_date_version", ["project_id", "reporting_date", "version"]
        )


def downgrade():
    raise RuntimeError("Report version history cannot be downgraded without losing data.")
