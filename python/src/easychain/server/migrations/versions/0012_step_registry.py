"""Custom step registry: packages, their published versions, and what is shared server-wide

Revision 0012, after 0011. Phase 6.2 (docs/custom-steps.md). A package belongs to the workspace
that made it and keeps its Editors' draft; a version is frozen when its tests pass (or when it is
imported from a .easystep file), and a shared version is in the registry every workspace on the
server can install from. Installed versions are files next to each workspace's flows, so nothing
here is needed to run a flow.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "step_packages",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("workspace_id", sa.String(40)),
        sa.Column("name", sa.String(200)),
        sa.Column("draft", sa.JSON),
        sa.Column("created_by", sa.String(200), nullable=True),
        sa.Column("created_at", sa.Float),
        sa.Column("updated_by", sa.String(200), nullable=True),
        sa.Column("updated_at", sa.Float),
    )
    op.create_index(op.f("ix_step_packages_workspace_id"), "step_packages", ["workspace_id"])
    op.create_table(
        "step_package_versions",
        sa.Column("package_id", sa.String(64), primary_key=True),
        sa.Column("version", sa.String(40), primary_key=True),
        sa.Column("workspace_id", sa.String(40)),
        sa.Column("content", sa.JSON),
        sa.Column("checksum", sa.String(64)),
        sa.Column("source", sa.String(20)),
        sa.Column("tests", sa.JSON, nullable=True),
        sa.Column("published_by", sa.String(200), nullable=True),
        sa.Column("published_at", sa.Float),
        sa.Column("shared", sa.Boolean),
        sa.Column("shared_by", sa.String(200), nullable=True),
        sa.Column("shared_at", sa.Float, nullable=True),
    )
    op.create_index(
        op.f("ix_step_package_versions_workspace_id"), "step_package_versions", ["workspace_id"]
    )
    op.create_index(op.f("ix_step_package_versions_shared"), "step_package_versions", ["shared"])


def downgrade() -> None:
    op.drop_table("step_package_versions")
    op.drop_table("step_packages")
