"""Daily totals, and how long model calls are kept (decision 6.5, docs/dashboard.md,
docs/gateway.md).

A worker that fires schedules also does the **upkeep**: every ten minutes one of them (they
claim the pass in the database, so it is one however many there are) goes through each
workspace and

1. adds the runs of past days that are over into ``run_totals`` and ``run_error_totals``,
   marking each run as it goes (``runs.rolled_up``), so a run is never added twice;
2. adds the model calls of each day that ended over an hour ago into ``call_totals``, moving
   the workspace's mark on in the same transaction, so a day is never added twice;
3. deletes model calls older than the workspace keeps them (``keep_calls_days`` in Settings →
   Model gateway, a year by default, or ``EASYCHAIN_MODEL_CALLS_DAYS``), and only those
   already in the daily totals.

Runs and their events are never deleted: they are the workspace's own records. A run changed
after it was added (carried on after an error, say) takes its whole day out of the totals in
the same transaction (db.py ``_unroll``), so the dashboard reads that day's runs themselves
until the next pass adds them again. The dashboard and the spending pages read the totals for
what they hold and the rows for the rest, and both go through the same arithmetic, so their
figures are the same before and after a roll-up.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .dashboard import DAY, day_start
from .gateway import keep_calls, load_by_key
from .spaces import setting_key

log = logging.getLogger("easychain.rollup")

# One upkeep pass every this many seconds, by one process.
EVERY = 600
# A day's model calls are added up this long after it ends (a call is recorded when it
# finishes; servers' clocks may differ a little).
GRACE = 3600
# At most this many days of each kind a workspace in one pass, so a pass stays short (a
# database upgraded with a year of calls catches up over a few passes).
DAYS_A_PASS = 60


async def keep_days_of(db: Any, workspace_id: str) -> int:
    """How many days the workspace keeps model calls (0: for ever)."""
    saved = await load_by_key(db, setting_key("gateway", workspace_id))
    return keep_calls(saved)[0]


async def roll_up_runs(db: Any, workspace_id: str, now: float, max_days: int | None = None) -> int:
    """Add the workspace's runs of past days that are over into the daily totals; returns
    how many days had some."""
    today = day_start(now)
    done = 0
    while max_days is None or done < max_days:
        day = await db.next_run_day(workspace_id, today)
        if day is None or not await db.roll_up_runs(workspace_id, day):
            break  # (nothing added: another process changed them meanwhile; next pass)
        done += 1
    return done


async def upkeep(db: Any, now: float | None = None, max_days: int | None = None) -> dict[str, int]:
    """One pass over every workspace (see the module's docstring). Safe to run in several
    processes at once, and to run again: nothing is added up twice."""
    now = time.time() if now is None else now
    done = {"run_days": 0, "call_days": 0, "forgotten": 0}
    for workspace_id in await db.workspace_ids():
        try:
            done["run_days"] += await roll_up_runs(db, workspace_id, now, max_days)
            done["call_days"] += await db.roll_up_calls(
                workspace_id, day_start(now - GRACE), max_days
            )
            days = await keep_days_of(db, workspace_id)
            if days:
                done["forgotten"] += await db.forget_calls(
                    workspace_id, day_start(now) - days * DAY
                )
        except Exception:
            log.exception("Rolling up workspace %s's runs and model calls failed", workspace_id)
    if any(done.values()):
        log.info(
            "Rolled up %(run_days)d days of runs and %(call_days)d of model calls; "
            "deleted %(forgotten)d old model calls",
            done,
        )
    return done


async def upkeep_if_due(db: Any, now: float | None = None) -> dict[str, int] | None:
    """Do a pass if it's due and no other process has claimed it (None if not)."""
    now = time.time() if now is None else now
    if not await db.claim_upkeep(now, EVERY):
        return None
    return await upkeep(db, now, max_days=DAYS_A_PASS)
