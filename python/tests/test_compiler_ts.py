"""The LangGraph.js code generator: golden files, its checks and its source helpers.

Golden tests pin the TypeScript each flow compiles to, like test_compiler_golden.py does for the
Python. Regenerate after an intended change with
``UPDATE_GOLDEN=1 uv run pytest tests/test_compiler_ts.py`` and review the diff. Running the
generated code (and type-checking it) needs Node.js: that is test_js_export.py.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from easychain.compiler import CompileError
from easychain.compiler.ts import compile_flow_ts, js_issues, package_json, tsconfig_json
from easychain.compiler.ts.expressions import ts_condition, ts_expression
from easychain.compiler.ts.packages import CORE, JS_PROVIDERS, version_of
from easychain.compiler.ts.tscode import (
    TsImports,
    TsNames,
    array,
    call,
    camel,
    doc_comment,
    obj,
    pascal,
    ts_key,
    ts_literal,
    ts_regex,
    ts_str,
)
from easychain.spec import load_spec

from .conftest import TEMPLATES, input_step, make_spec, output_step
from .test_compiler_golden import CASES, GOLDEN, _name, resolve

EXPECTED = GOLDEN / "expected_ts"

# The golden cases' custom steps are installed (tests/golden/cases/steps).
pytestmark = pytest.mark.usefixtures("golden_steps")


def _compile(path: Path):
    return compile_flow_ts(
        load_spec(path),
        allow_errors=True,
        resolve=resolve,
        flow_id=path.name.removesuffix(".flow.yaml"),
    )


@pytest.mark.parametrize("path", CASES, ids=_name)
def test_golden_ts(path: Path):
    compiled = _compile(path)
    expected_path = EXPECTED / f"{_name(path)}.ts"
    if os.environ.get("UPDATE_GOLDEN") or not expected_path.exists():
        expected_path.parent.mkdir(parents=True, exist_ok=True)
        expected_path.write_text(compiled.source, encoding="utf-8", newline="\n")
        if not os.environ.get("UPDATE_GOLDEN"):
            pytest.fail(f"Wrote new golden file {expected_path.name}; review it and re-run.")
    assert compiled.source == expected_path.read_text(encoding="utf-8")


_IMPORT = re.compile(r'^import (?:type )?[\s\S]*? from "([^"]+)";', re.M)


def _package(module: str) -> str:
    parts = module.split("/")
    return "/".join(parts[:2]) if module.startswith("@") else parts[0]


@pytest.mark.parametrize("path", CASES, ids=_name)
def test_every_import_is_a_pinned_dependency(path: Path):
    """Exported code imports only Node's own modules, its own files, and packages its
    package.json pins (so `npm install` gets everything, at the checked versions)."""
    compiled = _compile(path)
    for name, text in compiled.files.items():
        for module in _IMPORT.findall(text):
            if module.startswith(("node:", "./", "../")):
                continue
            assert _package(module) in compiled.dependencies, f"{name} imports {module}"
    for package, version in compiled.dependencies.items():
        assert version == version_of(package)
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), "pins are exact"


def test_templates_export_as_js_without_problems():
    for path in sorted(TEMPLATES.glob("*.flow.yaml")):
        compiled = compile_flow_ts(load_spec(path))
        assert compiled.issues == [], path.name


def test_python_output_is_unchanged_by_javascript_settings():
    """code_js is only for the LangGraph.js export: the Python code ignores it."""
    from easychain.compiler import compile_flow

    path = GOLDEN / "cases" / "decision_rules.flow.yaml"
    spec = load_spec(path)
    expected = (GOLDEN / "expected" / "decision_rules.py").read_text(encoding="utf-8")
    assert compile_flow(spec, resolve=resolve, flow_id="decision_rules").source == expected
    assert "code_js" not in expected


# ── the project files ────────────────────────────────────────────────────────


def test_package_json_pins_the_packages_and_scripts():
    compiled = compile_flow_ts(load_spec(TEMPLATES / "research-assistant.flow.yaml"))
    data = json.loads(package_json(compiled))
    assert data["type"] == "module"
    assert data["engines"]["node"] == ">=22"
    assert data["scripts"]["typecheck"] == "tsc --noEmit"
    assert data["scripts"]["start"] == f"node dist/{compiled.module_name}.js"
    for name, version in CORE.items():
        assert data["dependencies"][name] == version
    assert data["dependencies"]["deepagents"] == version_of("deepagents")
    assert data["dependencies"]["@langchain/openai"] == JS_PROVIDERS["openai"][2]
    assert "typescript" in data["devDependencies"]
    config = json.loads(tsconfig_json())
    assert config["compilerOptions"]["strict"] is True
    assert config["compilerOptions"]["module"] == "NodeNext"


def test_code_steps_get_their_own_javascript_files():
    compiled = compile_flow_ts(load_spec(TEMPLATES / "inbox-triage.flow.yaml"))
    code = compiled.files["src/code/create_ticket.js"]
    assert code.startswith("// Code · Create a ticket (sets ticket, title, priority)")
    assert 'import { crc32 } from "node:zlib";' in code
    assert code.rstrip().endswith("export { run };")
    types = compiled.files["src/code/create_ticket.d.ts"]
    assert "export function run(data: Record<string, any>): any;" in types
    source = compiled.source
    assert 'import { run as createTicketCode } from "./code/create_ticket.js";' in source
    # It sends at most once: a retry or a resume reuses the first result.
    assert "return await runOnce(idempotencyKey(), () => createTicketCode(data));" in source


def test_code_that_already_exports_run_is_left_as_it_is():
    spec = make_spec(
        [
            input_step("text"),
            {
                "id": "count",
                "type": "code",
                "settings": {
                    "code": "def run(data):\n    return {'n': len(data['text'])}\n",
                    "code_js": "export function run(data) {\n  return { n: data.text.length };\n}\n",
                },
            },
            output_step("n"),
        ],
        [("input", "count"), ("count", "output")],
    )
    compiled = compile_flow_ts(spec)
    assert len(re.findall(r"^export", compiled.files["src/code/count.js"], re.M)) == 1


def test_a_step_used_as_a_tool_returns_what_the_agent_gets():
    compiled = compile_flow_ts(load_spec(TEMPLATES / "sql-analyst.flow.yaml"))
    signature = (
        "export async function runQuery(data: Record<string, any>): Promise<Record<string, any>>"
    )
    assert signature in compiled.source
    assert (
        "const result: Record<string, any> = await runQuery({ ...data, sql });" in compiled.source
    )


def test_routers_and_extra_nodes_are_reported_for_the_runner():
    compiled = compile_flow_ts(load_spec(TEMPLATES / "plan-and-execute.flow.yaml"))
    assert compiled.node_steps["each_step__done"] == "each_step"
    assert compiled.node_steps["each_step__next"] == "each_step"
    compiled = compile_flow_ts(load_spec(TEMPLATES / "support-bot.flow.yaml"))
    assert compiled.routers == {"found": "routeFound"}
    assert compiled.has_interrupts is True


def test_flow_settings_become_the_run_config():
    spec = make_spec(
        [
            input_step("text"),
            {"id": "count", "type": "code", "settings": {"code_js": "function run(data) {}"}},
            output_step(),
        ],
        [("input", "count"), ("count", "output")],
        settings={"max_steps": 40, "max_parallel": 3},
    )
    compiled = compile_flow_ts(spec, allow_errors=True)
    assert compiled.run_config == {"recursionLimit": 40, "maxConcurrency": 3}
    assert "export const RUN_CONFIG = { recursionLimit: 40, maxConcurrency: 3 };" in compiled.source


# ── checks only the LangGraph.js export has ──────────────────────────────────


def _codes(issues) -> list[str]:
    return [i.code for i in issues]


def test_a_python_code_step_needs_javascript():
    spec = make_spec(
        [input_step("text"), {"id": "count", "type": "code", "settings": {}}, output_step()],
        [("input", "count"), ("count", "output")],
    )
    issues = js_issues(spec)
    (issue,) = [i for i in issues if i.code == "js_code_missing"]
    assert issue.level == "error" and issue.step == "count" and issue.setting == "code_js"
    assert "JavaScript" in issue.message
    assert issue.fix is not None and issue.fix.params["key"] == "code_js"
    assert "function run(data)" in issue.fix.params["value"]
    with pytest.raises(CompileError) as caught:
        compile_flow_ts(spec)
    assert "js_code_missing" in [i.code for i in caught.value.issues]
    # Python doesn't mind.
    from easychain.compiler import compile_flow

    compile_flow(spec)


def test_javascript_without_a_run_function_is_flagged():
    spec = make_spec(
        [
            input_step("text"),
            {"id": "count", "type": "code", "settings": {"code_js": "const x = 1;"}},
            output_step(),
        ],
        [("input", "count"), ("count", "output")],
    )
    assert "js_code_no_run" in _codes(js_issues(spec))
    for good in ("function run(data) {}", "async function run(d) {}", "const run = (d) => ({})"):
        spec.steps[1].settings.code_js = good
        assert "js_code_no_run" not in _codes(js_issues(spec))


def test_steps_and_providers_with_no_javascript_equivalent_are_flagged():
    spec = make_spec(
        [
            input_step("question"),
            {"id": "lookup", "type": "mcp_tool", "settings": {"server": "docs", "tool": "find"}},
            {"id": "child", "type": "subflow", "settings": {"flow": "other"}},
            {
                "id": "answer",
                "type": "ai_model",
                "settings": {"model": "openrouter:meta/llama", "prompt": "question"},
            },
            {
                "id": "helper",
                "type": "agent",
                "settings": {
                    "mcp": [{"server": "docs"}],
                    "addons": {"fallback_models": ["openrouter:x/y"]},
                },
            },
            output_step(),
        ],
        [
            ("input", "lookup"),
            ("lookup", "child"),
            ("child", "answer"),
            ("answer", "helper"),
            ("helper", "output"),
        ],
    )
    issues = js_issues(spec)
    codes = _codes(issues)
    assert codes.count("js_step_not_available") == 2
    assert codes.count("js_provider_not_available") == 2
    assert "js_mcp_not_available" in codes
    by_step = {(i.code, i.step, i.setting) for i in issues}
    assert ("js_provider_not_available", "helper", "addons.fallback_models.0") in by_step
    assert all(i.level == "error" for i in issues)


def test_custom_update_rules_and_object_field_names_are_flagged():
    spec = make_spec(
        [
            input_step("constructor"),
            {"id": "count", "type": "code", "settings": {"code_js": "function run(d) {}"}},
            output_step(),
        ],
        [("input", "count"), ("count", "output")],
        data=[
            {
                "name": "total",
                "type": "number",
                "update": "custom",
                "combine": "def combine(old, new):\n    return new\n",
            }
        ],
    )
    codes = _codes(js_issues(spec))
    assert "js_custom_update" in codes
    assert "js_field_name" in codes


def test_python_only_regex_and_endpoints_are_warnings():
    spec = make_spec(
        [
            input_step("subject"),
            {
                "id": "route",
                "type": "decision",
                "settings": {
                    "exits": [
                        {
                            "label": "Ref",
                            "when": {"field": "subject", "op": "matches", "value": "(?i)\\Aref"},
                        }
                    ],
                },
            },
            {
                "id": "answer",
                "type": "ai_model",
                "settings": {
                    "model": "mistralai:mistral-small-latest",
                    "prompt": "subject",
                    "base_url": "https://example.com/v1",
                },
            },
            output_step(),
        ],
        [("input", "route"), ("route", "Ref", "answer"), ("answer", "output")],
    )
    issues = {i.code: i for i in js_issues(spec)}
    assert issues["js_regex"].level == "warning"
    assert issues["js_base_url_ignored"].level == "warning"


def test_expressions_that_cant_be_translated_are_errors():
    spec = make_spec(
        [
            input_step("subject"),
            {
                "id": "route",
                "type": "decision",
                "settings": {"exits": [{"label": "A", "when": {"expression": "subject.lower"}}]},
            },
            output_step(),
        ],
        [("input", "route"), ("route", "A", "output")],
    )
    assert "js_expression" in _codes(js_issues(spec))


def test_knowledge_bases_need_embeddings_javascript_has():
    def flow(model: str):
        return make_spec(
            [
                input_step("question"),
                {
                    "id": "search",
                    "type": "knowledge_search",
                    "settings": {"knowledge_base": "kb", "embedding_model": model},
                },
                output_step("context"),
            ],
            [("input", "search"), ("search", "output")],
        )

    assert "js_embeddings_not_available" in _codes(js_issues(flow("mistralai:mistral-embed")))
    for model in ("keywords", "openai:text-embedding-3-small", "ollama:nomic-embed-text"):
        assert "js_embeddings_not_available" not in _codes(js_issues(flow(model)))
    source = compile_flow_ts(flow("openai:text-embedding-3-small")).source
    assert 'new OpenAIEmbeddings({ model: "text-embedding-3-small" })' in source


def test_a_step_that_cant_be_written_says_so_when_it_runs():
    spec = make_spec(
        [
            input_step("question"),
            {"id": "lookup", "type": "mcp_tool", "settings": {"server": "docs", "tool": "find"}},
            output_step(),
        ],
        [("input", "lookup"), ("lookup", "output")],
    )
    source = compile_flow_ts(spec, allow_errors=True).source
    assert "MCP tool steps aren’t in the LangGraph.js export yet." in source or (
        "MCP tool steps aren't in the LangGraph.js export yet." in source
    )


# ── expressions ──────────────────────────────────────────────────────────────

EXPRESSIONS = [
    ("len(subject) > 10 and priority >= 3", "size(data.subject) > 10 && data.priority >= 3"),
    ("desk != 'flights'", 'data.desk !== "flights"'),
    ('"error" not in page', '!has(data.page, "error")'),
    ("count + 1", "data.count + 1"),
    ("name or 'friend'", 'truthy(data.name) ? data.name : "friend"'),
    ("a and b", "truthy(data.a) ? data.b : data.a"),
    ("not done", "!truthy(data.done)"),
    ("not (a > 1)", "!(data.a > 1)"),
    ("'ab' * 2", 'multiply("ab", 2)'),
    ("total // 2", "Math.floor(data.total / 2)"),
    ("-x", "-data.x"),
    ("tags[0]", "data.tags?.at(0)"),
    ("tags[-1]", "data.tags?.at(-1)"),
    ("order['id']", 'data.order?.["id"]'),
    ("items[i]", "data.items?.[data.i]"),
    ("text[1:3]", "data.text.slice(1, 3)"),
    ("text[2:]", "data.text.slice(2)"),
    ("x if ok else y", "truthy(data.ok) ? data.x : data.y"),
    ("str(n)", 'String(data.n ?? "")'),
    ("int(n)", "Math.trunc(Number(data.n))"),
    ("float(n)", "Number(data.n)"),
    ("bool(n)", "truthy(data.n)"),
    ("abs(n)", "Math.abs(data.n)"),
    ("max(a, b)", "Math.max(data.a, data.b)"),
    ("min(scores)", "Math.min(...data.scores)"),
    ("round(n)", "Math.round(data.n)"),
    ("round(n, 2)", "Math.round(data.n * 10 ** 2) / 10 ** 2"),
    ("any(flags)", "(data.flags ?? []).some(truthy)"),
    ("all(flags)", "(data.flags ?? []).every(truthy)"),
    ("subject.lower()", "data.subject.toLowerCase()"),
    ("subject.strip().upper()", "data.subject.trim().toUpperCase()"),
    ("subject.startswith('RE')", 'data.subject.startsWith("RE")'),
    ("order.get('id', 0)", 'data.order?.["id"] ?? 0'),
    ("order.keys()", "Object.keys(data.order ?? {})"),
    ("order.values()", "Object.values(data.order ?? {})"),
    ("text.count('a')", 'data.text.split("a").length - 1'),
    ("text.split(',')", 'data.text.split(",")'),
    ("text.split()", "data.text.trim().split(/\\s+/).filter(Boolean)"),
    ("code.isdigit()", "/^[0-9]+$/.test(data.code)"),
    ("x == None", "data.x == null"),
    ("x is not None", "data.x != null"),
    ("tags == other", "same(data.tags, data.other)"),
    ("tags != other", "!same(data.tags, data.other)"),
    ("1 < x < 5", "1 < data.x && data.x < 5"),
    ("a > 1 or b > 2 and c > 3", "data.a > 1 || (data.b > 2 && data.c > 3)"),
    ("[1, 2]", "[1, 2]"),
    ("True", "true"),
    ("3.5", "3.5"),
]


@pytest.mark.parametrize(("python", "typescript"), EXPRESSIONS)
def test_expressions_in_typescript(python: str, typescript: str):
    used: list[str] = []
    assert ts_expression(python, lambda name: used.append(name) or name) == typescript


def test_conditions_read_values_the_way_python_does():
    assert ts_condition("tags", lambda n: n) == "truthy(data.tags)"
    assert ts_condition("x > 1", lambda n: n) == "data.x > 1"


def test_untranslatable_expressions_say_why():
    with pytest.raises(ValueError, match="on its own"):
        ts_expression("subject.lower", lambda n: n)


# ── writing TypeScript ───────────────────────────────────────────────────────


def test_strings_and_literals():
    assert ts_str("plain") == '"plain"'
    assert ts_str('{"a": 1}') == "'{\"a\": 1}'"
    assert ts_str('it\'s "quoted"') == "'it\\'s \"quoted\"'"
    assert ts_str("two\nlines") == '"two\\nlines"'
    assert (
        ts_str("two\nlines with `ticks` and ${x}", multiline=True)
        == "`two\nlines with \\`ticks\\` and \\${x}`"
    )
    assert (
        ts_literal({"a": 1.0, "b c": [True, None], "d": 2.5})
        == '{ a: 1, "b c": [true, null], d: 2.5 }'
    )
    assert ts_literal([]) == "[]" and ts_literal({}) == "{}"
    long = ts_literal({"text": "x" * 120})
    assert long.startswith("{\n  text: ")
    with pytest.raises(TypeError):
        ts_literal(object())
    assert ts_key("ok_name") == "ok_name" and ts_key("sign-in") == '"sign-in"'
    assert camel("write_prompt") == "writePrompt" and pascal("write_prompt") == "WritePrompt"
    assert camel("") == ""


def test_regexes_become_literals_when_they_can():
    assert ts_regex("#\\d+", "i") == "/#\\d+/i"
    assert ts_regex("a/b") == "/a\\/b/"
    assert ts_regex("*bad") == 'new RegExp("*bad")'
    assert ts_regex("ends\\", "i") == 'new RegExp("ends\\\\", "i")'


def test_layout_helpers_wrap_long_lists():
    assert call("f", ["a", "b"]) == "f(a, b)"
    assert call("f", ["x" * 60, "y" * 60]) == f"f(\n  {'x' * 60},\n  {'y' * 60},\n)"
    assert obj([]) == "{}" and obj(["a: 1"]) == "{ a: 1 }"
    assert array([]) == "[]" and array(["1"]) == "[1]"
    assert array(["z" * 60, "w" * 60]).startswith("[\n  ")
    assert doc_comment("One line.") == "/** One line. */"
    assert doc_comment("Title\n\nBody") == "/**\n * Title\n *\n * Body\n */"
    assert doc_comment("Stop */ here") == "/** Stop *\\/ here */"


def test_imports_are_grouped_and_names_are_unique():
    imports = TsImports()
    imports.add("@langchain/langgraph", "StateGraph", "END")
    imports.add_type("@langchain/langgraph", "BaseStore")
    imports.add_type("deepagents", "SubAgent")
    imports.add("node:url", "pathToFileURL")
    imports.add("./code/a.js", "run as aCode")
    text = imports.render()
    assert text.splitlines() == [
        'import { pathToFileURL } from "node:url";',
        'import { END, StateGraph, type BaseStore } from "@langchain/langgraph";',
        'import type { SubAgent } from "deepagents";',
        'import { run as aCode } from "./code/a.js";',
    ]
    names = TsNames({"graph"})
    assert names.claim("graph") == "graph2"
    assert names.claim("delete") == "delete2"
    assert names.claim("fresh") == "fresh"
    names.reserve("taken")
    assert names.used("taken")


def test_database_queries_with_values_and_more_knowledge_settings():
    spec = make_spec(
        [
            input_step("country", "question"),
            {
                "id": "count",
                "type": "sql_query",
                "settings": {
                    "connection": "postgresql://reader@db/shop",
                    "query": "SELECT count(*) AS n FROM customers WHERE country = '{country}'",
                    "read_only": False,
                    "max_rows": 5,
                },
            },
            {
                "id": "all_rows",
                "type": "sql_query",
                "settings": {"connection": "sqlite:///x.db", "query": "SELECT 1", "max_rows": 7},
            },
            {
                "id": "search",
                "type": "knowledge_search",
                "settings": {
                    "knowledge_base": "kb",
                    "query": "question",
                    "mode": "words",
                    "rerank_model": "openai:gpt-4o-mini",
                    "embedding_model": "ollama:nomic-embed-text",
                },
            },
            {
                "id": "trim",
                "type": "memory",
                "settings": {"action": "trim", "messages": "history", "keep": 4},
            },
            {
                "id": "recall",
                "type": "memory",
                "settings": {"action": "recall", "text": "question"},
            },
            output_step("rows", "context", "memories"),
        ],
        [
            ("input", "count"),
            ("count", "all_rows"),
            ("all_rows", "search"),
            ("search", "trim"),
            ("trim", "recall"),
            ("recall", "output"),
        ],
        data=[{"name": "history", "type": "messages"}],
    )
    compiled = compile_flow_ts(spec, allow_errors=True)
    source = compiled.source
    assert (
        'export const COUNT_SQL = "SELECT count(*) AS n FROM customers WHERE country = :country";'
        in source
    )
    assert "{ country: data.country }," in source and "readOnly: false" in source
    assert 'await runSql("sqlite:///x.db", ALL_ROWS_SQL, {}, { maxRows: 7 })' in source
    assert 'mode: "words"' in source and "rerankPassages(" in source
    assert 'new OllamaEmbeddings({ model: "nomic-embed-text" })' in source
    assert compiled.dependencies["@langchain/ollama"] and compiled.dependencies["pg"]
    assert "const recent = messages.slice(-4);" in source
    assert 'await recallFacts(memoryNamespace(), String(data.question || ""), 5)' in source
