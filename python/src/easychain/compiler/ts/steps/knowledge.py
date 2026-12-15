"""Knowledge Base search, Memory and Database query steps in TypeScript."""

from __future__ import annotations

from typing import Any

from ....providers import EMBEDDING_MODELS, split_model
from ....steps.knowledge import MODES
from ....steps.sql import bind, lone_field, sql_fields
from ..codegen import TsContext, TsStepCode
from ..packages import JS_EMBEDDINGS, JS_PROVIDERS
from ..tscode import call, obj, ts_literal, ts_str
from .ai import function, step_doc


def embeddings_ts(model: str, ctx: TsContext) -> str:
    """TypeScript that creates the embedding model a Knowledge Base was built with."""
    if model == "keywords":
        return f"new {ctx.helper('KeywordEmbeddings')}()"
    info = EMBEDDING_MODELS.get(model)
    provider = info.provider if info else split_model(model)[0]
    found = JS_EMBEDDINGS.get(provider or "")
    _, name = split_model(model)
    if found is None:  # the checks stop an export before this
        return f"undefined as never /* {model} has no LangGraph.js embeddings */"
    cls, package = found
    ctx.module.package(package)
    if provider in JS_PROVIDERS:
        ctx.module.package(JS_PROVIDERS[provider][1])
    ctx.imports.add(package, cls)
    return f"new {cls}({{ model: {ts_str(name or model)} }})"


def last_text(field: str) -> str:
    """The text of the last message of a chat field."""
    return f'data.{field}?.at(-1)?.text ?? ""'


def emit_knowledge_search(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    fn = ctx.fn(step.id)
    handler = ctx.an.handlers[step.id]
    field = handler.query_field(step, ctx.an) or "question"
    if ctx.field_type(field) == "messages":
        query = last_text(field)
    else:
        query = f'String(data.{field} || "")'
    search = ctx.helper("searchKnowledge")
    cite = ctx.helper("citePassages")
    pool = s.top_k * 3 if s.rerank_model else s.top_k
    options = [f"topK: {pool}"]
    if s.mode != "hybrid":
        options.append(f"mode: {ts_str(s.mode)}")
    if s.min_similarity:
        options.append(f"minSimilarity: {ts_literal(s.min_similarity)}")
    lines = [
        f"const query = {query};",
        f"const embeddings = {embeddings_ts(s.embedding_model, ctx)};",
        "let hits = await "
        + call(search, [ts_str(s.knowledge_base), "query", "embeddings", obj(options)], 15)
        + ";",
    ]
    if s.rerank_model:
        rerank = ctx.helper("rerankPassages")
        model = ctx.model_call(s.rerank_model, {"temperature": "0"})
        lines.append(f"hits = await {rerank}({model}, query, hits, {s.top_k});")
    lines.append(f"return {{ {s.save_as}: {cite}(hits), {s.sources_as}: hits }};")
    rerank_note = f", re-ranked by {s.rerank_model}" if s.rerank_model else ""
    doc = step_doc(
        step,
        ctx,
        f"Finds the {s.top_k} passages of the Knowledge Base `{s.knowledge_base}` that best match "
        f"`{field}` ({MODES[s.mode]}{rerank_note}), and saves them numbered for citing as "
        f"`{s.save_as}` and as a list as `{s.sources_as}`.",
    )
    return TsStepCode([function(fn, doc, lines)], node=fn)


def emit_memory(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    fn = ctx.fn(step.id)
    an = ctx.an
    handler = an.handlers[step.id]
    if s.action in ("trim", "summarise"):
        return _emit_chat_memory(step, ctx, fn)
    ctx.helper("memory")
    ctx.module.uses_store = True
    field = handler.text_field(step, an) or "text"
    user = s.user or ("user_id" if "user_id" in an.available_fields(step.id) else None)
    who = f"data.{user}" if user else ""
    if ctx.field_type(field) == "messages":
        value = last_text(field)
    else:
        value = f'String(data.{field} || "")'
    owner = f"`{user}`" if user else "this conversation"
    if s.action == "remember":
        doc = step_doc(
            step, ctx, f"Saves `{field}` to long-term memory for {owner} (LangGraph store)."
        )
        body = [f"await rememberFact(memoryNamespace({who}), {value});", "return {};"]
    else:
        doc = step_doc(
            step,
            ctx,
            f"Looks up what was remembered for {owner} that fits `{field}`, and saves up to "
            f"{s.limit} facts as `{s.save_as}`.",
        )
        body = [
            f"const facts = await recallFacts(memoryNamespace({who}), {value}, {s.limit});",
            f'return {{ {s.save_as}: facts.map((fact) => `- ${{fact}}`).join("\\n") }};',
        ]
    return TsStepCode([function(fn, doc, body)], node=fn)


def _emit_chat_memory(step: Any, ctx: TsContext, fn: str) -> TsStepCode:
    s = step.settings
    info = ctx.an.fields.get(s.messages)
    appends = info is not None and info.update == "append"
    lines = [
        f"const messages = data.{s.messages} ?? [];",
        f"if (messages.length <= {s.keep}) return {{}};",
    ]
    if appends:
        # With an append rule, old messages are removed by id (LangGraph's RemoveMessage).
        ctx.imports.add("@langchain/core/messages", "RemoveMessage")
        lines.append(f"const older = messages.slice(0, -{s.keep});")
        update = "older.map((m) => new RemoveMessage({ id: m.id! }))"
    else:
        lines.append(f"const older = messages.slice(0, -{s.keep});")
        lines.append(f"const recent = messages.slice(-{s.keep});")
        update = "recent"
    if s.action == "summarise":
        model = ctx.model_call(s.model)
        lines += [
            f"const model = {model};",
            'const text = older.map((m) => `${m.type}: ${m.text}`).join("\\n");',
            "const reply = await model.invoke(",
            '  "Summarise this conversation so far in a few sentences, keeping names, " +',
            '    "numbers and decisions:\\n\\n" + text,',
            ");",
            f"return {{ {s.save_as}: reply.text, {s.messages}: {update} }};",
        ]
        what = (
            f"When `{s.messages}` has more than {s.keep} messages, summarises the older ones with "
            f"{s.model} into `{s.save_as}` and keeps the latest {s.keep}."
        )
    else:
        lines.append(f"return {{ {s.messages}: {update} }};")
        what = f"Keeps only the latest {s.keep} messages of `{s.messages}`."
    return TsStepCode([function(fn, step_doc(step, ctx, what), lines)], node=fn)


def emit_sql_query(step: Any, ctx: TsContext) -> TsStepCode:
    s = step.settings
    fn = ctx.fn(step.id)
    ctx.helper("sql")
    connection = ts_str(s.connection)
    if s.mode == "schema":
        doc = step_doc(
            step,
            ctx,
            f"Describes the database's tables and columns and saves it as `{s.save_as}`.",
        )
        body = [f"return {{ {s.save_as}: await describeDatabase({connection}) }};"]
        return TsStepCode([function(fn, doc, body)], node=fn)
    options = []
    if not s.read_only:
        options.append("readOnly: false")
    if s.max_rows != 100:
        options.append(f"maxRows: {s.max_rows}")
    field = lone_field(s.query)
    definitions: list[str] = []
    if field:
        args = [connection, f'String(data.{field} || "")']
        what = f"Runs the SQL in `{field}`"
    else:
        names = sql_fields(s.query)
        const = ctx.names.claim(f"{step.id}_sql".upper())
        definitions.append(
            f"export const {const} = {ts_str(bind(s.query).strip(), multiline=True)};"
        )
        args = [connection, const]
        if names or options:
            args.append(obj([f"{n}: data.{n}" for n in names]))
        what = "Runs a query"
    if options:
        if len(args) == 2:
            args.append("{}")
        args.append(obj(options))
    mode = "read only" if s.read_only else "it may change data"
    doc = step_doc(
        step,
        ctx,
        f"{what} on the database ({mode}) and saves up to {s.max_rows} rows as `{s.save_as}`.",
    )
    returned = "{ rows }" if s.save_as == "rows" else f"{{ {s.save_as}: rows }}"
    body = [f"const rows = await {call('runSql', args, 2)};", f"return {returned};"]
    definitions.append(function(fn, doc, body))
    return TsStepCode(definitions, node=fn)
