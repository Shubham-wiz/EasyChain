# @easychain/web (the editor)

The Easy Chain web app: the home page with templates, the canvas editor, the run panel, the
Inbox and the Knowledge page. It is a client of the API in [`python/`](../../python); it has no
step forms or step rules of its own, because those come from the API's step catalog. For the
project as a whole, see the [project README](../../README.md).

React 19, TypeScript, Vite, React Flow (xyflow) 12, Tailwind 4, Radix primitives in the
shadcn/ui style, Zustand, Yjs (the open flow as a shared document: editing together and
per-person undo), Monaco (bundled locally, loaded lazily), and dagre for auto-layout.

## Run it

```bash
pnpm install                          # from the repo root
pnpm dev                              # API on :8000 + this app on http://localhost:5173
# or just the app, against an API somewhere else:
EASYCHAIN_API=http://127.0.0.1:8000 pnpm --filter @easychain/web dev
pnpm --filter @easychain/web build    # production build into dist/ (served by `easychain dev`)
```

In development, Vite proxies `/api` to `EASYCHAIN_API` (default `http://127.0.0.1:8000`),
WebSockets included (editing a flow together uses one).

## Pages

| Route | Page |
|---|---|
| `#/` | Home: templates (**Try it** / **Use template**), your flows, **Import a flow** (LangGraph Python, Langflow or Flowise; [docs/import.md](../../docs/import.md)), links to the Inbox and Knowledge |
| `#/flows/{id}` | The editor: Step library, canvas, inspector, run panel, Copilot. **Try it** opens `#/flows/{id}?try=1`, which runs the flow on its sample data once; `?try=1` is dropped as the run starts, so a reload or Back shows that run instead of starting another. |
| `#/inbox`, `#/inbox/{id}` | Everything waiting for a person: approvals, answers, tool approvals (works on phones) |
| `#/knowledge`, `#/knowledge/{id}` | Knowledge Bases: documents, chunk preview, test search |
| `#/skills`, `#/skills/{name}`, `#/skills/new` | The Skills library: workspace and built-in skills, editing SKILL.md and its files |
| `#/steps`, `#/steps/{id}` | Custom steps: the workspace's own (files, form preview, tests, publish, share), the installed ones, and those shared on the server (review, install); importing a `.easystep` file ([docs/custom-steps.md](../../docs/custom-steps.md)) |

## How the code is organised

```
src/
  App.tsx, main.tsx     routing (hash routes) and start-up
  components/
    Home.tsx            templates and flows
    Editor.tsx          the editor layout: Step library | canvas | inspector and run panel
    TopBar.tsx          flow name, save state, undo/redo, who else is here, problems, Pro mode,
                        theme, export, run
    StepLibrary.tsx     searchable list of step types (from the catalog), and the agent team patterns
    Inbox.tsx           the Inbox page
    Knowledge.tsx       the Knowledge page
    Skills.tsx          the Skills page
    CopilotPanel.tsx    the describe-it copilot: request, the proposal's changes and test cases
    CodeView.tsx, MonacoEditor.tsx   code views and editors (Monaco, lazy)
    ui.tsx              the small UI kit (buttons, inputs, dialogs, tabs, tooltips…)
    canvas/             React Flow canvas: step and note nodes, edges (incl. dashed tool edges), icons
    collab/             editing together: who is here, others' selections and pointers, comment
                        badges, the notice bar (Presence.tsx); the Comments tab (CommentsPanel.tsx)
    inspector/          the step form (one control per form field kind), Agent tools and add-ons,
                        the reply format builder, Knowledge/SQL/MCP pickers, flow settings and Flow Data
    run/                run panel: form or chat, live trace, tool calls, citations, answers to
                        Ask a Human and tool approvals, Save Points and time travel
    dialogs/            Import a flow (ImportFlowDialog), Settings (keys and providers, MCP
                        servers, notifications), export (Python or LangGraph.js, with the
                        JavaScript checks), triggers, Import an API
  state/                Zustand stores (below)
  lib/
    spec.ts             pure flow-editing helpers (spec → new spec): add, connect (with a reason
                        when refused), tools, rename, copy/paste, layout…  Unit tested.
    types.ts            TypeScript mirror of the Python flow spec and API types
    api.ts              the API client (REST, SSE parsing)
    fixes.ts            one-click fixes for problems and run errors
    copilot.ts          the copilot's changes: apply the kept ones to a flow, mark new and changed steps
    collab/model.ts     the flow as a Yjs document, the same layout as the server's
                        (python/src/easychain/collab/model.py): fill one, read one back, write a
                        change into one (long text by character). fixture.json holds documents
                        the server's model wrote, which the tests read.
  index.css             design tokens (light and dark themes, WCAG AA contrast)
e2e/                    Playwright journeys against the real app and a fake model server
```

### State

| Store | Holds |
|---|---|
| `flow` | The open flow's spec and save state. The spec is read from a Yjs document (`flowDoc()`): `apply()` writes each edit into it as the change from the spec before, and changes from others (`REMOTE`) are read back with the parts that didn't change kept as they were. Undo and Redo are a `Y.UndoManager` that tracks only this person's changes (`LOCAL`, and `MINE` for a change the server made for them, such as an applied suggestion). Typing in one field merges into one undo step. |
| `live` | The connection to the flow's room (`/api/flows/{id}/live`, [docs/collaboration.md](../../docs/collaboration.md)): who else is here and where, sending changes and applying others', keeping changes while offline, saving the old way (`PUT` with the version it started from) when live editing can't start, notices from the server. `saveNow()` makes sure the file has every change before something reads it (Optimise). |
| `comments` | The open flow's comment threads; fetched again when the room says they changed. |
| `check` | Problems, analysis and compiled code, refreshed in the background after each edit. |
| `run` | Per-step run state built from events: status, tokens, tool calls, progress, Sub-flow detail, waiting requests, Save Points; and the chat. The panel follows one stream at a time: a new run, a replay or opening another flow stops following the last one, and a stream that no longer owns the panel changes nothing. A stream that drops mid-run is picked up again from the last event (`?after=`, four tries over about 7 s), then the panel says the connection was lost and offers **Reconnect**. |
| `ui` | Selection, Beginner/Pro mode, theme, open dialogs; breakpoints and the stand-in AI setting for the open flow (kept per flow in the browser). The Stand-in AI switch applies to every flow; **Try it** without a key turns it on for that flow only. |
| `catalog` | Step types and their forms, providers and models, embedding models, templates. |
| `copilot` | The copilot's request, an open proposal, the changes and test cases kept, and the preview of the flow with them. While a proposal is open the canvas and its step cards read the preview (`useShown`) and editing is paused; applying is one `apply()`, so one undo step. |

Canvas nodes subscribe only to their own step, run state and problems, so a streaming token
re-renders one node. That keeps a 300-step flow responsive.

Inputs that save when you leave them (field names, lists typed with commas, sticky notes) use
`DraftInput` / `useDraft` from `ui.tsx`: they follow the saved value when it changes from
outside (undo, a one-click fix, a row above removed, someone else's edit), keeping what was
typed and not yet saved (`mergeText`). Inputs, text areas and the code editor keep the caret
where it was when the text changes from outside. Rows of a list use `useRowKeys` for stable
keys. Passwords, webhook URLs and auth headers use `SecretInput`: a password box with Show,
that treats a value the server sends back hidden (`••••••`) as "unchanged" and suggests
`{secret:NAME}` for anything typed in plain. Screen readers hear the run's status and final
reply from one polite live region (`RunAnnouncer`), not each streamed token.

## Tests

```bash
pnpm --filter @easychain/web typecheck
pnpm --filter @easychain/web test         # vitest: editing helpers, undo (per person), the shared document, SSE parsing, citations, the copilot
pnpm --filter @easychain/web build && pnpm --filter @easychain/web e2e   # Playwright
SCREENSHOTS=1 pnpm --filter @easychain/web exec playwright test e2e/zz-screenshots.spec.ts  # refresh docs images
```

The Playwright config starts the fake OpenAI-compatible server, the test MCP server and
`easychain dev` with a temporary data folder, so the journeys run without keys. They cover:

- building, running, debugging and exporting a flow;
- templates and chat;
- Ask a Human and the Inbox;
- For Each, breakpoints and Save Points;
- triggers;
- agent tools and tool approval;
- Knowledge Bases and citations;
- MCP and API import;
- the copilot: propose, preview on the canvas, apply as one undo step, discard;
- two signed-in people editing one flow at once, each undoing their own change, a comment
  resolved, and a Viewer watching (`e2e/collab.spec.ts`);
- axe WCAG 2.2 AA scans;
- a 300-step canvas.

Locators must be exact (`{ exact: true }`), because several labels repeat. Tool-capable
steps have two source handles, so scope handle selectors with `:not(.tool-handle)` (see
`e2e/helpers.ts`).
