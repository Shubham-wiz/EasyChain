# Phase 6: report

**Status: Phase 6 (Ecosystem) meets its "Done when".** This is the last phase of the build
prompt. Work stops here for review.

The Phase 5 report's questions were answered "continue everything" to the recommendations
([decisions 6.1–6.5](../handover/decisions.md#phase-6-answers-to-the-phase-5-reports-questions)):

- the four "Done when" criteria below;
- the order: Helm and images first, collaboration last;
- release images on the GitHub Container Registry;
- a real-model check before a release, with keys the owner adds as repository secrets;
- model-call records kept a year by default, rolled up into daily totals.

Build decisions taken along the way are decisions 6.6–6.13 in the same file. The milestones
were built in the agreed order (6.6, 6.1, 6.2, 6.3, 6.5, 6.4); Import and prompt
optimisation were built alongside the JavaScript export and the registry, and merged in turn.

## Done when

| Done when | Evidence |
|---|---|
| The exported **LangGraph.js** project passes the same Test Set as the Python export, for every template | `easychain test TESTS --target js` compiles the flow to TypeScript, builds it with `tsc` and runs it in Node.js, with the same stand-in AI and fake model server as the Python runs. **All 13 templates pass their Test Sets (139 cases)** (`tests/test_js_export.py`, marked `js`). CI runs these on **Linux and Windows** (the *LangGraph.js export* jobs), and type-checks the TypeScript for every golden case under `strict`. |
| A **custom step** published to the registry installs into another workspace and runs | `tests/test_custom_steps_api.py::test_a_step_made_in_one_workspace_installs_and_runs_in_another`, on SQLite and Postgres: workspace A makes a step, tests it, publishes 0.1.0 and shares it; workspace B reviews its code and what it reads and sets, installs it, adds it to a flow and runs it. `e2e/custom-steps.spec.ts` does the same journey in the browser; the saved flow pins version 0.1.0. |
| **Two people edit the same flow at once** without losing changes | <ul><li>`e2e/collab.spec.ts`: two signed-in Editors and a Viewer open one flow. Each sees the others' presence, selected step and pointer. They edit different steps **and the same Message box at once**, and both end with the same flow, which matches the saved file. Each one's **Undo** undoes only their own change. A comment is added, replied to and resolved. The Viewer sees every change live and can't edit or comment.</li><li>`tests/test_collab.py` (20 tests): concurrent edits converge and the file matches; offline edits merge on reconnect; a file changed on disk is merged in; prompt optimisation's Apply goes through the open room; read-only roles can't write; another workspace can't reach the flow; one audit entry per save names everyone who contributed; **two API processes on Postgres share a room**.</li></ul> |
| The **Helm chart** deploys to a local Kubernetes (kind) cluster and passes the smoke test | The CI job *Helm chart on kind* lints the chart, builds the image, installs the chart on a kind cluster (API, two workers, Postgres with pgvector), checks health and that sign-in is waiting for its first Owner, runs the same smoke test as Docker Compose (a flow run by a worker), then upgrades to three workers and checks that the generated secrets stayed the same. |

**Tests at the end of Phase 6:**

| Suite | Passing |
|---|---|
| Python, Windows here (with Postgres, Docker for the sandbox, Node.js for the `js` tests) | 1037 |
| Python, Linux and Windows (CI) | all |
| Web unit | 149 |
| Client package | 14 |
| Playwright journeys | 53 |
| Template Test Sets, Python and LangGraph.js | 13 of 13 each |
| CI gate (`easychain eval`, eight templates against their baselines) | all |
| Helm chart on kind (CI) | passes |

## What was built

### 6.6 Helm chart and published images

- **`deploy/helm/easychain`**: the API (it only queues runs), workers that scale on their own
  or on CPU, a bundled Postgres with pgvector or your own database, an optional ingress, and
  the shared data folder. The vault key and database password are made at install and kept
  across upgrades and uninstalls ([kubernetes.md](../kubernetes.md)).
- **Release workflow**: on a version tag, CI builds the image for amd64 and arm64 and pushes
  it and the chart to `ghcr.io/shubham-wiz`. `easychain deploy` now builds on the published
  image (closes F37).

### Model-call records (decision 6.5)

Model calls are kept a year by default (a setting per workspace, or
`EASYCHAIN_MODEL_CALLS_DAYS`). Finished days are rolled up into daily totals, so the
dashboard, spending page and budgets read totals plus today's rows, and give the same answers
before and after a roll-up (closes F40 and F44).

### 6.1 LangGraph.js export

- **Export → LangGraph.js (TypeScript)**, or `easychain export FLOW --target js`: one
  TypeScript module with pinned npm packages, a strict `tsconfig.json` and `langgraph.json`
  ([export-js.md](../export-js.md)).
- **Code steps carry a JavaScript version** next to their Python. Every template's Code steps
  have one; without it, the export stops and offers a starter.
- `--target js` on `test`, `eval`, `compile` and `validate` runs or checks the JavaScript.
- Sub-flow and MCP steps are not in the JavaScript export yet; a check says so (F59).

### 6.3 Import

- **Home → Import a flow**, `easychain import FILE`, or the API: LangGraph Python, Langflow
  JSON and Flowise JSON become a flow, with notes for what didn't map
  ([import.md](../import.md)). Nothing in an imported file runs.
- **Easy Chain's own exports come back exactly**: all 13 templates round-trip to the same code.
  A step changed by hand after export comes back as a Code step running that code.

### 6.5 Prompt optimisation

- **Improve these instructions** (in the inspector and the Tests tab), or `easychain
  optimise`: a model suggests rewrites of one step's instructions, each is scored with the
  Test Set, and they are shown ranked, as diffs, with their Test Run against the current text
  ([optimise.md](../optimise.md)).
- **Held-out cases**: half the cases are kept from the model writing the suggestions, and the
  ranking uses them, so a suggestion can't win by copying expected answers.
- **Never applied silently**: a suggestion changes the flow only when someone presses Apply;
  it is one undo step, a saved version and an audit entry. A cap and the budgets limit the
  cost.

### 6.2 Custom step registry

- **Custom steps** (from Home or the top bar), or `easychain steps`: a step is packaged as a
  form, Python code (and optionally JavaScript) and a Test Set
  ([custom-steps.md](../custom-steps.md)).
- Publish needs every test case to pass; versions never change once published; the owning
  workspace's Owner shares it; other workspaces review its code before they install it.
- Flows pin a version. **Update to vN** in the inspector shows what changes in the form first.
- `.easystep` files move a package between servers.
- **A package is data, not a Python plugin** (decision 6.12): installing never runs code on
  the server, and exported code needs nothing extra. This differs from the ROADMAP's wording;
  question 1 below asks you to confirm it.

### 6.4 Real-time collaboration

- **Edit together**: open the same flow in two browsers and both edit at once. Edits to
  different steps never clash, and two people can type in the same instructions or code box
  ([collaboration.md](../collaboration.md)).
- **Who's here**: initials in the top bar, and each person's selected step and pointer on the
  canvas.
- **Comments on steps**: threads you can reply to and resolve, kept in the database, not in the
  flow file. Runners and above comment; Viewers read.
- **Undo is your own**: each person's Undo undoes only their changes.
- The flow file stays the source of truth: the server writes it back after a short pause, with
  versions and one audit entry naming everyone who contributed. A file changed on disk (a
  `git pull`) is merged in.
- It works across several API servers on Postgres, and falls back to ordinary saves (with a
  notice) if a proxy blocks WebSockets. Prompt optimisation's Apply goes through it (closes
  F66).

### Also

- **`easychain test/eval --model PROVIDER:MODEL`** runs every AI step with one model, such as
  a local one in Ollama or Docker's model runner ([testing.md](../testing.md)). With
  **Gemma 3n E4B** running locally, every template without agents passes its Test Set; the
  agent templates need a model that can call tools (F51).
- Two tests that failed only on Windows or outside US English were fixed.

## Demo script (about 20 minutes)

1. **Kubernetes.** On a cluster (kind or Docker Desktop's Kubernetes):
   `helm install easychain deploy/helm/easychain`, then follow the printed notes to forward
   the port and make the first Owner.
2. **Import.** On Home, press **Import a flow** and choose a Langflow export (one is in
   `python/tests/fixtures/import/`). Read what it becomes and what didn't map, then import it.
3. **LangGraph.js.** Open the **Support bot** template, press **Export**, and choose
   **LangGraph.js (TypeScript)**. Then, from the command line:
   `easychain test python/src/easychain/templates/support-bot.tests.yaml --target js`.
4. **Improve instructions.** In the **Smart summary** template, select its Instructions step
   and press **Improve these instructions**. Watch the suggestions get scored, compare one
   with the current text, and **Apply** it. Undo puts the old text back.
5. **Custom steps.** In **Custom steps**, make a step from the example, run its tests,
   **Publish** and **Share** it. Switch to another workspace, review it and **Install**. Add
   it to a flow from the Step library and run it.
6. **Collaboration.** Open the same flow in two browsers (or a normal and a private window,
   signed in as two people). Select a step in one and watch it light up in the other; type in
   the same Instructions box from both; press Undo in one and see only its change go. Add a
   comment on a step, reply from the other window, and resolve it.
7. **A local model.** With Docker Desktop's model runner:
   `docker model pull ai/gemma3n:4B-Q4_K_M`, then run a Test Set with
   `--model openai:ai/gemma3n:4B-Q4_K_M` ([testing.md](../testing.md)).

## Known gaps and risks

Each one is in the README's **Fix later** table, with where it will be handled.

- **Real models.** The agent templates have still not run against a real model that calls
  tools (F51). A local model that can (for example Qwen 2.5 in Ollama) or the repository
  secrets (decision 6.4) would close it.
- **Releases.** No version has been tagged yet, so no image or chart is on ghcr.io. After the
  first release, GitHub keeps them private until you make them public (F47).
- **Kubernetes:** Code steps can't use the Docker sandbox there (F45), and several nodes need
  a shared (ReadWriteMany) volume (F46).
- **LangGraph.js export:** no Sub-flow or MCP steps (F59); the Postgres paths are untested
  (F60); small differences in how values print (F61).
- **Import:** a Jump's exit names, a Sub-flow's child flow, and some Code step details don't
  come back (F52–F54); other tools' formats were checked against written-out examples, not
  real exports (F57).
- **Prompt optimisation:** one step at a time; suggestions are checked for placeholders and
  validation errors, not for meaning (F69).
- **Custom steps** can't be an Agent's tools yet (F72).
- **Collaboration:** short values (a model, a number, a switch) are last-writer-wins (F79);
  edits made while offline live only in the tab's memory (F80); several API processes on
  SQLite don't share presence (F81).

## After Phase 6

The build prompt ends with Phase 6. What I'd suggest next:

1. **Release 0.6.0.** Tag `v0.6.0` so the Release workflow publishes the image and the chart,
   then make the ghcr.io packages public (F47).
2. **Run the real-model check** with tool-calling models (F51), and fix what it finds.
3. **Work down the Fix later table** in order of risk: first the shared-server gaps (F25,
   F28, F30, F45), then the export gaps (F59–F61), then the rest.
4. **Toward 1.0**: freeze the flow spec (version 1), write upgrade notes, and keep the golden
   files as the compatibility promise.

## Questions for you

My recommendation is in *italics*.

1. **Custom step packages:** a package is a data file (a form, code and tests) that runs like
   a Code step, not a Python plugin installed on the server (decision 6.12). Is that right?
   *Yes: nothing runs on the server at install, and exports need nothing extra.*
2. **Importing another workspace's step:** if someone imports a `.easystep` file identical to
   another workspace's version that was never shared, should it install (F75)? *Yes: they
   already have the files; the install is audited.*
3. **Release:** may I tag `v0.6.0`, which publishes the image and chart to ghcr.io? *Yes,
   then you make the two packages public in GitHub (F47).*
4. **Real-model check:** would you rather install Ollama with a tool-calling model (free,
   about 5 GB), or add API keys as repository secrets with a $5 limit? *Ollama with
   `qwen2.5:7b` first; the keys later, before 1.0.*
5. **What next:** is the order under "After Phase 6" right?

Reply "go on" to accept the recommendations, or change any of them.
