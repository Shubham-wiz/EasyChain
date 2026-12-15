# The dashboard

The **Dashboard** (on the home page, or `#/dashboard`) shows how a workspace's flows are
doing over time. Everyone who can see runs can see it, Viewers included.

## Filters

The filters above the dashboard apply to everything below them:

- the **period**: the last 7, 30 or 90 days;
- one **flow**, or every flow;
- one **environment**, or every environment. **Drafts** means runs of flows that aren't
  [published](publish.md).

Days are in UTC, and every day of the period is shown, even a day with no runs.

## What it shows

**Headline numbers:**

| Number | What it is |
|---|---|
| **Runs** | how many runs started in the period, and how many are waiting for someone |
| **Failed** | the share of finished runs that ended with an error |
| **Time to finish (p95)** | 95% of finished runs took at most this long. The note gives the median (p50). See [how they're worked out](#times-to-finish) |
| **Tokens** | tokens sent to and received from AI models, from the [model gateway](gateway.md) |
| **Cost** | what those model calls cost, from the same record as the spending page |

**Charts, one point per day:**

- **Runs a day.** Failed runs are in red; the rest (succeeded, waiting, stopped) are in gray.
- **Time to finish.** The p50 and p95 lines.
- **Tokens a day.**
- **Cost a day.**

To read a day, point at a chart, or focus it and use the arrow keys.

**Tables:**

- **Flows**: each flow's runs, failure rate, p95 time and cost.
- **Common errors**: the failures that happened most often, by flow and message, with when
  each last happened.
- **Each day, as a table**: every number in the charts.

**Where the numbers come from.**

- Runs, failures and times come from the runs themselves. A run that is waiting for someone
  counts as a run, but not as finished.
- Tokens and cost come from what the [model gateway](gateway.md) recorded for runs, so they
  match the spending page.
- Kept Test Runs, Test Sets run in the Tests tab and the copilot are not runs, so they are
  not on the dashboard. The spending page shows their cost.

## Daily totals

A busy workspace can have hundreds of thousands of runs and millions of model calls in 90
days. So the dashboard doesn't read them all each time. Past days are kept as **daily
totals** in the database, and the dashboard reads those, plus the runs and model calls that
aren't in them yet. The figures are the same either way.

**What goes into the totals.**

- **Runs that are over**, once their day (UTC) has ended. A run is over when it succeeded,
  failed or was stopped. Each day keeps, per flow and environment: how many runs succeeded,
  failed and were stopped, their times to finish, and the failures by message.
- **Model calls**, an hour after their day has ended. Each day keeps, per flow, environment,
  person and model: the calls, those answered from the cache, those that failed, those with
  no known price, the tokens and the cost.

**What is read as it is.** Today's runs and calls, runs still going or waiting for someone,
and runs that changed after their day was added up.

A run can change after its day was added up. It may be carried on after an error, or finish
an Ask a Human step days later. Then its whole day is taken out of the totals at once, and
that day's runs are read as they are. The next roll-up adds them again. So the figures are
never out of date.

**Who adds them up.** A worker does it every ten minutes: the one inside `easychain dev`, or
your `easychain worker` processes. With several workers, one of them does each turn. Workers
started with `--no-schedules` leave it to the others. Until a day is added up, the dashboard
reads that day's runs and calls as before. After upgrading, the first few passes add up the
history, 60 days at a time.

**Runs are never deleted.** They are your records: the totals are made from them, and a run
stays readable in Runs whatever its age. Model calls are kept a year by default, then only
their daily totals stay (see [the model gateway](gateway.md#how-long-model-calls-are-kept)).
The dashboard reads the totals, so its 90 days are complete whatever you keep.

### Times to finish

The median (p50) and p95 have to be worked out over many days, and a day's totals can't
keep every run's time. So each time to finish goes into a **bucket 5% wide**, which keeps how
many runs it holds and the shortest and longest of them. A percentile is read from the
buckets of every day in the period: the bucket that holds it, and a place between its
shortest and longest time.

- With few runs, each bucket holds one time, or the same time more than once. Then the
  figure is exact: the time of the run at that rank.
- With many runs, the figure is within the bucket, so it is off by less than 5%, and usually
  by much less.

Today's runs are worked out the same way, so the figures don't change when a day is added up.

## The API

```
GET /api/dashboard?days=7|30|90&flow_id=…&environment=drafts|dev|staging|production   (Viewers)
→ {days, since, totals, series: [{day, runs, ok, errors, paused, cancelled, running,
                                  p50_ms, p95_ms, input_tokens, output_tokens, cost}],
   flows: [...], errors: [...]}
```

To send runs to your own monitoring, see [tracing](tracing.md).
