"""Turn a flow spec into a LangGraph.js module (TypeScript).

The second code generator, next to the Python one (``compiler/codegen.py``). It shares the
analysis (``FlowAnalysis``) and the checks (``validate`` plus the LangGraph.js checks in
``checks.py``), and writes plain LangGraph.js + LangChain.js: nothing from Easy Chain is needed
to run what it makes. Each step type's TypeScript comes from ``compiler/ts/steps``.

The module is laid out like the Python one: Flow Data (a LangGraph ``Annotation.Root``),
helpers, steps, ``buildGraph()`` and ``graph``, then a ``main()`` that runs the flow from the
terminal when the file is run directly.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ... import __version__
from ...providers import split_model
from ...spec.models import SPEC_VERSION, FlowSpec
from ..analysis import FlowAnalysis, Resolver
from ..codegen import DEFAULT_MAX_STEPS, _example_input, _input_defaults, exit_targets, module_name
from ..issues import CompileError, Issue
from .helpers import HELPER_NAMES, HELPERS
from .packages import CORE, DEV, JS_PROVIDERS, NODE_ENGINE, version_of
from .tscode import (
    TsImports,
    TsNames,
    camel,
    doc_comment,
    indent,
    obj,
    section,
    ts_key,
    ts_literal,
    ts_str,
)

TS_TYPES = {
    "text": "string",
    "number": "number",
    "yes_no": "boolean",
    "list": "any[]",
    "object": "Record<string, any>",
    "file": "string",
    "messages": "BaseMessage[]",
    "any": "any",
}

# Names the generated module uses itself.
RESERVED = {
    "FlowData",
    "FlowInput",
    "FlowOutput",
    "FlowState",
    "FlowUpdate",
    "buildGraph",
    "graph",
    "main",
    "data",
    "INPUT_DEFAULTS",
    "ROUND_COUNTERS",
    "RUN_CONFIG",
    # Imported names
    "Annotation",
    "StateGraph",
    "START",
    "END",
    "Command",
    "Send",
    "interrupt",
    "initChatModel",
    "createAgent",
    "createDeepAgent",
    "tool",
    "toolStrategy",
    "ChatPromptTemplate",
    "MessagesPlaceholder",
    "BaseMessage",
    "BaseMessageLike",
    "HumanMessage",
    "AIMessage",
    "RemoveMessage",
    "MemorySaver",
    "InMemoryStore",
    "BaseCheckpointSaver",
    "BaseStore",
    "messagesStateReducer",
    "getConfig",
    "getStore",
    "z",
    "pathToFileURL",
    "createInterface",
    "createHash",
    "randomUUID",
    "homedir",
    "join",
    "Embeddings",
    "OpenAIEmbeddings",
    "OllamaEmbeddings",
    "StructuredTool",
    "BaseChatModel",
    "SubAgent",
    "AgentMiddleware",
    "GENERAL_PURPOSE_SUBAGENT",
    "isGraphBubbleUp",
    "createMiddleware",
    # Locals that sit next to calls of other steps' functions (a For Each item, a tool).
    "result",
    "state",
}


@dataclass
class TsStepCode:
    """Generated TypeScript for one step."""

    definitions: list[str] = field(default_factory=list)
    # The step's function (exported, so the code can be tested and reused).
    node: str | None = None
    # The function that picks the next step (a conditional edge).
    router: str | None = None
    # Lines for buildGraph() that replace the usual edges (e.g. For Each's Send).
    wiring: list[str] | None = None
    # More addNode options (e.g. ends for a Jump).
    node_options: dict[str, str] = field(default_factory=dict)
    # More addNode lines this step needs (e.g. For Each's "collect results" node).
    extra_nodes: list[str] = field(default_factory=list)

    def text(self) -> str:
        return "\n\n".join(d.strip("\n") for d in self.definitions)


class TsModule:
    """State shared while emitting one module."""

    def __init__(self) -> None:
        self.imports = TsImports()
        self.names = TsNames(RESERVED | HELPER_NAMES)
        self.helpers: dict[str, None] = {}
        self.packages: dict[str, None] = {}
        self.dev_packages: dict[str, None] = {}
        self.has_interrupts = False
        self.uses_store = False
        # Code steps' JavaScript, in its own files: path -> source.
        self.code_files: dict[str, str] = {}
        # Custom step packages already imported: (package id, version) -> function name.
        self.custom_functions: dict[tuple[str, str], str] = {}
        # Steps already wrapped as agent tools: step id -> factory name.
        self.agent_tools: dict[str, str] = {}

    def helper(self, name: str) -> str:
        helper = HELPERS[name]
        for dep in helper.requires:
            self.helper(dep)
        if name not in self.helpers:
            self.helpers[name] = None
        for module, names in helper.imports:
            self.imports.add(module, *names)
        for module, names in helper.type_imports:
            self.imports.add_type(module, *names)
        for package in helper.packages:
            if package.startswith("@types/"):
                self.dev_packages[package] = None
            else:
                self.packages[package] = None
        return name

    def package(self, name: str) -> None:
        self.packages[name] = None


class TsContext:
    """Per-flow state while emitting one flow's TypeScript."""

    def __init__(self, analysis: FlowAnalysis, module: TsModule):
        self.an = analysis
        self.module = module
        self.imports = module.imports
        self.names = module.names
        self.fn_names: dict[str, str] = {}
        # For Each rewires the step it runs per item.
        self.node_override: dict[str, str] = {}
        self.edge_override: dict[str, list[str]] = {}
        for sid in analysis.order:
            if analysis.handlers[sid].has_node:
                self.fn_names[sid] = self.names.claim(camel(sid))

    def fn(self, step_id: str) -> str:
        return self.fn_names[step_id]

    def helper(self, name: str) -> str:
        return self.module.helper(name)

    def field_type(self, name: str | None) -> str:
        return self.an.field_type(name)

    def model_call(self, model: str, options: dict[str, Any] | None = None) -> str:
        """``await initChatModel("openai:gpt-4o-mini", {...})`` for a provider:model string."""
        self.imports.add("langchain", "initChatModel")
        provider, name = split_model(model)
        js = JS_PROVIDERS.get(provider or "")
        if js is not None:
            self.module.package(js[1])
            model = f"{js[0]}:{name}"
        args = [ts_str(model)]
        if options:
            args.append(obj([f"{ts_key(k)}: {v}" for k, v in options.items()]))
        return f"await initChatModel({', '.join(args)})"


@dataclass
class CompiledTs:
    """A flow compiled to LangGraph.js."""

    source: str
    module_name: str
    # Every file of the project, by path (the flow module, Code steps' JavaScript, …).
    files: dict[str, str]
    # npm packages and their pinned versions.
    dependencies: dict[str, str]
    dev_dependencies: dict[str, str]
    issues: list[Issue]
    chat: bool
    input_defaults: dict[str, Any]
    example_input: dict[str, Any]
    output_fields: list[str]
    # Step id -> the exported function that picks its exit.
    routers: dict[str, str]
    # Node name -> the step it belongs to (For Each adds nodes of its own).
    node_steps: dict[str, str]
    round_counters: dict[str, Any]
    run_config: dict[str, Any]
    has_interrupts: bool
    analysis: FlowAnalysis = field(repr=False)


def compile_flow_ts(
    spec: FlowSpec,
    *,
    allow_errors: bool = False,
    resolve: Resolver | None = None,
    flow_id: str | None = None,
) -> CompiledTs:
    """Compile a flow spec to a LangGraph.js module. Raises CompileError if the flow has
    errors, including problems only the LangGraph.js export has (``checks.js_issues``)."""
    from ..validate import validate
    from .checks import js_issues

    an = FlowAnalysis(spec, resolve=resolve, flow_id=flow_id)
    issues = validate(spec, analysis=an) + js_issues(spec, an)
    errors = [i for i in issues if i.level == "error"]
    if errors and not allow_errors:
        raise CompileError(errors)
    return _emit_module(spec, an, issues)


# ── the module ───────────────────────────────────────────────────────────────


def _emit_module(spec: FlowSpec, an: FlowAnalysis, issues: list[Issue]) -> CompiledTs:
    from .steps import emit_step

    module = TsModule()
    module.imports.add("@langchain/langgraph", "Annotation", "END", "START", "StateGraph")
    ctx = TsContext(an, module)

    codes: dict[str, TsStepCode] = {}
    routers: dict[str, str] = {}
    for sid in an.order:
        handler = an.handlers[sid]
        if not handler.has_node or sid not in an.reachable:
            continue
        code = emit_step(an.steps[sid], ctx)
        codes[sid] = code
        if code.router:
            routers[sid] = code.router
    if any(
        s.type == "ask_human"
        or (s.type in ("agent", "deep_agent", "helper") and s.settings.addons.approve_tools)
        for s in spec.steps
    ):
        module.has_interrupts = True

    state = _emit_state(an, ctx)
    build = _emit_build(an, ctx, codes, routers)
    example = _example_input(an)
    run_config = _run_config(spec)
    main = _emit_main(an, ctx, example, run_config)

    reducers = [name for name in module.helpers if HELPERS[name].reducer]
    helpers_code = "\n\n".join(
        HELPERS[name].code.strip("\n")
        for name in module.helpers
        if name not in reducers and name != "askInTerminal"
    )
    reducers_code = "\n\n".join(HELPERS[name].code.strip("\n") for name in reducers)
    mod = module_name(spec.name)
    header = _emit_header(spec, an, module)

    parts = [header, module.imports.render(), section("Flow Data")]
    if reducers_code:
        parts.append(reducers_code)
    parts.append(state)
    constants = _constants(an, run_config)
    if constants:
        parts.append(constants)
    if helpers_code:
        parts += [section("Helpers"), helpers_code]
    step_blocks = [code.text() for code in codes.values() if code.definitions]
    if step_blocks:
        parts += [section("Steps"), *step_blocks]
    unreachable = [
        an.steps[s]
        for s in an.order
        if s not in an.reachable
        and an.handlers[s].has_node
        and s not in an.tool_of
        and an.steps[s].type != "helper"
    ]
    if unreachable:
        names = ", ".join(f"{s.name or s.id} ({s.id})" for s in unreachable)
        parts.append(f"// Not connected to Input, so not included: {' '.join(names.split())}")
    parts += [section("Flow"), build, "export const graph = buildGraph();", main]
    source = "\n\n".join(p.strip("\n") for p in parts if p.strip()) + "\n"

    node_steps = {sid: sid for sid in codes}
    for sid, code in codes.items():
        for line in code.extra_nodes:
            name = line.split('"')[1] if '"' in line else None
            if name:
                node_steps[name] = sid
    dependencies = {name: version_of(name) for name in CORE}
    for name in module.packages:
        dependencies[name] = version_of(name)
    dev = {name: version_of(name) for name in DEV}
    for name in module.dev_packages:
        dev[name] = version_of(name)
    files = {f"src/{mod}.ts": source, **module.code_files}
    return CompiledTs(
        source=source,
        module_name=mod,
        files=files,
        dependencies=dict(sorted(dependencies.items())),
        dev_dependencies=dict(sorted(dev.items())),
        issues=issues,
        chat=an.chat,
        input_defaults=_input_defaults(an),
        example_input=example,
        output_fields=an.output_fields(),
        routers=routers,
        node_steps=node_steps,
        round_counters=an.round_counters(),
        run_config=run_config,
        has_interrupts=module.has_interrupts,
        analysis=an,
    )


def _emit_header(spec: FlowSpec, an: FlowAnalysis, module: TsModule) -> str:
    lines = [spec.name, ""]
    if spec.description:
        lines += [" ".join(spec.description.split()), ""]
    lines.append(
        f"Generated by Easy Chain {__version__} from a version {SPEC_VERSION} flow spec, for "
        "LangGraph.js."
    )
    extra = [p for p in module.packages if p not in CORE and not p.startswith("@langchain/")]
    needs = "LangChain.js and LangGraph.js" + (f" (and {', '.join(extra)})" if extra else "")
    lines.append(f"It needs only {needs}: `npm install`, then")
    if an.chat:
        lines.append("`npm start` to chat in the terminal.")
    else:
        lines.append("`npm start -- '<inputs as JSON>'`.")
    lines += [
        "",
        "The compiled graph is `graph`; call `buildGraph({ checkpointer })` to keep Save Points.",
    ]
    if module.code_files:
        lines += [
            "Code steps run their JavaScript (in src/code/) in this process. Easy Chain runs Code",
            "steps in a sandbox; run this only with code you trust.",
        ]
    if module.has_interrupts:
        lines.append(
            "Ask a Human steps and tool approvals pause the run (a LangGraph interrupt); resume "
            "with `new Command({ resume: ... })`."
        )
    return doc_comment("\n".join(lines))


# ── Flow Data ────────────────────────────────────────────────────────────────


def field_channel(info: Any, ctx: TsContext) -> str:
    """The Annotation for one Flow Data field, with its update rule."""
    base = TS_TYPES.get(info.type, "any")
    if info.type == "messages":
        ctx.imports.add_type("@langchain/core/messages", "BaseMessage")
    if info.reducer == "collect_items":
        reducer = ctx.helper("collectItems")
        return f"Annotation<any[], any[] | null>({{ reducer: {reducer}, default: () => [] }})"
    if info.update in ("append", "add"):
        if info.type == "messages":
            ctx.imports.add("@langchain/langgraph", "messagesStateReducer")
            ctx.imports.add_type("@langchain/core/messages", "BaseMessageLike")
            return (
                "Annotation<BaseMessage[], BaseMessageLike[]>({\n"
                "  reducer: messagesStateReducer,\n  default: () => [],\n})"
            )
        if info.type == "number":
            return "Annotation<number>({ reducer: (old, add) => old + add, default: () => 0 })"
        if info.type in ("text", "file"):
            return 'Annotation<string>({ reducer: (old, add) => old + add, default: () => "" })'
        return (
            f"Annotation<{base}>({{ reducer: (old, add) => old.concat(add), default: () => [] }})"
        )
    if info.update == "merge":
        reducer = ctx.helper("mergeObjects")
        return f"Annotation<{base}>({{ reducer: {reducer}, default: () => ({{}}) }})"
    return f"Annotation<{base}>"


def _field_lines(an: FlowAnalysis, ctx: TsContext, names: list[str], reuse: bool) -> str:
    lines: list[str] = []
    for fname in names:
        info = an.fields[fname]
        comment = info.description.strip().splitlines()[0] if info.description.strip() else ""
        if info.update != "replace" and not info.private:
            comment = (
                comment.rstrip(".") + "; " if comment else ""
            ) + f"update rule: {info.update}"
        if comment:
            lines.append(doc_comment(comment, 2))
        channel = f"FlowData.spec.{fname}" if reuse else field_channel(info, ctx)
        if "\n" not in channel and len(fname) + len(channel) > 94 and "({ " in channel:
            head, _, rest = channel.partition("({ ")
            parts = rest.removesuffix(" })").split(", ")
            channel = head + "({\n" + "".join(f"  {p},\n" for p in parts) + "})"
        lines.append(f"  {fname}: {indent(channel, 2)},")
    return "\n".join(lines)


def _emit_state(an: FlowAnalysis, ctx: TsContext) -> str:
    blocks = [
        doc_comment("The named fields that steps read and write.")
        + "\nexport const FlowData = Annotation.Root({\n"
        + _field_lines(an, ctx, list(an.fields), reuse=False)
        + "\n});",
        "export type FlowState = typeof FlowData.State;\nexport type FlowUpdate = typeof FlowData.Update;",
    ]
    inputs = [f for f in an.fields if an.fields[f].is_input or an.fields[f].reset is not None]
    if inputs:
        blocks.append(
            doc_comment("What a run takes.")
            + "\nexport const FlowInput = Annotation.Root({\n"
            + _field_lines(an, ctx, inputs, reuse=True)
            + "\n});"
        )
    outputs = [f for f in an.output_fields() if f in an.fields]
    if outputs:
        blocks.append(
            doc_comment("What a run returns.")
            + "\nexport const FlowOutput = Annotation.Root({\n"
            + _field_lines(an, ctx, outputs, reuse=True)
            + "\n});"
        )
    return "\n\n".join(blocks)


def _constants(an: FlowAnalysis, run_config: dict[str, Any]) -> str:
    blocks: list[str] = []
    defaults = _input_defaults(an)
    if defaults:
        blocks.append(f"export const INPUT_DEFAULTS = {ts_literal(defaults)};")
    counters = an.round_counters()
    if counters:
        blocks.append(
            "// Loop round counters; every new run starts them again.\n"
            f"export const ROUND_COUNTERS = {ts_literal(counters)};"
        )
    if run_config:
        blocks.append(f"export const RUN_CONFIG = {ts_literal(run_config)};")
    return "\n\n".join(blocks)


def _run_config(spec: FlowSpec) -> dict[str, Any]:
    config: dict[str, Any] = {}
    if spec.settings.max_steps != DEFAULT_MAX_STEPS:
        config["recursionLimit"] = spec.settings.max_steps
    if spec.settings.max_parallel:
        config["maxConcurrency"] = spec.settings.max_parallel
    return config


# ── wiring ───────────────────────────────────────────────────────────────────


def target_of(an: FlowAnalysis, step_id: str) -> str:
    """A node name for a connection's target: END for Output."""
    return "END" if an.steps[step_id].type == "output" else json.dumps(step_id)


def ts_exit_targets(an: FlowAnalysis, sid: str) -> dict[str, str]:
    """Exit label -> target expression (END or a quoted node name)."""
    return {
        label: target if target == "END" else json.dumps(json.loads(target))
        for label, target in exit_targets(an, sid).items()
    }


def _node_line(sid: str, an: FlowAnalysis, ctx: TsContext, code: TsStepCode) -> list[str]:
    step = an.steps[sid]
    fn = ctx.node_override.get(sid, ctx.fn(sid))
    options: dict[str, str] = {}
    policy = step.run
    if policy.retries:
        retry = {"maxAttempts": policy.retries + 1, "initialInterval": policy.retry_wait * 1000}
        options["retryPolicy"] = ts_literal(retry)
    if policy.timeout:
        options["timeout"] = ts_literal(policy.timeout * 1000)
    if policy.cache:
        options["cachePolicy"] = (
            ts_literal({"ttl": policy.cache_ttl * 1000}) if policy.cache_ttl else "true"
        )
    if policy.wait_for_all:
        options["defer"] = "true"
    options.update(code.node_options)
    args = [json.dumps(sid), fn]
    if options:
        args.append(obj([f"{k}: {v}" for k, v in options.items()], indent_by=2))
    return [f".addNode({', '.join(args)})", *code.extra_nodes]


def _edge_lines(
    sid: str, an: FlowAnalysis, ctx: TsContext, code: TsStepCode, routers: dict[str, str]
) -> list[str]:
    if sid in ctx.edge_override:
        return ctx.edge_override[sid]
    if code.wiring is not None:
        return code.wiring
    if code.node_options.get("ends"):
        return []  # a Jump picks its next step itself
    if sid in routers:
        path_map = ts_exit_targets(an, sid)
        items = [f"{ts_key(k)}: {v}" for k, v in path_map.items()]
        head = f".addConditionalEdges({json.dumps(sid)}, {routers[sid]}, "
        return [f"{head}{obj(items, start=4 + len(head) + 1)})"]
    targets: list[str] = []
    for conn in an.outgoing[sid]:
        target = target_of(an, conn.target)
        if target not in targets:
            targets.append(target)
    return [f".addEdge({json.dumps(sid)}, {target})" for target in targets or ["END"]]


def _emit_build(
    an: FlowAnalysis, ctx: TsContext, codes: dict[str, TsStepCode], routers: dict[str, str]
) -> str:
    ctx.imports.add_type("@langchain/langgraph", "BaseCheckpointSaver", "BaseStore")
    schemas = []
    if any(an.fields[f].is_input or an.fields[f].reset is not None for f in an.fields):
        schemas.append("input: FlowInput")
    if [f for f in an.output_fields() if f in an.fields]:
        schemas.append("output: FlowOutput")
    lines: list[str] = []
    for sid, code in codes.items():
        lines += _node_line(sid, an, ctx, code)
    if an.input_step is not None:
        starts: list[str] = []
        for conn in an.outgoing[an.input_step.id]:
            target = target_of(an, conn.target)
            if target not in starts:
                starts.append(target)
        lines += [f".addEdge(START, {target})" for target in starts]
    for sid, code in codes.items():
        lines += _edge_lines(sid, an, ctx, code, routers)
    lines.append(".compile({ checkpointer, store });")
    graph_args = "FlowData" + (f", {{ {', '.join(schemas)} }}" if schemas else "")
    body = "\n".join("    " + indent(line, 4) for line in lines)
    doc = doc_comment(
        "Wire the steps into a LangGraph graph.\n\n"
        "Pass a checkpointer (for example new MemorySaver()) to keep a Save Point after every "
        "step,\nand a store to remember side effects across retries."
    )
    return (
        f"{doc}\nexport function buildGraph({{\n  checkpointer,\n  store,\n}}: "
        "{ checkpointer?: BaseCheckpointSaver; store?: BaseStore } = {}) {\n"
        f"  return new StateGraph({graph_args})\n{body}\n}}"
    )


# ── main ─────────────────────────────────────────────────────────────────────


def _emit_main(
    an: FlowAnalysis, ctx: TsContext, example: dict[str, Any], run_config: dict[str, Any]
) -> str:
    module = ctx.module
    ctx.imports.add("node:url", "pathToFileURL")
    stateful = an.chat or module.has_interrupts or module.uses_store
    starts = [
        name
        for name, present in (
            ("INPUT_DEFAULTS", _input_defaults(an)),
            ("ROUND_COUNTERS", an.round_counters()),
        )
        if present
    ]
    config_parts: list[str] = []
    body: list[str] = []
    if stateful:
        ctx.imports.add("@langchain/langgraph", "MemorySaver")
        if module.uses_store:
            ctx.imports.add("@langchain/langgraph", "InMemoryStore")
            body.append(
                "const app = buildGraph({ checkpointer: new MemorySaver(), store: new InMemoryStore() });"
            )
        else:
            body.append("const app = buildGraph({ checkpointer: new MemorySaver() });")
        config_parts.append('configurable: { thread_id: "terminal" }')
    else:
        body.append("const app = graph;")
    if run_config:
        config_parts.append("...RUN_CONFIG")
    body.append(
        f"const config = {{ {', '.join(config_parts)} }};" if config_parts else "const config = {};"
    )
    if module.has_interrupts or an.chat:
        ctx.imports.add("node:readline", "createInterface")
        body += [
            "// Answers come one per line: typed, or piped in (nothing more to read: an empty one).",
            "const terminal = createInterface({ input: process.stdin });",
            "const lines = terminal[Symbol.asyncIterator]();",
            "const ask = async (question: string) => {",
            "  process.stdout.write(question);",
            "  const next = await lines.next();",
            '  return next.done ? "" : String(next.value);',
            "};",
        ]

    def finish(var: str) -> list[str]:
        if not module.has_interrupts:
            return []
        ctx.imports.add("@langchain/langgraph", "Command")
        ctx.helper("askInTerminal")
        return [
            f"while ({var}.__interrupt__?.length) {{",
            f"  const answer = await askInTerminal({var}.__interrupt__[0].value as Record<string, any>, ask);",
            f"  {var} = await app.invoke(new Command({{ resume: answer }}), config);",
            "}",
        ]

    start = "".join(f"...{s}, " for s in starts)
    if an.chat:
        payload = f'{{ {start}messages: [{{ role: "user", content: text }}] }}'
        if example:
            body.append(
                f"const extra = process.argv[2] ? JSON.parse(process.argv[2]) : {ts_literal(example)};"
            )
            payload = f'{{ {start}...extra, messages: [{{ role: "user", content: text }}] }}'
        body += [
            "// Chat in the terminal. Save Points keep the conversation between turns.",
            "for (;;) {",
            '  const text = (await ask("you> ")).trim();',
            "  if (!text) break;",
            f"  let result: any = await app.invoke({payload}, config);",
            *("  " + line for line in finish("result")),
            '  console.log("ai>", result.messages.at(-1)?.text);',
            "}",
            "terminal.close();",
        ]
    else:
        merged = f"{{ {start}...inputs }}" if starts else "inputs"
        body += [
            f"const example = {ts_literal(example)};",
            "const inputs = process.argv[2] ? JSON.parse(process.argv[2]) : example;",
            f"let result: any = await app.invoke({merged}, config);",
            *finish("result"),
            "console.log(JSON.stringify(result, null, 2));",
        ]
        if module.has_interrupts:
            body.append("terminal.close();")
    text = "\n".join(("  " + indent(line, 2)) if line else "" for line in body)
    ask = HELPERS["askInTerminal"].code.strip("\n") + "\n\n" if module.has_interrupts else ""
    return (
        section("Run it from the terminal")
        + "\n\n"
        + ask
        + doc_comment(
            "Run the flow on the inputs given as JSON (or the example), and print what it returns."
        )
        + f"\nasync function main(): Promise<void> {{\n{text}\n}}\n\n"
        + "if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {\n"
        + "  await main();\n}"
    )


# ── the project around the module ────────────────────────────────────────────


def package_json(compiled: CompiledTs) -> str:
    name = compiled.module_name.replace("_", "-")
    data = {
        "name": name,
        "version": "0.1.0",
        "private": True,
        "description": f"Exported from Easy Chain: {compiled.analysis.spec.name}",
        "type": "module",
        "main": f"dist/{compiled.module_name}.js",
        "engines": {"node": NODE_ENGINE},
        "scripts": {
            "build": "tsc",
            "typecheck": "tsc --noEmit",
            "prestart": "tsc",
            "start": f"node dist/{compiled.module_name}.js",
        },
        "dependencies": compiled.dependencies,
        "devDependencies": compiled.dev_dependencies,
    }
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


TSCONFIG = {
    "compilerOptions": {
        "target": "ES2022",
        "module": "NodeNext",
        "moduleResolution": "NodeNext",
        "lib": ["ES2023"],
        "types": ["node"],
        "strict": True,
        "esModuleInterop": True,
        "skipLibCheck": True,
        "allowJs": True,
        "checkJs": False,
        "outDir": "dist",
        "rootDir": "src",
    },
    "include": ["src"],
}


def tsconfig_json() -> str:
    return json.dumps(TSCONFIG, indent=2) + "\n"
