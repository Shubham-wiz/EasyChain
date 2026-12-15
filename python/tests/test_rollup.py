"""Daily totals and how long model calls are kept (decision 6.5, server/rollup.py,
docs/dashboard.md, docs/gateway.md): migration 0010 upgrades a 0009 database with its data;
the roll-up adds each run and each day's model calls once, however often and however many
processes run it; the dashboard, the spending page and budgets show the same figures before
and after (and while runs change after their day was rolled up); old model calls are deleted
only once they are in the totals, per workspace, and runs never are; who may change how long
calls are kept."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from fastapi.testclient import TestClient

from easychain import current_workspace as context
from easychain.server import migrations, rollup
from easychain.server import worker as worker_module
from easychain.server.app import create_app
from easychain.server.dashboard import (
    DAY,
    EDGES,
    add_duration,
    bucket_of,
    dashboard_of,
    day_start,
    duration_percentile,
    merge_durations,
    summarise,
    window,
)
from easychain.server.db import (
    FINISHED,
    SPENDING_KEYS,
    Database,
    call_totals,
    model_calls,
    new_id,
    run_error_totals,
    run_events,
    run_totals,
    runs,
    workspaces,
)
from easychain.server.gateway_api import since_of

from . import pg
from .test_auth import PASSWORD, add_person, bearer, setup_owner, sign_in

NOW = 1_761_300_000.0  # Friday 24 October 2025, 10:00 UTC
TODAY = day_start(NOW)
SCOPES = ("workspace", "drafts", "dev", "staging", "production")


@pytest.fixture(scope="module")
def pg_base() -> Iterator[str | None]:
    if not pg.available():
        yield None
        return
    with pg.server() as base:
        yield base


@pytest.fixture(params=["sqlite", "postgres"])
def url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path / 'runs.db'}"
    base = request.getfixturevalue("pg_base")
    if base is None:
        pytest.skip("Postgres isn't available here")
    return pg.new_database(base)


# ── time to finish, in buckets ──────────────────────────────────────────────


def test_times_to_finish_are_kept_in_buckets_5_percent_wide():
    assert EDGES[0] == 1.0 and math.isclose(EDGES[1], 1.05)
    assert bucket_of(0) == "0" and bucket_of(1.0) == "1" and bucket_of(1.04) == "1"
    assert int(bucket_of(1e12)) == len(EDGES), "very long times go in the last bucket"
    few: dict[str, list[float]] = {}
    for ms in (500, 700, 1000, 3000):
        add_duration(few, ms)
    # One time a bucket: exact, as nearest rank over the times themselves.
    assert duration_percentile(few, 0.5) == 700 and duration_percentile(few, 0.95) == 3000
    many: dict[str, list[float]] = {}
    values = [1000 + 7 * i for i in range(500)]
    for ms in values:
        add_duration(many, ms)
    for share in (0.5, 0.95, 0.99):
        exact = sorted(values)[math.ceil(share * len(values)) - 1]
        assert abs(duration_percentile(many, share) - exact) <= 0.05 * exact
    # Added up in any order, the buckets are the same.
    one, other = {}, {}
    for ms in values[:200]:
        add_duration(one, ms)
    for ms in values[200:]:
        add_duration(other, ms)
    merged: dict[str, list[float]] = {}
    merge_durations(merged, other)
    merge_durations(merged, one)
    assert merged == many
    assert duration_percentile({}, 0.5) is None


# ── a workspace's history ───────────────────────────────────────────────────


class History:
    """Runs and model calls over the last 40 days, in two workspaces."""

    def __init__(self, db: Database, now: float = NOW):
        self.db, self.now, self.n = db, now, 0
        self.ids: dict[str, str] = {}

    def at(self, days_ago: int, hour: float) -> float:
        self.n += 1
        return day_start(self.now) - days_ago * DAY + hour * 3600 + self.n

    async def run(
        self,
        days_ago: int,
        *,
        flow: str | None = "a",
        name: str | None = "Support bot",
        status: str = "ok",
        ms: float | None = None,
        environment: str | None = None,
        error: dict | None = None,
        workspace: str = "default",
        hour: float = 1.0,
        tag: str | None = None,
    ) -> str:
        token = context.workspace.set(workspace)
        try:
            run_id = await self.db.create_run(
                flow_id=flow,
                flow_name=name or "",
                version_id="v",
                thread_id=new_id(),
                inputs={},
                options={},
                environment=environment,
            )
        finally:
            context.workspace.reset(token)
        created = self.at(days_ago, hour)
        values: dict[str, Any] = {"created_at": created, "status": status, "flow_name": name}
        if status in FINISHED:
            values["finished_at"] = created + 5
        if ms is not None:
            values["duration_ms"] = ms
        if error is not None:
            values["error"] = error
        await self.db.update_run(run_id, **values)
        if tag:
            self.ids[tag] = run_id
        return run_id

    async def call(
        self,
        days_ago: int,
        *,
        flow: str | None = "a",
        kind: str = "run",
        environment: str | None = None,
        cost: float | None = 0.01,
        tokens: tuple[int, int] = (100, 20),
        user: tuple[str | None, str | None] = ("u1", "Olive"),
        model: tuple[str, str] = ("openai", "gpt-4o-mini"),
        cached: bool = False,
        error: str | None = None,
        workspace: str = "default",
        hour: float = 2.0,
    ) -> None:
        await self.db.add_model_call(
            {
                "at": self.at(days_ago, hour),
                "workspace_id": workspace,
                "kind": kind,
                "run_id": f"r{self.n}",
                "flow_id": flow,
                "flow_name": {"a": "Support bot", "b": "Triage"}.get(flow or ""),
                "environment": environment,
                "user_id": user[0],
                "user_name": user[1],
                "step": "ask",
                "provider": model[0],
                "model": model[1],
                "input_tokens": tokens[0],
                "output_tokens": tokens[1],
                "cost": cost,
                "cached": cached,
                "error": error,
            }
        )

    async def workspace(self, workspace_id: str) -> None:
        async with self.db._tx() as conn:
            await conn.execute(
                workspaces.insert().values(id=workspace_id, name=workspace_id, created_at=self.now)
            )

    async def fill(self) -> None:
        await self.workspace("b")
        limited = {"kind": "rate_limit", "message": "OpenAI is limiting requests.", "step": "ask"}
        await self.run(40, ms=900)
        await self.call(40, cost=0.5)
        await self.run(20, flow="b", name="Triage", environment="production", ms=2000)
        await self.run(
            20,
            flow="b",
            name="Triage",
            environment="production",
            status="error",
            ms=150,
            error={"kind": "budget", "message": "The Production budget is used up."},
        )
        await self.call(20, flow="b", environment="production", cost=1.0, user=(None, "Key"))
        for ms in (1000, 1200, 5000):
            await self.run(5, ms=ms)
        await self.run(5, status="error", ms=400, error=limited, tag="error")
        await self.run(5, status="error", ms=450, error=limited, hour=3)
        await self.run(5, status="cancelled")
        await self.run(5, status="paused", tag="waiting")
        await self.run(5, status="queued")
        await self.run(5, flow=None, name=None, ms=300)
        await self.call(5, cost=None)
        await self.call(5, cached=True, cost=0.0, tokens=(0, 0))
        await self.call(5, error="Rate limited", cost=0.0, model=("openai", "gpt-4o"))
        await self.call(5, flow=None)
        for i in range(40):
            environment = ("dev", "staging")[i % 2]
            await self.run(3, ms=1000 + 50 * i + (i % 3), environment=environment)
            await self.call(3, environment=environment, cost=0.001 * (i + 1))
        await self.run(3, status="paused", tag="late", environment="dev")
        await self.call(2, kind="test_run", environment=None, cost=0.2)
        await self.call(4, kind="copilot", flow=None, cost=0.03, user=("u2", "Max"))
        await self.call(7, hour=12)  # inside the last 7 days by the clock, not a whole day
        await self.call(7, hour=8)
        await self.run(1, name="Support bot v2", ms=800)
        await self.run(
            1, name="Support bot v2", status="error", ms=90, error={"message": "Something else."}
        )
        await self.call(1, hour=23.5)
        await self.run(0, name="Support bot v2", ms=700, hour=1)
        await self.run(0, name="Support bot v2", status="running", hour=2)
        await self.call(0, hour=3)
        # Another workspace, whose rows never show in this one's figures.
        await self.run(5, workspace="b", ms=12345)
        await self.call(5, workspace="b", cost=7.0)
        await self.call(40, workspace="b", cost=9.0)


async def _rows(db: Database, table: sa.Table, workspace: str = "default") -> list[dict]:
    async with db.reader.connect() as conn:
        found = await conn.execute(sa.select(table).where(table.c.workspace_id == workspace))
        return [dict(r._mapping) for r in found]


def _keep(row: dict, flow_id: str | None, environment: str | None) -> bool:
    if flow_id and row.get("flow_id") != flow_id:
        return False
    if environment == "drafts":
        return row.get("environment") is None
    if environment:
        return row.get("environment") == environment
    return True


async def _figures(db: Database, now: float, truth: bool) -> dict:
    """Everything the dashboard, the spending page and budgets show: worked out from the
    runs and calls themselves (``truth``, as before daily totals), or as the server does."""
    every_run = await _rows(db, runs)
    every_call = await _rows(db, model_calls)
    out: dict[Any, Any] = {}
    for days in (7, 30, 90):
        for flow_id in (None, "a", "b"):
            for environment in (None, "drafts", "dev", "production"):
                key = ("dashboard", days, flow_id, environment)
                if not truth:
                    out[key] = await dashboard_of(
                        db,
                        "default",
                        days=days,
                        now=now,
                        flow_id=flow_id,
                        environment=environment,
                    )
                    continue
                since, _ = window(days, now)
                out[key] = summarise(
                    [
                        r
                        for r in every_run
                        if r["created_at"] >= since and _keep(r, flow_id, environment)
                    ],
                    [
                        c
                        for c in every_call
                        if c["kind"] == "run" and _keep(c, flow_id, environment)
                    ],
                    days=days,
                    now=now,
                )
    for period in ("today", "7d", "30d", "month"):
        since = since_of(period, now)
        for by in SPENDING_KEYS:
            key = ("spending", period, by)
            if truth:
                out[key] = _spending_truth(every_call, since, by)
            else:
                found = await db.spending("default", since=since, by=by)
                out[key] = {tuple(r[n] for n in SPENDING_KEYS[by]): r for r in found}
        for scope in SCOPES:
            key = ("spent", period, scope)
            if truth:
                out[key] = sum(
                    c["cost"] or 0.0
                    for c in every_call
                    if c["at"] >= since
                    and (scope == "workspace" or (c["environment"] or "drafts") == scope)
                )
            else:
                out[key] = await db.spent("default", scope, since)
    return out


def _spending_truth(calls: list[dict], since: float, by: str) -> dict:
    names = SPENDING_KEYS[by]
    found: dict[tuple, dict] = {}
    for c in calls:
        if c["at"] < since:
            continue
        key = tuple(c[n] for n in names)
        row = found.setdefault(
            key,
            {
                **{n: c[n] for n in names},
                **dict.fromkeys(("calls", "cached", "errors", "unpriced"), 0),
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": 0.0,
                "first": c["at"],
                "last": c["at"],
            },
        )
        row["calls"] += 1
        row["cached"] += int(bool(c["cached"]))
        row["errors"] += int(c["error"] is not None)
        row["unpriced"] += int(c["cost"] is None)
        row["input_tokens"] += c["input_tokens"]
        row["output_tokens"] += c["output_tokens"]
        row["cost"] += c["cost"] or 0.0
        row["first"], row["last"] = min(row["first"], c["at"]), max(row["last"], c["at"])
    return found


def _same(one: Any, other: Any, where: str = "") -> None:
    """Equal, with money added up in another order allowed to differ in its last digits."""
    if isinstance(one, dict) and isinstance(other, dict):
        assert one.keys() == other.keys(), (
            f"{where}: {sorted(map(str, one))} != {sorted(map(str, other))}"
        )
        for key in one:
            _same(one[key], other[key], f"{where}/{key}")
    elif isinstance(one, list) and isinstance(other, list):
        assert len(one) == len(other), f"{where}: {one} != {other}"
        for i, (a, b) in enumerate(zip(one, other, strict=True)):
            _same(a, b, f"{where}[{i}]")
    elif isinstance(one, float) or isinstance(other, float):
        assert one is not None and other is not None, f"{where}: {one} != {other}"
        assert math.isclose(one, other, rel_tol=1e-9, abs_tol=1e-9), f"{where}: {one} != {other}"
    else:
        assert one == other, f"{where}: {one} != {other}"


async def _shows_the_truth(db: Database, now: float = NOW) -> dict:
    shown = await _figures(db, now, truth=False)
    _same(await _figures(db, now, truth=True), shown)
    return shown


async def _totals(db: Database) -> dict[str, list]:
    """The daily totals as they are, without their ids (for comparing passes)."""
    out = {}
    for table in (run_totals, run_error_totals, call_totals):
        rows = [{k: v for k, v in r.items() if k != "id"} for r in await _rows(db, table)]
        out[table.name] = sorted(rows, key=repr)
    return out


async def _the_rollup_adds_each_run_and_call_once(url: str) -> None:
    db = await Database.connect(url)
    other = await Database.connect(url)  # another process
    try:
        history = History(db)
        await history.fill()
        before = await _shows_the_truth(db)
        seven = before[("dashboard", 7, None, None)]["totals"]
        assert (seven["runs"], seven["paused"], seven["running"]) == (54, 2, 2)
        assert seven["errors"] == 3 and seven["cancelled"] == 1
        flows = {f["flow_id"]: f for f in before[("dashboard", 7, None, None)]["flows"]}
        assert flows["a"]["flow"] == "Support bot v2", "the newest name of a flow"
        assert flows[None]["flow"] == "A flow given in full"

        # Two processes at once, and again: each run and each day's calls are added once.
        first, second = await asyncio.gather(rollup.upkeep(db, NOW), rollup.upkeep(other, NOW + 1))
        assert first["run_days"] + second["run_days"] >= 5
        assert first["call_days"] + second["call_days"] == 10, "8 days here, 2 in b"
        assert first["forgotten"] == second["forgotten"] == 0, "nothing is a year old"
        totals = await _totals(db)
        assert totals["run_totals"] and totals["call_totals"] and totals["run_error_totals"]
        assert sum(r["calls"] for r in totals["call_totals"]) == len(
            [c for c in await _rows(db, model_calls) if c["at"] < TODAY]
        )
        assert await rollup.upkeep(db, NOW) == {"run_days": 0, "call_days": 0, "forgotten": 0}
        for day in range(1, 41):
            assert await db.roll_up_runs("default", TODAY - day * DAY) == 0
        assert await db.roll_up_calls("default", TODAY) == 0
        assert await _totals(db) == totals
        assert await db.calls_rolled_until("default") == TODAY
        assert await db.calls_rolled_until("b") == TODAY

        # What is left to read live: today's runs and those not over.
        live = [r for r in await _rows(db, runs) if not r["rolled_up"]]
        assert sorted(r["status"] for r in live) == ["ok", "paused", "paused", "queued", "running"]
        after = await _shows_the_truth(db)
        _same(before, after)

        # A run carried on after its day was rolled up takes the day out of the totals...
        await db.enqueue(history.ids["error"], "continue")
        day5 = TODAY - 5 * DAY
        assert not [r for r in await _rows(db, run_totals) if r["day"] == day5]
        assert not [r for r in await _rows(db, run_error_totals) if r["day"] == day5]
        assert not [
            r
            for r in await _rows(db, runs)
            if r["rolled_up"] and day_start(r["created_at"]) == day5
        ]
        await _shows_the_truth(db)
        await db.update_run(history.ids["error"], status="ok", duration_ms=650.0)
        await _shows_the_truth(db)
        # ...one that finishes later is read as it is until it's added...
        late = history.ids["late"]
        await db.update_run(late, status="ok", duration_ms=2222.0, finished_at=NOW)
        assert [r for r in await _rows(db, run_totals) if r["day"] == TODAY - 3 * DAY]
        await _shows_the_truth(db)
        # ...and a change that isn't counted leaves the day as it was.
        await db.update_run(history.ids["waiting"], checkpoint_id="c1")
        ok_day3 = next(
            r
            for r in await _rows(db, runs)
            if r["rolled_up"] and day_start(r["created_at"]) == TODAY - 3 * DAY
        )
        await db.update_run(ok_day3["id"], checkpoint_id="c2")
        assert [r for r in await _rows(db, run_totals) if r["day"] == TODAY - 3 * DAY]
        # A run moved to another day takes the day it leaves out of the totals.
        await db.update_run(ok_day3["id"], created_at=TODAY - 2 * DAY + 60)
        assert not [r for r in await _rows(db, run_totals) if r["day"] == TODAY - 3 * DAY]
        moved = next(r for r in await _rows(db, runs) if r["id"] == ok_day3["id"])
        assert not moved["rolled_up"]
        await _shows_the_truth(db)

        # The next pass adds them again.
        again = await rollup.upkeep(other, NOW + 60)
        assert again["run_days"] == 3 and again["call_days"] == 0
        await _shows_the_truth(db)
        assert [r for r in await _rows(db, runs) if r["id"] == late][0]["rolled_up"]

        # The next day: yesterday's runs and calls are added, and the figures still agree.
        tomorrow = NOW + DAY
        later = History(db, tomorrow)
        await later.run(0, ms=1234, hour=1)
        await later.call(0, hour=1)
        before = await _figures(db, tomorrow, truth=False)
        _same(await _figures(db, tomorrow, truth=True), before)
        done = await rollup.upkeep(db, tomorrow)
        assert done["run_days"] == 1 and done["call_days"] == 1
        _same(before, await _shows_the_truth(db, tomorrow))
    finally:
        await other.close()
        await db.close()


async def test_the_rollup_adds_each_run_and_call_once(url: str):
    await _the_rollup_adds_each_run_and_call_once(url)


async def test_runs_changing_while_rolling_up_are_counted_once(url: str):
    # Three processes: two carry runs of a rolled-up day on and finish them, one rolls up.
    dbs = [await Database.connect(url) for _ in range(3)]
    try:
        history = History(dbs[0])
        await history.fill()
        await rollup.upkeep(dbs[0], NOW)
        day3 = [
            r["id"]
            for r in await _rows(dbs[0], runs)
            if r["rolled_up"] and day_start(r["created_at"]) == TODAY - 3 * DAY
        ]
        assert len(day3) == 40

        async def carry_on(db: Database, run_ids: list[str]) -> None:
            for run_id in run_ids:
                await db.enqueue(run_id, "continue")
                await db.update_run(run_id, status="error", duration_ms=99.0, error={})

        async def roll_up(db: Database) -> None:
            for _ in range(6):
                await rollup.upkeep(db, NOW)

        await asyncio.gather(
            carry_on(dbs[0], day3[:10]), carry_on(dbs[1], day3[10:20]), roll_up(dbs[2])
        )
        await _shows_the_truth(dbs[0])
        await rollup.upkeep(dbs[2], NOW)
        shown = await _shows_the_truth(dbs[0])
        assert shown[("dashboard", 7, "a", None)]["totals"]["errors"] == 3 + 20
        assert not [r for r in await _rows(dbs[0], runs) if r["id"] in day3 and not r["rolled_up"]]
    finally:
        for db in dbs:
            await db.close()


# ── keeping model calls ─────────────────────────────────────────────────────


async def test_old_model_calls_are_deleted_only_once_rolled_up(
    url: str, monkeypatch: pytest.MonkeyPatch
):
    db = await Database.connect(url)
    try:
        history = History(db)
        await history.fill()
        await history.workspace("c")
        await history.call(100, workspace="c")
        await history.call(45, workspace="c")
        runs_before = len(await _rows(db, runs)) + len(await _rows(db, runs, "b"))
        async with db.reader.connect() as conn:
            events_before = (await conn.execute(sa.select(sa.func.count(run_events.c.id)))).scalar()

        # Not rolled up yet: nothing is deleted, however old.
        assert await db.forget_calls("c", TODAY) == 0
        await db.roll_up_calls("c", TODAY - 50 * DAY)
        assert await db.forget_calls("c", TODAY) == 1, "only the day already rolled up"
        assert [day_start(c["at"]) for c in await _rows(db, model_calls, "c")] == [TODAY - 45 * DAY]

        # A year by default: nothing here is that old.
        assert (await rollup.upkeep(db, NOW))["forgotten"] == 0
        shown = await _figures(db, NOW, truth=False)
        # 31 days in this workspace: the calls of 40 days ago go; their totals stay.
        await db.set_setting("gateway", {"keep_calls_days": 31})
        assert (await rollup.upkeep(db, NOW))["forgotten"] == 1
        assert min(c["at"] for c in await _rows(db, model_calls)) >= TODAY - 31 * DAY
        assert len(await _rows(db, model_calls, "b")) == 2, "another workspace keeps its own"
        _same(shown, await _figures(db, NOW, truth=False))
        ninety = shown[("dashboard", 90, None, None)]["totals"]
        assert ninety["cost"] >= 0.5, "the dashboard still counts them"

        # The server's environment wins: 31 days everywhere.
        monkeypatch.setenv("EASYCHAIN_MODEL_CALLS_DAYS", "31")
        await db.set_setting("gateway@b", {"keep_calls_days": 0})
        assert (await rollup.upkeep(db, NOW))["forgotten"] == 2, "one in b, one in c"
        assert len(await _rows(db, model_calls, "b")) == 1
        assert await _rows(db, model_calls, "c") == []
        # 0 keeps them for ever; nonsense is ignored.
        monkeypatch.setenv("EASYCHAIN_MODEL_CALLS_DAYS", "0")
        assert (await rollup.upkeep(db, NOW + 400 * DAY))["forgotten"] == 0
        monkeypatch.setenv("EASYCHAIN_MODEL_CALLS_DAYS", "7")
        await db.set_setting("gateway", {"keep_calls_days": 0})
        assert (await rollup.upkeep(db, NOW + 400 * DAY))["forgotten"] == 0

        # Runs and their events are never deleted.
        assert len(await _rows(db, runs)) + len(await _rows(db, runs, "b")) == runs_before
        async with db.reader.connect() as conn:
            assert (
                await conn.execute(sa.select(sa.func.count(run_events.c.id)))
            ).scalar() == events_before
    finally:
        await db.close()


async def test_one_process_does_each_upkeep_pass(tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'runs.db'}"
    one, two = await Database.connect(url), await Database.connect(url)
    try:
        claims = await asyncio.gather(one.claim_upkeep(NOW, 600), two.claim_upkeep(NOW, 600))
        assert sorted(claims) == [False, True]
        assert not await one.claim_upkeep(NOW + 10, 600)
        assert await two.claim_upkeep(NOW + 601, 600)
        assert await rollup.upkeep_if_due(one, NOW + 700) is None
        assert await rollup.upkeep_if_due(one, NOW + 1300) == {
            "run_days": 0,
            "call_days": 0,
            "forgotten": 0,
        }
    finally:
        await one.close()
        await two.close()


async def test_one_process_does_each_upkeep_pass_on_postgres(pg_base: str | None):
    if pg_base is None:
        pytest.skip("Postgres isn't available here")
    url = pg.new_database(pg_base)
    one, two = await Database.connect(url), await Database.connect(url)
    try:
        for start in (NOW, NOW + 601):
            claims = await asyncio.gather(
                *(db.claim_upkeep(start, 600) for db in (one, two, one, two))
            )
            assert sorted(claims) == [False, False, False, True]
    finally:
        await one.close()
        await two.close()


# ── migration 0010 ──────────────────────────────────────────────────────────


async def test_a_0009_database_is_upgraded_with_its_data(url: str):
    engine = sa.create_engine(
        url.replace("postgresql://", "postgresql+psycopg://", 1)
        if url.startswith("postgresql")
        else url
    )
    created = NOW - 3 * DAY
    try:
        with engine.begin() as conn:
            command.upgrade(migrations.config(conn), "0009")
            conn.execute(
                sa.text(
                    "INSERT INTO runs (id, workspace_id, flow_id, flow_name, version_id, "
                    "thread_id, status, created_at, finished_at, duration_ms) VALUES "
                    "('r1', 'default', 'a', 'Support bot', 'v', 't', 'ok', :at, :end, 1500)"
                ),
                {"at": created, "end": created + 2},
            )
            conn.execute(
                sa.text(
                    "INSERT INTO model_calls (at, workspace_id, kind, run_id, flow_id, "
                    "input_tokens, output_tokens, cost, cached) VALUES "
                    "(:at, 'default', 'run', 'r1', 'a', 10, 5, 0.25, :no)"
                ),
                {"at": created + 1, "no": False},
            )
        with engine.begin() as conn:
            ran = migrations.upgrade(conn)
            # 0010 runs first (the migrations after it don't touch these tables).
            assert [m.split()[0] for m in ran][:1] == ["0010"]
            names = set(sa.inspect(conn).get_table_names())
            assert {"run_totals", "run_error_totals", "call_totals", "rollup_marks"} <= names
            row = conn.execute(sa.text("SELECT rolled_up, duration_ms FROM runs")).one()
            assert not row.rolled_up and row.duration_ms == 1500
    finally:
        engine.dispose()
    db = await Database.connect(url)
    try:
        assert db.migrated == []
        before = await dashboard_of(db, "default", days=7, now=NOW)
        assert before["totals"]["runs"] == 1 and before["totals"]["cost"] == 0.25
        assert await rollup.upkeep(db, NOW) == {"run_days": 1, "call_days": 1, "forgotten": 0}
        _same(before, await dashboard_of(db, "default", days=7, now=NOW))
    finally:
        await db.close()


# ── through the API ─────────────────────────────────────────────────────────


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    # No worker: the runs made up here have no flow to run.
    monkeypatch.setenv("EASYCHAIN_WORKER", "off")
    app = create_app(
        home=tmp_path / "home",
        workspace=tmp_path / "flows",
        static_dir=tmp_path / "no-web",
        worker_options={"poll": 0.05, "schedules": False},
    )
    with TestClient(app) as test_client:
        yield test_client


def test_the_dashboard_and_spending_pages_read_the_totals(client: TestClient):
    db = client.app.state.hub.db
    now = time.time()
    client.portal.call(History(db, now).fill)
    pages = [("/api/dashboard", {"days": d}) for d in (7, 30, 90)]
    pages += [("/api/dashboard", {"days": 30, "environment": "drafts", "flow_id": "a"})]
    pages += [
        ("/api/spending", {"period": p, "by": b})
        for p in ("7d", "month")
        for b in ("flow", "model")
    ]
    before = [client.get(page, params=params).json() for page, params in pages]
    budgets = client.get("/api/gateway").json()["budgets"]
    done = client.portal.call(rollup.upkeep, db)
    assert done["run_days"] >= 5 and done["call_days"] >= 7
    after = [client.get(page, params=params).json() for page, params in pages]
    for one, other in zip(before, after, strict=True):
        if "rows" in one:  # the spending page: the same rows, maybe in another order of ties
            one["rows"] = sorted(one.pop("rows"), key=lambda r: str(r["key"]) + r["label"])
            other["rows"] = sorted(other.pop("rows"), key=lambda r: str(r["key"]) + r["label"])
        _same(one, other)
    _same(budgets, client.get("/api/gateway").json()["budgets"])
    assert before[2]["totals"]["runs"] == 57


def test_the_worker_does_the_upkeep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    passes: list[Any] = []

    async def upkeep_if_due(db: Any) -> None:
        passes.append(db)

    monkeypatch.setattr(worker_module, "upkeep_if_due", upkeep_if_due)
    app = create_app(
        home=tmp_path / "home",
        workspace=tmp_path / "flows",
        static_dir=tmp_path / "no-web",
        worker_options={"poll": 0.05, "schedules": True},
    )
    with TestClient(app):
        for _ in range(100):
            if passes:
                break
            time.sleep(0.05)
    assert passes and passes[0] is app.state.hub.db


# ── the setting ─────────────────────────────────────────────────────────────


def test_owners_change_how_long_calls_are_kept_and_editors_see_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("EASYCHAIN_AUTH", "on")
    app = create_app(
        home=tmp_path / "home",
        workspace=tmp_path / "flows",
        static_dir=tmp_path / "no-web",
        worker_options={"poll": 0.05, "schedules": False},
    )
    with TestClient(app) as client:
        setup_owner(client)
        add_person(client, "ed@example.com", "editor")
        add_person(client, "vi@example.com", "viewer")
        keys = {}
        for email in ("ed@example.com", "vi@example.com"):
            assert sign_in(client, email) == 200
            keys[email] = client.post("/api/keys", json={}).json()["key"]
        assert sign_in(client, "owner@example.com", PASSWORD) == 200
        editor, viewer = bearer(keys["ed@example.com"]), bearer(keys["vi@example.com"])

        shown = client.get("/api/gateway").json()
        assert shown["settings"]["keep_calls_days"] == 365
        assert shown["keep_calls"] == {"days": 365, "source": "settings", "rolled_until": None}
        too_short = client.put("/api/gateway", json={"keep_calls_days": 10})
        assert too_short.status_code == 422
        assert "at least 31 days" in " ".join(too_short.json()["problems"])
        assert client.put("/api/gateway", json={"keep_calls_days": 90}).status_code == 200
        assert (
            client.put("/api/gateway", json={"keep_calls_days": 90}, headers=editor).status_code
            == 403
        )
        seen = client.get("/api/gateway", headers=editor)
        assert seen.status_code == 200 and seen.json()["keep_calls"]["days"] == 90
        assert client.get("/api/gateway", headers=viewer).status_code == 403
        assert (
            client.put("/api/gateway", json={"keep_calls_days": 0}).json()["keep_calls"]["days"]
            == 0
        )
        entry = client.get("/api/audit").json()["entries"][0]
        assert entry["action"] == "settings.gateway" and entry["detail"]["keep_calls_days"] == 0

        monkeypatch.setenv("EASYCHAIN_MODEL_CALLS_DAYS", "120")
        assert client.get("/api/gateway").json()["keep_calls"] == {
            "days": 120,
            "source": "environment",
            "rolled_until": None,
        }
        monkeypatch.setenv("EASYCHAIN_MODEL_CALLS_DAYS", "five")
        assert client.get("/api/gateway").json()["keep_calls"]["source"] == "settings"
