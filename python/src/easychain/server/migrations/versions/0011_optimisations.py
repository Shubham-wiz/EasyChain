"""Optimisations: better instructions for one step, from its flow's Test Set

Revision 0011, after 0010. Phase 6.5 (optimise.py, docs/optimise.md).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "optimisations",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("workspace_id", sa.String(40)),
        sa.Column("flow_id", sa.String(100)),
        sa.Column("step_id", sa.String(100)),
        sa.Column("version_id", sa.String(40)),
        sa.Column("status", sa.String(20)),
        sa.Column("settings", sa.JSON),
        sa.Column("cases", sa.JSON),
        sa.Column("phase", sa.String(20), nullable=True),
        sa.Column("done", sa.Integer),
        sa.Column("total", sa.Integer),
        sa.Column("results", sa.JSON, nullable=True),
        sa.Column("applied", sa.JSON, nullable=True),
        sa.Column("created_by", sa.String(200), nullable=True),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("created_at", sa.Float),
        sa.Column("started_at", sa.Float, nullable=True),
        sa.Column("finished_at", sa.Float, nullable=True),
    )
    op.create_index(op.f("ix_optimisations_workspace_id"), "optimisations", ["workspace_id"])
    op.create_index(op.f("ix_optimisations_flow_id"), "optimisations", ["flow_id"])


def downgrade() -> None:
    op.drop_table("optimisations")
