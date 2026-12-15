# Export as LangGraph.js (TypeScript)

A flow can be exported as a **LangGraph.js** project in TypeScript, as well as the usual LangGraph
Python. Like the Python export, it is plain code: **LangChain.js + LangGraph.js**, nothing from
Easy Chain, so it runs on its own (Node.js 22 or newer) and you can change it like any other
code.

Both exports come from the same flow and the same checks. Every template's LangGraph.js export
passes the same Test Set as its Python export (CI runs them on Linux and Windows).

## Exporting

**In the app:** **Export** in the top bar, then the **LangGraph.js (TypeScript)** tab. It shows
the code, any problems that stop a JavaScript export (with what to do about each), and
**Download project (.zip)**.

**On the command line:**

```bash
easychain export my-flow.flow.yaml --target js -o my-flow-js/   # a folder
easychain export my-flow.flow.yaml --target js --zip            # a .zip
easychain compile my-flow.flow.yaml --target js                 # print the TypeScript
easychain validate my-flow.flow.yaml --target js                # the checks, JavaScript's too
```

## What's in the project

| File | What it is |
|---|---|
| `src/<flow>.ts` | The flow as LangGraph.js code: Flow Data (`FlowData`, an `Annotation.Root`), one exported function per step, `buildGraph()` and `graph` |
| `src/code/<step>.js` | Each Code step's JavaScript (see below), with a `.d.ts` that types it |
| `package.json` | The dependencies, pinned exactly; `npm start`, `npm run build`, `npm run typecheck` |
| `tsconfig.json` | Strict TypeScript, ES modules (`NodeNext`) |
| `langgraph.json` | So `npx @langchain/langgraph-cli dev` serves the graph with the LangGraph API and Studio |
| `.env.example` | The keys and settings the flow reads from the environment |
| `<flow>.flow.yaml` | The flow itself, to open it on the canvas again |

Run it:

```bash
npm install
cp .env.example .env        # fill in your keys, and export them
npm start                   # runs the example inputs (a chat flow chats in the terminal)
npm run build && node dist/my_flow.js '{"url": "https://example.com"}'
```

Use it from your own code:

```ts
import { graph } from "./src/my_flow.js";

const result = await graph.invoke({ url: "https://example.com" });
```

`buildGraph({ checkpointer, store })` builds it with your own Save Points (a LangGraph
checkpointer such as `MemorySaver` or a Postgres one) and store. Ask a Human steps and tool
approvals pause the run with a LangGraph interrupt; resume it with
`app.invoke(new Command({ resume: answer }), config)`, as `main()` at the end of the file does.

## How each step is written

The TypeScript mirrors the Python step for step, so the two read alike:

| Step | In LangGraph.js |
|---|---|
| AI Model | `initChatModel("openai:gpt-4o-mini", { … })` from `langchain`; a reply format is a zod schema and `withStructuredOutput` |
| Instructions | `ChatPromptTemplate.fromMessages(…)` |
| Agent | `createAgent` from `langchain`, its tools made with `tool()`, Add-ons as LangChain.js middleware |
| Deep Agent, Helpers | `createDeepAgent` from `deepagents` (the JavaScript package of the library the Python export uses), Helpers as its sub-agents |
| Decision, Jump | Rules and Pro expressions as TypeScript (below); a Jump returns a `Command` |
| Ask a Human | `interrupt()` |
| For Each | `Send`, with the same "at most this many at once" groups |
| Web request | `fetch()`, at most once with an `Idempotency-Key` for changes |
| Knowledge Base search | The same hybrid search over Easy Chain's Knowledge Base tables: SQLite through Node's built-in `node:sqlite`, Postgres through `pg` |
| Database query | SQLite (`node:sqlite`) and Postgres (`pg`), read-only the same way |
| Memory | Trim and summarise the chat; remember and recall in the LangGraph store |
| Code | The step's JavaScript (below) |

**Pro expressions** are written in a small part of Python. The export translates them so they
mean the same thing: `len(page) > 5000 and "error" not in page` becomes
`size(data.page) > 5000 && !has(data.page, "error")`. Where the two languages differ (an empty
list is "no" in Python; `in` works on text and lists), a small helper keeps Python's meaning.

## Code steps need JavaScript too

Easy Chain runs a Code step's **Python**. For the LangGraph.js export, give the step the same
function in JavaScript under **JavaScript (for the LangGraph.js export)** in its settings
(`code_js` in the flow file):

```js
function run(data) {
  return { word_count: (data.page ?? "").split(/\s+/).filter(Boolean).length };
}
```

It reads the same Flow Data and returns the same fields as the Python (Easy Chain works out which
fields a step sets from the Python). It may be `async`, and may `import` Node's own modules
(`import { crc32 } from "node:zlib";`). It goes into its own file, `src/code/<step>.js`, so it
stays plain JavaScript. Without it the export stops with a check that says so, with an example
to start from.

## Custom steps

A [custom step](custom-steps.md) uses its package's `step.js`: the export writes it once into
`src/code/custom-<id>-<version>.js` (with a `.d.ts` beside it), and each step that uses the
package imports `run` from there and calls it with its own settings. A package without
`step.js` stops the export with a check that says so; add it and publish a new version, or
export as Python. `easychain steps test FOLDER --target js` runs the package's tests against
its JavaScript.

## What stops a JavaScript export

These checks run before a LangGraph.js export (and show in the Export dialog and in
`easychain validate --target js`). Each says what to do instead:

| Check | Why |
|---|---|
| A Code step has no JavaScript | Easy Chain can't translate Python to JavaScript; write the function (above) |
| The JavaScript has no `run(data)` | The step calls `run` |
| A custom step's package has no `step.js`, or it has no `run(data, settings)` | The step calls the package's `run` |
| Sub-flow and MCP tool steps; tools from MCP servers | Not in the LangGraph.js export yet (export as Python) |
| A model from a provider with no LangGraph.js package (OpenRouter) | `initChatModel` can't make it |
| A Knowledge Base built with embeddings LangGraph.js can't make (only Keywords, OpenAI and Ollama can) | The search has to embed the question the same way |
| A custom update rule (`combine` in Python) | It's Python code |
| A Flow Data field called `constructor`, `prototype`, `toString`… | Every JavaScript object already has one |
| A pattern with Python-only syntax (`(?i)`, `\A`, `\Z`): a warning | JavaScript reads it differently |
| A custom endpoint for a provider whose LangGraph.js model has no such setting: a warning | Set the endpoint in the provider's own environment variables |

## Small differences from the Python

- **Time limits** are in milliseconds in LangChain.js; the export converts them.
- **Numbers** print the JavaScript way: `20.0` is `20`, and `true` is `true` (not `True`) when a
  value is put into text.
- **"Most model calls"** (an Agent Add-on) is a small middleware in the export
  (`modelCallLimit`): LangChain.js's own `modelCallLimitMiddleware` isn't asked again after a
  turn whose tool calls were all refused (by a tool-call limit or a person), so an agent with a
  reply format could go on past the limit.
- **A reply format's optional fields** are `.nullable()` in the zod schema (OpenAI's structured
  replies need every field); one the model leaves out isn't set in Flow Data.
- **Retries of a reply format** (`retries`) retry on any error, not only a reply that doesn't fit.

## Testing the export with a Test Set

```bash
easychain test my-flow.tests.yaml --target js
```

runs a Test Set against the LangGraph.js export instead of the Python: the same cases, inputs,
answers for Ask a Human and checks. Easy Chain exports the flow, builds it with TypeScript's
compiler (so it also checks that the code type-checks) and runs it in Node.js.

- **The stand-in AI** answers a JavaScript run exactly as it answers a Python run, scripted turns
  included: every chat model the flow makes talks to Easy Chain's fake OpenAI server as the model
  `stand-in`. The exported code isn't changed for this; a Node module hook swaps
  `initChatModel` for the run.
- **The npm packages** are downloaded once into a cache, `EASYCHAIN_JS_CACHE` or `easychain/js`
  in the system's cache folder (`%LOCALAPPDATA%` on Windows, `~/.cache` elsewhere), so later runs
  take seconds. It needs Node.js 22 or newer and npm.
- Without the stand-in AI (`--real-model`, or a Test Set without `stand_in: true`), the flow's
  real models answer, with the keys in the environment.

## The versions it pins

The export's `package.json` pins exact versions, checked together like the Python pins
(ARCHITECTURE.md, "Version policy"): every template's Test Set passes on them.

| Package | Version |
|---|---|
| `@langchain/langgraph` | 1.8.1 |
| `@langchain/core` | 1.5.5 |
| `langchain` | 1.6.12 |
| `zod` | 4.6.7 |
| `@langchain/openai` | 1.8.8 |
| `@langchain/anthropic` | 1.6.9 |
| `@langchain/ollama` | 1.3.2 |
| `@langchain/google-genai`, `@langchain/google-vertexai` | 2.3.10 |
| `@langchain/aws` (Bedrock) | 1.5.5 |
| `@langchain/mistralai` | 1.2.2 |
| `@langchain/groq` | 1.3.4 |
| `@langchain/deepseek` | 1.1.30 |
| `@langchain/xai` | 1.5.11 |
| `@langchain/fireworks`, `@langchain/together-ai` | 0.2.29 |
| `deepagents` (Deep Agents) | 1.17.3 |
| `pg` (Postgres) | 8.23.1 |
| `typescript` (to build) | 5.9.3 |
| `@types/node`, `@types/pg` | 22.20.8, 8.23.1 |

Only the packages a flow uses are in its `package.json`. They are in
`python/src/easychain/compiler/ts/packages.py`; to upgrade, change them there, run
`easychain test --target js` on every template (`uv run pytest -m js`), then update the golden
files (`pnpm golden`) and read the diff.

The export needs **Node.js 22** or newer: the current `@langchain/openai` needs it, and Knowledge
Base search and Database queries on SQLite use Node's built-in `node:sqlite` (22.13 and newer
need no flag).
