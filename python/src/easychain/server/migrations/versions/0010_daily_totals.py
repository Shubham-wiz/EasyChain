"""Daily totals: finished runs and model calls added up per day, and how far that has got

Revision 0010, after 0009. Phase 6, decision 6.5. The dashboard and the spending pages read
these totals for past days instead of every run and model call, and model calls older than a
workspace keeps (a year by default) can be deleted once they are in them. A run says whether
it is counted in its day's totals. Nothing is added up here: the first roll-up does that
(server/rollup.py), and until then the pages read the runs and calls themselves, as before.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def _id() -> sa.Column:
    return sa.Column(
        "id",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )


def upgrade() -> None:
    op.add_column(
        "runs", sa.Column("rolled_up", sa.Boolean, nullable=False, server_default=sa.false())
    )
    op.create_index("ix_runs_rollup", "runs", ["workspace_id", "rolled_up", "created_at"])
    op.create_table(
        "run_totals",
        _id(),
        sa.Column("workspace_id", sa.String(40)),
        sa.Column("day", sa.Float),
        sa.Column("flow_id", sa.String(100), nullable=True),
        sa.Column("environment", sa.String(20), nullable=True),
        sa.Column("flow_name", sa.String(200), nullable=True),
        sa.Column("last_at", sa.Float),
        sa.Column("ok", sa.Integer),
        sa.Column("errors", sa.Integer),
        sa.Column("cancelled", sa.Integer),
        sa.Column("durations", sa.JSON),
    )
    op.create_index("ix_run_totals_day", "run_totals", ["workspace_id", "day"])
    op.create_table(
        "run_error_totals",
        _id(),
        sa.Column("workspace_id", sa.String(40)),
        sa.Column("day", sa.Float),
        sa.Column("flow_id", sa.String(100), nullable=True),
        sa.Column("environment", sa.String(20), nullable=True),
        sa.Column("kind", sa.String(60)),
        sa.Column("message", sa.String(200)),
        sa.Column("count", sa.Integer),
        sa.Column("last_at", sa.Float),
        sa.Column("last_run_id", sa.String(40), nullable=True),
        sa.Column("step", sa.String(100), nullable=True),
    )
    op.create_index("ix_run_error_totals_day", "run_error_totals", ["workspace_id", "day"])
    op.create_table(
        "call_totals",
        _id(),
        sa.Column("workspace_id", sa.String(40)),
        sa.Column("day", sa.Float),
        sa.Column("kind", sa.String(20)),
        sa.Column("flow_id", sa.String(100), nullable=True),
        sa.Column("flow_name", sa.String(200), nullable=True),
        sa.Column("environment", sa.String(20), nullable=True),
        sa.Column("user_id", sa.String(40), nullable=True),
        sa.Column("user_name", sa.String(200), nullable=True),
        sa.Column("provider", sa.String(40), nullable=True),
        sa.Column("model", sa.String(200), nullable=True),
        sa.Column("calls", sa.Integer),
        sa.Column("cached", sa.Integer),
        sa.Column("errors", sa.Integer),
        sa.Column("unpriced", sa.Integer),
        sa.Column("input_tokens", sa.BigInteger),
        sa.Column("output_tokens", sa.BigInteger),
        sa.Column("cost", sa.Float),
        sa.Column("first_at", sa.Float),
        sa.Column("last_at", sa.Float),
    )
    op.create_index("ix_call_totals_day", "call_totals", ["workspace_id", "day"])
    op.create_table(
        "rollup_marks",
        sa.Column("name", sa.String(80), primary_key=True),
        sa.Column("at", sa.Float),
    )


def downgrade() -> None:
    op.drop_table("rollup_marks")
    op.drop_index("ix_call_totals_day", "call_totals")
    op.drop_table("call_totals")
    op.drop_index("ix_run_error_totals_day", "run_error_totals")
    op.drop_table("run_error_totals")
    op.drop_index("ix_run_totals_day", "run_totals")
    op.drop_table("run_totals")
    op.drop_index("ix_runs_rollup", "runs")
    with op.batch_alter_table("runs") as batch:
        batch.drop_column("rolled_up")
