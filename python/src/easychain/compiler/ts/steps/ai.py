"""AI Model and Instructions steps in TypeScript, and structured replies as zod schemas."""

from __future__ import annotations

from typing import Any

from ....providers import split_model
from ...templates import to_fstring_template
from ..codegen import TsContext, TsStepCode
from ..tscode import array, camel, doc_comment, obj, pascal, ts_literal, ts_str

_SCALARS = {
    "text": "z.string()",
    "number": "z.number()",
    "whole_number": "z.number().int()",
    "yes_no": "z.boolean()",
}


def title(step: Any, ctx: TsContext) -> str:
    return ctx.an.handlers[step.id].title(step)


def step_doc(step: Any, ctx: TsContext, detail: str) -> str:
    return doc_comment(f"{title(step, ctx)}\n\n{detail}")


def function(fn: str, doc: str, body: list[str], returns: str = "Promise<FlowUpdate>") -> str:
    """An exported async step function: ``export async function fn(data: FlowState)``."""
    lines = "\n".join(("  " + line.replace("\n", "\n  ")) if line else "" for line in body)
    return f"{doc}\nexport async function {fn}(data: FlowState): {returns} {{\n{lines}\n}}"


def model_options(settings: Any, provider: str | None) -> dict[str, str]:
    """An AI Model step's settings as initChatModel options (TypeScript source values)."""
    options: dict[str, str] = {}
    if settings.temperature is not None:
        options["temperature"] = ts_literal(settings.temperature)
    if settings.max_tokens is not None:
        options["maxTokens"] = ts_literal(settings.max_tokens)
    if settings.reasoning_effort:
        options["reasoning"] = obj([f"effort: {ts_str(settings.reasoning_effort)}"])
    if settings.stop:
        options["stop"] = ts_literal(list(settings.stop))
    if settings.timeout is not None:
        options["timeout"] = ts_literal(settings.timeout * 1000)  # milliseconds in LangChain.js
    if settings.max_retries is not None:
        options["maxRetries"] = ts_literal(settings.max_retries)
    if settings.base_url:
        if provider == "ollama":
            options["baseUrl"] = ts_str(settings.base_url)
        elif provider == "anthropic":
            options["anthropicApiUrl"] = ts_str(settings.base_url)
        else:
            options["configuration"] = obj([f"baseURL: {ts_str(settings.base_url)}"])
    if settings.api_key:
        options["apiKey"] = f'process.env[{ts_str(settings.api_key)}] ?? ""'
    return options


def prompt_arg(field: str, ctx: TsContext) -> str:
    """What an AI Model sends: the field as it is for text and messages, JSON for data."""
    ftype = ctx.field_type(field)
    if ftype in ("text", "messages", "file"):
        return f"data.{field}"
    if ftype in ("list", "object"):
        return f"JSON.stringify(data.{field})"
    return f"String(data.{field})"


# ── structured replies ───────────────────────────────────────────────────────


def emit_zod(output: Any, name: str, doc: str, ctx: TsContext) -> list[str]:
    """zod schemas for a structured reply, nested ones first."""
    ctx.imports.add("zod", "z")
    blocks: list[str] = []

    def build(schema_name: str, fields: list[Any], text: str) -> None:
        entries: list[str] = []
        for f in fields:
            value = _zod_type(f, schema_name)
            if not f.required:
                # Not every reply has it; OpenAI's structured output wants it null then.
                value += ".nullable()"
            if f.description.strip():
                value += f".describe({ts_str(' '.join(f.description.split()))})"
            entries.append(f"{f.name}: {value}")
        body = obj(entries)
        blocks.append(
            f"export const {schema_name} = z\n  .object({body.replace(chr(10), chr(10) + '  ')})\n"
            f"  .describe({ts_str(' '.join(text.split()))});"
        )

    def _zod_type(f: Any, owner: str) -> str:
        if f.type in _SCALARS:
            return _SCALARS[f.type]
        if f.type == "choice":
            return f"z.enum({ts_literal(list(f.options))})"
        if f.type == "object" or (f.type == "list" and f.items == "object"):
            singular = (
                f.name[:-1]
                if f.type == "list" and f.name.endswith("s") and not f.name.endswith("ss")
                else f.name
            )
            nested = ctx.names.claim(f"{owner}{pascal(singular)}")
            build(nested, f.fields, f.description or f"One {f.name.replace('_', ' ')}.")
            return f"z.array({nested})" if f.type == "list" else nested
        if f.type == "list":
            return f"z.array({_SCALARS.get(f.items, 'z.string()')})"
        return "z.any()"

    build(name, output.fields, doc)
    return blocks


# ── Instructions ─────────────────────────────────────────────────────────────


def emit_instructions(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    fn = ctx.fn(step.id)
    handler = ctx.an.handlers[step.id]
    ctx.imports.add("@langchain/core/prompts", "ChatPromptTemplate")
    template = ctx.names.claim(f"{camel(step.id)}Template")
    constants: list[str] = []

    def text(role: str, value: str) -> str:
        value = to_fstring_template(value)
        if "\n" not in value:
            return ts_str(value)
        # Multi-line text reads best as a module-level constant.
        const = ctx.names.claim(f"{step.id}_{role}".upper())
        constants.append(f"const {const} = {ts_str(value, multiline=True)};")
        return const

    messages: list[str] = []
    if s.system.strip():
        messages.append(f'["system", {text("system", s.system)}]')
    for n, example in enumerate(s.examples, start=1):
        role = "human" if example.role == "user" else "ai"
        messages.append(f'["{role}", {text(f"example_{n}", example.content)}]')
    if s.history:
        ctx.imports.add("@langchain/core/prompts", "MessagesPlaceholder")
        messages.append(f"new MessagesPlaceholder({ts_str(s.history)})")
    if s.user.strip():
        messages.append(f'["human", {text("message", s.user)}]')
    head = f"const {template} = ChatPromptTemplate.fromMessages("
    definition = f"{head}{array(messages, start=len(head) + 2)});"

    values: list[str] = []
    for name in handler.template_vars(step):
        if ctx.field_type(name) in ("list", "object"):
            # Lists and objects read better in a prompt as text than as JSON on one line.
            values.append(f"{name}: {ctx.helper('asText')}(data.{name})")
        else:
            values.append(f'{name}: data.{name} ?? ""')
    if s.history:
        values.append(f"{s.history}: data.{s.history} ?? []")
    used = ", ".join(f"{{{v}}}" for v in handler.template_vars(step))
    detail = f"Fills in {used} and saves" if used else "Saves"
    code = function(
        fn,
        step_doc(step, ctx, f"{detail} the prompt messages as `{s.save_as}`."),
        [
            f"const prompt = await {template}.invoke({obj(values, 2)});",
            f"return {{ {s.save_as}: prompt.toChatMessages() }};",
        ],
    )
    return TsStepCode(["\n\n".join([*constants, definition]), code], node=fn)


# ── AI Model ─────────────────────────────────────────────────────────────────


def emit_ai_model(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    fn = ctx.fn(step.id)
    handler = ctx.an.handlers[step.id]
    field = handler.prompt_field(step, ctx.an) or "prompt"
    arg = prompt_arg(field, ctx)
    provider, _ = split_model(s.model)
    model = ctx.model_call(s.model, model_options(s, provider))
    if s.output is not None:
        return _emit_structured(step, ctx, fn, field, arg, model)
    out_type = handler.writes(step, ctx.an)[s.save_as]
    result = "[reply]" if out_type == "messages" else "reply.text"
    code = function(
        fn,
        step_doc(step, ctx, f"Sends `{field}` to {s.model} and saves the reply as `{s.save_as}`."),
        [
            f"const model = {model};",
            f"const reply = await model.invoke({arg});",
            f"return {{ {s.save_as}: {result} }};",
        ],
    )
    return TsStepCode([code], node=fn)


def _emit_structured(
    step: Any, ctx: TsContext, fn: str, field: str, arg: str, model: str
) -> TsStepCode:
    s = step.settings
    output = s.output
    schema = ctx.names.claim(f"{pascal(step.id)}Reply")
    what = output.description.strip() or f"The reply of “{step.name or step.id}”."
    schemas = emit_zod(output, schema, what, ctx)
    structured = f"model.withStructuredOutput({schema}, {{ name: {ts_str(schema)} }})"
    if output.retries:
        # Ask again when a reply doesn't fit the format.
        structured += f".withRetry({{ stopAfterAttempt: {output.retries + 1} }})"
    spread = [f for f in output.fields] if output.spread else []
    # A field the reply may leave out (null) isn't set in Flow Data.
    values = [f"{s.save_as}: reply"] + [
        f"{f.name}: reply.{f.name}" + ("" if f.required else " ?? undefined") for f in spread
    ]
    note = (
        f" Each field is also saved on its own: {', '.join(f'`{f.name}`' for f in spread)}."
        if spread
        else ""
    )
    code = function(
        fn,
        step_doc(
            step,
            ctx,
            f"Sends `{field}` to {s.model} and saves the reply, in the {schema} format, as "
            f"`{s.save_as}`.{note}",
        ),
        [
            f"const model = {model};",
            f"const structured = {structured};",
            f"const reply = await structured.invoke({arg});",
            "if (!reply) {",
            f"  throw new Error({ts_str(f'The model didn’t reply in the {schema} format.')});",
            "}",
            f"return {obj(values, 2)};",
        ],
    )
    return TsStepCode([*schemas, code], node=fn)
