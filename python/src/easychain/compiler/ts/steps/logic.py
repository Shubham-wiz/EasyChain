"""Decision and Jump steps in TypeScript: rules, Pro expressions and the AI's pick."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from ....providers import model_info
from ....steps.logic import _number, round_counter
from ...templates import variables
from ..codegen import TsContext, TsStepCode, ts_exit_targets
from ..expressions import ts_condition, ts_expression
from ..tscode import array, doc_comment, obj, pascal, ts_literal, ts_regex, ts_str
from .ai import function, step_doc


def python_regex(pattern: str) -> str:
    """A Python regular expression in JavaScript's spelling (named groups differ)."""
    pattern = re.sub(r"\(\?P<([A-Za-z_][A-Za-z0-9_]*)>", r"(?<\1>", pattern)
    return re.sub(r"\(\?P=([A-Za-z_][A-Za-z0-9_]*)\)", r"\\k<\1>", pattern)


def condition_ts(cond: Any, field_type: str, ctx: TsContext) -> str:
    """TypeScript for one rule, reading fields from ``data``; Python's meaning is kept."""
    if cond.expression:
        return ts_condition(cond.expression, ctx.helper)
    get = f"data.{cond.field}"
    op, value = cond.op, cond.value
    if op in ("is_empty", "is_false"):
        return f"!{ctx.helper('truthy')}({get})"
    if op in ("is_not_empty", "is_true"):
        return f"{ctx.helper('truthy')}({get})"
    if op in ("longer_than", "shorter_than"):
        sign = ">" if op == "longer_than" else "<"
        return f"{ctx.helper('size')}({get}) {sign} {ts_literal(_number(value))}"
    if op in ("greater_than", "less_than"):
        sign = ">" if op == "greater_than" else "<"
        return f"Number({get} || 0) {sign} {ts_literal(_number(value))}"
    text = f"{ctx.helper('text')}({get})"
    if op == "matches":
        return f"{ts_regex(python_regex(str(value)), 'i')}.test({text})"
    if op in ("equals", "not_equals"):
        same = op == "equals"
        if field_type == "number" and _number(value) is not None:
            return f"{get} {'===' if same else '!=='} {ts_literal(_number(value))}"
        if field_type == "yes_no" or isinstance(value, bool):
            truthy = str(value).strip().lower() in ("true", "yes", "1")
            sign = "===" if same else "!=="
            return f"{ctx.helper('truthy')}({get}) {sign} {'true' if truthy else 'false'}"
        wanted = json.dumps(str(value).strip().lower(), ensure_ascii=False)
        return f"{text}.trim().toLowerCase() {'===' if same else '!=='} {wanted}"
    if op in ("contains", "not_contains"):
        neg = "!" if op == "not_contains" else ""
        if field_type == "list":
            return f"{neg}({get} ?? []).includes({ts_literal(value)})"
        return f"{neg}{text}.toLowerCase().includes({ts_str(str(value).lower())})"
    if op in ("starts_with", "ends_with"):
        method = "startsWith" if op == "starts_with" else "endsWith"
        return f"{text}.toLowerCase().{method}({ts_str(str(value).lower())})"
    raise ValueError(f"Unknown condition {op}")


def conditions_body(
    exits: list[Any],
    otherwise: str,
    ctx: TsContext,
    result: Callable[[str], str] | None = None,
) -> list[str]:
    """Lines that check exit rules top to bottom and return the first match."""
    out = result or ts_str
    body: list[str] = []
    for ex in exits:
        if ex.when is None:
            body.append(f"return {out(ex.label)};")
            return body
        src = condition_ts(ex.when, ctx.field_type(ex.when.field), ctx)
        body.append(f"if ({src}) return {out(ex.label)};")
    body.append(f"return {out(otherwise)};")
    return body


def router(name: str, doc: str, body: list[str], param: str = "data") -> str:
    lines = "\n".join("  " + line.replace("\n", "\n  ") for line in body)
    return f"{doc_comment(doc)}\nexport function {name}({param}: FlowState): string {{\n{lines}\n}}"


def _guard_lines(step: Any) -> list[str]:
    s = step.settings
    if not s.max_rounds:
        return []
    counter = round_counter(step)
    leave = s.when_max or s.otherwise
    return [
        f"if ((data.{counter} ?? 0) >= {s.max_rounds}) return {ts_str(leave)}; // round limit reached"
    ]


def emit_decision(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    fn = ctx.fn(step.id)
    route = ctx.names.claim(f"route{pascal(step.id)}")
    name = step.name or step.id
    if s.mode == "ai":
        return _emit_ai(step, ctx, fn, route)
    if s.max_rounds:
        counter = round_counter(step)
        node = function(
            fn,
            step_doc(step, ctx, f"Counts the rounds in `{counter}`; {route} below picks the exit."),
            [f"return {{ {counter}: (data.{counter} ?? 0) + 1 }};"],
        )
    else:
        node = function(
            fn,
            step_doc(step, ctx, f"Changes no data; {route} below picks the exit."),
            ["return {};"],
        )
    body = _guard_lines(step) + conditions_body(s.exits, s.otherwise, ctx)
    routing = router(route, f'Pick the exit for the Decision "{name}".', body)
    return TsStepCode([node, routing], node=fn, router=route)


def _emit_ai(step: Any, ctx: TsContext, fn: str, route: str) -> TsStepCode:
    s = step.settings
    handler = ctx.an.handlers[step.id]
    field = handler.input_field(step, ctx.an) or "input"
    pick = ctx.helper("pickExit")
    exits_const = ctx.names.claim(f"{step.id}_exits".upper())
    guide_const = ctx.names.claim(f"{step.id}_guidance".upper())
    lines = [s.instructions.strip()] if s.instructions.strip() else []
    lines.append("Choose the exit that fits best. Reply with the exit name only.")
    lines.append("")
    lines.append("Exits:")
    for ex in s.exits:
        lines.append(f"- {ex.label}" + (f": {ex.description}" if ex.description else ""))
    lines.append(f"- {s.otherwise}: none of the above")
    labels = [e.label for e in s.exits]
    consts = (
        f"export const {exits_const} = {ts_literal(labels)};\n"
        f"export const {guide_const} = {ts_str(chr(10).join(lines), multiline=True)};"
    )
    # Flow Data in the guidance ({field}) is filled in at each visit (a supervisor in a loop
    # sees what the specialists added).
    guidance = (
        f"{ctx.helper('fill')}({guide_const}, data)" if variables(s.instructions) else guide_const
    )
    if ctx.field_type(field) == "messages":
        content = f'data.{field}?.at(-1)?.text ?? ""'
    else:
        content = f'String(data.{field} ?? "")'
    info = model_info(s.model)
    options = {} if info is not None and not info.accepts_temperature else {"temperature": "0"}
    model = ctx.model_call(s.model, options)
    values = [f"{s.save_as}: {pick}(reply.text, {exits_const}, {ts_str(s.otherwise)})"]
    if s.max_rounds:
        counter = round_counter(step)
        values.append(f"{counter}: (data.{counter} ?? 0) + 1")
    node = function(
        fn,
        step_doc(
            step, ctx, f"Asks {s.model} which exit fits `{field}` and saves it as `{s.save_as}`."
        ),
        [
            f"const model = {model};",
            "const reply = await model.invoke("
            + array([f'["system", {guidance}]', f'["human", {content}]'], start=37)
            + ");",
            f"return {obj(values, 2)};",
        ],
    )
    body = _guard_lines(step) + [f"return data.{s.save_as} || {ts_str(s.otherwise)};"]
    routing = router(route, f'Follow the exit the AI picked for "{step.name or step.id}".', body)
    return TsStepCode([consts, node, routing], node=fn, router=route)


def _template_value(text: str, ctx: TsContext) -> str:
    """TypeScript for a value typed as text with {field} placeholders (a lone {field} keeps
    the field's value as it is)."""
    whole = re.fullmatch(r"\{([a-z][a-z0-9_]*)\}", text.strip())
    if whole:
        return f"data.{whole.group(1)}"
    if re.search(r"\{(?:secret:)?[A-Za-z_][A-Za-z0-9_]*\}", text):
        return f"{ctx.helper('fill')}({ts_str(text)}, data)"
    return ts_str(text)


def jump_targets(step: Any, ctx: TsContext) -> dict[str, str]:
    targets = ts_exit_targets(ctx.an, step.id)
    # A single plain connection works for a Jump with no rules.
    plain = [c for c in ctx.an.outgoing[step.id] if c.exit is None]
    if plain and not step.settings.exits:
        target = ctx.an.steps[plain[0].target]
        targets[step.settings.otherwise] = (
            "END" if target.type == "output" else json.dumps(plain[0].target)
        )
    return targets


def emit_jump(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    fn = ctx.fn(step.id)
    ctx.imports.add("@langchain/langgraph", "Command")
    targets = jump_targets(step, ctx)
    what = ", ".join(f"`{up.field}`" for up in s.updates) or "nothing"
    body: list[str] = []
    if s.updates:
        body.append(
            "const data: Record<string, any> = { ...state }; // later fields see the earlier ones"
        )
        for up in s.updates:
            value = (
                ts_expression(up.expression, ctx.helper)
                if up.expression
                else _template_value(up.value, ctx)
            )
            body.append(f"data.{up.field} = {value};")
        names = ", ".join(f"{up.field}: data.{up.field}" for up in s.updates)
        body.append(f"const update = {{ {names} }};")
    else:
        body.append("const data = state;")
        body.append("const update = {};")
    body += conditions_body(
        s.exits,
        s.otherwise,
        ctx,
        result=lambda label: f"new Command({{ update, goto: {targets.get(label, 'END')} }})",
    )
    destinations = list(dict.fromkeys(targets.values()))
    doc = step_doc(step, ctx, f"Sets {what} (in order), then picks the next step.")
    lines = "\n".join("  " + line for line in body)
    code = f"{doc}\nexport async function {fn}(state: FlowState): Promise<Command> {{\n{lines}\n}}"
    options = {"ends": "[" + ", ".join(destinations) + "]"}
    return TsStepCode([code], node=fn, node_options=options)
