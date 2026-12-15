# Easy Chain

**Draw your AI app, press Run, watch it think, ship it with one click.**

Easy Chain is an open-source, drag-and-drop builder for LLM apps and AI agents, made for
low-code builders: analysts, operations and product people, consultants. It is a visual layer
on top of the real LangChain stack, not a replacement for it. Every flow compiles to plain
LangGraph code. That same code runs when you press Run and is what you get when you export,
with no Easy Chain runtime required.

![The Easy Chain editor running a flow with a Decision](docs/images/editor-run.png)

> **Status: Phase 6 (Ecosystem), the last phase, is done** and waiting for review
> ([report](docs/phases/phase-6.md); [all phases in one report](docs/report.md)). Every step is
> marked in the [build tracker](#build-tracker), with known issues under [Fix later](#fix-later).
> Easy Chain is a multi-user server (sign-in, roles, workspaces, audit; Test Sets and a CI gate;
> Publish; a model gateway; dashboards and tracing), and now also exports **LangGraph.js**,
> imports **LangGraph, Langflow and Flowise** flows, suggests **better instructions** from Test
> Sets, shares **custom steps** between workspaces, lets **several people edit one flow at
> once**, and installs on **Kubernetes** with a Helm chart.

## Quick start

**With Docker (one command):**

```bash
docker compose up        # Postgres + API + a worker; open http://localhost:8000
docker compose up --scale worker=3   # more workers; stopping or killing one is safe
```

In Docker, people sign in. The first account (an Owner) needs the code that
`docker compose logs easychain` shows; then add your team under Settings → People
([docs/people.md](docs/people.md)). From source on your own computer, sign-in is off, as before.

**On Kubernetes** (the Helm chart; API, scalable workers, Postgres, optional ingress):

```bash
helm install easychain deploy/helm/easychain     # see docs/kubernetes.md
```

**From source** on Windows, macOS or Linux (needs [uv](https://docs.astral.sh/uv/) and
[pnpm](https://pnpm.io/), Node 20+):

```bash
pnpm run setup           # Python 3.12 environment + web dependencies
pnpm dev                 # API on :8000, web app on http://localhost:5173
```

`make install` and `make dev` do the same where `make` is installed. Windows notes are in
[docs/handover/environment.md](docs/handover/environment.md#windows).

Then pick a template and press **Try it**. No API key yet? Switch on the **stand-in AI** in the
Run panel to see the flow work with placeholder answers, or add your key under **Settings → Keys
and providers** (it is stored encrypted on your machine and never saved in flows or exports).
The *Support bot over docs*, *SQL analyst* and *Inbox triage* templates come with a sample help
centre and shop database, so they work straight away; the *Research assistant* reads the pages
you give it.

**From the command line:**

```bash
cd python
uv run easychain run ../examples/hello.flow.yaml -i question="What is LangGraph?" --stand-in
uv run easychain export ../examples/hello.flow.yaml -o hello/   # a standalone LangGraph project
uv run easychain worker --database-url postgresql://…           # a worker for a shared database
```

## What you get

### Phase 4: autopilot and teams

| | |
|---|---|
| **Deep Agent** | An agent for longer tasks (`create_deep_agent`): it plans with a to-do list, keeps notes and drafts in files, and hands sub-tasks to Helpers. The run panel shows the list and each file as they change. Files are kept with every Save Point, so they survive a crash and rewind with time travel. |
| **Helpers** | Specialists under a Deep Agent, each with its own role, model and tools. Their work nests under the task that started it in the trace, with its own tokens and cost. Approvals inside a Helper go to the Inbox. |
| **Skills** | A Skills library in the Agent Skills format (`SKILL.md` and its files): how to write a report, take notes, sort email. An agent reads a skill when its description fits the task, and the skills ship inside exports. |
| **Agent teams** | Supervisor, handoffs and plan-and-execute, made of ordinary steps (so they stay editable and export to plain LangGraph). Insert one from the step library, or start from a template. |
| **Code sandbox** | Code steps run in a locked-down Docker container per call (gVisor when installed): no host files, no network unless allowed, limits on memory, time and processes. Escape tests prove it. |
| **Copilot** | Describe a flow or a change in words. The proposal is checked before it is shown, previewed on the canvas, and you keep the changes you want: one undo step. Any model you have a key for. |
| **Templates** | *Research assistant* (a Deep Agent with a researcher and a reviewer) and *Inbox triage* (a supervisor; urgent email waits for a person), each with a 10-case Test Set. |

See [docs/steps/deep_agent.md](docs/steps/deep_agent.md), [docs/skills.md](docs/skills.md),
[docs/patterns.md](docs/patterns.md), [docs/sandbox.md](docs/sandbox.md) and
[docs/copilot.md](docs/copilot.md).

![A Deep Agent's run: its to-do list, a Helper's work nested under its task, and the report it wrote](docs/images/deep-agent.png)

### Phase 3: agents and knowledge

| | |
|---|---|
| **Agent step** | An AI that calls tools until it has an answer (`create_agent`). Any Web request, Code, Sub-flow, Knowledge Base search, Database query, MCP tool or Memory step becomes a tool: drag it onto the agent's **Tools** handle and describe it. Tool calls show live under the agent and in the trace. |
| **Add-ons** | Agent middleware behind toggles: **ask a person before** a tool runs (approve, edit or reject in the run panel or Inbox), call limits, retries, fallback models, summarising long chats, personal data filters, tool selection, a to-do list, long-term memory. |
| **Knowledge Bases** | Upload PDF, Word, HTML, Markdown, CSV or text, or add web pages; see how they split; search by meaning, words, or both (hybrid), with optional re-ranking. Answers cite `[1]` and the run panel links each citation to its passage, page and heading. pgvector on Postgres, SQLite locally. |
| **Structured replies** | A field builder for the AI Model and Agent: text, numbers, yes/no, choices, lists, nested groups. Replies are validated, retried when they don't fit, and each field can go straight into Flow Data. |
| **Tools from everywhere** | **MCP servers** (HTTP, or approved local commands) in Settings; **Import an API** from an OpenAPI description into typed Web request steps; a **Database query** step that is read-only unless you say otherwise; a **Memory** step to remember facts about a user, or keep a long chat short. |
| **14 model providers** | OpenAI, Anthropic, Ollama, Google Gemini and Vertex AI, AWS Bedrock, Azure OpenAI, Mistral, Groq, Together, Fireworks, OpenRouter, DeepSeek and xAI, plus eight embedding model families. |

See [docs/agents.md](docs/agents.md) and [docs/knowledge.md](docs/knowledge.md).

![An Agent with Database query tools](docs/images/agent.png)

![The Support bot answering with citations](docs/images/support-bot.png)

### Phase 2: a real runtime

| | |
|---|---|
| **Durable runs** | Runs, their events and Save Points live in SQLite (local) or Postgres. A queue hands runs to workers; if a worker dies, another carries the run on from its last Save Point. Finished steps never run again, and side effects (POST requests, Code marked *run at most once*) are remembered and carry an `Idempotency-Key`, so nothing is sent twice. |
| **Ask a Human and the Inbox** | A step that pauses the run until a person approves, edits, answers or picks an option, in the run panel or the **Inbox**, a minute or a week later. Notifications by webhook, Slack or email. |
| **Loops, branches and lists** | Round limits on Decisions, **Jump** (set data and pick the next step), parallel branches that **wait for all**, **For Each** with a concurrency limit, and **Sub-flows** (a flow as a step; double-click to open it). |
| **Per-step run policy** | Retries with backoff, time limits, a cache for repeated inputs. Flow settings for max rounds, parallelism, runs at once, and what happens when a chat gets a second message while busy. |
| **Flow Data panel** | Declare fields with types and update rules: replace, add to the list, add up, merge, or a custom Python `combine(old, new)`. |
| **Debugging** | Breakpoints before or after any step, **Save Points** with the Flow Data at each one, and **run again from here** with edited values (time travel). Stop a run and carry it on later. Runs keep going if you reload the page. |
| **Triggers and the API** | Start flows from a webhook, a schedule (cron with time zones), a file upload, or when another flow finishes. Follow any run over SSE (`Last-Event-ID` resumes) or a WebSocket, and use [`@easychain/client`](packages/client) with its React hook in your own app. |

See [docs/runs.md](docs/runs.md) for how runs, workers, the Inbox, triggers and the API work.

![A run waiting at an Ask a Human step](docs/images/ask-a-human.png)

### Phase 1: the visual builder

| | |
|---|---|
| **Canvas** | Drag steps from a searchable Step library, connect them, auto-layout, minimap, sticky notes, undo/redo, copy/paste across flows, keyboard shortcuts. Dropping a connection on empty canvas offers to add a step there. Invalid connections explain why. |
| **Inspector** | A form for every step, with tooltips and examples, **More options** for advanced settings, and a **Code** tab showing the LangGraph code each step compiles to. |
| **Checks before a run** | Missing inputs, misspelt `{variables}` ("Did you mean `{page}`?"), unreachable steps, loops with no way out, missing API keys. Each problem is pinned to a step, and many have a one-click fix. |
| **See it think** | The active step glows, tokens stream inside the AI step, data pulses along connections, Decisions highlight the exit they took, and each step shows its time, tokens and cost. Click any step in the trace to see what it read and saved. **Run Replay** plays a past run back on the canvas. |
| **Fail loudly and helpfully** | Errors appear on the step that failed, in plain words ("The web request got 404 Not Found from example.com"), with buttons such as **Add your API key** or **Try with the stand-in AI**. |
| **Chat and forms** | Chat flows get a chat panel that remembers the conversation; other flows get a form generated from their inputs. |
| **Export** | A zip with idiomatic, commented Python (`langgraph` + `langchain` only), `requirements.txt`, `langgraph.json` for `langgraph dev`, a `.env.example` listing every key, secret and connection the flow reads, and the flow file. |
| **Beginner and Pro modes** | Pro mode shows the LangChain/LangGraph term next to each name, advanced settings, step ids and Decision expressions. Light and dark themes. |

### The steps

| Easy Chain name | LangChain-stack term | What it does |
|---|---|---|
| Input | `START` + input schema | Where a run starts: form fields, or chat messages |
| Instructions | `ChatPromptTemplate` | A prompt with `{variables}` filled from Flow Data |
| AI Model | chat model via `init_chat_model` | Sends text or a prompt to a model; free text or fixed fields (`with_structured_output`) |
| Agent | `create_agent` + middleware | Calls tools (other steps, MCP servers) until it has an answer |
| Deep Agent | `create_deep_agent` (deepagents) | Plans, keeps files, follows skills and hands sub-tasks to Helpers |
| Helper | deepagents sub-agent | A specialist a Deep Agent hands tasks to, with its own role, tools and model |
| Web request | HTTP request tool | Fetches a page (as readable text) or calls an API |
| Code | Python function | `run(data)` returns the Flow Data fields to update |
| Decision | conditional edge | Picks an exit by rules, a safe expression, or by asking an AI; round limits for loops |
| For Each | `Send` (map-reduce) | Runs a step for every item of a list, side by side, and collects the results in order |
| Sub-flow | subgraph | Runs another flow as one step, with shared or mapped Flow Data |
| Jump | `Command(update, goto)` | Sets Flow Data and picks the next step in one move (Pro) |
| Ask a Human | `interrupt()` | Pauses until a person approves, edits, answers or chooses |
| Knowledge Base search | retriever (hybrid search) | Finds the passages that answer a question, numbered for citing |
| Memory | LangGraph store, `trim_messages` | Remembers facts about a user, or keeps a long chat short |
| Database query | SQL tool (SQLAlchemy) | Runs read-only SQL with safe parameters, or describes the tables |
| MCP tool | `langchain-mcp-adapters` | Calls a tool on a connected MCP server |
| Output | `END` + output schema | Chooses what a run returns |

Each has a docs page in [`docs/steps/`](docs/steps).

## How it works

```
 canvas (React Flow) ──► flow spec (YAML) ──► compiler ──► LangGraph Python ──► run (stream events)
                                                     └──────────────────────────► export (zip)
```

1. A flow is a **flow spec**: a readable YAML file ([format](docs/flow-spec.md),
   [JSON Schema](spec/flow.schema.json)), kept in a folder you can put in git.
2. The **compiler** turns it into a LangGraph module: Flow Data becomes a `TypedDict` state
   with reducers, steps become nodes, Decisions become conditional edges.
3. **Run** queues the run; a **worker** executes exactly that module with a Postgres or SQLite
   checkpointer, writing per-step events that the canvas (or your app) streams. **Export** writes
   the same module to a zip.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the details and the decisions behind them.

## Project layout

```
apps/web/            React + TypeScript web app (React Flow, Tailwind, Zustand, Monaco)
packages/client/     @easychain/client: TypeScript client and React hook for the runs API
python/              the `easychain` Python package: spec, compiler, runtime, API server, workers, CLI
  src/easychain/templates/   starter flows and their Test Sets
  tests/                     unit, golden, behaviour, server and export tests
spec/flow.schema.json        published JSON Schema for flow files
examples/                    example flows
docs/                        user guides, step pages, phase reports, roadmap, handover (index: docs/README.md)
```

## Development

```bash
pnpm test        # Python tests + web and client unit tests
pnpm e2e         # Playwright: build, run, debug, export, Ask a Human, Inbox, Save Points, triggers,
                 # agents and tool approval, Knowledge Bases and citations, MCP, API import,
                 # Deep Agents and Helpers, Skills, Inbox triage, the copilot, a11y
pnpm worker      # a separate worker process (run the server with EASYCHAIN_WORKER=off)
pnpm lint        # ruff + TypeScript
pnpm golden      # regenerate compiler golden files after an intended change
```

These run `scripts/tasks.mjs`, so they work the same on Windows, macOS and Linux (`make test`
and so on also work where `make` is installed). CI runs the tests on Linux and on Windows.

The end-to-end and template tests use a small fake OpenAI-compatible server
(`python -m easychain.testing.fake_openai`, with tool calls, structured replies and embeddings)
and a small MCP server (`python -m easychain.testing.mcp_server`), so nothing calls a paid API. The queue and crash
tests run on SQLite and, when Postgres is installed (or `EASYCHAIN_TEST_POSTGRES_URL` is set),
on Postgres too. See
[CONTRIBUTING.md](CONTRIBUTING.md) for adding a step type.

**Picking the project up?** Start with [AGENTS.md](AGENTS.md) and
[docs/handover](docs/handover/README.md): the current status, every decision made so far, the
traps already found, and how to set up a machine. Every document is listed in
[docs/README.md](docs/README.md); the plan for what's left is [docs/ROADMAP.md](docs/ROADMAP.md).

## Roadmap

The detailed plan, milestone by milestone, is in [docs/ROADMAP.md](docs/ROADMAP.md).

| Phase | Scope | Status |
|---|---|---|
| 0. Foundations | Monorepo, CI, Docker Compose, flow spec, compiler, CLI | ✅ Done |
| 1. Visual MVP | Canvas, Step library, inspector, Input / AI Model / Instructions / Action / Decision / Output, three providers, streaming chat, run trace, Python export | ✅ Done |
| 2. Real runtime | Flow Data panel and update rules, loops with guards, parallel branches, For Each, Sub-flows, Postgres Save Points, crash recovery, Ask a Human and Inbox, time travel, background runs, triggers | ✅ Done |
| 3. Agents and knowledge | Agent step and add-ons, MCP, OpenAPI import, structured output, Knowledge Base, memory, all providers | ✅ Done |
| 4. Autopilot and teams | Deep Agents, Helpers, Skills, sandboxes, multi-agent patterns, describe-it copilot | ✅ Done |
| 5. Platform | Test Sets and Checks, Test Runs, CI gate, dashboards, model gateway, Publish, environments, roles, SSO | 🚧 In progress |
| 6. Ecosystem | LangGraph.js export, custom module registry, import, collaboration, prompt optimisation, Helm | |

## Build tracker

Every step of the build, marked as it lands, so anything can be found and fixed later. It is
updated in the same commit as the work (decision 5.6). Each phase's report has the details.

✅ done · 🚧 in progress · ⬜ not started · ⚠️ done, with a known issue (see [Fix later](#fix-later))

### Phase 0: Foundations ✅ ([report](docs/phases/phase-0-1.md))

- [x] ✅ Monorepo (Python + web app), CI, Dockerfile, Docker Compose, Apache 2.0 licence
- [x] ✅ Flow spec v1: Pydantic models, YAML in and out, published JSON Schema
- [x] ✅ Compiler: analysis, checks before a run, LangGraph code generation, golden files
- [x] ✅ Runtime (in-memory Save Points at first) and the `easychain` command line
- [x] ✅ ARCHITECTURE.md

### Phase 1: Visual MVP ✅ ([report](docs/phases/phase-0-1.md))

- [x] ✅ Canvas: drag and drop, checked connections, quick-add, Decision exits, sticky notes, auto-layout, minimap, undo/redo, copy/paste, shortcuts
- [x] ✅ Steps: Input, Output, AI Model, Instructions, Web request, Code, Decision
- [x] ✅ Providers OpenAI, Anthropic, Ollama; the stand-in AI
- [x] ✅ Inspector forms, More options, Pro mode, per-step Code tab
- [x] ✅ Run panel: form or chat, live glow and tokens, time/token/cost badges, trace, plain errors with fixes, Run Replay
- [x] ✅ Export (zip with module, requirements, langgraph.json, .env.example, README)
- [x] ⚠️ Home, templates gallery, Settings, themes: phone and tablet layouts of the editor aren't tuned
- [x] ✅ Templates: Summarise a URL, Chat assistant, Reply to feedback, Smart summary (Test Sets 10–12 cases)
- [x] ⚠️ "A new user builds a flow in under 5 minutes": shown by a scripted test, not by real users

### Phase 2: Real runtime ✅ ([report](docs/phases/phase-2.md))

- [x] ✅ Flow Data panel and update rules (replace, add to the list, add up, merge, custom)
- [x] ✅ Loops with round limits; parallel branches that wait for all
- [x] ✅ For Each with a concurrency limit; Sub-flows; Jump
- [x] ✅ Ask a Human (approve, edit, answer, choose)
- [x] ✅ Run policy: retries, time limits, cache
- [x] ⚠️ Side effects at most once (Idempotency-Key): relies on the receiving service honouring the key in one crash case
- [x] ✅ Save Points in SQLite or Postgres; run database; table job queue with leases; `easychain worker`
- [x] ⚠️ Resume, continue, fork, breakpoints, stop: stopping a Code step mid-way lets it finish in the background
- [x] ✅ Events over SSE and WebSocket (between processes: about 2 ms on Postgres since 5.8; SQLite polls)
- [x] ✅ Inbox with notifications (webhook, Slack, email)
- [x] ⚠️ Triggers (webhook, schedule, upload, email, after another flow): no queue triggers (SQS, Kafka); email polls IMAP
- [x] ✅ Double texting rules for chat
- [x] ✅ Compose with Postgres and workers; `@easychain/client` and its React hook
- [x] ✅ Templates: Approval workflow, Summarise several pages

### Phase 3: Agents and knowledge ✅ ([report](docs/phases/phase-3.md))

- [x] ✅ Agent step, steps as tools, live tool calls
- [x] ✅ Add-ons (approvals, limits, retries, fallbacks, summarising, PII filters, to-do list, memory)
- [x] ✅ Structured replies (field builder, validation, retry, spread into Flow Data)
- [x] ⚠️ MCP client and MCP tool step: tools only (no prompts or resources), no OAuth, reconnects each run
- [x] ⚠️ Import an API (OpenAPI): optional query parameters aren't sent
- [x] ⚠️ Knowledge Bases: no OCR; one vector store (documents are read by workers since 5.8)
- [x] ✅ Knowledge Base search step, hybrid search, re-ranking, citations
- [x] ✅ Memory step; Database query step (read-only by default)
- [x] ⚠️ 14 model providers: prices known for listed models only
- [x] ✅ Templates: Support bot over docs, SQL analyst

### Code review and Windows ✅ ([review](docs/handover/review.md))

- [x] ✅ 13 "fix first" findings fixed, each with a test
- [x] ✅ Windows support, tested in CI on every push
- [x] ⚠️ One item left on purpose: real-model checks before a release (5.2). The egress allow-list is done (5.6f)

### Phase 4: Autopilot and teams ✅ ([report](docs/phases/phase-4.md))

- [x] ⚠️ 4.1 Code sandbox (Docker, gVisor when installed), escape tests: needs Docker; the Compose overlay gives the worker the Docker socket; exports run Code in-process
- [x] ⚠️ 4.2 Deep Agent step: very large files make every Save Point bigger
- [x] ✅ 4.3 Helpers (nested trace, tokens and cost per Helper, approvals in the Inbox)
- [x] ⚠️ 4.4 Skills library: scripts inside a skill aren't run (no shell)
- [x] ✅ 4.5 Agent team patterns: supervisor, handoffs, plan-and-execute
- [x] ⚠️ 4.6 Describe-it copilot: sends the whole flow each time; only checked with scripted replies in CI
- [x] ⚠️ 4.7 Templates Research assistant and Inbox triage: no web search tool; triage's customer lookup and ticket are stand-ins

### Phase 5: Platform ✅ ([report](docs/phases/phase-5.md))

**5.8 Platform groundwork** ✅

- [x] ✅ Database migrations (Alembic): a baseline for today's schema, existing databases upgraded in place, safe when several processes start at once, `easychain db status` / `upgrade`
- [x] ✅ Knowledge Base ingestion on the job queue: workers read documents, which survive restarts; files wait in the database, so workers need no shared disk
- [x] ✅ Postgres LISTEN/NOTIFY: events and jobs wake other processes in about 2 ms instead of up to 250 ms; polling stays as the fallback

**5.6 Users, roles, SSO, audit** ✅

- [x] ✅ 5.6a Local accounts and sign-in (on by default when the server answers the network); the first Owner with a code from the server's log; keys for scripts; `easychain users` / `keys`; People and Keys pages ([docs](docs/people.md))
- [x] ✅ 5.6a Roles (Owner, Editor, Runner, Viewer) enforced on every endpoint, with a test that fails for an undeclared one
- [x] ✅ 5.6b Role-aware web app: a view-only editor for Viewers and Runners, Runners run saved flows and answer the Inbox, Editors see server settings read-only; a Playwright journey per role
- [x] ✅ 5.6c Audit log: every change with who, when and what (a test fails for a change that isn't recorded); append-only in the database; Settings → Audit log, `GET /api/audit`, `easychain audit` ([docs](docs/audit.md)). Publishing joins it in 5.4
- [x] ✅ 5.6d Workspaces and per-workspace vaults: flows, runs, Inbox, triggers, Knowledge Bases, skills, settings, secrets, long-term memory, people and the audit log kept apart; roles per workspace; secrets reach runs through a per-run layer over `os.environ`, never exported into the process; a workspace menu and Settings → Workspaces; `easychain workspaces` ([docs](docs/workspaces.md))
- [x] ✅ 5.6e Single sign-on (OpenID Connect, PKCE, ID tokens checked), tested against a local test provider; new people get a role by domain; Settings → Single sign-on; setup for Okta, Google and Entra ([docs](docs/sso.md))
- [x] ✅ 5.6f Egress allow-list: a shared server reaches public sites, and internal addresses only when allowed (or only an allow-list); Web request steps, Knowledge Base pages, OpenAPI documents and MCP servers; checked again at connect time against DNS rebinding; Settings → Network ([docs](docs/network.md))

**5.1 Test Sets editor and Checks** ✅

- [x] ✅ Edit Test Set cases in the app: a Tests tab with inputs, Ask a Human answers, scripted AI turns and checks; run all or one case and read why each check failed ([docs](docs/testing.md))
- [x] ✅ Checks: equals, contains, matches, lengths, JSON schema, numbers, one of; steps, route, tools, tool calls; time, token and cost budgets over every part of a case
- [x] ✅ AI judge with a rubric (any model with a key; skipped without one, and with the stand-in AI)
- [x] ✅ Trajectory checks (the order of tool calls: in order, exact, any order)

**5.2 Test Runs and baselines** ✅

- [x] ✅ Run a Test Set against a flow version and keep the results: on a worker, with the cases copied in, under Kept Test Runs in the Tests tab ([docs](docs/testing.md#test-runs-and-baselines))
- [x] ✅ Compare with a baseline: better, same or worse per case (new and not run too); time and cost changes
- [x] ✅ Repeat runs to measure flakiness with real models (1 to 10 times; a pass rate per case, flaky cases marked)
- [x] ✅ Manual CI workflow for real-model checks before a release (decision 5.5): `.github/workflows/real-models.yml`, keys as repository secrets, a budget per Test Set ([docs](docs/ci.md#real-models-before-a-release))

**5.3 CI gate** ✅

- [x] ✅ `easychain eval` fails on a regression against the baseline (a baseline file in git; known failures aren't regressions; optional time and cost limits; a budget) ([docs](docs/ci.md))
- [x] ✅ GitHub Action (`.github/actions/easychain-eval`) and a guide for other CI systems; results posted as a summary; Easy Chain's own CI gates the templates with it (the Flows job)

**5.4 Environments and Publish** ✅

- [x] ✅ Environments (dev, staging, production) with their own secrets (over the workspace's), model swaps and Knowledge Base swaps; Settings → Environments; Test Runs in an environment ([docs](docs/publish.md))
- [x] ✅ Promotion draft → staging → production only when the Test Run passes: staging needs a passing kept Test Run of the version in Staging, production takes the Staging version and an Owner; `easychain publish` for CI
- [x] ⚠️ Publish: a stable API endpoint, a hosted chat page and an embeddable widget (the chat page shows plain text; F36)
- [x] ✅ Access keys and rate limits per key (per minute, counted in the database for every API server; chat links per visitor too)
- [x] ⚠️ `easychain deploy`: a Docker image or Compose bundle (self-hosted, decision 5.3); builds on a locally built Easy Chain image (F37)

**5.5 Model gateway** ✅

- [x] ⚠️ Budgets and alerts per environment (and for the workspace and drafts), a day or a month: alerts through Notifications, and a budget can stop model calls; checked before each call, so calls under way can go a little over (F39) ([docs](docs/gateway.md))
- [x] ⚠️ Response caching (exact, per workspace, for drafts and chosen environments), provider fallbacks and retries, rate-limit smoothing (per server process: F38)
- [x] ✅ Cost per flow, run and user (and per environment and model): every model call recorded with its tokens and cost; Settings → Model gateway; your own prices for any model (fixes F13)

**5.7 Dashboards and tracing** ✅

- [x] ⚠️ Runs, errors, latency, tokens and cost over time, per flow and environment: the Dashboard (7, 30 or 90 days, UTC; headline numbers, four charts, flows, common errors, a table of each day); added up in the server (F44) ([docs](docs/dashboard.md))
- [x] ⚠️ OpenTelemetry export (a span per run, step, tool call and model call, GenAI attributes, one trace per run across pauses): OTLP over HTTP, sent after each part of a run (F43) ([docs](docs/tracing.md))
- [x] ✅ LangSmith tracing (with your key): per workspace, the key in its secrets, a project and address in Settings → Tracing

**End of phase**

- [x] ✅ The four "Done when" checks (decision 5.1), the Phase 5 report ([phase-5.md](docs/phases/phase-5.md)), the handover update; waiting for the owner's review

### Phase 6: Ecosystem ✅ ([plan](docs/ROADMAP.md#phase-6-ecosystem), decisions 6.1–6.13, [report](docs/phases/phase-6.md))

- [x] ⚠️ Model-call records kept a year (a setting), older ones rolled up into daily totals the dashboard reads (decision 6.5; closes F40 and F44; F48–F50) ([docs](docs/dashboard.md))
- [x] ⚠️ 6.1 LangGraph.js export (`--target js`: one TypeScript module with pinned npm packages; Code steps carry a JavaScript version; all 13 templates pass their Test Sets in Node.js, on Linux and Windows in CI) (F58–F64) ([docs](docs/export-js.md))
- [x] ⚠️ 6.2 Custom step registry (package a step's form, code and tests; publish, share with other workspaces, review and install; flows pin a version; `.easystep` files move between servers; `easychain steps`) (F71–F76) ([docs](docs/custom-steps.md))
- [x] ⚠️ 6.3 Import (LangGraph Python, with Easy Chain's own exports coming back exactly; Langflow and Flowise JSON; nothing in a file runs) from Home, the API or `easychain import` (F52–F57) ([docs](docs/import.md))
- [x] ⚠️ 6.4 Real-time collaboration (Yjs over a WebSocket: several people edit one flow at once, see each other and their selections, comment on steps, and each undoes only their own changes; works across API servers on Postgres) (F77–F85) ([docs](docs/collaboration.md))
- [x] ⚠️ 6.5 Prompt optimisation from Test Sets (Improve these instructions: rewrites scored on held-out cases, shown as diffs with their Test Run, applied only by the person's click; `easychain optimise`) (F65–F70) ([docs](docs/optimise.md))
- [x] ⚠️ 6.6 Helm chart (`deploy/helm/easychain`: API, scalable workers, Postgres or your own, ingress, kept secrets) tested on kind in CI, and published images and chart on ghcr.io for each version tag (F45, F46, F47) ([docs](docs/kubernetes.md))
- [x] ✅ The four "Done when" checks (decision 6.1), the Phase 6 report ([phase-6.md](docs/phases/phase-6.md)), the handover update; waiting for the owner's review

### Fix later

Known issues, newest last. Each says where it will be handled; "backlog" means no phase has it
yet.

| # | Issue | Where it came from | Where it's handled |
|---|---|---|---|
| F1 | ~~No login, roles or audit log~~ | Phase 1 | ✅ Fixed in 5.6a–c (sign-in, roles, the audit log) |
| F2 | ~~No egress allow-list for fetches the server makes (pages, OpenAPI documents, Web request tools)~~ | Review | ✅ Fixed in 5.6f (Settings → Network) |
| F3 | Real models are never called in CI; agent templates need a real-model check before a release | Phase 1 | 5.2 (manual CI workflow) |
| F4 | ~~No database migrations (`create_all` plus a version number)~~ | Phase 2 | ✅ Fixed in 5.8 (Alembic) |
| F5 | ~~Knowledge Base ingestion runs in the API server; a restart fails documents mid-way~~ | Phase 3 | ✅ Fixed in 5.8 (workers, from the job queue) |
| F6 | ~~Live events between processes poll the database (50–250 ms)~~ | Phase 2 | ✅ Fixed in 5.8 on Postgres (LISTEN/NOTIFY); SQLite still polls |
| F7 | Stopping a run lets a Code step that's mid-way finish in the background (its result is dropped) | Phase 2 | backlog (the sandbox can kill containers: wire Stop to it) |
| F8 | "At most once" relies on the receiving service honouring `Idempotency-Key` when a worker dies after sending | Phase 2 | backlog (by design; documented) |
| F9 | No queue triggers (SQS, Kafka, Redis Streams); email triggers poll IMAP once a minute | Phase 2 | backlog |
| F10 | MCP: tools only, no OAuth, servers reconnected each run | Phase 3 | backlog |
| F11 | OpenAPI import doesn't send optional query parameters | Phase 3 | backlog |
| F12 | No OCR for scanned PDFs; one vector store (no Qdrant, Chroma, Pinecone) | Phase 3 | backlog |
| F13 | ~~Model prices known for listed models only~~ | Phase 1 | ✅ Fixed in 5.5 (your own prices in Settings → Model gateway) |
| F14 | The Code sandbox needs Docker; the Compose overlay gives the worker the Docker socket; a container per call adds start-up time | Phase 4 | backlog (warm pool, sidecar sandbox service, hosted sandboxes) |
| F15 | Exported code runs Code steps in its own process (no sandbox) | Phase 4 | backlog (documented in the export) |
| F16 | Deep Agent files live in the run's state: very large files make Save Points bigger | Phase 4 | backlog (store-backed `/memories/`) |
| F17 | Skills can't run their scripts (no shell in Deep Agents) | Phase 4 | backlog |
| F18 | The copilot sends the whole flow each time (long prompts for big flows) | Phase 4 | backlog |
| F19 | Research assistant has no web search tool; Inbox triage's customer lookup and ticket are stand-ins | Phase 4 | backlog (add a search API or MCP tool; connect real APIs) |
| F20 | Editor layouts for phones and tablets aren't tuned (the Inbox is) | Phase 1 | backlog |
| F21 | "Under 5 minutes for a new user" is shown by a scripted test, not real users | Phase 1 | backlog (a usability test with 3–5 people) |
| F22 | No labelled frames, version history view or visual diff on the canvas | Phase 1 | backlog (collaboration in 6.4) |
| F23 | Server logs show a harmless Pydantic serialisation warning from `langchain-openai` structured replies | Phase 4 | backlog (upstream) |
| F24 | A live-run WebSocket closed by the client mid-run can leave a database connection for the garbage collector (a warning in tests) | 5.6a | backlog |
| F25 | Wrong-password counts live in each API process's memory: with several API servers, each counts on its own, and a restart forgets them | 5.6a | backlog (count in the database) |
| F26 | ~~The web app shows every button to every role~~ | 5.6a | ✅ Fixed in 5.6b |
| F28 | The egress policy doesn't cover AI model endpoints (an AI Model step's custom endpoint can point anywhere), notification addresses or tracing addresses (OpenTelemetry, LangSmith); through a proxy only the URL is checked | 5.6f | backlog (an option to check model endpoints too) |
| F27 | The audit log is protected by database triggers: someone with direct database access could drop them; nothing removes old entries | 5.6c | backlog (a hash chain, or shipping entries to a log service) |
| F29 | Workspaces can't be deleted; a server Owner can't switch into a workspace they aren't in (they add themselves with `easychain users add … --workspace`) | 5.6d | backlog |
| F30 | Workspaces are kept apart inside Easy Chain, but a Code step run without the sandbox runs in the server's process and could read another workspace's files | 5.6d | backlog (require the sandbox outside the default workspace when sign-in is on); docs say to set it to required |
| F31 | Exported code, `easychain run` and `easychain test` use the default workspace's secrets | 5.6d | 5.4 (environments) |
| F32 | In the default workspace, a long-term memory search over every namespace can return fewer than its limit (other workspaces' items are filtered out after the search) | 5.6d | backlog |
| F33 | The real-model workflow hasn't been run yet: it needs API keys stored as repository secrets (with a spending limit) | 5.2 | the owner, before a release |
| F34 | **Run all** in the Tests tab waits for every case in one request; a long Test Set with real models can outlast a proxy's timeout | 5.1 | backlog (stream results; kept Test Runs already run on a worker) |
| F35 | A chat link's per-visitor limit counts the address the server sees: behind a proxy, every visitor shares the proxy's | 5.4 | backlog (trust the proxy's forwarded address when configured) |
| F36 | The hosted chat page shows replies as plain text: no Markdown, citations or Ask a Human answers | 5.4 | backlog |
| F37 | ~~`easychain deploy` builds on an Easy Chain image you build yourself; there's no published image yet~~ | 5.4 | ✅ Fixed in 6.6 (release images on ghcr.io for each version tag; `easychain deploy` builds on them) |
| F38 | Smoothing (requests a second per provider) is per server process: with several workers, a provider sees up to that many times the rate | 5.5 | backlog (a shared limiter in the database or Redis) |
| F39 | Budgets are checked before each model call, so calls already under way (parallel steps, several workers) can take spending a little past the limit | 5.5 | by design; documented |
| F40 | ~~`model_calls` keeps every call: nothing removes old rows~~ | 5.5 | ✅ Fixed by decision 6.5 (kept a year by default, a setting; older calls rolled up per day) |
| F41 | Embedding calls (reading and searching Knowledge Bases) aren't recorded or budgeted; only chat models are | 5.5 | backlog |
| F42 | The answer cache is exact: a question worded differently is a new call (no semantic cache) | 5.5 | backlog |
| F43 | OpenTelemetry is OTLP over HTTP only (no gRPC), and a run's spans are sent when each part of it ends, so a run that hangs shows nothing until it stops; Test Runs and the copilot aren't traced | 5.7 | backlog |
| F44 | ~~The dashboard reads up to 100,000 runs of the period and adds them up in the server: very busy workspaces need daily totals kept in the database~~ | 5.7 | ✅ Fixed by decision 6.5 (daily totals; only today's and unfinished runs are read live) |
| F45 | On Kubernetes, Code steps run inside the workers: the Docker sandbox needs a Docker daemon, which a pod doesn't have | 6.6 | backlog (a Kubernetes sandbox backend: a Job or a gVisor RuntimeClass per call) |
| F46 | The Helm chart's shared data folder (flows, vault, uploads) is ReadWriteOnce by default, so the API and workers stay on one node unless the cluster has ReadWriteMany storage | 6.6 | backlog (keep flows and the vault in the database) |
| F47 | GitHub makes the first release's image and chart private; the owner sets them public once | 6.6 | the owner, after the first version tag |
| F48 | Daily totals are made only by workers that fire schedules: with every worker on `--no-schedules`, nothing is rolled up or deleted (figures stay right, just slower); there's no `easychain db rollup` and no roll-up status in `easychain db status` | decision 6.5 | backlog |
| F49 | A model call written more than an hour after its day ended (clocks off by over an hour) is missing from that day's totals | decision 6.5 | backlog |
| F50 | Upgrading a large Postgres `runs` table to migration 0010 builds `ix_runs_rollup` without CONCURRENTLY, so writes to runs wait while it builds | decision 6.5 | backlog |
| F51 | The real-model check with a local model: Gemma 3n through Docker's model runner can't call tools, so the agent templates need another local model (one with tool calls, e.g. Qwen 2.5 in Ollama) or the hosted-model workflow | 6 (real-model check) | the owner: install Ollama with a tool-calling model, or add the keys (decision 6.4) |
| F52 | Import: a Jump's exit names aren't in the exported code, so they come back as "Go to …"/"Next" (a label comment in the Jump's code would fix it, with a golden change) | 6.3 | backlog |
| F53 | Import: a Sub-flow step comes back with a note; the child flow isn't imported with it | 6.3 | backlog |
| F54 | Import: a Code step's JavaScript version (for the LangGraph.js export), package versions and "network" setting are lost on the round trip (the export lists only package names), and helper functions written after `run` are read only up to the next step's code | 6.3 | backlog |
| F55 | Import of other LangGraph code: `Send` fan-out, `Command(goto)`, subgraphs, async agent nodes and Pydantic attribute access are only partly mapped (notes or Code steps); tools defined outside the file aren't imported | 6.3 | backlog |
| F56 | Import: Langflow custom Python components and Flowise JavaScript (custom tools and functions) aren't converted; Agentflow V2 loop, iteration and execute-flow nodes become notes | 6.3 | backlog |
| F57 | The Langflow and Flowise test files were written from their export formats, not exported from running instances: check them once against real exports | 6.3 | backlog |
| F58 | `easychain test/eval --model` works with the Python export only; `--target js` refuses it | 6.1 | backlog |
| F59 | LangGraph.js export: Sub-flow steps, MCP Tool steps and agents' MCP tools aren't in it yet (a check says so), nor custom update rules (`combine`) or Knowledge Bases with embeddings other than Keywords, OpenAI or Ollama | 6.1 | backlog |
| F60 | LangGraph.js export: the Postgres paths (Knowledge Base search with pgvector, Database query) are written but only SQLite is tested | 6.1 | backlog |
| F61 | LangGraph.js export differs in small ways (documented in export-js.md): numbers and true/false print the JavaScript way; optional reply-format fields are left out of Flow Data when the model leaves them out; reply-format retries retry on any error | 6.1 | backlog |
| F62 | LangGraph.js export: no Playwright journey for the Export dialog's JS tab (unit-tested); serving it with the LangGraph.js CLI isn't tested; JS Test Sets run from the CLI only, not the app | 6.1 | backlog |
| F63 | The LangGraph.js export pins its direct npm packages but ships no `package-lock.json` (like the Python export's `requirements.txt`), and CI installs npm packages twice on a cold cache | 6.1 | backlog |
| F64 | LangChain.js 1.6.12's `modelCallLimitMiddleware` skips its check after a turn whose tool calls were all refused; the export uses its own small middleware. Report upstream, and go back to it once fixed | 6.1 | backlog |
| F65 | An optimisation always runs the flow as drawn, never in an environment (no model swaps) | 6.5 | backlog |
| F66 | ~~Applying a suggestion writes the flow file on the server (comments in a hand-written YAML file are lost, as with any save from the app); real-time collaboration may need to route it through its edit channel~~ | 6.5 | ✅ Fixed in 6.4 (Apply goes through the open room; comments in a hand-written file are still lost on any save from the app) |
| F67 | Offline, the stand-in ignores role and examples, so its example suggestions usually score "Same"; only message changes move the score | 6.5 | backlog |
| F68 | The web panel always asks the copilot's model for suggestions; only the API (`model`) and CLI (`--suggest-with`) can pick another | 6.5 | backlog |
| F69 | Optimisation works on one step at a time, and suggestions are checked only for placeholders and validation errors, not for meaning | 6.5 | backlog |
| F70 | If a worker stops right after the current text's run and before saving its state, the next worker runs it again and keeps a second Test Run | 6.5 | backlog |
| F71 | Two custom step packages with the same top-level name in their code give the flow a `custom_name_clash` error; helpers aren't renamed automatically | 6.2 | backlog |
| F72 | Custom steps can't be an Agent's tools yet | 6.2 | backlog |
| F73 | An imported `.easystep` version doesn't run its tests on import (the page and `easychain steps test` can) | 6.2 | backlog |
| F74 | Updating a custom step to a new version is one step at a time; there's no bulk update across flows | 6.2 | backlog |
| F75 | Importing a file identical to another workspace's unshared version installs it (the importer already has the files): decide whether that should need sharing | 6.2 | the owner (Phase 6 report) |
| F76 | Installed copies of a package aren't checked against the registry; a hand-edited install shows as "can't be read" only when it fails to parse | 6.2 | backlog |
| F77 | Collaboration: edits made before the room first answers are kept but can't be undone (each tab's undo history starts when it joins) | 6.4 | backlog |
| F78 | Collaboration: once the editor has fallen back to ordinary saves, it doesn't switch back to live editing without a reload | 6.4 | backlog |
| F79 | Collaboration: short values (a model, a number, a switch) are last-writer-wins per value | 6.4 | by design; revisit if people ask |
| F80 | Collaboration: edits made while offline are kept only in the tab's memory; closing the tab while offline loses them | 6.4 | backlog |
| F81 | Collaboration: with several API processes on SQLite, people on different processes don't see each other's presence (changes still sync); presence crosses processes only through Postgres | 6.4 | backlog (use Postgres for more than one API process) |
| F82 | Collaboration: a flow's change log is compacted after 200 saved rows but kept until the flow is deleted | 6.4 | backlog |
| F83 | Comments are on steps only; comments on a deleted step stay listed, marked "(removed)" | 6.4 | backlog |
| F84 | Accessibility: the Flow inspector's Flow Data "Set by" links sometimes fail axe's target-size rule (the collaboration journey scans the top bar, canvas and comments only) | before 6.4 | backlog |
| F85 | Compose has no reverse proxy of its own; the WebSocket settings for nginx or Caddy are only documented | 6.4 | backlog |

## Licence

[Apache 2.0](LICENSE).
