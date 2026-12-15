"""Real-time collaboration: shared flow documents, their changes, and comments on steps

Revision 0013, after 0012. Phase 6.4 (docs/collaboration.md). While people edit a flow together,
every change to its shared (Yjs) document is kept in order, so every API server sees the same
flow and a browser that was offline can catch up; the flow file stays the source of truth and
is written from the document. Comments on steps live here, not in the flow file.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "collab_rooms",
        sa.Column("workspace_id", sa.String(40), primary_key=True),
        sa.Column("flow_id", sa.String(100), primary_key=True),
        sa.Column("saved_upto", sa.BigInteger),
        sa.Column("saved_hash", sa.String(64), nullable=True),
        sa.Column("saved_text", sa.Text, nullable=True),
        sa.Column("audit_marks", sa.JSON, nullable=True),
        sa.Column("created_at", sa.Float),
        sa.Column("updated_at", sa.Float),
    )
    op.create_table(
        "collab_updates",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer, "sqlite"),
            primary_key=True,
            autoincrement=True,
        ),
        sa.Column("workspace_id", sa.String(40)),
        sa.Column("flow_id", sa.String(100)),
        sa.Column("data", sa.LargeBinary),
        sa.Column("kind", sa.String(20)),
        sa.Column("session", sa.String(64), nullable=True),
        sa.Column("actor_id", sa.String(40), nullable=True),
        sa.Column("actor", sa.String(320), nullable=True),
        sa.Column("via", sa.String(20), nullable=True),
        sa.Column("created_at", sa.Float),
    )
    op.create_index("ix_collab_updates_room", "collab_updates", ["workspace_id", "flow_id", "id"])
    op.create_table(
        "flow_comments",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("workspace_id", sa.String(40)),
        sa.Column("flow_id", sa.String(100)),
        sa.Column("step_id", sa.String(100)),
        sa.Column("thread_id", sa.String(40), nullable=True),
        sa.Column("body", sa.Text),
        sa.Column("author_id", sa.String(40), nullable=True),
        sa.Column("author", sa.String(320)),
        sa.Column("created_at", sa.Float),
        sa.Column("resolved_at", sa.Float, nullable=True),
        sa.Column("resolved_by", sa.String(320), nullable=True),
    )
    op.create_index("ix_flow_comments_flow", "flow_comments", ["workspace_id", "flow_id"])


def downgrade() -> None:
    op.drop_table("flow_comments")
    op.drop_index("ix_collab_updates_room", table_name="collab_updates")
    op.drop_table("collab_updates")
    op.drop_table("collab_rooms")
