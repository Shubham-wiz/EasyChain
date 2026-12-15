"""The TypeScript for each step type, for the LangGraph.js export.

One function per step type, next to the Python emitter it mirrors (``easychain.steps``): the
step handlers keep the form, the reads and writes and the checks; these only write code.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..codegen import TsContext, TsStepCode
from .actions import emit_code, emit_http_request
from .agents import emit_agent, emit_deep_agent
from .ai import emit_ai_model, emit_instructions
from .custom import emit_custom
from .flow import emit_ask_human, emit_for_each
from .knowledge import emit_knowledge_search, emit_memory, emit_sql_query
from .logic import emit_decision, emit_jump

TS_EMITTERS: dict[str, Callable[[Any, TsContext], TsStepCode]] = {
    "instructions": emit_instructions,
    "ai_model": emit_ai_model,
    "agent": emit_agent,
    "deep_agent": emit_deep_agent,
    "knowledge_search": emit_knowledge_search,
    "memory": emit_memory,
    "http_request": emit_http_request,
    "code": emit_code,
    "sql_query": emit_sql_query,
    "decision": emit_decision,
    "jump": emit_jump,
    "ask_human": emit_ask_human,
    "for_each": emit_for_each,
    "custom": emit_custom,
}

# Step types the LangGraph.js export can't write yet (checks.py says so before an export).
NOT_YET = {"subflow", "mcp_tool"}


def emit_step(step: Any, ctx: TsContext) -> TsStepCode:
    emitter = TS_EMITTERS.get(step.type)
    code = _not_available(step, ctx) if emitter is None else emitter(step, ctx)
    if step.id in ctx.an.tool_of and code.node:
        # A step an agent uses as a tool gets the fields it reads from the agent's call, and
        # what it returns goes back to the agent, not into Flow Data.
        head = f"export async function {code.node}(data: FlowState): Promise<FlowUpdate>"
        tool = f"export async function {code.node}(data: Record<string, any>): Promise<Record<string, any>>"
        code.definitions = [d.replace(head, tool) for d in code.definitions]
    return code


def _not_available(step: Any, ctx: TsContext) -> TsStepCode:
    """A step with no LangGraph.js version yet: it says so when it runs (the checks stop an
    export before that)."""
    fn = ctx.fn(step.id)
    label = ctx.an.handlers[step.id].label
    message = f"{label} steps aren't in the LangGraph.js export yet."
    code = (
        f"export async function {fn}(_data: FlowState): Promise<FlowUpdate> {{\n"
        f"  throw new Error({_quote(message)});\n}}"
    )
    return TsStepCode([code], node=fn)


def _quote(text: str) -> str:
    import json

    return json.dumps(text, ensure_ascii=False)
