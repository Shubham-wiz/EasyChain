"""Agent, Deep Agent and Helper steps in TypeScript.

An Agent is LangChain.js's ``createAgent``; a Deep Agent is deepagents' ``createDeepAgent``
(the JavaScript package of the same library the Python export uses), and its Helpers are
deepagents sub-agents. Other steps become the agent's tools through ``tool()``, each running
the step's own function; Add-ons are LangChain.js's agent middleware.
"""

from __future__ import annotations

from typing import Any

from ....steps.agent import has_run_policy, tool_description
from ....steps.deep_agent import skill_files
from ...templates import variables
from ..codegen import TsContext, TsStepCode
from ..packages import version_of
from ..tscode import array, call, camel, doc_comment, indent, obj, pascal, ts_literal, ts_str
from .ai import emit_zod, function, step_doc

_ARG_TYPES = {
    "text": "z.string()",
    "number": "z.number()",
    "yes_no": "z.boolean()",
    "list": "z.array(z.any())",
    "object": "z.record(z.string(), z.any())",
    "file": "z.string()",
}


def _names(ids: list[str]) -> str:
    return f"{', '.join(ids[:-1])} and {ids[-1]}" if len(ids) > 1 else ids[0]


def _instructions(step: Any, text: str, ctx: TsContext, definitions: list[str]) -> str | None:
    """The role and rules as a constant (filled with Flow Data when they use it)."""
    if not text.strip():
        return None
    const = ctx.names.claim(f"{step.id}_instructions".upper())
    definitions.append(f"export const {const} = {ts_str(text.strip(), multiline=True)};")
    return f"{ctx.helper('fill')}({const}, data)" if variables(text) else const


def _output_schema(step: Any, ctx: TsContext, definitions: list[str]) -> str | None:
    s = step.settings
    if s.output is None:
        return None
    schema = ctx.names.claim(f"{pascal(step.id)}Answer")
    what = s.output.description.strip() or f"The answer of “{step.name or step.id}”."
    definitions += emit_zod(s.output, schema, what, ctx)
    ctx.imports.add("langchain", "toolStrategy")
    return schema


def tool_factory(tool: Any, ctx: TsContext) -> tuple[str, list[str]]:
    """``<tool>Tool(data)``: the step as a LangChain.js tool (written once per module)."""
    from . import emit_step

    emitted = ctx.module.agent_tools
    if tool.id in emitted:
        return emitted[tool.id], []
    an = ctx.an
    handler = an.handlers[tool.id]
    code = emit_step(tool, ctx)
    defs = list(code.definitions)
    step_fn = code.node or ctx.fn(tool.id)
    factory = ctx.names.claim(f"{camel(tool.id)}Tool")
    emitted[tool.id] = factory
    ctx.imports.add("langchain", "tool")
    ctx.imports.add("zod", "z")
    params: list[str] = []
    fields: list[str] = []
    for name in an.tool_args(tool.id):
        zod = _ARG_TYPES.get(an.field_type(name), "z.string()")
        info = an.fields.get(name)
        desc = info.description.strip().splitlines()[0] if info and info.description.strip() else ""
        if desc:
            zod += f".describe({ts_str(desc)})"
        fields.append(f"{name}: {zod}")
        params.append(name)
    primary = handler.primary_output(tool)
    writes = handler.writes(tool, an)
    result = f"result.{primary}" if primary and primary in writes else "result"
    call_data = "{ ...data, " + ", ".join(params) + " }" if params else "data"
    run = f"{step_fn}({call_data})"
    if has_run_policy(tool):
        # The step's own time limit and retries (LangGraph applies them to steps in the flow;
        # a tool call isn't one, so the tool applies them itself).
        policy = []
        if tool.run.timeout:
            policy.append(f"timeout: {ts_literal(tool.run.timeout)}")
        if tool.run.retries:
            policy.append(f"maxAttempts: {tool.run.retries + 1}")
            policy.append(f"initialInterval: {ts_literal(tool.run.retry_wait)}")
        runner = ctx.helper("withRunPolicy")
        run = f"{runner}(() => {run}, {obj(policy)})"
    args = "{ " + ", ".join(params) + " }" if params else ""
    description = tool_description(tool, handler)
    schema = f"z.object({obj(fields, 4)})" if fields else "z.object({})"
    args_text = ", ".join(params)
    lines = [
        "return tool(",
        f"  async ({args}) => {{",
        f"    const result: Record<string, any> = await {run};",
        f"    return {ctx.helper('asText')}({result});",
        "  },",
        f"  {{ name: {ts_str(tool.id)}, description: {ts_str(description)}, schema: {schema} }},",
        ");",
    ]
    if len(lines[5]) > 100:
        lines[5:6] = [
            "  {",
            f"    name: {ts_str(tool.id)},",
            f"    description: {ts_str(description)},",
            f"    schema: {indent(schema, 4)},",
            "  },",
        ]
    body = "\n".join("  " + line for line in lines)
    doc = doc_comment(
        f"{handler.label} “{tool.name or tool.id}” as a tool for agents: {tool.id}({args_text})."
    )
    factory_code = f"{doc}\nexport function {factory}(data: FlowState) {{\n{body}\n}}"
    return factory, [*defs, factory_code]


def _tools(step: Any, s: Any, ctx: TsContext, definitions: list[str]) -> list[str]:
    an = ctx.an
    calls: list[str] = []
    for tool_id in s.tools:
        tool = an.steps.get(tool_id)
        if tool is None or tool_id == step.id:
            continue
        factory, defs = tool_factory(tool, ctx)
        definitions += defs
        calls.append(f"{factory}(data)")
    if getattr(s.addons, "memory", False):
        calls.append(f"...{ctx.helper('memoryTools')}(data)")
        ctx.module.uses_store = True
    return calls


def middleware(
    step: Any, ctx: TsContext, model_name: str | None = None, todo_list: bool = True
) -> list[str]:
    """Add-ons as LangChain.js middleware. ``model_name`` is the model add-ons that need one
    use (a Helper's comes from its Deep Agent)."""
    s = step.settings
    a = s.addons
    out: list[str] = []

    def use(name: str) -> str:
        ctx.imports.add("langchain", name)
        return name

    def model() -> str:
        return ctx.model_call(model_name or s.model)

    for kind in a.pii:
        out.append(
            f"{use('piiMiddleware')}({ts_str(kind)}, {{ strategy: {ts_str(a.pii_strategy)} }})"
        )
    if a.summarise:
        out.append(
            f"{use('summarizationMiddleware')}("
            + obj(
                [
                    f"model: {model()}",
                    f"trigger: {{ tokens: {a.summarise_after} }}",
                    f"keep: {{ messages: {a.summarise_keep} }}",
                ]
            )
            + ")"
        )
    if a.clear_tool_results:
        edit = (
            f"new {use('ClearToolUsesEdit')}({{ trigger: {{ tokens: {a.clear_tool_results} }} }})"
        )
        out.append(f"{use('contextEditingMiddleware')}({{ edits: [{edit}] }})")
    if a.select_tools:
        out.append(
            f"{use('llmToolSelectorMiddleware')}({{ model: {model()}, maxTools: {a.select_tools} }})"
        )
    if a.todo_list and todo_list:
        out.append(f"{use('todoListMiddleware')}()")
    if a.approve_tools:
        rules = {
            name: {"allowedDecisions": ["approve", "edit", "reject"]} for name in a.approve_tools
        }
        out.append(
            f"{use('humanInTheLoopMiddleware')}("
            + obj(
                [
                    f"interruptOn: {ts_literal(rules)}",
                    'descriptionPrefix: "The agent wants to use a tool that needs your approval"',
                ]
            )
            + ")"
        )
    if a.max_model_calls:
        out.append(f"{ctx.helper('modelCallLimit')}({a.max_model_calls})")
    if a.max_tool_calls:
        out.append(f"{use('toolCallLimitMiddleware')}({{ runLimit: {a.max_tool_calls} }})")
    if a.fallback_models:
        fallbacks = ", ".join(ctx.model_call(m) for m in a.fallback_models)
        out.append(f"{use('modelFallbackMiddleware')}({fallbacks})")
    if a.model_retries:
        out.append(
            f'{use("modelRetryMiddleware")}({{ maxRetries: {a.model_retries}, onFailure: "error" }})'
        )
    if a.tool_errors == "tell_agent":
        out.append(f"{use('toolErrorMiddleware')}({{ onError: {ctx.helper('tellAgent')} }})")
    if a.tool_retries:
        out.append(
            f'{use("toolRetryMiddleware")}({{ maxRetries: {a.tool_retries}, onFailure: "error" }})'
        )
    if a.emulate_tools:
        out.append(f"{use('toolEmulatorMiddleware')}({{ model: {model()} }})")
    return out


def _messages(step: Any, ctx: TsContext) -> tuple[str, str]:
    """The field the agent works on, and the messages that start it."""
    handler = ctx.an.handlers[step.id]
    field = handler.input_field(step, ctx.an) or "question"
    ftype = ctx.field_type(field)
    if ftype == "messages":
        return field, f"data.{field} ?? []"
    ctx.imports.add("langchain", "HumanMessage")
    if ftype in ("list", "object"):
        value = f"{ctx.helper('asText')}(data.{field})"
    else:
        value = f'String(data.{field} ?? "")'
    return field, f"[new HumanMessage({value})]"


def _answer(step: Any, ctx: TsContext, schema: str | None) -> tuple[list[str], list[str]]:
    """Lines that check the answer, and the Flow Data it returns."""
    s = step.settings
    out_type = ctx.an.handlers[step.id].writes(step, ctx.an)[s.save_as]
    tail: list[str] = []
    returns: list[str] = []
    last = 'result.messages.at(-1)?.text ?? ""'
    if schema:
        tail += [
            "if (!result.structuredResponse) {",
            "  // A limit (or an error the agent was told about) ended it before it answered.",
            "  throw new Error(`The agent stopped before it answered: ${result.messages.at(-1)?.text}`);",
            "}",
            "const answer = result.structuredResponse;",
        ]
        returns.append(f"{s.save_as}: answer")
        if s.output.spread:
            returns += [
                f"{f.name}: answer.{f.name}" + ("" if f.required else " ?? undefined")
                for f in s.output.fields
            ]
    elif out_type == "messages":
        ctx.imports.add("langchain", "AIMessage")
        returns.append(f"{s.save_as}: [new AIMessage({last})]")
    else:
        returns.append(f"{s.save_as}: {last}")
    if s.save_messages:
        returns.append(f"{s.save_messages}: result.messages")
    return tail, returns


def emit_agent(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    an = ctx.an
    fn = ctx.fn(step.id)
    ctx.imports.add("langchain", "createAgent")
    definitions: list[str] = []
    instructions = _instructions(step, s.instructions, ctx, definitions)
    schema = _output_schema(step, ctx, definitions)
    tools = _tools(step, s, ctx, definitions)
    addons = middleware(step, ctx)
    options = {"temperature": ts_literal(s.temperature)} if s.temperature is not None else {}
    args = [f"model: {ctx.model_call(s.model, options)}", f"tools: {array(tools, 2)}"]
    if instructions:
        args.append(f"systemPrompt: {instructions}")
    if addons:
        args.append(f"middleware: {array(addons, 2)}")
    if schema:
        args.append(f"responseFormat: toolStrategy({schema})")
    args.append(f"name: {ts_str(step.id)}")
    field, messages = _messages(step, ctx)
    tail, returns = _answer(step, ctx, schema)
    tool_ids = [t.id for t in an.handlers[step.id].tool_steps(step, an)]
    uses = f" and the tool{'s' if len(tool_ids) > 1 else ''} {_names(tool_ids)}" if tool_ids else ""
    doc = step_doc(
        step,
        ctx,
        f"Works on `{field}` using {s.model}{uses}, and saves its answer as `{s.save_as}`.",
    )
    body = [
        f"const agent = createAgent({obj(args, 2)});",
        "const result = await "
        + call(
            "agent.invoke",
            [f"{{ messages: {messages} }}", f"{{ recursionLimit: {s.max_steps} }}"],
            15,
        )
        + ";",
        *tail,
        f"return {obj(returns, 2)};",
    ]
    definitions.append(function(fn, doc, body))
    return TsStepCode(definitions, node=fn)


# ── Deep Agents and their Helpers ─────────────────────────────────────────────


def _use_deepagents(ctx: TsContext) -> None:
    ctx.module.package("deepagents")
    version_of("deepagents")


def _skill_sources(agent_id: str, names: list[str]) -> str | None:
    return f'["/skills/{agent_id}/"]' if names else None


def _helper_spec(helper: Any, ctx: TsContext, owner: Any) -> tuple[str, list[str]]:
    """``<helper>Helper(data)``: a Helper as a deepagents SubAgent spec."""
    s = helper.settings
    an = ctx.an
    handler = an.handlers[helper.id]
    _use_deepagents(ctx)
    ctx.imports.add("deepagents", "createFilesystemMiddleware")
    ctx.imports.add_type("deepagents", "SubAgent")
    files = ctx.helper("FILE_TOOLS")
    definitions: list[str] = []
    instructions = _instructions(helper, s.instructions, ctx, definitions)
    tools = _tools(helper, s, ctx, definitions)
    model_name = handler.model_of(helper, an)
    temperature = s.temperature
    if temperature is None and not s.model:
        temperature = owner.settings.temperature
    options = {"temperature": ts_literal(temperature)} if temperature is not None else {}
    description = " ".join((helper.description or helper.name or f"The helper {helper.id}").split())
    entries = [f"name: {ts_str(helper.id)}", f"description: {ts_str(description)}"]
    if instructions:
        entries.append(f"systemPrompt: {instructions}")
    entries.append(f"model: {ctx.model_call(model_name, options)}")
    entries.append(f"tools: {array(tools, 4)}")
    stack = [
        f"createFilesystemMiddleware({{ tools: {files} }})",
        *middleware(helper, ctx, model_name),
    ]
    entries.append(f"middleware: {array(stack, 4)}")
    sources = _skill_sources(helper.id, s.skills)
    if sources:
        entries.append(f"skills: {sources}")
    factory = ctx.names.claim(f"{camel(helper.id)}Helper")
    tool_ids = [t.id for t in handler.tool_steps(helper, an)]
    uses = (
        f", works on them with the tool{'s' if len(tool_ids) > 1 else ''} {_names(tool_ids)}"
        if tool_ids
        else ""
    )
    doc = step_doc(
        helper,
        ctx,
        f"A sub-agent of `{owner.id}`: it gets tasks from it{uses}, and replies using "
        f"{model_name}.",
    )
    definitions.append(function(factory, doc, [f"return {obj(entries, 2)};"], "Promise<SubAgent>"))
    return factory, definitions


def emit_deep_agent(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    an = ctx.an
    fn = ctx.fn(step.id)
    handler = an.handlers[step.id]
    _use_deepagents(ctx)
    ctx.imports.add("deepagents", "createDeepAgent", "createFilesystemMiddleware")
    ctx.imports.add("langchain", "todoListMiddleware")
    ctx.imports.add_type("@langchain/core/tools", "StructuredTool")
    files = ctx.helper("FILE_TOOLS")
    definitions: list[str] = []
    instructions = _instructions(step, s.instructions, ctx, definitions)
    schema = _output_schema(step, ctx, definitions)
    tools = _tools(step, s, ctx, definitions)

    helpers: list[str] = []
    helper_ids: list[str] = []
    team_skills = skill_files(step.id, s.skills)
    for helper in handler.helper_steps(step, an):
        factory, defs = _helper_spec(helper, ctx, step)
        definitions += defs
        helpers.append(f"await {factory}(data)")
        helper_ids.append(helper.id)
        team_skills.update(skill_files(helper.id, helper.settings.skills))
    skills_const = None
    if team_skills:
        skills_const = ctx.names.claim(f"{step.id}_skills".upper())
        entries = "".join(
            f"  {ts_str(k)}: {ts_str(v, multiline=True)},\n" for k, v in team_skills.items()
        )
        definitions.append(
            f"// The skills (from the Skills library) of “{step.name or step.id}” and its "
            f"Helpers, in their files.\nexport const {skills_const}: Record<string, string> = "
            f"{{\n{entries}}};"
        )

    options = {"temperature": ts_literal(s.temperature)} if s.temperature is not None else {}
    body = [f"const model = {ctx.model_call(s.model, options)};"]
    body.append(f"const tools: StructuredTool[] = {array(tools, 2)};")
    addons = middleware(step, ctx, todo_list=False)
    body.append(f"const addons = {array(addons, 2)};")
    stack = f"[todoListMiddleware(), createFilesystemMiddleware({{ tools: {files} }}), ...addons]"
    sources = _skill_sources(step.id, s.skills)
    general = f"{ctx.helper('generalHelper')}(model, tools, addons" + (
        f", {sources})" if sources else ")"
    )
    args = ["model", "tools"]
    if instructions:
        args.append(f"systemPrompt: {instructions}")
    args.append(f"middleware: {stack}")
    if sources:
        args.append(f"skills: {sources}")
    args.append(f"subagents: {array([general, *helpers], 2)}")
    if schema:
        args.append(f"responseFormat: toolStrategy({schema})")
    args.append(f"name: {ts_str(step.id)}")
    body.append(f"const agent = createDeepAgent({obj(args, 2)});")

    field, messages = _messages(step, ctx)
    entries = [f"messages: {messages}"]
    if s.files or skills_const:
        kept = f"data.{s.files}" if s.files else "undefined"
        extra = f", {skills_const}" if skills_const else ""
        entries.append(f"files: {ctx.helper('agentFiles')}({kept}{extra})")
    body.append(
        "const result = await "
        + call("agent.invoke", [obj(entries, 2), f"{{ recursionLimit: {s.max_steps} }}"], 15)
        + ";"
    )
    tail, returns = _answer(step, ctx, schema)
    if s.files:
        returns.append(f"{s.files}: {ctx.helper('flowFiles')}(result.files)")
    if s.save_todos:
        returns.append(f"{s.save_todos}: result.todos ?? []")
    body += [*tail, f"return {obj(returns, 2)};"]

    tool_ids = [t.id for t in handler.tool_steps(step, an)]
    uses = f" and the tool{'s' if len(tool_ids) > 1 else ''} {_names(tool_ids)}" if tool_ids else ""
    team = (
        f", hands tasks to the Helper{'s' if len(helper_ids) > 1 else ''} {_names(helper_ids)}"
        if helper_ids
        else ""
    )
    keeps = f", keeps its files in `{s.files}`" if s.files else ""
    doc = step_doc(
        step,
        ctx,
        f"Works on `{field}` using {s.model}{uses}{team}{keeps}, and saves its answer as "
        f"`{s.save_as}`.",
    )
    definitions.append(function(fn, doc, body))
    return TsStepCode(definitions, node=fn)
