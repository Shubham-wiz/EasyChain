"""Web request and Code steps in TypeScript."""

from __future__ import annotations

import re
from typing import Any

from ....steps.actions import USER_AGENT
from ...templates import secrets, variables
from ..codegen import TsContext, TsStepCode
from ..tscode import camel, doc_comment, indent, line_comment, obj, ts_key, ts_literal, ts_str
from .ai import function, step_doc

# A Code step's JavaScript defines run(data): as a function, or a constant holding one.
RUN_FUNCTION = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+run\s*\(|^\s*(?:export\s+)?(?:const|let|var)\s+run\s*=",
    re.M,
)
EXPORTED_RUN = re.compile(
    r"^\s*export\s+(?:async\s+)?function\s+run\s*\(|^\s*export\s+(?:const|let|var)\s+run\s*=|"
    r"^\s*export\s*\{[^}]*\brun\b[^}]*\}",
    re.M,
)


def emit_http_request(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    fn = ctx.fn(step.id)
    handler = ctx.an.handlers[step.id]

    def templated(text: str, kind: str = "fill") -> str:
        whole = re.fullmatch(r"\{([a-z][a-z0-9_]*)\}", text.strip())
        if whole and kind == "fillUrl":
            return f"data.{whole.group(1)}"  # the whole URL comes from a field
        if variables(text) or secrets(text):
            ctx.helper("fill")
            return f"{ctx.helper(kind)}({ts_str(text)}, data)"
        return ts_str(text)

    headers: dict[str, str] = {}
    if not any(k.lower() == "user-agent" for k in s.headers):
        headers["User-Agent"] = USER_AGENT
    body = s.body if s.method != "GET" else ""
    content_type = next((v for k, v in s.headers.items() if k.lower() == "content-type"), "")
    is_json = "json" in content_type.lower() or (
        not content_type and body.strip()[:1] in ("{", "[")
    )
    if is_json and not content_type:
        headers["Content-Type"] = "application/json"
    headers.update(s.headers)
    once = handler.side_effect(step)
    header_items = [f"{ts_key(k)}: {templated(v)}" for k, v in headers.items()]
    if once and not any(k.lower() == "idempotency-key" for k in headers):
        header_items.append('"Idempotency-Key": key')
    options = [f"method: {ts_str(s.method)}", f"headers: {obj(header_items, 4)}"]
    if body.strip():
        options.append(f"body: {templated(body, 'fillJson' if is_json else 'fill')}")
    options += [
        'redirect: "follow"',
        f"signal: AbortSignal.timeout({ts_literal(s.timeout * 1000)})",
    ]

    if s.response == "json":
        value, what = "await response.json()", "the JSON data"
    elif s.response == "text":
        value, what = "await response.text()", "the response"
    else:
        value, what = f"{ctx.helper('readableText')}(await response.text())", "the page text"
    if s.max_chars and s.response != "json":
        value = (
            f"({value}).slice(0, {s.max_chars})"
            if value.startswith("await")
            else (f"{value}.slice(0, {s.max_chars})")
        )
    summary = f"{s.method} {s.url} and save {what} as `{s.save_as}`."
    if once:
        summary += (
            " It changes something elsewhere, so it is sent at most once: a retry or a resume "
            "after a crash reuses the first answer."
        )
    url = templated(s.url, "fillUrl")
    request = [
        f"const url = {url};",
        f"const response = await fetch(url, {obj(options, 0)});",
        "if (!response.ok) {",
        "  const where = new URL(url).host;",
        "  throw new Error(`The web request got “${response.status} ${response.statusText}” from ${where}.`);",
        "}",
    ]
    if not once:
        code = function(
            fn,
            step_doc(step, ctx, summary),
            [*request, f"return {{ {s.save_as}: {value} }};"],
        )
        return TsStepCode([code], node=fn)
    key = ctx.helper("idempotencyKey")
    run_once = ctx.helper("runOnce")
    send = "\n".join(
        [
            "const send = async () => {",
            *(f"  {indent(line, 2)}" for line in request),
            f"  return {value};",
            "};",
        ]
    )
    code = function(
        fn,
        step_doc(step, ctx, summary),
        [f"const key = {key}();", send, f"return {{ {s.save_as}: await {run_once}(key, send) }};"],
    )
    return TsStepCode([code], node=fn)


def code_file(step_id: str) -> str:
    return f"src/code/{step_id}.js"


def emit_code(step: Any, ctx: TsContext) -> TsStepCode:
    """A Code step's JavaScript goes in its own file (src/code/<step>.js), so it stays plain
    JavaScript; the flow module imports its run() and calls it."""
    s = step.settings
    fn = ctx.fn(step.id)
    handler = ctx.an.handlers[step.id]
    sets = ", ".join(handler.writes(step, ctx.an)) or "no fields"
    title = handler.title(step)
    source = s.code_js.strip("\n")
    if source:
        if not EXPORTED_RUN.search(source):
            source += "\n\nexport { run };"
        header = line_comment(f"{title} (sets {sets}), for the LangGraph.js export of the flow.")
        ctx.module.code_files[code_file(step.id)] = f"{header}\n{source}\n"
        ctx.module.code_files[code_file(step.id)[:-3] + ".d.ts"] = (
            doc_comment(f"{title}: run(data) returns the Flow Data fields to set.")
            + "\nexport function run(data: Record<string, any>): any;\n"
        )
        user_fn = ctx.names.claim(f"{camel(step.id)}Code")
        ctx.imports.add(f"./code/{step.id}.js", f"run as {user_fn}")
        call = f"await {user_fn}(data)"
    else:
        call = None
    once = s.side_effect and call is not None
    if call is None:
        # No JavaScript yet: the checks stop an export, and the step says why if it runs.
        message = (
            f"The Code step “{step.name or step.id}” has no JavaScript yet. Add it in the step's "
            "JavaScript setting."
        )
        body = [f"throw new Error({ts_str(message)});"]
        doc = step_doc(step, ctx, f"Sets {sets}.")
        code = (
            doc
            + f"\nexport async function {fn}(_data: FlowState): Promise<FlowUpdate> {{\n  {body[0]}\n}}"
        )
        return TsStepCode([code], node=fn)
    if once:
        key = ctx.helper("idempotencyKey")
        run_once = ctx.helper("runOnce")
        body = [f"return await {run_once}({key}(), () => {call[len('await ') :]});"]
        detail = (
            f"Runs src/code/{step.id}.js at most once (it sets {sets}): a retry or a resume after a "
            "crash reuses its first result."
        )
    else:
        body = [f"return {call};"]
        detail = f"Runs src/code/{step.id}.js, which sets {sets}."
    return TsStepCode([function(fn, step_doc(step, ctx, detail), body)], node=fn)
