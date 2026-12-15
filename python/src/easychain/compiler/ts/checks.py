"""Checks for the LangGraph.js export: what a flow uses that has no JavaScript equivalent.

They run on top of the usual checks (``validate``) before a flow is exported as TypeScript.
Each problem says what can't be exported and what to do instead, pinned to its step and
setting like every other check.
"""

from __future__ import annotations

import re
from typing import Any

from ...providers import EMBEDDING_MODELS, PROVIDERS, split_model
from ...spec.models import FlowSpec
from ..analysis import FlowAnalysis
from ..expressions import ExpressionError
from ..issues import Fix, Issue, error, warning
from .expressions import ts_expression
from .packages import JS_EMBEDDINGS, JS_PROVIDERS

JS_CODE_TEMPLATE = (
    'function run(data) {\n  return { word_count: (data.answer ?? "").split(/\\s+/).length };\n}'
)

# Field names a JavaScript object already has (data.constructor is never empty).
_OBJECT_NAMES = {"constructor", "prototype", "toString", "valueOf", "hasOwnProperty", "__proto__"}

# Regular expression syntax Python reads and JavaScript doesn't.
_PYTHON_ONLY_REGEX = re.compile(r"\(\?[aiLmsux]+\)|\\A|\\Z|\(\?#|\(\?P>")

# Where an endpoint setting reaches the provider's LangGraph.js chat model.
_BASE_URL_PROVIDERS = {"openai", "azure_openai", "ollama", "anthropic", "deepseek", "xai", "groq"}

_RUN_FUNCTION = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+run\s*\(|^\s*(?:export\s+)?(?:const|let|var)\s+run\s*=",
    re.M,
)


def js_issues(spec: FlowSpec, an: FlowAnalysis | None = None) -> list[Issue]:
    """Problems only the LangGraph.js export has (the usual checks are ``validate``)."""
    an = an or FlowAnalysis(spec)
    issues: list[Issue] = []
    for decl in spec.data:
        if decl.update == "custom":
            issues.append(
                error(
                    "js_custom_update",
                    f"`{decl.name}` combines values with Python code (a custom update rule), which "
                    "the LangGraph.js export can't run.",
                    hint="Use one of the built-in rules (replace, append, merge, add), or export "
                    "the flow as Python.",
                )
            )
    for name in sorted(set(an.fields) & _OBJECT_NAMES):
        issues.append(
            error(
                "js_field_name",
                f"`{name}` can't be a Flow Data field in the LangGraph.js export: every JavaScript "
                "object already has it.",
                hint=f"Rename it everywhere it is used, for example to `{name}_value`.",
            )
        )
    for step in spec.steps:
        if step.id not in an.reachable and step.id not in an.tool_of and step.type != "helper":
            continue
        issues += _step_issues(step, an)
    return issues


def _models(step: Any) -> list[tuple[str, str]]:
    """(setting, model) for every chat model a step uses."""
    s = step.settings
    found: list[tuple[str, str]] = []
    if (
        step.type in ("ai_model", "agent", "deep_agent")
        or step.type == "decision"
        and s.mode == "ai"
        or step.type == "memory"
        and s.action == "summarise"
        or step.type == "helper"
        and s.model
    ):
        found.append(("model", s.model))
    elif step.type == "knowledge_search" and s.rerank_model:
        found.append(("rerank_model", s.rerank_model))
    if step.type in ("agent", "deep_agent", "helper"):
        found += [
            (f"addons.fallback_models.{n}", m) for n, m in enumerate(s.addons.fallback_models)
        ]
    return found


def _step_issues(step: Any, an: FlowAnalysis) -> list[Issue]:
    s = step.settings
    label = an.handlers[step.id].label
    issues: list[Issue] = []
    if step.type in ("subflow", "mcp_tool"):
        issues.append(
            error(
                "js_step_not_available",
                f"{label} steps aren't in the LangGraph.js export yet.",
                step=step.id,
                hint="Export this flow as Python, or do this step's work another way (a Web "
                "request or a Code step).",
            )
        )
    for setting, model in _models(step):
        provider, _ = split_model(model)
        if provider in PROVIDERS and provider not in JS_PROVIDERS:
            issues.append(
                error(
                    "js_provider_not_available",
                    f"{PROVIDERS[provider].label} models have no LangGraph.js chat model, so "
                    "this step can't be exported as TypeScript.",
                    step=step.id,
                    setting=setting,
                    hint="Pick a model from another provider (for example openai:gpt-4o-mini), "
                    "or export the flow as Python.",
                )
            )
    if step.type == "ai_model" and s.base_url:
        provider, _ = split_model(s.model)
        if provider not in _BASE_URL_PROVIDERS:
            issues.append(
                warning(
                    "js_base_url_ignored",
                    "The custom endpoint isn't passed to this provider's LangGraph.js chat model.",
                    step=step.id,
                    setting="base_url",
                    hint="Set the endpoint in the provider's own settings (its environment "
                    "variables) where the export runs.",
                )
            )
    if step.type in ("agent", "deep_agent", "helper") and s.mcp:
        issues.append(
            error(
                "js_mcp_not_available",
                "Tools from MCP servers aren't in the LangGraph.js export yet.",
                step=step.id,
                setting="mcp",
                hint="Export this flow as Python, or give the agent other steps as tools.",
            )
        )
    if step.type == "code":
        issues += _code_issues(step)
    if step.type == "custom":
        issues += _custom_issues(step, an)
    if step.type == "knowledge_search":
        model = s.embedding_model
        info = EMBEDDING_MODELS.get(model)
        provider = info.provider if info else split_model(model)[0]
        if model != "keywords" and provider not in JS_EMBEDDINGS:
            issues.append(
                error(
                    "js_embeddings_not_available",
                    f"This Knowledge Base was built with {model}, which the LangGraph.js export "
                    "can't use to search it.",
                    step=step.id,
                    setting="knowledge_base",
                    hint="Use a Knowledge Base built with Keywords, OpenAI or Ollama embeddings, "
                    "or export the flow as Python.",
                )
            )
    if step.type in ("decision", "jump"):
        issues += _rule_issues(step)
    return issues


def _code_issues(step: Any) -> list[Issue]:
    s = step.settings
    if not s.code_js.strip():
        return [
            error(
                "js_code_missing",
                "This Code step is written in Python. The LangGraph.js export needs the same "
                "function in JavaScript.",
                step=step.id,
                setting="code_js",
                hint="Write it under “JavaScript (for the LangGraph.js export)”: "
                "function run(data) { … } returning the same fields as the Python.",
                fix=Fix(
                    "set_setting",
                    "Start from an example",
                    {"key": "code_js", "value": JS_CODE_TEMPLATE},
                ),
            )
        ]
    if not _RUN_FUNCTION.search(s.code_js):
        return [
            error(
                "js_code_no_run",
                "The JavaScript needs a function called run(data) that returns the fields to set.",
                step=step.id,
                setting="code_js",
                hint="For example: function run(data) { return { total: data.price * 2 }; }",
            )
        ]
    return []


def _custom_issues(step: Any, an: FlowAnalysis) -> list[Issue]:
    package = an.handlers[step.id].package(step)
    if package is None:
        return []  # the usual checks say it isn't installed
    name = package.manifest.name
    if not package.code_js.strip():
        return [
            error(
                "js_custom_step_no_js",
                f"The custom step {name} ({package.label}) has no JavaScript version, so it "
                "can't be in a LangGraph.js export.",
                step=step.id,
                setting="version",
                hint="Ask its author to add step.js to the package and publish a new version, "
                "or export the flow as Python.",
            )
        ]
    if not _RUN_FUNCTION.search(package.code_js):
        return [
            error(
                "js_custom_step_no_run",
                f"The JavaScript of the custom step {name} ({package.label}) has no "
                "run(data, settings) function.",
                step=step.id,
                setting="version",
                hint="Ask its author to fix step.js and publish a new version, or export the "
                "flow as Python.",
            )
        ]
    return []


def _rule_issues(step: Any) -> list[Issue]:
    s = step.settings
    issues: list[Issue] = []
    expressions = [ex.when.expression for ex in s.exits if ex.when and ex.when.expression]
    if step.type == "jump":
        expressions += [up.expression for up in s.updates if up.expression]
    for expression in expressions:
        try:
            ts_expression(expression, lambda name: name)
        except (ExpressionError, ValueError) as exc:
            issues.append(
                error(
                    "js_expression",
                    f"The expression “{expression}” can't be written in TypeScript: {exc}",
                    step=step.id,
                    setting="exits",
                )
            )
    for ex in s.exits:
        cond = ex.when
        if cond is None or cond.expression or cond.op != "matches":
            continue
        if _PYTHON_ONLY_REGEX.search(str(cond.value)):
            issues.append(
                warning(
                    "js_regex",
                    f"The pattern for “{ex.label}” uses Python-only syntax, which JavaScript "
                    "reads differently.",
                    step=step.id,
                    setting="exits",
                    hint="Leave out inline flags like (?i) (rules already ignore case) and use ^ "
                    "and $ instead of \\A and \\Z.",
                )
            )
    return issues
