"""Add reviewed project model observations.

Revision ID: e8a14d652c70
Revises: d4b6e812a730
"""
from alembic import op
import sqlalchemy as sa

revision = "e8a14d652c70"
down_revision = "d4b6e812a730"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "project_model_observations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("reviewed_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("feature", sa.String(40), nullable=False),
        sa.Column("value", sa.JSON(), nullable=False),
        sa.Column("source_date", sa.Date(), nullable=False),
        sa.Column("applies_on", sa.Date(), nullable=False),
        sa.Column("evidence", sa.String(500), nullable=False),
        sa.Column("original_value", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_model_observations_project_date", "project_model_observations", ["project_id", "applies_on"])


def downgrade():
    raise RuntimeError("Reviewed project observations cannot be downgraded without losing data.")
