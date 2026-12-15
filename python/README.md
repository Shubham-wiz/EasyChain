# easychain (the Python package)

This package is the product: the flow spec, the compiler that turns a flow into LangGraph
Python, the runtime that runs it, the API server and workers, the Knowledge Base and
integrations, and the CLI. The web app in [`apps/web`](../apps/web) is a client of the API
served from here. For the project as a whole, see the [project README](../README.md) and
[ARCHITECTURE.md](../ARCHITECTURE.md).

Python 3.12, managed with [uv](https://docs.astral.sh/uv/). The LangChain stack is pinned
exactly (`langgraph==1.2.12`, `langchain==1.4.3`, `langchain-core==1.6.6`; see
`pyproject.toml`).

## Install and run

```bash
uv sync --extra providers          # everything, including the optional model providers
uv run easychain dev               # API + built web app on http://127.0.0.1:8000 (SQLite, in-process worker)
uv run easychain worker --database-url postgresql://…   # extra workers on a shared Postgres
```

`easychain dev` serves the built web app from `EASYCHAIN_WEB_DIST`, else from
`src/easychain/server/static` (where `pnpm build` copies it, and where the Docker image has it),
else, in a git checkout, straight from `apps/web/dist`. So run `pnpm build` in the repo root
first. During web development, run `pnpm dev` from the repo root instead: API on :8000, Vite
on :5173.

## The CLI

| Command | What it does |
|---|---|
| `easychain new NAME [--template ID]` | Create a flow file, blank or from a template. |
| `easychain validate FLOW [--target js]` | Check a flow for problems (the same checks as the canvas; `--target js` adds what a LangGraph.js export can't do). |
| `easychain compile FLOW [--target js]` | Print the LangGraph code for a flow (`--target js`: the LangGraph.js TypeScript). |
| `easychain export FLOW -o DIR [--target js] [--zip]` | Write a standalone LangGraph project (code, `requirements.txt`, `langgraph.json`, the flow); `--target js` writes a LangGraph.js project in TypeScript ([docs/export-js.md](../docs/export-js.md)). |
| `easychain import FILE [-o FLOW]` | Make a flow from LangGraph Python (an Easy Chain export comes back exactly) or a Langflow or Flowise export; nothing in the file runs. Lists what didn't map ([docs/import.md](../docs/import.md)). |
| `easychain run FLOW -i key=value [--stand-in]` | Run a flow and print the result. Ask a Human and tool approvals are answered in the terminal. |
| `easychain test TESTS.yaml [--stand-in] [--var k=v] [--target js] [--model P:M]` | Run a Test Set against its flow; `--target js` runs its LangGraph.js export in Node.js 22+; `--model` runs every AI step with one model, e.g. a local one ([docs/testing.md](../docs/testing.md)). |
| `easychain optimise FLOW --step ID [--tests FILE] [--candidates N] [--model …]` | Suggest better instructions for a step from its Test Set, scored and ranked, with diffs. Changes nothing ([docs/optimise.md](../docs/optimise.md)). |
| `easychain steps new\|test\|pack\|publish\|install\|list …` | Custom steps: make a package folder, run its tests (`--target js` too), pack a `.easystep` file, publish it on a server, install one from a server or a file, list them ([docs/custom-steps.md](../docs/custom-steps.md#the-command-line)). |
| `easychain schema [-o FILE]` | Print the flow spec JSON Schema. |
| `easychain templates` | List the starter templates. |
| `easychain dev [--port N]` | Start the app: API, web app and a worker in one process. |
| `easychain worker` | Run queued runs. Start more of them to scale out. |
| `easychain db status` / `upgrade` | Show which migrations the run database has, or run the missing ones. Easy Chain also upgrades the database itself when it starts. |
| `easychain users list` / `add` / `role` / `disable` / `enable` / `password` / `remove` / `setup-code` | People who can sign in, and their roles, when sign-in is on ([docs/people.md](../docs/people.md)). `--password-stdin` reads a password from a script. |
| `easychain keys list` / `create EMAIL` / `revoke ID` | Keys for scripts and other apps. `create` prints only the key. |
| `easychain audit` | What people changed, newest last; `--person`, `--kind`, `--target`, `--since`, `--json` ([docs/audit.md](../docs/audit.md)). |

`--stand-in` uses the clearly labelled stand-in AI, so no API key is needed.

## How the code is organised

```
src/easychain/
  spec/          the flow spec: Pydantic models (models.py), YAML in/out (io.py), JSON Schema (schema.py)
  steps/         one handler per step type: form, reads/writes, checks, code emitter
  compiler/      flow spec → LangGraph Python source; compiler/ts/: → LangGraph.js TypeScript
  js/            run a LangGraph.js export in Node.js for Test Sets (`--target js`)
  runtime/       load and run compiled code; model gateway; stand-in AI; events; Code sandbox
  server/        FastAPI app, run database, job queue and workers, Inbox, triggers, notifications
  knowledge/     Knowledge Bases: reading files, splitting, embeddings, storage, hybrid search; memory
  integrations/  read-only SQL, MCP client, OpenAPI import
  importers/     import flows: LangGraph Python (read with ast, never run), Langflow and Flowise JSON
  collab/        a flow as a shared Yjs document (pycrdt), for editing together: model.py fills
                 one from a flow, reads one back, and writes a change into one
  templates/     starter flows, their Test Sets, the sample data they use, and built-in skills
  testing/       a fake OpenAI-compatible server and a small MCP server, for tests and demos
  cli.py         the `easychain` command
  export.py      the export zip / folder
  testsets.py    Test Sets: run cases, apply checks
  skills.py      the Skills library (Agent Skills folders in <workspace>/skills/, and built-in ones)
  custom_steps/  custom step packages: the package format, the installed steps (<workspace>/steps/),
                 running a package's tests, and `easychain steps`
  copilot.py     the describe-it copilot: a flow from words, checked, as separate changes
  optimise.py    better instructions for a step from its Test Set: held-out cases, suggestions, scores
  providers.py   the 14 model providers, their models, prices and keys; embedding models
```

### `spec/`: the source of truth

`models.py` defines every step's settings, Flow Data fields, connections and canvas positions.
Defaults are left out when a flow is saved, so a default can't change under a saved flow
without bumping the spec `version`. After changing it, run `pnpm schema` to regenerate
[`spec/flow.schema.json`](../spec/flow.schema.json).

### `steps/`: one handler per step type

| File | Step types |
|---|---|
| `io_steps.py` | Input, Output |
| `ai.py` | Instructions, AI Model (including structured replies) |
| `actions.py` | Web request, Code |
| `logic.py` | Decision |
| `flow_control.py` | For Each, Sub-flow, Jump, Ask a Human |
| `agent.py` | Agent (tools, add-ons, MCP tools) |
| `deep_agent.py` | Deep Agent (`create_deep_agent`: to-do list, files, Helpers, skills) and Helper (a sub-agent spec) |
| `knowledge.py` | Knowledge Base search |
| `memory.py` | Memory |
| `sql.py` | Database query |
| `mcp.py` | MCP tool |
| `base.py` | `StepHandler`, `FormField`, `StepCode`: the interface every step implements |

A handler gives the catalog entry and inspector form (the web app has no hard-coded forms),
what the step reads and writes, its checks (problems in plain words, each pinned to a setting,
with a one-click fix where possible) and the code it compiles to. Adding a step type follows
the checklist in [CONTRIBUTING.md](../CONTRIBUTING.md).

### `compiler/`: flow spec in, LangGraph Python out

| File | Job |
|---|---|
| `analysis.py` | The graph's shape, Flow Data fields and types, what each step reads and writes, which steps are an agent's tools. |
| `validate.py` | The checks before a run: structure, connections, data flow, step settings, keys. |
| `codegen.py` | Writes the module: a `TypedDict` state with reducers, one node per step, conditional edges, `build_graph()`, a `main` for the terminal. |
| `helpers.py` | Small functions copied into generated code when a flow needs them (templating, run-once side effects, search, MCP, SQL, memory). |
| `schema_code.py` | Structured replies → Pydantic classes. |
| `reducers.py`, `expressions.py`, `templates.py` | Update rules, safe Decision expressions, `{placeholder}` filling. |
| `pycode.py`, `issues.py` | Readable source (imports, names, wrapping); problems and fixes. |

Generated code imports only LangGraph, LangChain, provider packages and a few libraries it
lists in its header and `requirements.txt`. Golden files in `tests/golden/expected/` pin it:
run `pnpm golden` after an intended change and read the diff.

### `compiler/ts/`: the same flow as LangGraph.js (TypeScript)

The second code generator, for the [LangGraph.js export](../docs/export-js.md). It shares
`analysis.py` and `validate.py` with the Python one.

| File | Job |
|---|---|
| `codegen.py` | Writes the module: Flow Data as an `Annotation.Root`, one exported function per step, `buildGraph()` (a chained `StateGraph`), a `main()` for the terminal; `package.json` and `tsconfig.json`. |
| `steps/` | Each step type's TypeScript, next to the Python emitter it mirrors (`ai.py`, `agents.py`, `logic.py`, `flow.py`, `actions.py`, `knowledge.py`). |
| `checks.py` | What only the JavaScript export can't do (`js_issues`): Code steps without JavaScript, Sub-flow and MCP steps, providers and embeddings with no LangGraph.js package, custom update rules. |
| `helpers.py` | The TypeScript helpers copied into an export when a step needs them (the twins of `compiler/helpers.py`). |
| `expressions.py` | Pro expressions (a small part of Python) translated to TypeScript with Python's meaning. |
| `packages.py` | The npm packages an export pins, and each provider's LangGraph.js package. |
| `tscode.py` | Readable TypeScript: strings, literals, imports, names, wrapping. |

Golden files in `tests/golden/expected_ts/` pin it (`pnpm golden` regenerates both).

### `js/`: running a LangGraph.js export

`easychain test --target js` builds the export (`project.py`: npm packages installed once into a
cache, `tsc` builds it) and runs it in Node.js (`runner.py` with `assets/run.mjs`), turning what
LangGraph.js streams into the same run events a Python run has, so a Test Set's checks apply
unchanged. With the stand-in AI, a Node module hook (`assets/hooks.mjs`) gives every chat model
the fake OpenAI server's `stand-in` model, which answers as the stand-in AI does.

### `runtime/`: running a flow

`runner.py` compiles (cached), loads the module with `loader.py`, builds the graph with a
checkpointer, store and cache from `resources.py`, and streams LangGraph's output as Easy
Chain events: step started and finished, tokens, routes, tool calls, Save Points, progress and
pauses. It starts, resumes, continues and forks runs, with breakpoints and cancel.

`gateway.py` replaces `init_chat_model`, `init_embeddings` and the MCP tool loader in the loaded
module. It checks keys and installed packages, and hands back the stand-in AI
(`standin.py`) when asked. `errors.py` turns exceptions into messages people can act on, and
`inputs.py` checks run inputs. `sandbox.py` runs Code steps in a locked-down Docker container
per call (gVisor when Docker has it); the loader swaps each Code step's function for its proxy.

### `server/`: the API, the queue and the workers

| File | Job |
|---|---|
| `app.py` | The FastAPI app: flows, catalog, checks, compile, export, runs (SSE and WebSocket), Inbox, secrets, settings, templates, triggers, the Skills library (`/api/skills`), the copilot (`/api/copilot`). Serves the web app. |
| `db.py` | The run database (SQLite or Postgres): runs, events, jobs, Inbox, triggers, flow versions, settings. |
| `migrations/` | Alembic migrations for the run database. They run when Easy Chain starts; a database made before them is stamped at the baseline. A schema change in `db.py` needs a migration (`tests/test_migrations.py` checks they agree). |
| `listen.py` | On Postgres, one LISTEN connection per process that wakes it when another process writes run events, queues a job, or changes a flow being edited together. |
| `rooms.py`, `collab_api.py` | Editing a flow together ([docs/collaboration.md](../docs/collaboration.md)): one room per open flow (its shared document, who is in it), each change kept in `collab_updates` and passed on to every server, the flow file written from it (checked, versioned, audited) and a file changed on disk merged in; the WebSocket (`/api/flows/{id}/live`) and comments on steps. |
| `hub.py` | Starting, resuming and watching runs; shared by the API, the worker and triggers. |
| `worker.py` | Leases jobs, runs them, heartbeats, takes over jobs from dead workers; fires schedules and does the upkeep. |
| `dashboard.py`, `rollup.py` | The dashboard's figures; the daily totals of runs and model calls the dashboard and spending pages read, and deleting model calls older than a workspace keeps them (one worker every ten minutes). |
| `store.py` | Flow files in the workspace folder. |
| `secrets.py` | The encrypted local secrets vault. |
| `knowledge_api.py`, `integrations_api.py` | Knowledge Bases (documents are queued as `ingest` jobs that workers read); MCP servers and OpenAPI import. |
| `import_api.py` | Importing flows from other tools: preview a file, or import it into the request's workspace. |
| `steps_api.py`, `step_registry.py` | Custom steps: the workspace's packages, testing and publishing them, the server-wide registry (sharing), installing, `.easystep` files. |
| `cron.py`, `mail.py`, `notify.py` | Schedules, the email trigger, and notifications (webhook, Slack, email). |

The API at a glance (all under `/api`):

| Area | Endpoints |
|---|---|
| Flows | `GET/POST /flows`, `GET/PUT/DELETE /flows/{id}`, `/flows/{id}/yaml`, `/flows/{id}/versions`, `/flows/{id}/export`, `/versions/{id}` |
| Editing together | `WS /flows/{id}/live`, `GET/POST /flows/{id}/comments`, `POST /flows/{id}/comments/{comment}/resolve` — see [docs/collaboration.md](../docs/collaboration.md#the-api) |
| Building | `GET /catalog`, `GET /providers`, `GET /schema`, `GET /templates`, `GET /templates/{id}`, `POST /check`, `POST /compile`, `POST /export` (`?target=js` on compile and both exports: LangGraph.js) |
| Import | `POST /import/preview`, `POST /import` (JSON text or a `file` upload), `GET /import/formats` — see [docs/import.md](../docs/import.md) |
| Copilot | `POST /copilot` (a proposal: summary, changes, test cases), `GET/PUT /settings/copilot` (its model), `POST /flows/{id}/tests` (add cases to the flow's Test Set) — see [docs/copilot.md](../docs/copilot.md) |
| Skills | `GET /skills`, `GET/PUT/DELETE /skills/{name}` — see [docs/skills.md](../docs/skills.md) |
| Custom steps | `GET/POST /custom-steps`, `GET /custom-steps/registry`, `GET/PUT/DELETE /custom-steps/{id}`, `POST /custom-steps/{id}/test`, `/publish`, `/versions/{v}/share`, `/versions/{v}/install`, `GET /custom-steps/{id}/versions/{v}`, `…/file`, `GET /custom-steps/{id}/diff`, `POST /custom-steps/import/preview`, `/import` — see [docs/custom-steps.md](../docs/custom-steps.md#the-api) |
| Runs | `GET/POST /runs`, `GET /runs/{id}`, `/runs/{id}/events` (SSE, `Last-Event-ID`), `/runs/{id}/ws`, `POST /runs/{id}/resume`, `/continue`, `/fork`, `/cancel`, `GET /runs/{id}/savepoints`, `GET /threads` |
| People | `GET /inbox`, `GET /inbox/{id}`, `POST /inbox/{id}/answer` |
| Triggers | `GET/POST /triggers`, `PATCH/DELETE /triggers/{id}`, `POST /hooks/{id}`, `POST /hooks/{id}/upload` |
| Knowledge | `GET/POST /knowledge`, `GET/PATCH/DELETE /knowledge/{id}`, `POST /knowledge/{id}/files`, `/urls`, `/text`, `/search`, `GET/DELETE /knowledge/{id}/documents/{doc}…`, `POST /knowledge-preview` |
| Settings | `GET /secrets`, `PUT/DELETE /secrets/{name}`, `GET/PUT /settings/mcp`, `POST /mcp/tools`, `GET/PUT /settings/notifications`, `POST /settings/notifications/test`, `POST /openapi/inspect`, `POST /openapi/steps` |

How runs, events, the Inbox and triggers behave is in [docs/runs.md](../docs/runs.md).
[`@easychain/client`](../packages/client) is a TypeScript client for the runs API.

### `knowledge/` and `integrations/`

- `knowledge/loaders.py` reads PDF, Word, HTML, Markdown, CSV and text, and web pages (through
  `fetch.py`, which stops reading past a size limit; OpenAPI import uses it too).
- `ingest.py` splits and embeds them. `store.py` keeps them in `kb_*` tables: pgvector on
  Postgres when it's there (an HNSW index per Knowledge Base, at half precision above 2,000
  dimensions), numpy otherwise, plus full-text search.
- `search.py` runs hybrid search and citations. This code is also copied into exports.
- `memory.py` holds the long-term memory helpers (the LangGraph store).
- `integrations/sql.py` runs SQL read-only by default, `mcp.py` connects to MCP servers, and
  `openapi.py` turns OpenAPI operations into Web request steps.

See [docs/knowledge.md](../docs/knowledge.md) and [docs/agents.md](../docs/agents.md).

### `importers/`

Turns files from elsewhere into a flow spec plus plain-language notes (also put on the
canvas) about what didn't map. `import_text(text, filename)` works out the format.

- `pysource.py` reads Python with `ast` and `tokenize` only (imported code never runs);
  `graphcode.py` finds the `StateGraph` builder and its nodes and edges; `models.py`
  recognises chat models, prompt templates and prebuilt agents.
- `easychain_code.py` reads Easy Chain's own exports back step by step (each step function's
  title names its type), then compiles what it read and compares it with the file: a step
  changed by hand becomes a Code step with that code.
- `langgraph.py` maps other LangGraph code by shape; `codesteps.py` turns a function and what
  it uses from the file into a Code step, renaming names that would clash.
- `langflow.py` and `flowise.py` read those tools' JSON exports; `dataflow.py` turns their
  wires into connections.

Tests: `tests/test_import.py` (every template's export round-trips; fixtures for each format in
`tests/fixtures/import/`, with where they came from in its README) and `tests/test_import_api.py`.
See [docs/import.md](../docs/import.md).

## Environment variables

| Variable | What it does |
|---|---|
| `EASYCHAIN_HOME` | Data folder (default `~/.easychain`): SQLite database, secrets vault, uploads, samples. |
| `EASYCHAIN_DATABASE_URL` | Run database: `sqlite:///…` (default) or `postgresql://…`. |
| `EASYCHAIN_KNOWLEDGE_URL` | Where Knowledge Bases live, if not the run database. |
| `EASYCHAIN_WORKER` | `inline` (default for `dev`) or `off` (API only; run `easychain worker` separately). |
| `EASYCHAIN_SECRET_KEY` | Key for the secrets vault (otherwise `secret.key` in the data folder). |
| `EASYCHAIN_PUBLIC_URL` | Base URL for links in notifications. |
| `EASYCHAIN_WEB_DIST` | Folder with the built web app to serve. |
| `EASYCHAIN_SANDBOX` | Where Code steps run: `auto` (in a Docker container when Docker is there; the default), `docker` (always), `off` (in-process). Settings → Sandbox overrides it. See [docs/sandbox.md](../docs/sandbox.md). |
| `EASYCHAIN_SANDBOX_IMAGE`, `EASYCHAIN_SANDBOX_RUNTIME` | The sandbox image (default `python:3.12-slim`) and container runtime (`auto`: gVisor when Docker has it). |
| `EASYCHAIN_MCP_SERVERS` | MCP servers for exported code: JSON `{"<server id>": {"transport": …, "url" or "command": …}}` (see docs/steps/mcp_tool.md). |
| `EASYCHAIN_JS_CACHE` | Where `easychain test --target js` keeps the LangGraph.js npm packages (default: `easychain/js` in the system's cache folder). |
| `EASYCHAIN_ALLOWED_HOSTS` | More host names the API answers to (comma-separated; `*.example.com`; `*` for any), e.g. behind a reverse proxy. |
| `EASYCHAIN_MODEL_CALLS_DAYS` | How many days each model call is kept, for every workspace (otherwise Settings → Model gateway; a year by default). `0` keeps them for ever; at least 31. Older calls stay in daily totals. See [docs/gateway.md](../docs/gateway.md#how-long-model-calls-are-kept). |
| `EASYCHAIN_OPTIMISE_MAX_RUNS` | The most case runs one optimisation may make (default 200). See [docs/optimise.md](../docs/optimise.md#what-it-costs). |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, … | Provider keys (or set them in the app; they go in the vault). |

## Tests

```bash
uv run pytest -q                                   # everything (about 320 tests)
uv run pytest tests/test_compiler_golden.py -q     # generated code
uv run pytest tests/test_compiler_ts.py -q         # generated TypeScript (LangGraph.js)
uv run pytest -m js -q                             # LangGraph.js exports in Node.js 22+ (templates, tsc)
UPDATE_GOLDEN=1 uv run pytest tests/test_compiler_golden.py tests/test_compiler_ts.py   # after an intended compiler change
uv run pytest tests/test_durability.py -q          # worker crashes and day-later approvals
uv run ruff check src tests && uv run ruff format --check src tests
```

Tests never call a paid API. They use the stand-in AI, `easychain.testing.fake_openai` (an
OpenAI-compatible server with tool calls, JSON replies, embeddings and scripts), and
`easychain.testing.mcp_server`. Tests marked `js` run flows' LangGraph.js exports and need
Node.js 22 or newer (they are skipped without it; CI runs them in their own job). Postgres tests
run when Postgres is installed or
`EASYCHAIN_TEST_POSTGRES_URL` is set; otherwise they are skipped. The table in
[ARCHITECTURE.md §8](../ARCHITECTURE.md#8-testing) says what each test file proves.
