# Status

_Last updated: 2026-12-15 (Phase 6 in progress: 6.6, 6.1, 6.3, 6.5, 6.2 and model-call retention are done; 6.4 real-time collaboration is on the branch `wip/6.4-collaboration`, not yet tested or merged; the Phase 6 report is a draft)._

## In one paragraph

Phases 0 to 5 are built, tested and reported, and each met its "Done when". After Phase 3, a
full code review ([review.md](review.md)) was worked through, and Easy Chain runs on **Windows
as well as Linux** (decisions R.4, R.5). **Phase 4 (Autopilot and teams)** added:

- the **Code step sandbox**: a locked-down Docker container per call, with escape tests;
- the **Deep Agent** step and its **Helpers**: a to-do list, files kept with every Save Point,
  and sub-agents nested in the trace with their own tokens and cost;
- **Skills**: a library in the Agent Skills format, built into the generated code;
- three **agent team patterns** made of ordinary steps;
- the **describe-it copilot**;
- the **Research assistant** and **Inbox triage** templates, each passing a 10-case Test Set.

**Phase 5 (Platform)** turned it into a multi-user server: sign-in, roles, single sign-on,
workspaces and an audit log; Test Sets with every kind of check, kept Test Runs with baselines
and the `easychain eval` CI gate; environments and Publish (an API endpoint, a chat page and a
widget, with access keys and rate limits); the model gateway (budgets, caching, fallbacks,
spending); and the Dashboard with OpenTelemetry and LangSmith tracing. Its report is
[phase-5.md](../phases/phase-5.md).

**Phase 6 (Ecosystem)** is nearly done: the Helm chart and published images, the LangGraph.js
export, Import, prompt optimisation, the custom step registry and model-call retention are on
`main` with CI green. Real-time collaboration (6.4) is the last milestone; see "Pick up here".

All phases are summarised in [report.md](../report.md). Every step is marked in the README's
[build tracker](../../README.md#build-tracker), with known issues under *Fix later*
(decision 5.6).

## Pick up here

1. **Set up:** clone, `pnpm run setup`, then `pnpm lint` and `pnpm test` (Windows, macOS or
   Linux). Read [AGENTS.md](../../AGENTS.md), this page, [decisions.md](decisions.md) and the
   [Phase 5 report](../phases/phase-5.md).
2. **CI** runs on every push to `main`. If a run fails, its annotations name the failing tests;
   they are readable without admin rights:
   `curl -s https://api.github.com/repos/Shubham-wiz/EasyChain/check-runs/<job id>/annotations`
   (job ids: `…/actions/runs/<run id>/jobs`).
3. **Phase 6: only 6.4 real-time collaboration is left.** Everything else is on `main`
   (the README's build tracker shows each milestone). **6.4 is on the branch
   `wip/6.4-collaboration`** (3 commits on top of `main`: server side with `pycrdt` and
   migration 0013, editor side with Yjs, presence and comments, then docs). It has **not been
   reviewed or fully tested yet**. To carry on:
   1. `git fetch origin && git checkout -b collab origin/wip/6.4-collaboration`, then
      `pnpm run setup` (it adds `pycrdt` and `yjs`).
   2. Run the full checks: `pnpm lint`, `cd python && uv run pytest -q` (about 12 min),
      `pnpm --filter @easychain/web test`, and `pnpm e2e`. Fix what fails, and check the
      "Done when" #3 journey: two browser contexts editing one flow at once
      ([collaboration.md](../collaboration.md) describes the design).
   3. Merge it into `main` (`git checkout main && git merge --ff-only collab`, or rebase it
      onto `main` first if `main` moved), push, and watch CI.
   4. Record it: decision 6.13 in [decisions.md](decisions.md), the 6.4 line in the README's
      build tracker and its Fix later rows, this page and [state.yaml](state.yaml).
   5. Finish the **Phase 6 report** ([phase-6.md](../phases/phase-6.md), a draft): fill in the
      places marked `<!-- 6.4 … -->` and the final test counts, change its status line, then
      **stop for the owner's review**.
   6. Delete the branch afterwards: `git push origin --delete wip/6.4-collaboration`.

   **The owner's to do:** for the real-model check, install Ollama with a tool-calling model
   (`ollama pull qwen2.5:7b`) or add the model keys as repository secrets (decision 6.4).
4. **One review item is left on purpose** ([review.md](review.md)): before a release, run the
   agent templates' Test Sets with a real model (`--real-model`, or `--model` for a local one).
   With a local Gemma 3n, every template without agents passes; the agent templates need a
   model that can call tools (F51). The address filter for server-side fetches is done (5.6f).

## Phases

| Phase | Scope | State | Report |
|---|---|---|---|
| 0. Foundations | Monorepo, flow spec + JSON Schema, compiler, runtime, CLI, API server | Done | [phase-0-1.md](../phases/phase-0-1.md) |
| 1. Visual MVP | Canvas, step library, inspector, run panel, chat, export, templates | Done | [phase-0-1.md](../phases/phase-0-1.md) |
| 2. Real runtime | Flow Data, loops, parallel joins, For Each, Sub-flows, Jump, Ask a Human, Inbox, Save Points, time travel, workers, triggers, notifications | Done | [phase-2.md](../phases/phase-2.md) |
| 3. Agents and knowledge | Agent step + add-ons, MCP, OpenAPI import, structured output, Knowledge Base, memory, all providers | Done | [phase-3.md](../phases/phase-3.md) |
| Review fixes | Windows support; the findings of the 2026-10-04 review | Done (two items scheduled elsewhere, see review.md) | [review.md](review.md) |
| 4. Autopilot and teams | Deep Agents, Helpers, Skills, sandboxes, multi-agent patterns, describe-it copilot | Done | [phase-4.md](../phases/phase-4.md) |
| 5. Platform | Test Sets and Checks, Test Runs, CI gate, dashboards, tracing, model gateway, Publish, environments, roles, SSO, audit, workspaces | Done | [phase-5.md](../phases/phase-5.md) |
| 6. Ecosystem | LangGraph.js export, custom step registry, import, collaboration, prompt optimisation, Helm | **In progress** | plan in [ROADMAP.md](../ROADMAP.md#phase-6-ecosystem) |

`git log --oneline` lists every commit.

## Tests

| Suite | Result (2026-10-24, end of Phase 5) |
|---|---|
| Python on Linux (`pnpm test`, and CI) | 646 pass, with SQLite, Postgres (+ pgvector in CI) and Docker (the sandbox escape tests; skipped without Docker); compiler and steps coverage 94% |
| Python on Windows 11 (CI) | all pass |
| Web unit (vitest) | 114 passed |
| Client package (vitest) | 14 passed |
| Playwright e2e | 47 passed (Linux), three on a second server with sign-in on (sign-in, each role, single sign-on), one making and switching workspaces, one writing and running a Test Set case and comparing kept Test Runs with a baseline, one publishing a chat flow and chatting on its chat page, one where a budget stops a run and the spending page shows its cost, one reading the Dashboard and setting up tracing; the screenshot spec runs only with `SCREENSHOTS=1` |
| Template Test Sets | all 13 pass (`tests/test_templates.py`), with the stand-in AI and scripted turns; research-assistant 10/10, inbox-triage 10/10 |
| Lint | ruff check + format clean; tsc clean for web and client |

CI jobs: Python (Linux, Postgres + pgvector), Web, End-to-end (Playwright), Docker image and
Compose, **Windows** (Python suite, CLI and worker, web checks, the app serving its page), and
**Flows** (`easychain eval` over eight templates' Test Sets against their baselines). The
real-model workflow is started by hand and needs API keys as repository secrets.

## Next

1. ~~**5.8 Platform groundwork**~~ (done): database migrations (Alembic, `server/migrations/`),
   Knowledge Base documents read by workers from the job queue, and Postgres LISTEN/NOTIFY
   (`server/listen.py`).
2. **5.6 Users, roles, SSO, audit:**
   - Done: ~~5.6a, sign-in, people, roles on every endpoint and keys for scripts~~,
     ~~5.6b, the role-aware web app~~ ([people.md](../people.md)), and ~~5.6c, the audit
     log~~ ([audit.md](../audit.md)).
   - Done: ~~5.6f, the egress allow-list~~ ([network.md](../network.md)).
   - Done: ~~5.6e, single sign-on~~ ([sso.md](../sso.md)), tested against
     `easychain.testing.oidc_provider`.
   - Done: ~~5.6d, workspaces and per-workspace vaults~~ ([workspaces.md](../workspaces.md),
     decision 5.15). Secrets reach runs through a per-run layer over `os.environ`
     (`scoped_env.py`), which 5.4's environments will reuse (decision 5.13).
3. ~~**5.1, Test Sets editor and Checks**~~ (done): the Tests tab, `checks.py` (values, JSON
   schema, the run, the order of tool calls, budgets, the AI judge), and the Test Sets API
   ([testing.md](../testing.md), decision 5.16).
4. ~~**5.2, Test Runs and baselines**~~ (done): kept Test Runs on the job queue, repeats and
   flaky cases, a baseline per flow and the comparison with it (decision 5.17), and the manual
   real-model workflow.
5. ~~**5.3, the CI gate**~~ (done): `easychain eval` against baseline files in git, the GitHub
   Action, the Flows job in CI ([ci.md](../ci.md), decision 5.18).
6. ~~**5.4, environments and Publish**~~ (done): dev, staging and production with their own
   secrets and swaps, promotion through a passing Test Run in staging, access keys with rate
   limits, chat links with a hosted page and widget, `easychain publish` and `easychain
   deploy` ([publish.md](../publish.md), decision 5.19).
7. ~~**5.5, the model gateway**~~ (done): every model call recorded with its cost
   (`model_calls`), budgets per workspace, drafts and environment that alert and stop, cached
   answers, fallbacks, retries, smoothing, own prices, and spending per flow, person,
   environment, model and run ([gateway.md](../gateway.md), decision 5.20).
8. ~~**5.7, dashboards and tracing**~~ (done): the Dashboard (runs, failures, time to finish,
   tokens and cost per day, per flow and environment), OpenTelemetry traces (a span per run,
   step, tool call and model call) and LangSmith with the workspace's key
   ([dashboard.md](../dashboard.md), [tracing.md](../tracing.md), decision 5.21).
9. ~~**The Phase 5 report**~~ (done): [phase-5.md](../phases/phase-5.md).
10. ~~**The owner's review**~~ (done): the recommended answers (decisions 6.1–6.5).
11. **Now: Phase 6.**
    - ~~6.6 Helm chart and published images~~ (done): `deploy/helm/easychain`, installed on kind
      in CI with a flow run and an upgrade check ("Done when" #4); a Release workflow publishes
      the image and chart to ghcr.io on version tags ([kubernetes.md](../kubernetes.md)).
    - ~~Model-call records~~ (done, decision 6.5): kept a year, rolled up into daily totals.
    - ~~6.1 LangGraph.js export~~ (done, decision 6.10): `--target js`; all 13 templates pass
      their Test Sets in Node.js ("Done when" #1) ([export-js.md](../export-js.md)).
    - ~~6.3 Import~~ (done, decision 6.9): LangGraph Python (Easy Chain's own exports come back
      exactly), Langflow and Flowise JSON ([import.md](../import.md)).
    - ~~6.5 Prompt optimisation~~ (done, decision 6.11): Improve these instructions, scored on
      held-out cases and applied only by a click ([optimise.md](../optimise.md)).
    - ~~6.2 Custom step registry~~ (done, decision 6.12): a step made in one workspace installs
      into another and runs ("Done when" #2) ([custom-steps.md](../custom-steps.md)).
    - 6.4 Real-time collaboration: on the branch `wip/6.4-collaboration`, not yet tested or
      merged ("Done when" #3); see "Pick up here".

## GitHub

- `main` is on GitHub with the full history; CI runs on every push to `main` and on pull
  requests.
- The first branch, `claude/tender-fermat-4kj4k6`, which had the AI-attribution trailers, is
  deleted (decision R.3). Only `main` is left.
- Earlier pushes failed with HTTP 403 until the Claude GitHub App was given access to this repo;
  see lessons.md if it comes back.

## Known gaps carried forward

These are listed in full in the phase reports and review.md. The ones that matter next:

- Code steps run in the sandbox only where Docker is available (the check before a run warns
  otherwise). In Docker Compose, that takes the `docker-compose.sandbox.yml` overlay. Exported
  code runs Code steps in its own process.
- The copilot and the agent templates are tested with scripted model turns, not real models.
- Sign-in and roles are in (5.6a and 5.6b, [people.md](../people.md)). Sign-in is on when the
  server answers the network (Docker), and off for `easychain dev` on this computer. The web app
  shows each role what it can do. The audit log ([audit.md](../audit.md)) records every change.
  On a shared server, flows reach internal addresses only when an Owner allows them
  ([network.md](../network.md)). People can sign in with an OpenID Connect provider
  ([sso.md](../sso.md)). One server holds several workspaces, each with its own flows, runs,
  secrets and people ([workspaces.md](../workspaces.md)); without the sandbox, a Code step could
  still read another workspace's files (README Fix later F30).
- Knowledge Base documents are read by workers from the job queue (5.8); no OCR yet.
- Schema migrations are in place (Alembic, 5.8); every schema change needs one
  (`python/src/easychain/server/migrations/`).
- Between processes, events and jobs wake each other at once on Postgres (LISTEN/NOTIFY, 5.8); SQLite polls (up to 0.25 s).
- Real models are never called in CI. The template Test Sets run with the stand-in AI and
  scripted turns, so agent behaviour with real models must be checked by hand before a release.
