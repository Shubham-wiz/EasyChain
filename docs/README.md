# Easy Chain documentation

Start with the [project README](../README.md). This page lists every document.

## Using Easy Chain

| Page | What it covers |
|---|---|
| [flow-spec.md](flow-spec.md) | The flow file format (YAML): settings, Flow Data, steps, connections, placeholders |
| [import.md](import.md) | Importing flows: LangGraph Python (Easy Chain's own exports come back exactly), Langflow and Flowise exports; what maps, what becomes a note, the CLI and the API |
| [runs.md](runs.md) | How runs work: workers, Save Points, Ask a Human and the Inbox, triggers, notifications, the runs API and events |
| [agents.md](agents.md) | Agents and tools: steps as tools, Add-ons, MCP servers, Import an API, structured answers, testing agents; Deep Agents and Helpers |
| [audit.md](audit.md) | The audit log: what is recorded and what never is, append-only, reading it in the app, the CLI and the API |
| [network.md](network.md) | Network: which addresses Easy Chain may reach on a shared server (the egress allow-list), what is checked, DNS rebinding, the API |
| [sso.md](sso.md) | Single sign-on with OpenID Connect: setting it up (Okta, Google, Microsoft Entra), how people are matched, what is checked, the test provider |
| [people.md](people.md) | People and sign-in: when it's on, the first account, roles, adding people, keys for scripts, the API |
| [testing.md](testing.md) | Test Sets and Checks: the Tests tab, the file, every check (values, the run, budgets, the AI judge), the command line, the API |
| [publish.md](publish.md) | Environments and Publish: dev, staging and production, promotion, access keys and rate limits, chat links and the widget, `easychain deploy` and `easychain publish`, the API |
| [kubernetes.md](kubernetes.md) | Easy Chain on Kubernetes: the Helm chart, what it makes, settings, model keys, several nodes, published images |
| [dashboard.md](dashboard.md) | The dashboard: runs, failures, time to finish, tokens and cost per day, per flow and environment, the API |
| [tracing.md](tracing.md) | Tracing: OpenTelemetry (what each span holds, one trace per run) and LangSmith (with the workspace's key), exported code, the API |
| [gateway.md](gateway.md) | The model gateway: what model calls cost (per flow, person, environment, model, run), budgets and alerts, caching answers, fallbacks, retries, smoothing, prices, the API |
| [optimise.md](optimise.md) | Improving instructions: suggestions from the Test Set, held-out cases, scores and diffs, applying one, what it costs, the command line, the API |
| [ci.md](ci.md) | Checking flows in CI: `easychain eval` and baselines, the GitHub Action, real models before a release, other CI systems |
| [export-js.md](export-js.md) | Export as LangGraph.js (TypeScript): the project, how each step is written, Code steps' JavaScript, what stops a JavaScript export, testing it with `--target js`, the pinned versions |
| [collaboration.md](collaboration.md) | Editing a flow together: who is here and where, merged edits, your own undo, comments on steps, how saving and a file changed on disk work, roles, offline, proxies and several servers, the API and WebSocket protocol |
| [workspaces.md](workspaces.md) | Workspaces: what each keeps apart, the server's Owners, making and switching, people and keys in several, the API, Knowledge Bases and memory |
| [knowledge.md](knowledge.md) | Knowledge Bases: adding documents, search modes, citations, storage, the API |
| [patterns.md](patterns.md) | Agent team patterns: supervisor, handoffs and plan-and-execute, made of ordinary steps |
| [copilot.md](copilot.md) | The describe-it copilot: describe a flow or a change, review it on the canvas, keep the changes you want |
| [skills.md](skills.md) | Skills: the Skills library, the SKILL.md format, using skills in Deep Agents and Helpers |
| [custom-steps.md](custom-steps.md) | Custom steps: a step of your own (its form, code and tests) as a versioned package; testing, publishing, sharing across workspaces, installing, `.easystep` files, `easychain steps`, the API |
| [sandbox.md](sandbox.md) | The Code step sandbox: what code can't do, what it needs, settings, Docker Compose |
| [steps/](steps) | One page per step type (below) |

### Steps

| Step | Page | Step | Page |
|---|---|---|---|
| Input | [input.md](steps/input.md) | Ask a Human | [ask_human.md](steps/ask_human.md) |
| Output | [output.md](steps/output.md) | For Each | [for_each.md](steps/for_each.md) |
| Instructions | [instructions.md](steps/instructions.md) | Sub-flow | [subflow.md](steps/subflow.md) |
| AI Model | [ai_model.md](steps/ai_model.md) | Jump | [jump.md](steps/jump.md) |
| Agent | [agent.md](steps/agent.md) | Knowledge Base search | [knowledge_search.md](steps/knowledge_search.md) |
| Deep Agent | [deep_agent.md](steps/deep_agent.md) | Helper | [helper.md](steps/helper.md) |
| Web request | [http_request.md](steps/http_request.md) | Memory | [memory.md](steps/memory.md) |
| Code | [code.md](steps/code.md) | Database query | [sql_query.md](steps/sql_query.md) |
| Decision | [decision.md](steps/decision.md) | MCP tool | [mcp_tool.md](steps/mcp_tool.md) |
| Custom step | [custom.md](steps/custom.md) ([making one](custom-steps.md)) | | |

## Building Easy Chain

| Document | What it covers |
|---|---|
| [ARCHITECTURE.md](../ARCHITECTURE.md) | How it works, every design decision, and where it differs from the build prompt |
| [CONTRIBUTING.md](../CONTRIBUTING.md) | Setting up, conventions, adding a step type |
| [AGENTS.md](../AGENTS.md) | Rules of the build, repo map, commands, traps (read first if you're a coding agent) |
| [python/README.md](../python/README.md) | The Python package: CLI, modules, API endpoints, environment variables, tests |
| [apps/web/README.md](../apps/web/README.md) | The web app: pages, code layout, state stores, tests |
| [packages/client/README.md](../packages/client/README.md) | `@easychain/client`: the TypeScript client and React hook |
| [ROADMAP.md](ROADMAP.md) | What's done and the plan for Phases 5 and 6, step by step |

## Project history and handover

| Document | What it covers |
|---|---|
| [report.md](report.md) ([PDF](easy-chain-report.pdf)) | **All phases in one report**: what each phase delivered and its evidence, the plan for Phases 5 and 6, quality over time, decisions, risks, and the open questions |
| [phases/phase-0-1.md](phases/phase-0-1.md) | Phases 0 and 1 report: foundations and the visual editor |
| [phases/phase-2.md](phases/phase-2.md) | Phase 2 report: the durable runtime |
| [phases/phase-3.md](phases/phase-3.md) | Phase 3 report: agents and knowledge |
| [phases/phase-4.md](phases/phase-4.md) | Phase 4 report: autopilot and teams (Deep Agents, Helpers, Skills, agent teams, the sandbox, the copilot) |
| [phases/phase-6.md](phases/phase-6.md) | Phase 6 report: ecosystem (Helm chart and published images, LangGraph.js export, Import, prompt optimisation, custom step registry, real-time collaboration) |
| [phases/phase-5.md](phases/phase-5.md) | Phase 5 report: platform (sign-in, roles, workspaces, audit; Test Sets, Test Runs, the CI gate; environments and Publish; the model gateway; the Dashboard and tracing) |
| [handover/](handover/README.md) | The project's memory: [status](handover/status.md), [decisions](handover/decisions.md), [conversation](handover/conversation.md), [lessons](handover/lessons.md), [environment](handover/environment.md), [build prompt summary](handover/build-prompt.md), [state.yaml](handover/state.yaml) |
