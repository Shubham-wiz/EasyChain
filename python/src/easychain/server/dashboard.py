"""The dashboard (Phase 5.7, docs/dashboard.md): runs, errors, latency, tokens and cost over
time, for a workspace, a flow or an environment.

Runs come from ``runs`` (when they started, how they ended, how long they took). Tokens and
cost come from ``model_calls`` (what the model gateway recorded for runs), so they match the
spending page. Days are UTC; every day of the window is in the series, empty or not.

**Daily totals** (decision 6.5). Past days are read from ``run_totals``,
``run_error_totals`` and ``call_totals`` (server/rollup.py fills them), and only the rest from
the runs and calls themselves. Both go through the same arithmetic here, so the figures are
the same before and after a day is rolled up:

- live runs are first added up (``tally``) into rows of the same shape as ``run_totals``;
- a time to finish is kept in a bucket 5% wide with its count and the shortest and longest
  time in it; p50 and p95 are read from the buckets of every day in the window (nearest rank,
  placed between the bucket's shortest and longest), so a percentile over many days needs no
  list of every run. It is exact when each bucket's runs took the same time (as with a few
  runs), and otherwise off by less than the bucket's width.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

DAY = 86400
WINDOWS = (7, 30, 90)
# Runs that have a time to finish.
FINISHED = ("ok", "error")

# The buckets for times to finish (ms): bucket i holds [EDGES[i-1], EDGES[i]). Made by
# repeated multiplication, which gives the same numbers on every machine (unlike log()).
RATIO = 1.05
EDGES: list[float] = []
_edge = 1.0
while _edge < 1e10:  # about four months
    EDGES.append(_edge)
    _edge *= RATIO

Durations = dict[str, list[float]]


def day_start(ts: float) -> float:
    return math.floor(ts / DAY) * DAY


def window(days: int, now: float) -> tuple[float, list[float]]:
    """The start of the window and the start of each of its days (today last)."""
    today = day_start(now)
    starts = [today - DAY * (days - 1 - i) for i in range(days)]
    return starts[0], starts


# ── times to finish, in buckets ─────────────────────────────────────────────


def bucket_of(ms: float) -> str:
    return str(bisect_right(EDGES, ms))


def add_duration(into: Durations, ms: float) -> None:
    key = bucket_of(ms)
    found = into.get(key)
    if found is None:
        into[key] = [1, ms, ms]
    else:
        found[0] += 1
        found[1] = min(found[1], ms)
        found[2] = max(found[2], ms)


def merge_durations(into: Durations, other: Durations | None) -> None:
    for key, (count, lowest, highest) in (other or {}).items():
        found = into.get(key)
        if found is None:
            into[key] = [count, lowest, highest]
        else:
            found[0] += count
            found[1] = min(found[1], lowest)
            found[2] = max(found[2], highest)


def duration_percentile(durations: Durations, share: float) -> float | None:
    """The nearest-rank percentile of bucketed times (None for none)."""
    total = sum(int(v[0]) for v in durations.values())
    if not total:
        return None
    rank = max(1, math.ceil(share * total))
    for key in sorted(durations, key=int):
        count, lowest, highest = durations[key]
        count = int(count)
        if rank <= count:
            if count == 1 or highest == lowest:
                return lowest
            return lowest + (highest - lowest) * (rank - 1) / (count - 1)
        rank -= count
    return None  # not reached


# ── adding up runs ──────────────────────────────────────────────────────────


def _error_of(run: dict[str, Any]) -> tuple[str, str, Any]:
    error = run.get("error") or {}
    if not isinstance(error, dict):
        error = {}
    message = str(error.get("message") or "The run failed.")[:200]
    step = error.get("step")
    return str(error.get("kind") or "error")[:60], message, str(step)[:100] if step else None


def _newer(at: float, tie: Any, than_at: float, than_tie: Any) -> bool:
    """Whether (at, tie) comes after (than_at, than_tie). The newest of many is then the same
    whichever order they are added up in (runs live, or rolled up a few at a time)."""
    return (at, str(tie or "")) > (than_at, str(than_tie or ""))


def tally(runs: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Runs added up per UTC day, flow and environment (rows shaped like ``run_totals``, with
    ``paused`` and ``running`` for runs not over yet), and their errors per day, flow,
    environment, kind and message (shaped like ``run_error_totals``)."""
    rows: dict[tuple[Any, ...], dict[str, Any]] = {}
    errors: dict[tuple[Any, ...], dict[str, Any]] = {}
    for run in runs:
        at = run.get("created_at") or 0.0
        day = day_start(at)
        key = (day, run.get("flow_id"), run.get("environment"))
        row = rows.get(key)
        if row is None:
            row = rows[key] = {
                "day": day,
                "flow_id": run.get("flow_id"),
                "environment": run.get("environment"),
                "flow_name": run.get("flow_name"),
                "last_at": at,
                "ok": 0,
                "errors": 0,
                "cancelled": 0,
                "paused": 0,
                "running": 0,
                "durations": {},
            }
        elif _newer(at, run.get("flow_name"), row["last_at"], row["flow_name"]):
            row.update(flow_name=run.get("flow_name"), last_at=at)
        status = run.get("status")
        if status == "ok":
            row["ok"] += 1
        elif status == "error":
            row["errors"] += 1
        elif status == "cancelled":
            row["cancelled"] += 1
        elif status == "paused":
            row["paused"] += 1
        else:
            row["running"] += 1
        if status in FINISHED and run.get("duration_ms") is not None:
            add_duration(row["durations"], float(run["duration_ms"]))
        if status == "error":
            kind, message, step = _error_of(run)
            found = errors.setdefault(
                (*key, kind, message),
                {
                    "day": day,
                    "flow_id": run.get("flow_id"),
                    "environment": run.get("environment"),
                    "kind": kind,
                    "message": message,
                    "count": 0,
                    "last_at": at,
                    "last_run_id": run.get("id"),
                    "step": step,
                },
            )
            found["count"] += 1
            if _newer(at, run.get("id"), found["last_at"], found["last_run_id"]):
                found.update(last_at=at, last_run_id=run.get("id"), step=step)
    return list(rows.values()), list(errors.values())


def merge_tallies(
    old: Iterable[dict[str, Any]], new: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Rows of one day added together per flow and environment (rolling up more runs into a
    day that already has totals)."""
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in [*old, *new]:
        key = (row["flow_id"], row["environment"])
        found = merged.get(key)
        if found is None:
            merged[key] = {**row, "durations": {}}
            merge_durations(merged[key]["durations"], row.get("durations"))
            continue
        for name in ("ok", "errors", "cancelled", "paused", "running"):
            found[name] = found.get(name, 0) + row.get(name, 0)
        merge_durations(found["durations"], row.get("durations"))
        if _newer(row["last_at"], row.get("flow_name"), found["last_at"], found.get("flow_name")):
            found.update(flow_name=row.get("flow_name"), last_at=row["last_at"])
    return list(merged.values())


def merge_errors(
    old: Iterable[dict[str, Any]], new: Iterable[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Error rows of one day added together per flow, environment, kind and message."""
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in [*old, *new]:
        key = (row["flow_id"], row["environment"], row["kind"], row["message"])
        found = merged.get(key)
        if found is None:
            merged[key] = dict(row)
            continue
        found["count"] += row["count"]
        if _newer(row["last_at"], row["last_run_id"], found["last_at"], found["last_run_id"]):
            found.update(last_at=row["last_at"], last_run_id=row["last_run_id"], step=row["step"])
    return list(merged.values())


# ── the dashboard ───────────────────────────────────────────────────────────


def _empty(start: float) -> dict[str, Any]:
    return {
        "day": datetime.fromtimestamp(start, UTC).strftime("%Y-%m-%d"),
        "start": start,
        "runs": 0,
        "ok": 0,
        "errors": 0,
        "paused": 0,
        "cancelled": 0,
        "running": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost": 0.0,
        "p50_ms": None,
        "p95_ms": None,
    }


COUNTS = ("ok", "errors", "paused", "cancelled", "running")


def _add_counts(into: dict[str, Any], row: dict[str, Any]) -> None:
    for name in COUNTS:
        count = int(row.get(name) or 0)
        into[name] += count
        into["runs"] += count


def calls_by_day(calls: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Model calls added up per UTC day and flow (shaped like the dashboard's call totals)."""
    rows: dict[tuple[Any, ...], dict[str, Any]] = {}
    for call in calls:
        day = day_start(call.get("at") or 0)
        row = rows.setdefault(
            (day, call.get("flow_id")),
            {
                "day": day,
                "flow_id": call.get("flow_id"),
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": 0.0,
            },
        )
        row["input_tokens"] += call.get("input_tokens") or 0
        row["output_tokens"] += call.get("output_tokens") or 0
        row["cost"] += call.get("cost") or 0.0
    return list(rows.values())


def summarise(
    runs: Iterable[dict[str, Any]] = (),
    calls: Iterable[dict[str, Any]] = (),
    *,
    days: int,
    now: float,
    run_rows: Iterable[dict[str, Any]] = (),
    error_rows: Iterable[dict[str, Any]] = (),
    call_rows: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """The totals, a series per day, each flow and the commonest errors.

    ``runs`` and ``calls`` are rows of ``runs`` and ``model_calls``; ``run_rows``,
    ``error_rows`` and ``call_rows`` are daily totals of others (never the same runs or calls
    twice)."""
    since, starts = window(days, now)
    live_rows, live_errors = tally(runs)
    series = [_empty(s) for s in starts]
    durations: list[Durations] = [{} for _ in starts]
    totals = _empty(since)
    all_durations: Durations = {}
    flows: dict[str, dict[str, Any]] = {}
    flow_durations: dict[str, Durations] = {}
    names: dict[str, tuple[float, str]] = {}

    def index_of(day: float) -> int | None:
        index = int((day - since) // DAY)
        return index if 0 <= index < days else None

    for row in [*run_rows, *live_rows]:
        index = index_of(row["day"])
        if index is None:
            continue
        _add_counts(series[index], row)
        _add_counts(totals, row)
        flow_key = row.get("flow_id") or "-"
        flow = flows.setdefault(
            flow_key,
            {
                "flow_id": row.get("flow_id"),
                "flow": "",
                "runs": 0,
                **{k: 0 for k in COUNTS},
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": 0.0,
                "p95_ms": None,
            },
        )
        _add_counts(flow, row)
        name = (row.get("last_at") or 0.0, row.get("flow_name") or "")
        if flow_key not in names or _newer(*name, *names[flow_key]):
            names[flow_key] = name
        merge_durations(durations[index], row.get("durations"))
        merge_durations(all_durations, row.get("durations"))
        merge_durations(flow_durations.setdefault(flow_key, {}), row.get("durations"))
    for key, flow in flows.items():
        flow["flow"] = names[key][1] or "A flow given in full"

    errors: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in [*error_rows, *live_errors]:
        if index_of(row["day"]) is None:
            continue
        flow_key = row.get("flow_id") or "-"
        key = (flow_key, row["kind"], row["message"])
        found = errors.get(key)
        if found is None:
            errors[key] = {
                "flow_id": row.get("flow_id"),
                "flow": flows[flow_key]["flow"] if flow_key in flows else "A flow given in full",
                "kind": row["kind"],
                "message": row["message"],
                "step": row.get("step"),
                "count": int(row["count"]),
                "last_at": row["last_at"],
                "last_run_id": row.get("last_run_id"),
            }
            continue
        found["count"] += int(row["count"])
        if _newer(row["last_at"], row.get("last_run_id"), found["last_at"], found["last_run_id"]):
            found.update(
                last_at=row["last_at"], last_run_id=row.get("last_run_id"), step=row.get("step")
            )

    for row in [*call_rows, *calls_by_day(calls)]:
        index = index_of(row["day"])
        if index is None:
            continue
        for into in (series[index], totals, flows.get(row.get("flow_id") or "-")):
            if into is None:
                continue
            into["input_tokens"] += int(row.get("input_tokens") or 0)
            into["output_tokens"] += int(row.get("output_tokens") or 0)
            into["cost"] += float(row.get("cost") or 0.0)

    for day, found in zip(series, durations, strict=True):
        day["p50_ms"] = duration_percentile(found, 0.5)
        day["p95_ms"] = duration_percentile(found, 0.95)
    totals["p50_ms"] = duration_percentile(all_durations, 0.5)
    totals["p95_ms"] = duration_percentile(all_durations, 0.95)
    finished = totals["ok"] + totals["errors"]
    totals["error_rate"] = totals["errors"] / finished if finished else None
    for key, flow in flows.items():
        flow["p95_ms"] = duration_percentile(flow_durations.get(key, {}), 0.95)
        done = flow["ok"] + flow["errors"]
        flow["error_rate"] = flow["errors"] / done if done else None
    for name in ("day", "start"):
        totals.pop(name)
    return {
        "days": days,
        "since": since,
        "totals": totals,
        "series": series,
        "flows": sorted(flows.values(), key=lambda f: (-f["runs"], f["flow"])),
        "errors": sorted(errors.values(), key=lambda e: (-e["count"], -e["last_at"]))[:10],
    }


async def dashboard_of(
    db: Any,
    workspace_id: str,
    *,
    days: int,
    now: float,
    flow_id: str | None = None,
    environment: str | None = None,
) -> dict[str, Any]:
    """The dashboard's figures: daily totals for the days rolled up, the runs and model calls
    themselves for the rest."""
    since, _ = window(days, now)
    parts = await db.dashboard_parts(
        workspace_id, since=since, now=now, flow_id=flow_id or None, environment=environment
    )
    return summarise(
        parts["runs"],
        days=days,
        now=now,
        run_rows=parts["run_rows"],
        error_rows=parts["error_rows"],
        call_rows=parts["call_rows"],
    )
