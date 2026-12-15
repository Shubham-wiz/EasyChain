"""Ask a Human and For Each steps in TypeScript."""

from __future__ import annotations

import json
from typing import Any

from ....steps.flow_control import (
    APPROVED,
    REJECTED,
    done_node,
    index_field,
    next_node,
    results_field,
)
from ...analysis import WHEN_DONE
from ...templates import variables
from ..codegen import TsContext, TsStepCode, target_of
from ..tscode import camel, doc_comment, pascal, ts_literal, ts_str
from .ai import function, step_doc
from .logic import router


def emit_ask_human(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    fn = ctx.fn(step.id)
    handler = ctx.an.handlers[step.id]
    ctx.imports.add("@langchain/langgraph", "interrupt")
    ctx.module.has_interrupts = True
    if variables(s.question):
        question = f"{ctx.helper('fill')}({ts_str(s.question)}, data)"
    else:
        question = ts_str(s.question)
    if s.kind == "choose":
        question = f"problem + {question}"
    request = [
        f"step: {ts_str(step.id)},",
        f"kind: {ts_str(s.kind)},",
        f"question: {question},",
    ]
    if s.show:
        shown = ", ".join(f"{name}: data.{name}" for name in s.show)
        request.append(f"show: {{ {shown} }},")
    definitions: list[str] = []
    options_const = None
    if s.kind == "edit" and s.field:
        request.append(f"field: {ts_str(s.field)},")
        request.append(f"value: data.{s.field},")
    if s.kind == "choose":
        options_const = ctx.names.claim(f"{step.id}_options".upper())
        definitions.append(f"export const {options_const} = {ts_literal(handler.exits(step))};")
        request.append(f"options: {options_const},")
    save, comment = s.save_as, f"{s.save_as}_comment"
    what = {
        "approve": f'approves or rejects; saves "{APPROVED}" or "{REJECTED}" as `{save}`',
        "edit": f"edits `{s.field}` and approves or rejects; saves the decision as `{save}`",
        "answer": f"answers; saves the answer as `{save}`",
        "choose": f"picks an option; saves it as `{save}`. An answer that isn't one of the "
        "options is asked again",
    }[s.kind]
    doc = step_doc(step, ctx, f"Pauses the run (a LangGraph interrupt) until a person {what}.")
    bare = 'if (answer === null || typeof answer !== "object") answer = { value: answer }; // resumed with a bare value'
    if s.kind == "choose":
        pick = ctx.helper("pickOption")
        body = [
            'let problem = ""; // says why when an answer has to be given again',
            "for (;;) {",
            "  let answer: any = interrupt({",
            *(f"    {line}" for line in request),
            "  });",
            f"  {bare}",
            '  const value = String(answer.value || "");',
            f"  const choice = {pick}(value, {options_const});",
            "  if (choice !== undefined) {",
            f'    return {{ {save}: choice, {comment}: String(answer.comment || "") }};',
            "  }",
            "  // Not one of the options: ask again (LangGraph matches answers to asks in order).",
            '  problem = `“${value.split(/\\s+/).filter(Boolean).join(" ").slice(0, 60)}” isn’t one of the options. `;',
            "}",
        ]
    else:
        body = ["let answer: any = interrupt({", *(f"  {line}" for line in request), "});", bare]
        if s.kind == "answer":
            body.append(f'return {{ {save}: String(answer.value || "") }};')
        else:
            body += [
                'const approved = (answer.action ?? "approve") === "approve";',
                "const update: FlowUpdate = {",
                f"  {save}: approved ? {ts_str(APPROVED)} : {ts_str(REJECTED)},",
                f'  {comment}: String(answer.comment || ""),',
                "};",
            ]
            if s.kind == "edit" and s.field:
                body.append(
                    f"if (approved && answer.value !== undefined && answer.value !== null) "
                    f"update.{s.field} = answer.value;"
                )
            body.append("return update;")
    definitions.append(function(fn, doc, body))
    if not handler.exits(step):
        return TsStepCode(definitions, node=fn)
    route = ctx.names.claim(f"route{pascal(step.id)}")
    if s.kind == "choose":
        pick_line = f"return data.{save} || {options_const}[0];"
    else:
        pick_line = (
            f"return data.{save} === {ts_str(APPROVED)} ? {ts_str(APPROVED)} : {ts_str(REJECTED)};"
        )
    definitions.append(
        router(route, f'Follow the answer given at "{step.name or step.id}".', [pick_line])
    )
    return TsStepCode(definitions, node=fn, router=route)


def emit_for_each(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    an = ctx.an
    handler = an.handlers[step.id]
    fn = ctx.fn(step.id)
    send = ctx.names.claim(f"send{pascal(step.id)}")
    done_fn = ctx.names.claim(f"{camel(step.id)}Done")
    ctx.imports.add("@langchain/langgraph", "Send")
    ctx.helper("collectItems")
    field = handler.items_field(step, an) or "items"
    body = handler.body(step, an)
    label = step.name or step.id
    results, index, done = results_field(step), index_field(step), done_node(step)

    node = function(
        fn,
        step_doc(
            step,
            ctx,
            f"Starts a new list of results; {send} below sends each item of `{field}` to "
            f"{f'`{body}`' if body else 'the step connected to Each item'}.",
        ),
        [f"return {{ {results}: null }}; // null starts the list again"],
    )
    # "At most this many at once" sends the items in groups of that size: the next group goes
    # once a group is done. It limits this step only.
    limit = s.concurrency if body else None
    doc = (
        f"Send the next {limit} items of `{field}` to their own runs of the step (they run side "
        f"by side); the next {limit} go once those are done."
        if limit
        else f"Send every item of `{field}` to its own run of the step (they run side by side)."
    )
    lines = [
        f"let items: any = data.{field};",
        "if (items === null || items === undefined) items = [];",
        "else if (!Array.isArray(items)) items = [items];",
    ]
    new_send = (
        f"new Send({json.dumps(body)}, {{ ...data, {s.item_name}: item, {index}: start + i }})"
    )
    if limit:
        lines += [
            f"const start = (data.{results} ?? []).length; // how many are done",
            f"if (start >= items.length) return {json.dumps(done)};",
            f"return items.slice(start, start + {limit}).map((item: any, i: number) => {new_send});",
        ]
    elif body:
        lines += [
            f"if (!items.length) return {json.dumps(done)};",
            "const start = 0;",
            f"return items.map((item: any, i: number) => {new_send});",
        ]
    else:
        lines.append(f"return {json.dumps(done)};")
    body_lines = "\n".join("  " + line for line in lines)
    routing = (
        f"{doc_comment(doc)}\nexport function {send}(data: FlowState): Send[] | string {{\n"
        f"{body_lines}\n}}"
    )
    definitions = [node, routing]

    if body:
        body_step = an.steps[body]
        body_handler = an.handlers[body]
        wrapper = ctx.names.claim(f"{camel(body)}For{pascal(step.id)}")
        primary = body_handler.primary_output(body_step)
        kept = f"result.{primary}" if primary else "result"
        what = f"`{primary}`" if primary else "the fields it sets"
        # The step it runs per item is written by its own emitter; this wraps it.
        definitions.append(
            function(
                wrapper,
                doc_comment(f"Run `{body}` for one item of “{label}” and keep {what}."),
                [
                    f"const result: Record<string, any> = (await {ctx.fn(body)}(data)) ?? {{}};",
                    f"return {{ {results}: [[data.{index}, {kept}]] }};",
                ],
            )
        )
        ctx.node_override[body] = wrapper
        after_item = next_node(step) if limit else done
        ctx.edge_override[body] = [f".addEdge({json.dumps(body)}, {json.dumps(after_item)})"]
    if limit:
        next_fn = ctx.names.claim(f"{camel(step.id)}Next")
        definitions.append(
            function(
                next_fn,
                f"/** Wait until the items {send} sent are done; then {send} sends the next. */",
                ["return {};"],
            )
        )
    definitions.append(
        function(
            done_fn,
            f"/** Put the results of “{label}” in item order and save them as `{s.save_as}`. */",
            [
                f"const collected = [...(data.{results} ?? [])].sort((a, b) => a[0] - b[0]);",
                f"return {{ {s.save_as}: collected.map(([, result]) => result) }};",
            ],
        )
    )
    targets = [json.dumps(done)] if not body else [json.dumps(body), json.dumps(done)]
    extra_nodes = [f".addNode({json.dumps(done)}, {done_fn}, {{ defer: true }})"]
    if body:
        wiring = [f".addConditionalEdges({json.dumps(step.id)}, {send}, [{', '.join(targets)}])"]
    else:
        wiring = [f".addEdge({json.dumps(step.id)}, {json.dumps(done)})"]
    if limit:
        extra_nodes.insert(0, f".addNode({json.dumps(next_node(step))}, {next_fn})")
        wiring.append(
            f".addConditionalEdges({json.dumps(next_node(step))}, {send}, [{', '.join(targets)}])"
        )
    after = [c for c in an.outgoing[step.id] if c.exit == WHEN_DONE]
    goto = target_of(an, after[0].target) if after else "END"
    wiring.append(f".addEdge({json.dumps(done)}, {goto})")
    return TsStepCode(definitions, node=fn, wiring=wiring, extra_nodes=extra_nodes)
