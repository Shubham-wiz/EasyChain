"""The run database: runs and their events, the job queue, the Inbox, triggers, flow
versions and settings.

SQLite for local use, Postgres for teams and production, through SQLAlchemy Core, so the
same code runs on both. Flows themselves stay as YAML files in the workspace (git-friendly);
each run records the exact version it ran.

The job queue is a table. A worker leases a job (``FOR UPDATE SKIP LOCKED`` and an
advisory lock per conversation on Postgres; one writer at a time on SQLite), keeps the lease
alive with heartbeats, and finishes it. A lease that isn't renewed runs out, so another
worker picks the job up and carries on from the run's last Save Point.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .. import current_workspace as context
from .dashboard import DAY, day_start, merge_errors, merge_tallies, tally

log = logging.getLogger("easychain.db")

# Advisory lock ids (Postgres) that keep processes starting together from racing.
SCHEMA_LOCK = 0x45415359  # "EASY"
# Postgres NOTIFY channels: a run has new events (the payload is its id); a job was queued or
# finished. server/listen.py wakes the other processes with them.
EVENTS_CHANNEL = "easychain_events"
JOBS_CHANNEL = "easychain_jobs"
# Flows edited together (server/rooms.py): new changes, who is where, comments, saves.
COLLAB_CHANNEL = "easychain_collab"

# The tables, as the latest migration (server/migrations/versions) leaves them. A change here
# needs a migration; tests/test_migrations.py checks that the two agree.

metadata = sa.MetaData()

flow_versions = sa.Table(
    "flow_versions",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    sa.Column("flow_id", sa.String(100), index=True),
    sa.Column("name", sa.String(200)),
    sa.Column("hash", sa.String(64), index=True),
    # {"spec": {...}, "children": {flow_id: spec}} so Sub-flows run as they were too.
    sa.Column("bundle", sa.JSON),
    sa.Column("note", sa.String(200), default=""),
    sa.Column("created_at", sa.Float),
    # The workspace it belongs to (Phase 5.6d, migration 0006).
    sa.Column("workspace_id", sa.String(40), index=True, server_default="default"),
)

runs = sa.Table(
    "runs",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    # The workspace it belongs to (Phase 5.6d, migration 0006).
    sa.Column("workspace_id", sa.String(40), index=True, server_default="default"),
    sa.Column("flow_id", sa.String(100), index=True, nullable=True),
    sa.Column("flow_name", sa.String(200)),
    # dev, staging or production, for a published flow's runs (Phase 5.4, migration 0008)
    sa.Column("environment", sa.String(20), index=True, nullable=True),
    sa.Column("version_id", sa.String(40)),
    sa.Column("thread_id", sa.String(100), index=True),
    # Who started it: their user id (None with sign-in off, or a trigger) and how they show up
    # (an access key's runs show the key). Phase 5.5, migration 0009.
    sa.Column("started_by", sa.String(40), nullable=True),
    sa.Column("started_by_name", sa.String(200), nullable=True),
    # queued, running, paused, ok, error, cancelled
    sa.Column("status", sa.String(20), index=True),
    sa.Column("trigger", sa.String(40), default="manual"),
    sa.Column("trigger_id", sa.String(40), nullable=True),
    sa.Column("parent_run_id", sa.String(40), nullable=True),
    sa.Column("inputs", sa.JSON),
    sa.Column("options", sa.JSON),
    sa.Column("output", sa.JSON, nullable=True),
    sa.Column("error", sa.JSON, nullable=True),
    sa.Column("usage", sa.JSON, nullable=True),
    sa.Column("cost", sa.Float, nullable=True),
    sa.Column("pending", sa.JSON, nullable=True),
    sa.Column("checkpoint_id", sa.String(80), nullable=True),
    sa.Column("created_at", sa.Float, index=True),
    sa.Column("started_at", sa.Float, nullable=True),
    sa.Column("finished_at", sa.Float, nullable=True),
    sa.Column("duration_ms", sa.Float, nullable=True),
    # Whether the run is counted in its day's run_totals (migration 0010). Only finished runs
    # of past days are; a change to one takes its whole day out of the totals again, until the
    # next roll-up (server/rollup.py).
    sa.Column("rolled_up", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Index("ix_runs_rollup", "workspace_id", "rolled_up", "created_at"),
)

run_events = sa.Table(
    "run_events",
    metadata,
    sa.Column(
        "id",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    ),
    sa.Column("run_id", sa.String(40), index=True),
    sa.Column("type", sa.String(30)),
    sa.Column("data", sa.JSON),
    sa.Column("ts", sa.Float),
)

jobs = sa.Table(
    "jobs",
    metadata,
    sa.Column(
        "id",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    ),
    sa.Column("run_id", sa.String(40), index=True),
    # start, resume, continue, fork
    sa.Column("action", sa.String(20)),
    sa.Column("payload", sa.JSON),
    sa.Column("thread_id", sa.String(100), index=True),
    sa.Column("flow_id", sa.String(100), nullable=True),
    sa.Column("flow_limit", sa.Integer, nullable=True),
    # queued, leased, done, failed, cancelled
    sa.Column("status", sa.String(20), index=True),
    sa.Column("lease_owner", sa.String(80), nullable=True),
    sa.Column("lease_expires", sa.Float, nullable=True),
    sa.Column("attempts", sa.Integer, default=0),
    sa.Column("cancel_requested", sa.Boolean, default=False),
    sa.Column("available_at", sa.Float),
    sa.Column("created_at", sa.Float),
    sa.Column("finished_at", sa.Float, nullable=True),
)

inbox = sa.Table(
    "inbox",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    # The workspace it belongs to (Phase 5.6d, migration 0006).
    sa.Column("workspace_id", sa.String(40), index=True, server_default="default"),
    sa.Column("run_id", sa.String(40), index=True),
    sa.Column("thread_id", sa.String(100)),
    sa.Column("flow_id", sa.String(100), nullable=True),
    sa.Column("flow_name", sa.String(200)),
    sa.Column("step", sa.String(100)),
    sa.Column("step_name", sa.String(200), default=""),
    sa.Column("path", sa.JSON),
    sa.Column("interrupt_id", sa.String(80)),
    sa.Column("request", sa.JSON),
    # open, answered, cancelled
    sa.Column("status", sa.String(20), index=True),
    sa.Column("answer", sa.JSON, nullable=True),
    sa.Column("answered_by", sa.String(200), nullable=True),
    sa.Column("created_at", sa.Float),
    sa.Column("answered_at", sa.Float, nullable=True),
)

triggers = sa.Table(
    "triggers",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    # The workspace it belongs to (Phase 5.6d, migration 0006).
    sa.Column("workspace_id", sa.String(40), index=True, server_default="default"),
    sa.Column("flow_id", sa.String(100), index=True),
    # webhook, schedule, upload, after_flow
    sa.Column("kind", sa.String(20)),
    sa.Column("name", sa.String(200), default=""),
    sa.Column("config", sa.JSON),
    sa.Column("enabled", sa.Boolean, default=True),
    sa.Column("token", sa.String(80)),
    sa.Column("next_fire_at", sa.Float, nullable=True),
    sa.Column("last_fired_at", sa.Float, nullable=True),
    sa.Column("last_run_id", sa.String(40), nullable=True),
    sa.Column("created_at", sa.Float),
)

settings = sa.Table(
    "settings",
    metadata,
    sa.Column("key", sa.String(100), primary_key=True),
    sa.Column("value", sa.JSON),
)

# Files added to a Knowledge Base, kept until a worker has read them (migration 0002). They
# live in the database so a worker needs no disk shared with the API server.
uploads = sa.Table(
    "uploads",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    sa.Column("name", sa.String(300)),
    sa.Column("content_type", sa.String(200), nullable=True),
    sa.Column("size", sa.Integer),
    sa.Column("data", sa.LargeBinary),
    sa.Column("created_at", sa.Float),
)

# ── people (Phase 5.6, migration 0003) ───────────────────────────────────────

users = sa.Table(
    "users",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    sa.Column("email", sa.String(320)),  # stored in lower case
    sa.Column("name", sa.String(200)),
    # scrypt (server/auth.py); empty for people who only sign in with single sign-on
    sa.Column("password_hash", sa.String(300), nullable=True),
    sa.Column("disabled", sa.Boolean),
    sa.Column("created_at", sa.Float),
    sa.Column("last_login_at", sa.Float, nullable=True),
    sa.UniqueConstraint("email", name="uq_users_email"),
)

workspaces = sa.Table(
    "workspaces",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    sa.Column("name", sa.String(200)),
    sa.Column("created_at", sa.Float),
)

# What each person may do in a workspace: owner, editor, runner or viewer.
memberships = sa.Table(
    "memberships",
    metadata,
    sa.Column("workspace_id", sa.String(40), primary_key=True),
    sa.Column("user_id", sa.String(40), primary_key=True),
    sa.Column("role", sa.String(20)),
    sa.Column("created_at", sa.Float),
)

# Signed-in browsers. The cookie holds a random token; only its SHA-256 is kept.
sessions = sa.Table(
    "sessions",
    metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("user_id", sa.String(40), index=True),
    sa.Column("created_at", sa.Float),
    sa.Column("expires_at", sa.Float),
    sa.Column("last_seen_at", sa.Float),
)

# Keys for scripts and other apps (Authorization: Bearer eck_<id>_<secret>); only the secret's
# SHA-256 is kept. A key acts as its person, with at most the role it was made with.
api_keys = sa.Table(
    "api_keys",
    metadata,
    sa.Column("id", sa.String(16), primary_key=True),
    sa.Column("user_id", sa.String(40), index=True),
    sa.Column("workspace_id", sa.String(40)),
    sa.Column("name", sa.String(200)),
    sa.Column("role", sa.String(20)),
    sa.Column("secret_hash", sa.String(64)),
    sa.Column("created_at", sa.Float),
    sa.Column("last_used_at", sa.Float, nullable=True),
    sa.Column("revoked_at", sa.Float, nullable=True),
)

# Single sign-on (Phase 5.6e, migration 0005): which account a provider's person is. The
# subject is the provider's own id for them, which stays the same if their email changes.
user_identities = sa.Table(
    "user_identities",
    metadata,
    sa.Column("provider", sa.String(40), primary_key=True),
    sa.Column("subject", sa.String(255), primary_key=True),
    sa.Column("user_id", sa.String(40), index=True),
    sa.Column("email", sa.String(320)),
    sa.Column("created_at", sa.Float),
    sa.Column("last_used_at", sa.Float, nullable=True),
)

# ── Test Runs (Phase 5.2, migration 0007) ────────────────────────────────────

# A Test Set run against one flow version on a worker (a "test" job), with its results; one
# per flow can be its baseline (testruns.py compares the others with it).
test_runs = sa.Table(
    "test_runs",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    sa.Column("workspace_id", sa.String(40), index=True),
    sa.Column("flow_id", sa.String(100), index=True),
    sa.Column("version_id", sa.String(40)),
    # queued, running, done, error
    sa.Column("status", sa.String(20)),
    sa.Column("stand_in", sa.Boolean),
    sa.Column("repeat", sa.Integer),
    sa.Column("judge_model", sa.String(200), nullable=True),
    # the cases as they were when it started
    sa.Column("cases", sa.JSON),
    # case runs finished so far
    sa.Column("done", sa.Integer),
    # one summary per case (testruns.case_summary), and the whole run's
    sa.Column("results", sa.JSON, nullable=True),
    sa.Column("summary", sa.JSON, nullable=True),
    sa.Column("baseline", sa.Boolean),
    sa.Column("created_by", sa.String(200), nullable=True),
    sa.Column("error", sa.Text, nullable=True),
    sa.Column("created_at", sa.Float),
    sa.Column("started_at", sa.Float, nullable=True),
    sa.Column("finished_at", sa.Float, nullable=True),
    # run with an environment's secrets and swaps (Phase 5.4, migration 0008)
    sa.Column("environment", sa.String(20), nullable=True),
)

# ── optimisations (Phase 6.5, migration 0011) ───────────────────────────────

# Better instructions for one step, from its flow's Test Set (optimise.py): the current text's
# Test Run, a model's rewrites, and each rewrite's Test Run, on a worker (an "optimise" job).
optimisations = sa.Table(
    "optimisations",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    sa.Column("workspace_id", sa.String(40), index=True),
    sa.Column("flow_id", sa.String(100), index=True),
    # the step the person picked (optimise.Target says whose text changes)
    sa.Column("step_id", sa.String(100)),
    sa.Column("version_id", sa.String(40)),
    # queued, running, cancelling, done, cancelled, error
    sa.Column("status", sa.String(20)),
    # what was asked (optimise.Settings)
    sa.Column("settings", sa.JSON),
    # the cases as they were when it started
    sa.Column("cases", sa.JSON),
    # baseline, suggesting, scoring, done (or stopped)
    sa.Column("phase", sa.String(20), nullable=True),
    # case runs finished so far, of how many
    sa.Column("done", sa.Integer),
    sa.Column("total", sa.Integer),
    # what it found so far (optimise.Optimisation.state)
    sa.Column("results", sa.JSON, nullable=True),
    # which suggestion was applied, by whom and when
    sa.Column("applied", sa.JSON, nullable=True),
    sa.Column("created_by", sa.String(200), nullable=True),
    sa.Column("error", sa.Text, nullable=True),
    sa.Column("created_at", sa.Float),
    sa.Column("started_at", sa.Float, nullable=True),
    sa.Column("finished_at", sa.Float, nullable=True),
)

# ── publishing (Phase 5.4, migration 0008) ──────────────────────────────────

# Which flow version is published to which environment; the one in force has no retired_at.
publications = sa.Table(
    "publications",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    sa.Column("workspace_id", sa.String(40), index=True),
    sa.Column("flow_id", sa.String(100), index=True),
    sa.Column("environment", sa.String(20)),
    sa.Column("version_id", sa.String(40)),
    sa.Column("test_run_id", sa.String(40), nullable=True),
    sa.Column("published_by", sa.String(200), nullable=True),
    sa.Column("published_at", sa.Float),
    sa.Column("retired_at", sa.Float, nullable=True),
)

# Keys that let other apps run a published flow (epk_<id>_<secret>; only the secret's SHA-256
# is kept), and chat links for the hosted chat page and the widget (no secret).
access_keys = sa.Table(
    "access_keys",
    metadata,
    sa.Column("id", sa.String(16), primary_key=True),
    sa.Column("workspace_id", sa.String(40)),
    sa.Column("flow_id", sa.String(100), index=True),
    sa.Column("environment", sa.String(20)),
    sa.Column("name", sa.String(200)),
    # secret or chat
    sa.Column("kind", sa.String(10)),
    sa.Column("secret_hash", sa.String(64), nullable=True),
    sa.Column("per_minute", sa.Integer),
    # sites that may embed the chat page (chat links)
    sa.Column("origins", sa.JSON),
    sa.Column("created_by", sa.String(200), nullable=True),
    sa.Column("created_at", sa.Float),
    sa.Column("last_used_at", sa.Float, nullable=True),
    sa.Column("revoked_at", sa.Float, nullable=True),
)

# Requests per key (or key and address) and minute, shared by every API process.
key_usage = sa.Table(
    "key_usage",
    metadata,
    sa.Column("key_id", sa.String(80), primary_key=True),
    sa.Column("minute", sa.Integer, primary_key=True),
    sa.Column("count", sa.Integer),
)

# ── the custom step registry (Phase 6.2, migration 0012) ────────────────────

# A custom step package, owned by the workspace that made it (its id is unique on the server),
# with the draft its Editors are working on (server/step_registry.py, docs/custom-steps.md).
step_packages = sa.Table(
    "step_packages",
    metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("workspace_id", sa.String(40), index=True),
    sa.Column("name", sa.String(200)),
    # the package as data (custom_steps.StepPackage.to_dict)
    sa.Column("draft", sa.JSON),
    sa.Column("created_by", sa.String(200), nullable=True),
    sa.Column("created_at", sa.Float),
    sa.Column("updated_by", sa.String(200), nullable=True),
    sa.Column("updated_at", sa.Float),
)

# A version of a package, frozen when it was published (its tests passed) or imported from a
# file. Shared versions are in the server-wide registry, for other workspaces to install.
step_package_versions = sa.Table(
    "step_package_versions",
    metadata,
    sa.Column("package_id", sa.String(64), primary_key=True),
    sa.Column("version", sa.String(40), primary_key=True),
    sa.Column("workspace_id", sa.String(40), index=True),
    sa.Column("content", sa.JSON),
    sa.Column("checksum", sa.String(64)),
    # "published" (its tests passed here) or "imported" (from a .easystep file)
    sa.Column("source", sa.String(20)),
    sa.Column("tests", sa.JSON, nullable=True),
    sa.Column("published_by", sa.String(200), nullable=True),
    sa.Column("published_at", sa.Float),
    sa.Column("shared", sa.Boolean, index=True),
    sa.Column("shared_by", sa.String(200), nullable=True),
    sa.Column("shared_at", sa.Float, nullable=True),
)

# ── the model gateway (Phase 5.5, migration 0009) ───────────────────────────

# Every model call of a run, a Test Run, a Test Set run in the app or the copilot, with its
# tokens and cost (None: no price is known). Budgets, alerts and the spending pages add these
# up (server/gateway.py).
model_calls = sa.Table(
    "model_calls",
    metadata,
    sa.Column(
        "id",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    ),
    sa.Column("at", sa.Float),
    sa.Column("workspace_id", sa.String(40)),
    # run, test_run, test_set, optimise or copilot
    sa.Column("kind", sa.String(20)),
    sa.Column("run_id", sa.String(40), nullable=True, index=True),
    sa.Column("flow_id", sa.String(100), nullable=True),
    sa.Column("flow_name", sa.String(200), nullable=True),
    sa.Column("environment", sa.String(20), nullable=True),
    sa.Column("user_id", sa.String(40), nullable=True),
    sa.Column("user_name", sa.String(200), nullable=True),
    sa.Column("step", sa.String(100), nullable=True),
    sa.Column("provider", sa.String(40), nullable=True),
    sa.Column("model", sa.String(200), nullable=True),
    sa.Column("input_tokens", sa.Integer),
    sa.Column("output_tokens", sa.Integer),
    sa.Column("cost", sa.Float, nullable=True),
    sa.Column("cached", sa.Boolean),
    sa.Column("error", sa.String(300), nullable=True),
    sa.Column("duration_ms", sa.Float, nullable=True),
    sa.Index("ix_model_calls_spend", "workspace_id", "at"),
)

# One row per alert sent: a budget's level (80, 100) in a period ("2026-10" or "2026-10-24").
budget_alerts = sa.Table(
    "budget_alerts",
    metadata,
    sa.Column("workspace_id", sa.String(40), primary_key=True),
    sa.Column("budget", sa.String(20), primary_key=True),
    sa.Column("period", sa.String(10), primary_key=True),
    sa.Column("level", sa.Integer, primary_key=True),
    sa.Column("spent", sa.Float),
    sa.Column("amount", sa.Float),
    sa.Column("at", sa.Float),
)

# Answers kept by the gateway's cache (runtime/model_policy.py AnswerCache), by a hash of the
# workspace, the model with its settings, and the messages.
answer_cache = sa.Table(
    "answer_cache",
    metadata,
    sa.Column("key", sa.String(64), primary_key=True),
    sa.Column("workspace_id", sa.String(40)),
    sa.Column("value", sa.Text),
    sa.Column("created_at", sa.Float),
    sa.Column("expires_at", sa.Float, index=True),
)

# ── daily totals (Phase 6, decision 6.5, migration 0010) ────────────────────

# Every table below has a row per UTC day (``day``: the day's start, in seconds) and what the
# dashboard and the spending pages group by. server/rollup.py fills them; server/dashboard.py
# and the spending queries read them for past days and the live rows for the rest.


def _id_column() -> sa.Column:
    return sa.Column(
        "id",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )


# Finished runs (those with ``rolled_up`` set) per day, flow and environment.
run_totals = sa.Table(
    "run_totals",
    metadata,
    _id_column(),
    sa.Column("workspace_id", sa.String(40)),
    sa.Column("day", sa.Float),
    sa.Column("flow_id", sa.String(100), nullable=True),
    # None: drafts
    sa.Column("environment", sa.String(20), nullable=True),
    # The name of the newest of these runs, and when it started (the dashboard shows the
    # newest name of a flow).
    sa.Column("flow_name", sa.String(200), nullable=True),
    sa.Column("last_at", sa.Float),
    sa.Column("ok", sa.Integer),
    sa.Column("errors", sa.Integer),
    sa.Column("cancelled", sa.Integer),
    # Times to finish of the runs that ended ok or with an error, in buckets 5% wide:
    # {"<bucket>": [runs, shortest ms, longest ms]} (server/dashboard.py).
    sa.Column("durations", sa.JSON),
    sa.Index("ix_run_totals_day", "workspace_id", "day"),
)

# The errors of those runs per day, flow, environment, kind and message.
run_error_totals = sa.Table(
    "run_error_totals",
    metadata,
    _id_column(),
    sa.Column("workspace_id", sa.String(40)),
    sa.Column("day", sa.Float),
    sa.Column("flow_id", sa.String(100), nullable=True),
    sa.Column("environment", sa.String(20), nullable=True),
    sa.Column("kind", sa.String(60)),
    sa.Column("message", sa.String(200)),
    sa.Column("count", sa.Integer),
    # the newest of them: when it started, which run, at which step
    sa.Column("last_at", sa.Float),
    sa.Column("last_run_id", sa.String(40), nullable=True),
    sa.Column("step", sa.String(100), nullable=True),
    sa.Index("ix_run_error_totals_day", "workspace_id", "day"),
)

# Model calls per day and everything the spending page groups by (not the run: "per run"
# reads the calls themselves, which are kept at least 31 days).
call_totals = sa.Table(
    "call_totals",
    metadata,
    _id_column(),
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
    # calls with no known price (their cost isn't in ``cost``)
    sa.Column("unpriced", sa.Integer),
    sa.Column("input_tokens", sa.BigInteger),
    sa.Column("output_tokens", sa.BigInteger),
    sa.Column("cost", sa.Float),
    sa.Column("first_at", sa.Float),
    sa.Column("last_at", sa.Float),
    sa.Index("ix_call_totals_day", "workspace_id", "day"),
)

# Where the roll-up has got to, by name: "calls:<workspace>" (every day before ``at`` is in
# call_totals, and model_calls before it may be deleted) and "upkeep" (when the next pass is
# due; one worker claims it).
rollup_marks = sa.Table(
    "rollup_marks",
    metadata,
    sa.Column("name", sa.String(80), primary_key=True),
    sa.Column("at", sa.Float),
)

# ── real-time collaboration (Phase 6.4, migration 0013) ─────────────────────

# A flow that people edit together (server/rooms.py, docs/collaboration.md): how far its file
# has caught up with the edits, and the file as Easy Chain last wrote or read it (the base for
# changes made to the file outside the app).
collab_rooms = sa.Table(
    "collab_rooms",
    metadata,
    sa.Column("workspace_id", sa.String(40), primary_key=True),
    sa.Column("flow_id", sa.String(100), primary_key=True),
    # the last edit (collab_updates.id) written to the flow file
    sa.Column("saved_upto", sa.BigInteger, default=0),
    sa.Column("saved_hash", sa.String(64), nullable=True),
    sa.Column("saved_text", sa.Text, nullable=True),
    # who was last recorded saving it, and when ({person: time}), so the audit log has one
    # flow.save per person and flow every few minutes, not one per keystroke
    sa.Column("audit_marks", sa.JSON, nullable=True),
    sa.Column("created_at", sa.Float),
    sa.Column("updated_at", sa.Float),
)

# Every change to a flow's shared document, in order (a Yjs update). Rows already in the file
# are merged into one now and then.
collab_updates = sa.Table(
    "collab_updates",
    metadata,
    sa.Column(
        "id",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    ),
    sa.Column("workspace_id", sa.String(40)),
    sa.Column("flow_id", sa.String(100)),
    sa.Column("data", sa.LargeBinary),
    # edit (a person in the editor), seed (from the file), file (the file changed on disk),
    # save (a save from outside the live editor), optimise (a suggestion applied), snapshot
    sa.Column("kind", sa.String(20)),
    # the editor tab it came from, or is for (an applied suggestion is that person's to undo)
    sa.Column("session", sa.String(64), nullable=True),
    sa.Column("actor_id", sa.String(40), nullable=True),
    sa.Column("actor", sa.String(320), nullable=True),
    sa.Column("via", sa.String(20), nullable=True),
    sa.Column("created_at", sa.Float),
    sa.Index("ix_collab_updates_room", "workspace_id", "flow_id", "id"),
)

# Comments on steps: a thread is its first comment and the replies to it. Kept here, not in
# the flow file.
flow_comments = sa.Table(
    "flow_comments",
    metadata,
    sa.Column("id", sa.String(40), primary_key=True),
    sa.Column("workspace_id", sa.String(40)),
    sa.Column("flow_id", sa.String(100)),
    sa.Column("step_id", sa.String(100)),
    # the thread's first comment (None for the first comment itself)
    sa.Column("thread_id", sa.String(40), nullable=True),
    sa.Column("body", sa.Text),
    sa.Column("author_id", sa.String(40), nullable=True),
    sa.Column("author", sa.String(320)),
    sa.Column("created_at", sa.Float),
    sa.Column("resolved_at", sa.Float, nullable=True),
    sa.Column("resolved_by", sa.String(320), nullable=True),
    sa.Index("ix_flow_comments_flow", "workspace_id", "flow_id"),
)

# ── the audit log (Phase 5.6c, migration 0004) ──────────────────────────────

# What people changed, newest last. Append-only: database triggers refuse UPDATE and DELETE
# (server/audit.py records it; docs/audit.md).
audit_log = sa.Table(
    "audit_log",
    metadata,
    sa.Column(
        "id",
        sa.BigInteger().with_variant(sa.Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    ),
    sa.Column("at", sa.Float, index=True),
    sa.Column("workspace_id", sa.String(40)),
    sa.Column("actor_id", sa.String(40), nullable=True, index=True),
    # how the person shows (name or email), kept as it was then
    sa.Column("actor", sa.String(320)),
    # session, key, local (sign-in off), trigger (a webhook), cli
    sa.Column("via", sa.String(20)),
    sa.Column("action", sa.String(60), index=True),
    sa.Column("target", sa.String(320), nullable=True, index=True),
    sa.Column("detail", sa.JSON),
    sa.Column("address", sa.String(100), nullable=True),
)

# Easy Chain 0.4.0 and earlier kept a schema number here; migrations replaced it.
meta = sa.Table(
    "easychain_meta",
    metadata,
    sa.Column("key", sa.String(40), primary_key=True),
    sa.Column("value", sa.String(200)),
)

ACTIVE = ("queued", "running")
FINISHED = ("ok", "error", "cancelled")
# What of a run its day's totals count: changing one of these takes the day out of them.
TALLIED = {"status", "duration_ms", "error", "flow_id", "flow_name", "environment", "created_at"}
# Postgres advisory locks (two-key form): one day's run totals (server/rollup.py).
ROLLUP_LOCK = 0x524F4C4C  # "ROLL"


def new_id() -> str:
    return uuid.uuid4().hex


def async_url(url: str) -> str:
    """The SQLAlchemy async driver URL for a sqlite:/// or postgresql:// URL."""
    if url.startswith("sqlite+aiosqlite://"):
        return url
    if url.startswith("sqlite://"):
        return "sqlite+aiosqlite://" + url[len("sqlite://") :]
    for prefix in ("postgresql+psycopg://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    raise ValueError(f"Unsupported database URL: {url}")


def checkpoint_url(url: str) -> str:
    """Where LangGraph keeps Save Points: a sibling SQLite file, or the same Postgres database.

    EASYCHAIN_SAVEPOINTS overrides it, e.g. ``python:my_package.backends:resources``.
    """
    import os

    if os.environ.get("EASYCHAIN_SAVEPOINTS"):
        return os.environ["EASYCHAIN_SAVEPOINTS"]
    if url.startswith("sqlite"):
        path = url.split(":///", 1)[1] if ":///" in url else url.split("://", 1)[1]
        file = Path(path)
        return "sqlite:///" + str(
            file.with_name(file.stem + ".savepoints" + (file.suffix or ".db"))
        )
    return url


def _row(row: Any) -> dict[str, Any] | None:
    return dict(row._mapping) if row is not None else None


def day_ceil(ts: float) -> float:
    """The start of the first whole UTC day from ``ts`` (``ts`` itself at midnight)."""
    start = day_start(ts)
    return start if start == ts else start + DAY


# What a day's model calls are added up by (call_totals), and what the spending page groups.
CALL_KEYS = (
    "kind",
    "flow_id",
    "flow_name",
    "environment",
    "user_id",
    "user_name",
    "provider",
    "model",
)
SPENDING_KEYS: dict[str, tuple[str, ...]] = {
    "flow": ("flow_id", "flow_name", "kind"),
    "person": ("user_id", "user_name"),
    "environment": ("environment",),
    "model": ("provider", "model"),
    "run": ("run_id", "kind", "flow_id", "flow_name", "environment", "user_name"),
    "total": (),
}
SPENDING_SUMS = ("calls", "cached", "errors", "unpriced", "input_tokens", "output_tokens")


def _add_spending(
    into: dict[tuple[Any, ...], dict[str, Any]], names: tuple[str, ...], row: dict[str, Any]
) -> None:
    """Add a group of model calls (from the calls or from daily totals) into ``into``."""
    if not row.get("calls"):
        return  # "total" of nothing
    key = tuple(row[n] for n in names)
    found = into.get(key)
    if found is None:
        found = into[key] = {
            **{n: row[n] for n in names},
            **{n: 0 for n in SPENDING_SUMS},
            "cost": 0.0,
            "first": row["first"],
            "last": row["last"],
        }
    else:
        found["first"] = min(found["first"], row["first"])
        found["last"] = max(found["last"], row["last"])
    for name in SPENDING_SUMS:
        found[name] += int(row[name] or 0)
    found["cost"] += float(row["cost"] or 0.0)


class Database:
    def __init__(self, url: str, engine: AsyncEngine):
        self.url = url
        self.engine = engine
        self.dialect = engine.dialect.name
        # Reads don't need SQLite's write lock.
        self.reader = engine.execution_options(easychain_read=True)
        # SQLite has one writer at a time; this keeps this process's writers in line.
        self._write_lock = asyncio.Lock() if self.dialect == "sqlite" else None
        # The migrations that ran when it connected.
        self.migrated: list[str] = []

    # ── setup ────────────────────────────────────────────────────────────────

    @classmethod
    async def connect(cls, url: str) -> Database:
        if url.startswith("sqlite"):
            path = url.split(":///", 1)[1] if ":///" in url else ""
            if path and path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_async_engine(async_url(url), pool_pre_ping=True)
        if engine.dialect.name == "sqlite":
            _sqlite_setup(engine)
        db = cls(url, engine)
        db.migrated = await db.create()
        return db

    async def create(self) -> list[str]:
        """Make or upgrade the tables (server/migrations). Processes that start together take
        turns: the first upgrades, the others find nothing left to do."""
        from . import migrations

        async with self.engine.begin() as conn:
            if self.dialect == "postgresql":
                await conn.execute(
                    sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": SCHEMA_LOCK}
                )
            ran = await conn.run_sync(migrations.upgrade)
        if ran:
            log.info("Upgraded the database: %s", "; ".join(ran))
        return ran

    async def close(self) -> None:
        await self.engine.dispose()

    def _tx(self) -> Any:
        return _Tx(self)

    async def _wake(self, conn: Any, channel: str, payload: str = "") -> None:
        """On Postgres, wake the other processes when this transaction commits (NOTIFY is
        delivered on commit, so they find what was written). SQLite has no such thing: there,
        other processes notice on their next poll."""
        if self.dialect == "postgresql":
            await conn.execute(
                sa.text("SELECT pg_notify(:channel, :payload)"),
                {"channel": channel, "payload": payload},
            )

    # ── flow versions ────────────────────────────────────────────────────────

    async def save_version(
        self, flow_id: str | None, bundle: dict[str, Any], note: str = ""
    ) -> str:
        workspace = context.current()
        digest = hashlib.sha256(
            json.dumps(bundle, sort_keys=True, default=str).encode()
        ).hexdigest()
        async with self._tx() as conn:
            query = sa.select(flow_versions.c.id).where(
                flow_versions.c.hash == digest, flow_versions.c.workspace_id == workspace
            )
            query = query.where(
                flow_versions.c.flow_id == flow_id if flow_id else flow_versions.c.flow_id.is_(None)
            )
            existing = (await conn.execute(query.limit(1))).scalar()
            if existing:
                return str(existing)
            version_id = new_id()
            await conn.execute(
                flow_versions.insert().values(
                    id=version_id,
                    workspace_id=workspace,
                    flow_id=flow_id,
                    name=bundle.get("spec", {}).get("name", ""),
                    hash=digest,
                    bundle=bundle,
                    note=note,
                    created_at=time.time(),
                )
            )
            return version_id

    async def get_version(self, version_id: str) -> dict[str, Any] | None:
        async with self.reader.connect() as conn:
            row = (
                await conn.execute(sa.select(flow_versions).where(flow_versions.c.id == version_id))
            ).first()
            return _row(row)

    async def list_versions(self, flow_id: str, limit: int = 50) -> list[dict[str, Any]]:
        cols = [c for c in flow_versions.c if c.name != "bundle"]
        async with self.reader.connect() as conn:
            rows = await conn.execute(
                sa.select(*cols)
                .where(
                    flow_versions.c.flow_id == flow_id,
                    flow_versions.c.workspace_id == context.current(),
                )
                .order_by(flow_versions.c.created_at.desc())
                .limit(limit)
            )
            return [dict(r._mapping) for r in rows]

    # ── runs and events ──────────────────────────────────────────────────────

    async def create_run(
        self,
        *,
        flow_id: str | None,
        flow_name: str,
        version_id: str,
        thread_id: str,
        inputs: dict[str, Any],
        options: dict[str, Any],
        action: str = "start",
        payload: dict[str, Any] | None = None,
        trigger: str = "manual",
        trigger_id: str | None = None,
        parent_run_id: str | None = None,
        flow_limit: int | None = None,
        run_id: str | None = None,
        environment: str | None = None,
        by: tuple[str | None, str] | None = None,
    ) -> str:
        run_id = run_id or new_id()
        now = time.time()
        by = by or context.person.get()
        async with self._tx() as conn:
            await conn.execute(
                runs.insert().values(
                    id=run_id,
                    workspace_id=context.current(),
                    flow_id=flow_id,
                    flow_name=flow_name,
                    environment=environment,
                    version_id=version_id,
                    thread_id=thread_id,
                    started_by=by[0] if by else None,
                    started_by_name=by[1] if by else None,
                    status="queued",
                    trigger=trigger,
                    trigger_id=trigger_id,
                    parent_run_id=parent_run_id,
                    inputs=inputs,
                    options=options,
                    created_at=now,
                )
            )
            await conn.execute(
                run_events.insert().values(
                    run_id=run_id,
                    type="run_queued",
                    data={
                        "type": "run_queued",
                        "run_id": run_id,
                        "thread_id": thread_id,
                        "ts": now * 1000,
                    },
                    ts=now,
                )
            )
            await self._enqueue(
                conn, run_id, action, payload or {}, thread_id, flow_id, flow_limit, now
            )
        return run_id

    async def enqueue(
        self,
        run_id: str,
        action: str,
        payload: dict[str, Any] | None = None,
        available_at: float | None = None,
    ) -> int:
        run = await self.get_run(run_id)
        if run is None:
            raise KeyError(run_id)
        now = time.time()
        async with self._tx() as conn:
            await self._lock_if_over(conn, run_id)
            changed = await conn.execute(
                runs.update()
                .where(runs.c.id == run_id)
                .values(status="queued", pending=None)
                .returning(runs.c.workspace_id, runs.c.created_at, runs.c.rolled_up)
            )
            await self._unless_rolled_up(conn, changed.first())
            await conn.execute(
                run_events.insert().values(
                    run_id=run_id,
                    type="run_queued",
                    data={
                        "type": "run_queued",
                        "run_id": run_id,
                        "action": action,
                        "ts": now * 1000,
                    },
                    ts=now,
                )
            )
            options = run.get("options") or {}
            return await self._enqueue(
                conn,
                run_id,
                action,
                payload or {},
                run["thread_id"],
                run["flow_id"],
                options.get("flow_limit"),
                available_at or now,
            )

    async def _enqueue(
        self,
        conn: Any,
        run_id: str,
        action: str,
        payload: dict[str, Any],
        thread_id: str,
        flow_id: str | None,
        flow_limit: int | None,
        available_at: float,
    ) -> int:
        result = await conn.execute(
            jobs.insert()
            .values(
                run_id=run_id,
                action=action,
                payload=payload,
                thread_id=thread_id,
                flow_id=flow_id,
                flow_limit=flow_limit,
                status="queued",
                attempts=0,
                cancel_requested=False,
                available_at=available_at,
                created_at=time.time(),
            )
            .returning(jobs.c.id)
        )
        await self._wake(conn, JOBS_CHANNEL)
        await self._wake(conn, EVENTS_CHANNEL, run_id)
        return int(result.scalar_one())

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        async with self.reader.connect() as conn:
            return _row((await conn.execute(sa.select(runs).where(runs.c.id == run_id))).first())

    async def list_runs(
        self,
        *,
        flow_id: str | None = None,
        thread_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        query = (
            sa.select(runs)
            .where(runs.c.workspace_id == context.current())
            .order_by(runs.c.created_at.desc())
            .limit(limit)
        )
        if flow_id:
            query = query.where(runs.c.flow_id == flow_id)
        if thread_id:
            query = query.where(runs.c.thread_id == thread_id)
        if status:
            query = query.where(runs.c.status.in_(status.split(",")))
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query)]

    async def list_threads(
        self, flow_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        last = sa.func.max(runs.c.created_at).label("last_at")
        query = (
            sa.select(runs.c.thread_id, runs.c.flow_id, sa.func.count().label("runs"), last)
            .where(runs.c.workspace_id == context.current())
            .group_by(runs.c.thread_id, runs.c.flow_id)
            .order_by(last.desc())
            .limit(limit)
        )
        if flow_id:
            query = query.where(runs.c.flow_id == flow_id)
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query)]

    async def thread_elsewhere(self, thread_id: str) -> bool:
        """Whether a conversation with this id belongs to another workspace."""
        query = sa.select(runs.c.id).where(
            runs.c.thread_id == thread_id, runs.c.workspace_id != context.current()
        )
        async with self.reader.connect() as conn:
            return (await conn.execute(query.limit(1))).first() is not None

    async def update_run(self, run_id: str, **values: Any) -> None:
        returned = (runs.c.workspace_id, runs.c.created_at, runs.c.rolled_up)
        async with self._tx() as conn:
            if TALLIED & values.keys():
                await self._lock_if_over(conn, run_id)
            moved = None
            if "created_at" in values:
                # It moves to another day: the one it leaves is the one to take out of the totals.
                moved = (
                    await conn.execute(
                        sa.select(*returned).where(runs.c.id == run_id).with_for_update()
                    )
                ).first()
                if moved is not None and moved.rolled_up:
                    values = {**values, "rolled_up": False}
            changed = await conn.execute(
                runs.update().where(runs.c.id == run_id).values(**values).returning(*returned)
            )
            if moved is not None:
                await self._unless_rolled_up(conn, moved)
            elif TALLIED & values.keys():
                await self._unless_rolled_up(conn, changed.first())

    async def add_events(self, run_id: str, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        now = time.time()
        rows = [{"run_id": run_id, "type": e.get("type", ""), "data": e, "ts": now} for e in events]
        async with self._tx() as conn:
            await conn.execute(run_events.insert(), rows)
            await self._wake(conn, EVENTS_CHANNEL, run_id)

    async def events_after(
        self, run_id: str, after: int = 0, limit: int = 1000, include_tokens: bool = True
    ) -> list[dict[str, Any]]:
        query = (
            sa.select(run_events.c.id, run_events.c.data)
            .where(run_events.c.run_id == run_id, run_events.c.id > after)
            .order_by(run_events.c.id)
            .limit(limit)
        )
        if not include_tokens:
            query = query.where(run_events.c.type != "token")
        async with self.reader.connect() as conn:
            return [{**r.data, "event_id": r.id} for r in await conn.execute(query)]

    async def end_event_id(self, run_id: str, status: str) -> int | None:
        """The id of the run_finished event that ends the run's latest part (since it was last
        queued) with this status, or None if it hasn't been written."""
        async with self.reader.connect() as conn:
            queued = (
                await conn.execute(
                    sa.select(sa.func.max(run_events.c.id)).where(
                        run_events.c.run_id == run_id, run_events.c.type == "run_queued"
                    )
                )
            ).scalar() or 0
            last = (
                await conn.execute(
                    sa.select(run_events.c.id, run_events.c.data)
                    .where(run_events.c.run_id == run_id, run_events.c.type == "run_finished")
                    .order_by(run_events.c.id.desc())
                    .limit(1)
                )
            ).first()
        if last is None or last.id < queued or (last.data or {}).get("status") != status:
            return None
        return int(last.id)

    async def drop_old_tokens(self, finished_before: float) -> None:
        """Token events are only for watching live; step_finished keeps the full text.

        They are dropped a while after a run ends, so late watchers still see them.
        """
        done = sa.select(runs.c.id).where(
            runs.c.finished_at.is_not(None), runs.c.finished_at < finished_before
        )
        async with self._tx() as conn:
            await conn.execute(
                run_events.delete().where(
                    run_events.c.type == "token", run_events.c.run_id.in_(done)
                )
            )

    # ── the job queue ────────────────────────────────────────────────────────

    async def lease(self, owner: str, lease_seconds: float = 30) -> dict[str, Any] | None:
        """Take the next job that may run now, or None.

        A job may run when its conversation (thread) has no other job running or waiting
        ahead of it, and its flow is under its limit of runs at once. Jobs whose worker
        stopped renewing the lease are taken over.
        """
        now = time.time()
        params = {"owner": owner, "now": now, "expires": now + lease_seconds}
        pick = """
            SELECT j.id FROM jobs j
            WHERE ((j.status = 'queued' AND j.available_at <= :now)
                   OR (j.status = 'leased' AND j.lease_expires < :now))
              AND NOT EXISTS (
                SELECT 1 FROM jobs b WHERE b.thread_id = j.thread_id AND b.id <> j.id
                  AND b.status = 'leased' AND b.lease_expires >= :now)
              AND NOT EXISTS (
                SELECT 1 FROM jobs e WHERE e.thread_id = j.thread_id AND e.id < j.id
                  AND e.status IN ('queued', 'leased'))
              AND (j.flow_limit IS NULL OR (
                SELECT count(*) FROM jobs c WHERE c.flow_id = j.flow_id
                  AND c.status = 'leased' AND c.lease_expires >= :now) < j.flow_limit)
              {lock}
            ORDER BY j.id
            LIMIT 1
            {skip}
        """
        if self.dialect == "postgresql":
            pick = pick.format(
                lock="AND pg_try_advisory_xact_lock(hashtext(j.thread_id))",
                skip="FOR UPDATE SKIP LOCKED",
            )
        else:
            pick = pick.format(lock="", skip="")
        sql = sa.text(
            f"""
            UPDATE jobs SET status = 'leased', lease_owner = :owner, lease_expires = :expires,
                attempts = attempts + 1
            WHERE id = ({pick})
            RETURNING id, run_id, action, payload, thread_id, flow_id, attempts, cancel_requested
            """
        )
        async with self._tx() as conn:
            row = (await conn.execute(sql, params)).first()
        if row is None:
            return None
        job = dict(row._mapping)
        if isinstance(job.get("payload"), str):
            job["payload"] = json.loads(job["payload"])
        return job

    async def heartbeat(self, job_id: int, owner: str, lease_seconds: float = 30) -> bool | None:
        """Renew a lease. Returns whether a cancel was asked for, or None if the lease was lost."""
        async with self._tx() as conn:
            row = (
                await conn.execute(
                    jobs.update()
                    .where(
                        jobs.c.id == job_id, jobs.c.lease_owner == owner, jobs.c.status == "leased"
                    )
                    .values(lease_expires=time.time() + lease_seconds)
                    .returning(jobs.c.cancel_requested)
                )
            ).first()
        return None if row is None else bool(row[0])

    async def finish_job(self, job_id: int, owner: str, status: str = "done") -> None:
        async with self._tx() as conn:
            await conn.execute(
                jobs.update()
                .where(jobs.c.id == job_id, jobs.c.lease_owner == owner)
                .values(status=status, finished_at=time.time(), lease_expires=None)
            )
            # The conversation's next job may run now.
            await self._wake(conn, JOBS_CHANNEL)

    # ── Knowledge Base documents ─────────────────────────────────────────────

    async def enqueue_ingest(
        self,
        kb_id: str,
        doc_id: str,
        source: dict[str, Any],
        data: bytes | None = None,
        name: str = "",
        content_type: str | None = None,
    ) -> int:
        """Queue a document for a worker to read, split and embed. ``source`` says what to read
        (``{"kind": "url", "url": …}``, ``{"kind": "text", …}``, or a file, whose bytes are
        kept in ``uploads`` until it has been read). One Knowledge Base's documents are read
        one at a time (their jobs share a thread)."""
        now = time.time()
        payload = {"kb_id": kb_id, "workspace": context.current(), **source}
        async with self._tx() as conn:
            if data is not None:
                upload_id = new_id()
                await conn.execute(
                    uploads.insert().values(
                        id=upload_id,
                        name=name[:300],
                        content_type=content_type,
                        size=len(data),
                        data=data,
                        created_at=now,
                    )
                )
                payload["upload_id"] = upload_id
            return await self._enqueue(
                conn, doc_id, "ingest", payload, f"kb:{kb_id}", None, None, now
            )

    # ── Test Runs (Phase 5.2, migration 0007) ────────────────────────────────

    async def create_test_run(
        self,
        flow_id: str,
        version_id: str,
        cases: list[dict[str, Any]],
        *,
        stand_in: bool,
        repeat: int,
        judge_model: str | None = None,
        created_by: str | None = None,
        environment: str | None = None,
    ) -> str:
        """Keep a Test Run and queue it for a worker (a ``test`` job)."""
        run_id = new_id()
        now = time.time()
        workspace = context.current()
        async with self._tx() as conn:
            await conn.execute(
                test_runs.insert().values(
                    id=run_id,
                    workspace_id=workspace,
                    flow_id=flow_id,
                    version_id=version_id,
                    status="queued",
                    stand_in=stand_in,
                    repeat=repeat,
                    judge_model=judge_model,
                    cases=cases,
                    done=0,
                    baseline=False,
                    created_by=created_by,
                    created_at=now,
                    environment=environment,
                )
            )
            await self._enqueue(
                conn,
                run_id,
                "test",
                {"workspace": workspace},
                f"test:{run_id}",
                None,
                None,
                now,
            )
        return run_id

    async def get_test_run(self, run_id: str) -> dict[str, Any] | None:
        async with self.reader.connect() as conn:
            row = (await conn.execute(sa.select(test_runs).where(test_runs.c.id == run_id))).first()
            return _row(row)

    async def list_test_runs(self, flow_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """The workspace's Test Runs of a flow, newest first (without their results)."""
        cols = [c for c in test_runs.c if c.name != "results"]
        query = (
            sa.select(*cols)
            .where(test_runs.c.flow_id == flow_id, test_runs.c.workspace_id == context.current())
            .order_by(test_runs.c.created_at.desc())
            .limit(limit)
        )
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query)]

    async def update_test_run(self, run_id: str, **values: Any) -> None:
        async with self._tx() as conn:
            await conn.execute(test_runs.update().where(test_runs.c.id == run_id).values(**values))

    async def set_baseline(self, run_id: str, flow_id: str) -> None:
        """Make this the flow's baseline (in its workspace); the one before stops being it."""
        async with self._tx() as conn:
            await conn.execute(
                test_runs.update()
                .where(
                    test_runs.c.flow_id == flow_id,
                    test_runs.c.workspace_id == context.current(),
                    test_runs.c.baseline.is_(True),
                )
                .values(baseline=False)
            )
            await conn.execute(
                test_runs.update().where(test_runs.c.id == run_id).values(baseline=True)
            )

    async def baseline_of(self, flow_id: str) -> dict[str, Any] | None:
        query = sa.select(test_runs).where(
            test_runs.c.flow_id == flow_id,
            test_runs.c.workspace_id == context.current(),
            test_runs.c.baseline.is_(True),
        )
        async with self.reader.connect() as conn:
            return _row((await conn.execute(query.limit(1))).first())

    async def keep_test_run(
        self,
        flow_id: str,
        version_id: str,
        cases: list[dict[str, Any]],
        results: list[dict[str, Any]],
        run_summary: dict[str, Any],
        *,
        stand_in: bool,
        repeat: int,
        judge_model: str | None = None,
        created_by: str | None = None,
    ) -> str:
        """Keep a Test Run that already ran (an optimisation's run of the current text), so it
        shows with the flow's other kept Test Runs."""
        run_id = new_id()
        now = time.time()
        async with self._tx() as conn:
            await conn.execute(
                test_runs.insert().values(
                    id=run_id,
                    workspace_id=context.current(),
                    flow_id=flow_id,
                    version_id=version_id,
                    status="done",
                    stand_in=stand_in,
                    repeat=repeat,
                    judge_model=judge_model,
                    cases=cases,
                    done=len(cases) * repeat,
                    results=results,
                    summary=run_summary,
                    baseline=False,
                    created_by=created_by,
                    created_at=now,
                    started_at=now,
                    finished_at=now,
                )
            )
        return run_id

    # ── optimisations (Phase 6.5, migration 0011) ────────────────────────────

    async def create_optimisation(
        self,
        flow_id: str,
        step_id: str,
        version_id: str,
        cases: list[dict[str, Any]],
        settings: dict[str, Any],
        *,
        total: int,
        created_by: str | None = None,
    ) -> str:
        """Keep an optimisation and queue it for a worker (an ``optimise`` job)."""
        opt_id = new_id()
        now = time.time()
        workspace = context.current()
        async with self._tx() as conn:
            await conn.execute(
                optimisations.insert().values(
                    id=opt_id,
                    workspace_id=workspace,
                    flow_id=flow_id,
                    step_id=step_id,
                    version_id=version_id,
                    status="queued",
                    settings=settings,
                    cases=cases,
                    done=0,
                    total=total,
                    created_by=created_by,
                    created_at=now,
                )
            )
            await self._enqueue(
                conn,
                opt_id,
                "optimise",
                {"workspace": workspace},
                f"optimise:{opt_id}",
                None,
                None,
                now,
            )
        return opt_id

    async def requeue_optimisation(self, opt_id: str, workspace: str) -> int:
        """Queue an optimisation again (its worker is stopping): the next one carries on."""
        async with self._tx() as conn:
            return await self._enqueue(
                conn,
                opt_id,
                "optimise",
                {"workspace": workspace},
                f"optimise:{opt_id}",
                None,
                None,
                time.time(),
            )

    async def get_optimisation(self, opt_id: str) -> dict[str, Any] | None:
        async with self.reader.connect() as conn:
            row = (
                await conn.execute(sa.select(optimisations).where(optimisations.c.id == opt_id))
            ).first()
            return _row(row)

    async def list_optimisations(self, flow_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """The workspace's optimisations of a flow, newest first (without their cases)."""
        cols = [c for c in optimisations.c if c.name != "cases"]
        query = (
            sa.select(*cols)
            .where(
                optimisations.c.flow_id == flow_id,
                optimisations.c.workspace_id == context.current(),
            )
            .order_by(optimisations.c.created_at.desc())
            .limit(limit)
        )
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query)]

    async def update_optimisation(self, opt_id: str, **values: Any) -> None:
        async with self._tx() as conn:
            await conn.execute(
                optimisations.update().where(optimisations.c.id == opt_id).values(**values)
            )

    async def cancel_optimisation(self, opt_id: str) -> str:
        """Stop an optimisation: a queued one stops now; a running one is told to stop (its
        worker keeps what it found). Returns its status; a finished one is left as it is."""
        now = time.time()
        async with self._tx() as conn:
            status = (
                await conn.execute(
                    sa.select(optimisations.c.status).where(optimisations.c.id == opt_id)
                )
            ).scalar()
            if status is None or status in ("done", "cancelled", "error"):
                return str(status or "cancelled")
            dropped = (
                await conn.execute(
                    jobs.update()
                    .where(jobs.c.run_id == opt_id, jobs.c.status == "queued")
                    .values(status="cancelled", finished_at=now)
                    .returning(jobs.c.id)
                )
            ).first()
            leased = (
                await conn.execute(
                    jobs.update()
                    .where(jobs.c.run_id == opt_id, jobs.c.status == "leased")
                    .values(cancel_requested=True)
                    .returning(jobs.c.id)
                )
            ).first()
            new = "cancelling" if leased is not None else "cancelled"
            if dropped is None and leased is None and status == "running":
                # Its worker is finishing it (another process): it says how it ended.
                return str(status)
            values: dict[str, Any] = {"status": new}
            if new == "cancelled":
                values["finished_at"] = now
            await conn.execute(
                optimisations.update().where(optimisations.c.id == opt_id).values(**values)
            )
            await self._wake(conn, JOBS_CHANNEL)
            return new

    # ── publishing (Phase 5.4, migration 0008) ───────────────────────────────

    async def publish(
        self,
        flow_id: str,
        environment: str,
        version_id: str,
        *,
        test_run_id: str | None = None,
        published_by: str | None = None,
    ) -> dict[str, Any]:
        """Pin a version to an environment; what was published there before is retired."""
        now = time.time()
        workspace = context.current()
        pub_id = new_id()
        async with self._tx() as conn:
            await conn.execute(
                publications.update()
                .where(
                    publications.c.workspace_id == workspace,
                    publications.c.flow_id == flow_id,
                    publications.c.environment == environment,
                    publications.c.retired_at.is_(None),
                )
                .values(retired_at=now)
            )
            await conn.execute(
                publications.insert().values(
                    id=pub_id,
                    workspace_id=workspace,
                    flow_id=flow_id,
                    environment=environment,
                    version_id=version_id,
                    test_run_id=test_run_id,
                    published_by=published_by,
                    published_at=now,
                )
            )
        return await self.publication(flow_id, environment) or {}

    async def publication(
        self, flow_id: str, environment: str, workspace: str | None = None
    ) -> dict[str, Any] | None:
        """What is published in an environment now (None: nothing)."""
        query = sa.select(publications).where(
            publications.c.workspace_id == (workspace or context.current()),
            publications.c.flow_id == flow_id,
            publications.c.environment == environment,
            publications.c.retired_at.is_(None),
        )
        async with self.reader.connect() as conn:
            return _row((await conn.execute(query.limit(1))).first())

    async def publications_of(self, flow_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Every time the flow was published, newest first."""
        query = (
            sa.select(publications)
            .where(
                publications.c.workspace_id == context.current(),
                publications.c.flow_id == flow_id,
            )
            .order_by(publications.c.published_at.desc())
            .limit(limit)
        )
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query)]

    async def unpublish(self, flow_id: str, environment: str) -> bool:
        async with self._tx() as conn:
            done = await conn.execute(
                publications.update()
                .where(
                    publications.c.workspace_id == context.current(),
                    publications.c.flow_id == flow_id,
                    publications.c.environment == environment,
                    publications.c.retired_at.is_(None),
                )
                .values(retired_at=time.time())
            )
        return bool(done.rowcount)

    async def create_access_key(self, **values: Any) -> None:
        async with self._tx() as conn:
            await conn.execute(
                access_keys.insert().values(
                    workspace_id=context.current(), created_at=time.time(), **values
                )
            )

    async def access_key(self, key_id: str) -> dict[str, Any] | None:
        async with self.reader.connect() as conn:
            row = (
                await conn.execute(sa.select(access_keys).where(access_keys.c.id == key_id))
            ).first()
        return _row(row)

    async def access_keys_of(self, flow_id: str) -> list[dict[str, Any]]:
        cols = [c for c in access_keys.c if c.name != "secret_hash"]
        query = (
            sa.select(*cols)
            .where(
                access_keys.c.workspace_id == context.current(),
                access_keys.c.flow_id == flow_id,
                access_keys.c.revoked_at.is_(None),
            )
            .order_by(access_keys.c.created_at)
        )
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query)]

    async def revoke_access_key(self, key_id: str) -> bool:
        async with self._tx() as conn:
            done = await conn.execute(
                access_keys.update()
                .where(
                    access_keys.c.id == key_id,
                    access_keys.c.workspace_id == context.current(),
                    access_keys.c.revoked_at.is_(None),
                )
                .values(revoked_at=time.time())
            )
        return bool(done.rowcount)

    async def touch_access_key(self, key_id: str) -> None:
        async with self._tx() as conn:
            await conn.execute(
                access_keys.update()
                .where(access_keys.c.id == key_id)
                .values(last_used_at=time.time())
            )

    async def count_use(self, key: str, now: float | None = None) -> int:
        """Count one request against ``key`` in this minute; the count so far (any process)."""
        minute = int((now or time.time()) // 60)
        sql = sa.text(
            "INSERT INTO key_usage (key_id, minute, count) VALUES (:key, :minute, 1) "
            "ON CONFLICT (key_id, minute) DO UPDATE SET count = key_usage.count + 1 "
            "RETURNING count"
        )
        async with self._tx() as conn:
            count = (await conn.execute(sql, {"key": key[:80], "minute": minute})).scalar()
            # Old minutes are of no use any more.
            await conn.execute(key_usage.delete().where(key_usage.c.minute < minute - 5))
        return int(count or 0)

    # ── the model gateway (Phase 5.5) ────────────────────────────────────────

    async def add_model_call(self, row: dict[str, Any]) -> None:
        async with self._tx() as conn:
            await conn.execute(model_calls.insert().values(**row))

    @staticmethod
    def _scope(query: Any, scope: str, table: sa.Table = model_calls) -> Any:
        """Model calls of a budget's scope: all of the workspace's, drafts' (no environment),
        or one environment's."""
        if scope == "drafts":
            return query.where(table.c.environment.is_(None))
        if scope != "workspace":
            return query.where(table.c.environment == scope)
        return query

    async def _call_spans(
        self, conn: Any, workspace_id: str, since: float, until: float | None = None
    ) -> tuple[list[Any] | None, list[Any]]:
        """How to read the model calls of [since, until): the whole days already rolled up
        from ``call_totals`` (None: none), the rest from ``model_calls``."""
        rolled = await self._mark(conn, f"calls:{workspace_id}")
        first = day_ceil(since)
        last = rolled if rolled is not None else first
        if until is not None:
            last = min(last, day_start(until))
        c = model_calls.c
        live = [c.workspace_id == workspace_id, c.at >= since]
        if until is not None:
            live.append(c.at < until)
        if last <= first:
            return None, live
        live.append(sa.or_(c.at < first, c.at >= last))
        t = call_totals.c
        return [t.workspace_id == workspace_id, t.day >= first, t.day < last], live

    async def spent(self, workspace_id: str, scope: str, since: float) -> float:
        """What the model calls of ``scope`` in the workspace cost since ``since``."""
        total = 0.0
        async with self._snapshot() as conn:
            rolled, live = await self._call_spans(conn, workspace_id, since)
            if rolled is not None:
                query = sa.select(sa.func.coalesce(sa.func.sum(call_totals.c.cost), 0.0)).where(
                    *rolled
                )
                query = self._scope(query, scope, call_totals)
                total += float((await conn.execute(query)).scalar() or 0.0)
            query = sa.select(sa.func.coalesce(sa.func.sum(model_calls.c.cost), 0.0)).where(*live)
            total += float((await conn.execute(self._scope(query, scope))).scalar() or 0.0)
        return total

    async def spending(
        self,
        workspace_id: str,
        *,
        since: float,
        until: float | None = None,
        by: str = "flow",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Model calls added up per flow, person, environment, model or run, the costliest
        first. Days already rolled up come from their daily totals; "run" reads the calls
        themselves (kept at least 31 days, longer than any period the page shows)."""
        names = SPENDING_KEYS[by]
        found: dict[tuple[Any, ...], dict[str, Any]] = {}
        c = model_calls.c

        def live_query(conditions: list[Any], top: bool) -> Any:
            keys = [c[n] for n in names]
            cost = sa.func.coalesce(sa.func.sum(c.cost), 0.0)
            query = (
                sa.select(
                    *keys,
                    sa.func.count().label("calls"),
                    sa.func.sum(sa.case((c.cached == sa.true(), 1), else_=0)).label("cached"),
                    sa.func.sum(sa.case((c.error.is_not(None), 1), else_=0)).label("errors"),
                    sa.func.sum(sa.case((c.cost.is_(None), 1), else_=0)).label("unpriced"),
                    sa.func.coalesce(sa.func.sum(c.input_tokens), 0).label("input_tokens"),
                    sa.func.coalesce(sa.func.sum(c.output_tokens), 0).label("output_tokens"),
                    cost.label("cost"),
                    sa.func.min(c.at).label("first"),
                    sa.func.max(c.at).label("last"),
                )
                .where(*conditions)
                .group_by(*keys)
            )
            if top:  # nothing to add to these: only the costliest are needed
                query = query.order_by(cost.desc(), sa.func.count().desc()).limit(limit)
            return query

        async with self._snapshot() as conn:
            if by == "run":
                live = [c.workspace_id == workspace_id, c.at >= since]
                if until is not None:
                    live.append(c.at < until)
                rolled = None
            else:
                rolled, live = await self._call_spans(conn, workspace_id, since, until)
            if rolled is not None:
                t = call_totals.c
                keys = [t[n] for n in names]
                query = (
                    sa.select(
                        *keys,
                        *(
                            sa.func.coalesce(sa.func.sum(t[n]), 0).label(n)
                            for n in ("calls", "cached", "errors", "unpriced")
                        ),
                        sa.func.coalesce(sa.func.sum(t.input_tokens), 0).label("input_tokens"),
                        sa.func.coalesce(sa.func.sum(t.output_tokens), 0).label("output_tokens"),
                        sa.func.coalesce(sa.func.sum(t.cost), 0.0).label("cost"),
                        sa.func.min(t.first_at).label("first"),
                        sa.func.max(t.last_at).label("last"),
                    )
                    .where(*rolled)
                    .group_by(*keys)
                )
                for row in await conn.execute(query):
                    _add_spending(found, names, dict(row._mapping))
            for row in await conn.execute(live_query(live, top=rolled is None)):
                _add_spending(found, names, dict(row._mapping))
        rows = sorted(found.values(), key=lambda r: (-r["cost"], -r["calls"]))
        return rows[:limit]

    async def dashboard_parts(
        self,
        workspace_id: str,
        *,
        since: float,
        now: float,
        flow_id: str | None = None,
        environment: str | None = None,
        limit: int = 100_000,
    ) -> dict[str, list[dict[str, Any]]]:
        """What the dashboard adds up (server/dashboard.py) from ``since`` (a day's start):
        ``run_rows`` and ``error_rows``, the daily totals of runs; ``runs``, the runs not in
        them (today's, those not over, those changed since); ``call_rows``, the tokens and
        cost of runs' model calls per day and flow. ``environment`` "drafts" is runs with
        none. Read at one moment, so a roll-up running meanwhile changes nothing."""

        def where(table: sa.Table) -> list[Any]:
            conditions = [table.c.workspace_id == workspace_id]
            if flow_id:
                conditions.append(table.c.flow_id == flow_id)
            if environment == "drafts":
                conditions.append(table.c.environment.is_(None))
            elif environment:
                conditions.append(table.c.environment == environment)
            return conditions

        def sums(table: sa.Table) -> list[Any]:
            return [
                sa.func.coalesce(sa.func.sum(table.c.input_tokens), 0).label("input_tokens"),
                sa.func.coalesce(sa.func.sum(table.c.output_tokens), 0).label("output_tokens"),
                sa.func.coalesce(sa.func.sum(table.c.cost), 0.0).label("cost"),
            ]

        r, t, c = runs.c, call_totals.c, model_calls.c
        async with self._snapshot() as conn:
            run_rows = await conn.execute(
                sa.select(run_totals).where(*where(run_totals), run_totals.c.day >= since)
            )
            error_rows = await conn.execute(
                sa.select(run_error_totals).where(
                    *where(run_error_totals), run_error_totals.c.day >= since
                )
            )
            found = {
                "run_rows": [dict(row._mapping) for row in run_rows],
                "error_rows": [dict(row._mapping) for row in error_rows],
                "call_rows": [],
            }
            live_runs = await conn.execute(
                sa.select(
                    r.id,
                    r.flow_id,
                    r.flow_name,
                    r.environment,
                    r.status,
                    r.created_at,
                    r.duration_ms,
                    r.error,
                )
                .where(*where(runs), r.created_at >= since, r.rolled_up == sa.false())
                .order_by(r.created_at.desc())
                .limit(limit)
            )
            found["runs"] = [dict(row._mapping) for row in live_runs]
            rolled = await self._mark(conn, f"calls:{workspace_id}")
            day = max(since, rolled) if rolled is not None else since
            if day > since:
                rows = await conn.execute(
                    sa.select(t.day, t.flow_id, *sums(call_totals))
                    .where(*where(call_totals), t.kind == "run", t.day >= since, t.day < day)
                    .group_by(t.day, t.flow_id)
                )
                found["call_rows"] += [dict(row._mapping) for row in rows]
            # The days not rolled up yet (usually today and yesterday), one at a time.
            while day <= now:
                rows = await conn.execute(
                    sa.select(c.flow_id, *sums(model_calls))
                    .where(*where(model_calls), c.kind == "run", c.at >= day, c.at < day + DAY)
                    .group_by(c.flow_id)
                )
                found["call_rows"] += [{"day": day, **dict(row._mapping)} for row in rows]
                day += DAY
        return found

    # ── daily totals (decision 6.5, server/rollup.py) ────────────────────────

    @contextlib.asynccontextmanager
    async def _snapshot(self) -> AsyncIterator[Any]:
        """Reads that all see the same moment, so daily totals and the rows not in them
        agree even while a roll-up commits (on Postgres, a REPEATABLE READ transaction; a
        SQLite read transaction already is one)."""
        if self.dialect == "postgresql":
            async with self.engine.connect() as conn:
                await conn.execution_options(isolation_level="REPEATABLE READ")
                async with conn.begin():
                    yield conn
        else:
            async with self.reader.connect() as conn:
                yield conn

    @staticmethod
    async def _mark(conn: Any, name: str, lock: bool = False) -> float | None:
        query = sa.select(rollup_marks.c.at).where(rollup_marks.c.name == name)
        if lock:
            query = query.with_for_update()
        value = (await conn.execute(query)).scalar()
        return None if value is None else float(value)

    async def calls_rolled_until(self, workspace_id: str) -> float | None:
        """Every day before this is in the workspace's call totals (None: no day yet)."""
        async with self.reader.connect() as conn:
            return await self._mark(conn, f"calls:{workspace_id}")

    async def workspace_ids(self) -> list[str]:
        async with self.reader.connect() as conn:
            found = {row[0] for row in await conn.execute(sa.select(workspaces.c.id))}
        return sorted(found | {"default"})

    async def _lock_day(self, conn: Any, workspace_id: str, day: float) -> None:
        """One writer at a time for a day's run totals (SQLite has one writer anyway)."""
        if self.dialect == "postgresql":
            await conn.execute(
                sa.text("SELECT pg_advisory_xact_lock(CAST(:space AS integer), hashtext(:key))"),
                {"space": ROLLUP_LOCK, "key": f"{workspace_id}:{int(day)}"},
            )

    async def _lock_if_over(self, conn: Any, run_id: str) -> None:
        """Before changing a run that is over (rolled up, or about to be), take its day's lock
        (on Postgres) in the order a roll-up takes them: the day, then its runs. Two changes to
        one day's runs then wait for each other rather than deadlock. A run still going can't
        be rolled up, so changing one (most changes) takes no lock."""
        if self.dialect != "postgresql":
            return
        r = runs.c
        found = (
            await conn.execute(
                sa.select(r.workspace_id, r.created_at, r.status, r.rolled_up).where(r.id == run_id)
            )
        ).first()
        if found is not None and (found.rolled_up or found.status in FINISHED):
            await self._lock_day(conn, found.workspace_id, day_start(found.created_at))

    async def _unless_rolled_up(self, conn: Any, run: Any) -> None:
        """A run that changed after it was rolled up takes its day out of the totals (all its
        runs are read as they are until the next roll-up adds them again)."""
        if run is not None and run.rolled_up:
            await self._unroll(conn, run.workspace_id, day_start(run.created_at))

    async def _unroll(self, conn: Any, workspace_id: str, day: float) -> None:
        await self._lock_day(conn, workspace_id, day)
        for table in (run_totals, run_error_totals):
            await conn.execute(
                table.delete().where(table.c.workspace_id == workspace_id, table.c.day == day)
            )
        r = runs.c
        await conn.execute(
            runs.update()
            .where(
                r.workspace_id == workspace_id,
                r.created_at >= day,
                r.created_at < day + DAY,
                r.rolled_up == sa.true(),
            )
            .values(rolled_up=False)
        )

    async def next_run_day(self, workspace_id: str, before: float) -> float | None:
        """The first day before ``before`` with runs that are over and not rolled up yet."""
        r = runs.c
        query = sa.select(sa.func.min(r.created_at)).where(
            r.workspace_id == workspace_id,
            r.rolled_up == sa.false(),
            r.status.in_(FINISHED),
            r.created_at < before,
        )
        async with self.reader.connect() as conn:
            found = (await conn.execute(query)).scalar()
        return None if found is None else day_start(found)

    async def roll_up_runs(self, workspace_id: str, day: float) -> int:
        """Add the day's runs that are over and not rolled up yet into its totals; returns
        how many. Each run is marked in the same transaction, so a run is added once however
        often (and by however many workers) this runs."""
        r = runs.c
        async with self._tx() as conn:
            await self._lock_day(conn, workspace_id, day)
            marked = await conn.execute(
                runs.update()
                .where(
                    r.workspace_id == workspace_id,
                    r.created_at >= day,
                    r.created_at < day + DAY,
                    r.status.in_(FINISHED),
                    r.rolled_up == sa.false(),
                )
                .values(rolled_up=True)
                .returning(
                    r.id,
                    r.flow_id,
                    r.flow_name,
                    r.environment,
                    r.status,
                    r.created_at,
                    r.duration_ms,
                    r.error,
                )
            )
            added = [dict(row._mapping) for row in marked]
            if not added:
                return 0
            new_rows, new_errors = tally(added)
            olds = {}
            for table in (run_totals, run_error_totals):
                rows = await conn.execute(
                    sa.select(table).where(table.c.workspace_id == workspace_id, table.c.day == day)
                )
                olds[table.name] = [dict(row._mapping) for row in rows]
                await conn.execute(
                    table.delete().where(table.c.workspace_id == workspace_id, table.c.day == day)
                )
            for table, rows in (
                (run_totals, merge_tallies(olds["run_totals"], new_rows)),
                (run_error_totals, merge_errors(olds["run_error_totals"], new_errors)),
            ):
                if not rows:
                    continue
                columns = [c.name for c in table.columns if c.name not in ("id", "workspace_id")]
                await conn.execute(
                    table.insert(),
                    [
                        {"workspace_id": workspace_id, **{n: row.get(n) for n in columns}}
                        for row in rows
                    ],
                )
        return len(added)

    async def roll_up_calls(
        self, workspace_id: str, before: float, max_days: int | None = None
    ) -> int:
        """Add up the model calls of each day before ``before`` (a day's start) that isn't in
        ``call_totals`` yet, oldest first; returns how many days had calls. The workspace's
        mark moves on in the same transaction, so a day is added once."""
        mark = f"calls:{workspace_id}"
        c = model_calls.c
        keys = [c[n] for n in CALL_KEYS]
        done = 0
        while max_days is None or done < max_days:
            async with self._tx() as conn:
                at = await self._mark(conn, mark, lock=True)
                if at is None:
                    first = (
                        await conn.execute(
                            sa.select(sa.func.min(c.at)).where(c.workspace_id == workspace_id)
                        )
                    ).scalar()
                    start = before if first is None else min(day_start(first), before)
                    await conn.execute(
                        sa.text(
                            "INSERT INTO rollup_marks (name, at) VALUES (:name, :at) "
                            "ON CONFLICT (name) DO NOTHING"
                        ),
                        {"name": mark, "at": start},
                    )
                    continue
                if at >= before:
                    return done
                # Skip days with no calls.
                following = (
                    await conn.execute(
                        sa.select(sa.func.min(c.at)).where(
                            c.workspace_id == workspace_id, c.at >= at
                        )
                    )
                ).scalar()
                day = before if following is None else max(at, day_start(following))
                if day >= before:
                    await conn.execute(
                        rollup_marks.update().where(rollup_marks.c.name == mark).values(at=before)
                    )
                    return done
                rows = await conn.execute(
                    sa.select(
                        *keys,
                        sa.func.count().label("calls"),
                        sa.func.sum(sa.case((c.cached == sa.true(), 1), else_=0)).label("cached"),
                        sa.func.sum(sa.case((c.error.is_not(None), 1), else_=0)).label("errors"),
                        sa.func.sum(sa.case((c.cost.is_(None), 1), else_=0)).label("unpriced"),
                        sa.func.coalesce(sa.func.sum(c.input_tokens), 0).label("input_tokens"),
                        sa.func.coalesce(sa.func.sum(c.output_tokens), 0).label("output_tokens"),
                        sa.func.coalesce(sa.func.sum(c.cost), 0.0).label("cost"),
                        sa.func.min(c.at).label("first_at"),
                        sa.func.max(c.at).label("last_at"),
                    )
                    .where(c.workspace_id == workspace_id, c.at >= day, c.at < day + DAY)
                    .group_by(*keys)
                )
                await conn.execute(
                    call_totals.insert(),
                    [
                        {
                            **dict(row._mapping),
                            "workspace_id": workspace_id,
                            "day": day,
                        }
                        for row in rows
                    ],
                )
                await conn.execute(
                    rollup_marks.update().where(rollup_marks.c.name == mark).values(at=day + DAY)
                )
                done += 1
        return done

    async def forget_calls(self, workspace_id: str, before: float, batch: int = 5000) -> int:
        """Delete the workspace's model calls from before ``before`` that are already in the
        daily totals (never one that isn't); returns how many."""
        c = model_calls.c
        gone = 0
        while True:
            async with self._tx() as conn:
                rolled = await self._mark(conn, f"calls:{workspace_id}")
                if rolled is None:
                    return gone
                upto = min(before, rolled)
                oldest = (
                    sa.select(c.id)
                    .where(c.workspace_id == workspace_id, c.at < upto)
                    .limit(batch)
                    .scalar_subquery()
                )
                result = await conn.execute(model_calls.delete().where(c.id.in_(oldest)))
                count = int(result.rowcount or 0)
            gone += count
            if count < batch:
                return gone

    async def claim_upkeep(self, now: float, every: float) -> bool:
        """Whether this process does the next upkeep pass: one process in ``every`` seconds,
        however many workers there are."""
        marks = rollup_marks.c
        async with self._tx() as conn:
            claimed = await conn.execute(
                rollup_marks.update()
                .where(marks.name == "upkeep", marks.at <= now)
                .values(at=now + every)
            )
            if claimed.rowcount:
                return True
            made = await conn.execute(
                sa.text(
                    "INSERT INTO rollup_marks (name, at) VALUES ('upkeep', :at) "
                    "ON CONFLICT (name) DO NOTHING"
                ),
                {"at": now + every},
            )
            return made.rowcount == 1

    async def model_calls_of(self, run_id: str, since: float = 0) -> list[dict[str, Any]]:
        """A run's model calls since ``since``, oldest first."""
        query = (
            sa.select(model_calls)
            .where(model_calls.c.run_id == run_id, model_calls.c.at >= since)
            .order_by(model_calls.c.at)
        )
        async with self.reader.connect() as conn:
            return [dict(row._mapping) for row in await conn.execute(query)]

    async def mark_alert(
        self, workspace_id: str, budget: str, period: str, level: int, spent: float, amount: float
    ) -> bool:
        """Note that an alert is sent; False if it was already (any process)."""
        sql = sa.text(
            "INSERT INTO budget_alerts (workspace_id, budget, period, level, spent, amount, at) "
            "VALUES (:ws, :budget, :period, :level, :spent, :amount, :at) ON CONFLICT DO NOTHING"
        )
        values = {
            "ws": workspace_id,
            "budget": budget,
            "period": period,
            "level": level,
            "spent": spent,
            "amount": amount,
            "at": time.time(),
        }
        async with self._tx() as conn:
            result = await conn.execute(sql, values)
            return result.rowcount == 1

    async def alerts(self, workspace_id: str, limit: int = 20) -> list[dict[str, Any]]:
        async with self.reader.connect() as conn:
            rows = await conn.execute(
                sa.select(budget_alerts)
                .where(budget_alerts.c.workspace_id == workspace_id)
                .order_by(budget_alerts.c.at.desc())
                .limit(limit)
            )
            return [dict(r._mapping) for r in rows]

    async def cache_get(self, key: str, now: float | None = None) -> str | None:
        query = sa.select(answer_cache.c.value).where(
            answer_cache.c.key == key, answer_cache.c.expires_at > (now or time.time())
        )
        async with self.reader.connect() as conn:
            return (await conn.execute(query)).scalar()

    async def cache_put(self, key: str, workspace_id: str, value: str, expires_at: float) -> None:
        now = time.time()
        sql = sa.text(
            'INSERT INTO answer_cache ("key", workspace_id, value, created_at, expires_at) '
            'VALUES (:key, :ws, :value, :now, :expires) ON CONFLICT ("key") DO UPDATE SET '
            "value = excluded.value, created_at = excluded.created_at, "
            "expires_at = excluded.expires_at"
        )
        values = {"key": key, "ws": workspace_id, "value": value, "now": now}
        async with self._tx() as conn:
            await conn.execute(sql, {**values, "expires": expires_at})
            # Answers past their time are of no use any more.
            await conn.execute(answer_cache.delete().where(answer_cache.c.expires_at < now))

    async def clear_cache(self, workspace_id: str) -> int:
        async with self._tx() as conn:
            result = await conn.execute(
                answer_cache.delete().where(answer_cache.c.workspace_id == workspace_id)
            )
            return int(result.rowcount or 0)

    async def get_upload(self, upload_id: str) -> dict[str, Any] | None:
        async with self.reader.connect() as conn:
            row = (await conn.execute(sa.select(uploads).where(uploads.c.id == upload_id))).first()
            return _row(row)

    async def delete_upload(self, upload_id: str) -> None:
        async with self._tx() as conn:
            await conn.execute(uploads.delete().where(uploads.c.id == upload_id))

    async def ingesting(self) -> set[str]:
        """The documents that have a reading job waiting or running."""
        async with self.reader.connect() as conn:
            rows = await conn.execute(
                sa.select(jobs.c.run_id).where(
                    jobs.c.action == "ingest", jobs.c.status.in_(("queued", "leased"))
                )
            )
            return {r[0] for r in rows}

    async def active_jobs(
        self, *, thread_id: str | None = None, run_id: str | None = None
    ) -> list[dict[str, Any]]:
        query = sa.select(jobs).where(jobs.c.status.in_(("queued", "leased")))
        if thread_id:
            query = query.where(jobs.c.thread_id == thread_id)
        if run_id:
            query = query.where(jobs.c.run_id == run_id)
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query.order_by(jobs.c.id))]

    async def request_cancel(self, run_id: str) -> str:
        """Stop a run: queued jobs are dropped, a running one is told to stop.

        Returns the run's new status: cancelled now, or cancelling (a worker will stop it).
        A run that has already finished is left as it is, and its status is returned.
        """
        now = time.time()
        async with self._tx() as conn:
            current = (
                await conn.execute(sa.select(runs.c.status).where(runs.c.id == run_id))
            ).scalar()
            if current is None or current in FINISHED:
                return str(current or "cancelled")
            await conn.execute(
                jobs.update()
                .where(jobs.c.run_id == run_id, jobs.c.status == "queued")
                .values(status="cancelled", finished_at=now)
            )
            leased = (
                await conn.execute(
                    jobs.update()
                    .where(jobs.c.run_id == run_id, jobs.c.status == "leased")
                    .values(cancel_requested=True)
                    .returning(jobs.c.id)
                )
            ).first()
            await conn.execute(
                inbox.update()
                .where(inbox.c.run_id == run_id, inbox.c.status == "open")
                .values(status="cancelled", answered_at=now)
            )
            if leased is not None:
                return "cancelling"
            stopped = (
                await conn.execute(
                    runs.update()
                    .where(runs.c.id == run_id, runs.c.status.notin_(FINISHED))
                    .values(status="cancelled", finished_at=now, pending=None)
                    .returning(runs.c.id)
                )
            ).first()
            if stopped is None:
                # It finished meanwhile (another process): its own end stays as it is.
                return str(
                    (
                        await conn.execute(sa.select(runs.c.status).where(runs.c.id == run_id))
                    ).scalar()
                )
            await conn.execute(
                run_events.insert().values(
                    run_id=run_id,
                    type="run_finished",
                    data={
                        "type": "run_finished",
                        "run_id": run_id,
                        "status": "cancelled",
                        "ts": now * 1000,
                    },
                    ts=now,
                )
            )
            await self._wake(conn, EVENTS_CHANNEL, run_id)
            return "cancelled"

    # ── the Inbox ────────────────────────────────────────────────────────────

    async def open_inbox_items(
        self, run: dict[str, Any], interrupts: list[dict[str, Any]]
    ) -> list[str]:
        ids = []
        now = time.time()
        async with self._tx() as conn:
            for intr in interrupts:
                existing = (
                    await conn.execute(
                        sa.select(inbox.c.id).where(
                            inbox.c.run_id == run["id"],
                            inbox.c.interrupt_id == intr["id"],
                            inbox.c.status == "open",
                        )
                    )
                ).scalar()
                if existing:
                    ids.append(str(existing))
                    continue
                item_id = new_id()
                await conn.execute(
                    inbox.insert().values(
                        id=item_id,
                        workspace_id=run.get("workspace_id") or context.current(),
                        run_id=run["id"],
                        thread_id=run["thread_id"],
                        flow_id=run["flow_id"],
                        flow_name=run["flow_name"],
                        step=intr.get("step") or "",
                        # Step names have no length limit; the column (on Postgres) does.
                        step_name=(intr.get("step_name") or intr.get("step") or "")[:200],
                        path=intr.get("path") or [],
                        interrupt_id=intr["id"],
                        request=intr.get("request") or {},
                        status="open",
                        created_at=now,
                    )
                )
                ids.append(item_id)
        return ids

    async def inbox_answers(self, run_id: str, interrupt_ids: list[str]) -> dict[str, Any]:
        """Answers already given for these waiting questions of a run ({interrupt_id: answer})."""
        if not interrupt_ids:
            return {}
        query = sa.select(inbox.c.interrupt_id, inbox.c.answer).where(
            inbox.c.run_id == run_id,
            inbox.c.status == "answered",
            inbox.c.interrupt_id.in_(interrupt_ids),
        )
        async with self.reader.connect() as conn:
            return {r.interrupt_id: r.answer for r in await conn.execute(query)}

    async def list_inbox(
        self, status: str | None = "open", limit: int = 200
    ) -> list[dict[str, Any]]:
        query = (
            sa.select(inbox)
            .where(inbox.c.workspace_id == context.current())
            .order_by(inbox.c.created_at.desc())
            .limit(limit)
        )
        if status:
            query = query.where(inbox.c.status == status)
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query)]

    async def get_inbox(self, item_id: str) -> dict[str, Any] | None:
        async with self.reader.connect() as conn:
            return _row((await conn.execute(sa.select(inbox).where(inbox.c.id == item_id))).first())

    async def answer_inbox(
        self, item_id: str, answer: Any, by: str | None = None
    ) -> dict[str, Any] | None:
        """Record an answer once; returns the item, or None if it was already closed."""
        async with self._tx() as conn:
            row = (
                await conn.execute(
                    inbox.update()
                    .where(inbox.c.id == item_id, inbox.c.status == "open")
                    .values(
                        status="answered", answer=answer, answered_by=by, answered_at=time.time()
                    )
                    .returning(*inbox.c)
                )
            ).first()
        return _row(row)

    # ── triggers ─────────────────────────────────────────────────────────────

    async def create_trigger(
        self,
        flow_id: str,
        kind: str,
        config: dict[str, Any],
        name: str = "",
        next_fire_at: float | None = None,
    ) -> dict[str, Any]:
        trigger_id = new_id()
        token = uuid.uuid4().hex + uuid.uuid4().hex[:8]
        async with self._tx() as conn:
            await conn.execute(
                triggers.insert().values(
                    id=trigger_id,
                    workspace_id=context.current(),
                    flow_id=flow_id,
                    kind=kind,
                    name=name,
                    config=config,
                    enabled=True,
                    token=token,
                    next_fire_at=next_fire_at,
                    created_at=time.time(),
                )
            )
        return await self.get_trigger(trigger_id)  # type: ignore[return-value]

    async def get_trigger(self, trigger_id: str) -> dict[str, Any] | None:
        async with self.reader.connect() as conn:
            return _row(
                (await conn.execute(sa.select(triggers).where(triggers.c.id == trigger_id))).first()
            )

    async def list_triggers(
        self, flow_id: str | None = None, kind: str | None = None
    ) -> list[dict[str, Any]]:
        query = (
            sa.select(triggers)
            .where(triggers.c.workspace_id == context.current())
            .order_by(triggers.c.created_at)
        )
        if flow_id:
            query = query.where(triggers.c.flow_id == flow_id)
        if kind:
            query = query.where(triggers.c.kind == kind)
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query)]

    async def update_trigger(self, trigger_id: str, **values: Any) -> None:
        async with self._tx() as conn:
            await conn.execute(
                triggers.update().where(triggers.c.id == trigger_id).values(**values)
            )

    async def delete_trigger(self, trigger_id: str) -> bool:
        async with self._tx() as conn:
            result = await conn.execute(triggers.delete().where(triggers.c.id == trigger_id))
            return bool(result.rowcount)

    async def due_schedules(self, now: float) -> list[dict[str, Any]]:
        async with self.reader.connect() as conn:
            rows = await conn.execute(
                sa.select(triggers).where(
                    triggers.c.kind.in_(("schedule", "email")),
                    triggers.c.enabled.is_(True),
                    triggers.c.next_fire_at.is_not(None),
                    triggers.c.next_fire_at <= now,
                )
            )
            return [dict(r._mapping) for r in rows]

    async def claim_schedule(
        self, trigger_id: str, expected: float, next_fire_at: float | None
    ) -> bool:
        """Move a schedule on; only one worker wins, so a schedule fires once."""
        async with self._tx() as conn:
            result = await conn.execute(
                triggers.update()
                .where(triggers.c.id == trigger_id, triggers.c.next_fire_at == expected)
                .values(next_fire_at=next_fire_at, last_fired_at=time.time())
            )
            return bool(result.rowcount)

    # ── settings ─────────────────────────────────────────────────────────────

    async def get_setting(self, key: str, default: Any = None) -> Any:
        async with self.reader.connect() as conn:
            value = (
                await conn.execute(sa.select(settings.c.value).where(settings.c.key == key))
            ).scalar()
        return default if value is None else value

    # ── the audit log ───────────────────────────────────────────────────────

    async def add_audit(self, **entry: Any) -> int:
        async with self._tx() as conn:
            done = await conn.execute(
                audit_log.insert().values(at=entry.pop("at", None) or time.time(), **entry)
            )
            return int(done.inserted_primary_key[0])

    async def list_audit(
        self,
        *,
        actor_id: str | None = None,
        action: str | None = None,
        target: str | None = None,
        since: float | None = None,
        before: int | None = None,
        limit: int = 100,
        workspace: str | None = None,
    ) -> list[dict[str, Any]]:
        """Newest first, of the workspace in hand (or ``workspace``). ``action`` may end in "."
        for a kind (``flow.``); ``before`` is an id."""
        query = sa.select(audit_log).where(
            audit_log.c.workspace_id == (workspace or context.current())
        )
        if actor_id:
            query = query.where(audit_log.c.actor_id == actor_id)
        if action:
            query = query.where(
                audit_log.c.action.startswith(action, autoescape=True)
                if action.endswith(".")
                else audit_log.c.action == action
            )
        if target:
            query = query.where(audit_log.c.target == target)
        if since is not None:
            query = query.where(audit_log.c.at >= since)
        if before is not None:
            query = query.where(audit_log.c.id < before)
        query = query.order_by(audit_log.c.id.desc()).limit(max(1, min(limit, 1000)))
        async with self.reader.connect() as conn:
            return [dict(r._mapping) for r in await conn.execute(query)]

    async def settings_starting(self, prefix: str) -> dict[str, Any]:
        async with self.reader.connect() as conn:
            rows = await conn.execute(
                sa.select(settings.c.key, settings.c.value).where(
                    settings.c.key.startswith(prefix, autoescape=True)
                )
            )
            return {r.key: r.value for r in rows}

    async def delete_setting(self, key: str) -> None:
        async with self._tx() as conn:
            await conn.execute(settings.delete().where(settings.c.key == key))

    async def set_setting(self, key: str, value: Any) -> None:
        async with self._tx() as conn:
            updated = await conn.execute(
                settings.update().where(settings.c.key == key).values(value=value)
            )
            if not updated.rowcount:
                await conn.execute(settings.insert().values(key=key, value=value))


class _Tx:
    """A write transaction (serialised within the process on SQLite)."""

    def __init__(self, db: Database):
        self.db = db
        self._cm: Any = None

    async def __aenter__(self) -> Any:
        if self.db._write_lock is not None:
            await self.db._write_lock.acquire()
        try:
            self._cm = self.db.engine.begin()
            return await self._cm.__aenter__()
        except BaseException:
            if self.db._write_lock is not None:
                self.db._write_lock.release()
            raise

    async def __aexit__(self, *exc: Any) -> None:
        try:
            await self._cm.__aexit__(*exc)
        finally:
            if self.db._write_lock is not None:
                self.db._write_lock.release()


def _sqlite_setup(engine: AsyncEngine) -> None:
    """WAL, a busy timeout, and BEGIN IMMEDIATE so writers from other processes queue up."""

    @event.listens_for(engine.sync_engine, "connect")
    def _connect(dbapi_connection: Any, record: Any) -> None:
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    @event.listens_for(engine.sync_engine, "begin")
    def _begin(conn: Any) -> None:
        read = conn.get_execution_options().get("easychain_read")
        conn.exec_driver_sql("BEGIN" if read else "BEGIN IMMEDIATE")
