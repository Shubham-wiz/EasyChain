# Contributing to Easy Chain

## Set up

```bash
pnpm run setup      # uv sync (Python 3.12) + pnpm install
pnpm dev            # API on :8000 + web dev server on http://localhost:5173
```

The `pnpm` tasks (in `scripts/tasks.mjs`) work on Windows, macOS and Linux. Where `make` is
installed, `make install`, `make dev` and so on run the same tasks.

No API key is needed for development: use the stand-in AI in the Run panel, or run the fake
OpenAI-compatible server and point the app at it:

```bash
cd python && uv run python -m easychain.testing.fake_openai --port 8765
OPENAI_API_KEY=sk-test OPENAI_BASE_URL=http://127.0.0.1:8765/v1 uv run easychain dev
```

## Checks

```bash
pnpm lint           # ruff (check + format) and TypeScript
pnpm test           # pytest (with coverage) + vitest
pnpm e2e            # Playwright (builds the web app, starts the app and the fake server)
```

CI runs all of these on Linux, the Python and web tests again on Windows, plus a Docker build.
Code must work on both: read and write text files with `encoding="utf-8"`, don't rely on POSIX
signals or `os.geteuid`, and put anything that has to differ in `easychain/_platform.py`.
Compiler code (`compiler/`, `steps/`) must stay at or above 90% coverage.

## Golden files

`python/tests/golden/expected/*.py` pins the exact code each flow compiles to, and
`expected_ts/*.ts` the LangGraph.js TypeScript. After an intended compiler change, run
`pnpm golden` and review the diff like any other code: it is what users will export.

## Adding a step type

A step that only needs a form and some code doesn't need a new step type: make it a
[custom step](docs/custom-steps.md) package. A new step type is for what a package can't do
(its own code generation, tools, exits, pauses).

1. **Settings model**: add `XSettings` and `XStep` to `python/src/easychain/spec/models.py`,
   include it in the `Step` union and `STEP_MODELS`, then run `pnpm schema`.
2. **Handler**: subclass `StepHandler` in `python/src/easychain/steps/`. It needs a plain-language
   `label` and `summary`, the LangChain/LangGraph `technical` term, a `form` (each field with help
   text and an example), `reads`/`writes`, `check` (messages written for people, each pinned to
   a setting, with a `Fix` where one is possible), and `emit` (readable code with a docstring).
   Register it in `steps/__init__.py`.
3. **LangGraph.js**: its TypeScript in `python/src/easychain/compiler/ts/steps/` (registered in
   `TS_EMITTERS`), or, when it has no JavaScript equivalent, a check in `compiler/ts/checks.py`
   that says so before an export.
4. **Tests**: a golden case in `tests/golden/cases/` (it pins both the Python and the TypeScript;
   `pnpm golden` writes both), behaviour tests in `test_compiler_run.py`, and checks in
   `test_validate.py`.
5. **Web**: usually nothing, because forms come from the catalog. Add an icon in
   `apps/web/src/components/canvas/stepMeta.ts` and a one-line summary in `stepSummary`.
   If agents may use the step as a tool, add its type to `TOOL_TYPES` in `steps/agent.py` and
   in `apps/web/src/lib/spec.ts`, and test it as a tool in `test_agent.py`.
6. **Docs**: `docs/steps/<type>.md` (what it does, settings, an example, the generated code, and
   errors you might see), and `docs/export-js.md` when it differs in the LangGraph.js export.

## Writing for users

Use the plain-language names from the build prompt (Flow, Step, Connection, Decision, Flow Data,
AI Model, Instructions, Action…) in the UI, docs and errors. Show the technical term only in Pro
mode or tooltips. Every error should say what happened and what to do next.
