"""Importing flows: Easy Chain's own Python exports (round trip over every template), other
LangGraph code, Langflow and Flowise exports. Fixtures are in tests/fixtures/import/."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from easychain.compiler import compile_flow
from easychain.compiler.analysis import FlowAnalysis
from easychain.compiler.validate import validate
from easychain.importers import ImportProblem, detect_format, import_text
from easychain.importers.base import Ids, ident
from easychain.importers.codesteps import rename
from easychain.importers.dataflow import _reduce
from easychain.runtime import RunOptions, run_flow
from easychain.spec import FlowSpec, dumps_spec, load_spec, spec_json
from easychain.steps.actions import analyse_code

from .conftest import TEMPLATES

FIXTURES = Path(__file__).parent / "fixtures" / "import"
TEMPLATE_NAMES = sorted(p.name.removesuffix(".flow.yaml") for p in TEMPLATES.glob("*.flow.yaml"))


def fixture(*parts: str) -> tuple[str, str]:
    path = FIXTURES.joinpath(*parts)
    return path.read_text(encoding="utf-8"), path.name


def errors(spec: Any) -> list[str]:
    return [f"{i.step}: {i.message}" for i in validate(spec) if i.level == "error"]


def note_text(result: Any) -> str:
    return "\n".join(result.note_texts())


# ── Easy Chain's own exports ─────────────────────────────────────────────────


def canonical(spec: Any) -> dict[str, Any]:
    """A flow's steps, connections and settings with the differences that can't show in the
    exported code taken out (see docs/import.md, "Round trip"):

    - a setting naming "what the previous step saved" explicitly, or leaving it empty;
    - a Code step listing the fields it sets when its code already shows them;
    - is yes / is no rules written as is not empty / is empty (the same check);
    - the labels of a Jump's exits (the code keeps where each goes, not its name);
    - the names of Input and Output, and descriptions of steps that aren't tools;
    - whether an Input field with a default is required.
    """
    an = FlowAnalysis(spec)
    tools = set(an.tool_of) | set(an.helper_of)
    steps: dict[str, Any] = {}
    for step in spec.steps:
        settings = step.settings.model_dump()
        for key in ("input", "prompt", "query", "items", "text"):
            if key in settings and settings[key] == an.upstream_output(step.id):
                settings[key] = None
        if step.type == "code" and settings["writes"] == (
            analyse_code(settings["code"]).writes or []
        ):
            settings["writes"] = []
        if step.type == "code":
            # The Python export has no JavaScript in it, so a Code step's JavaScript version
            # can't come back; the LangGraph.js export says so when it's missing.
            settings["code_js"] = None
        for ex in settings.get("exits") or []:
            when = ex.get("when") or {}
            if when.get("op") in ("is_true", "is_false"):
                when["op"] = {"is_true": "is_not_empty", "is_false": "is_empty"}[when["op"]]
                when["value"] = None
        if step.type == "jump":
            for n, ex in enumerate(settings["exits"]):
                ex["label"] = n
            settings["otherwise"] = None
        if step.type == "input":
            for f in settings["fields"]:
                if f["default"] is not None:
                    f["required"] = None
        steps[step.id] = {
            "type": step.type,
            "name": step.name if step.type not in ("input", "output") else None,
            "description": step.description if step.id in tools else None,
            "run": step.run.model_dump(),
            "settings": settings,
        }
    jumps = {s.id for s in spec.steps if s.type == "jump"}
    connections = sorted(
        (c.source, c.target, None if c.source in jumps else c.exit) for c in spec.connections
    )
    fields = {
        name: (info.type, info.update, info.description.split("\n")[0])
        for name, info in an.fields.items()
    }
    return {"steps": steps, "connections": connections, "fields": fields, "settings": spec.settings}


@pytest.mark.parametrize("name", TEMPLATE_NAMES)
def test_every_template_round_trips_through_its_exported_python(name):
    spec = load_spec(TEMPLATES / f"{name}.flow.yaml")
    exported = compile_flow(spec).source
    result = import_text(exported, f"{name}.py")
    assert result.format == "easychain"
    assert result.notes == []
    # The same steps, connections and settings...
    assert canonical(result.spec) == canonical(spec)
    assert result.spec.name == spec.name
    # (The description is wrapped to fit the code's docstring, so only its words compare.)
    assert result.spec.description.split() == spec.description.split()
    # ...so it compiles to the very same code.
    assert compile_flow(result.spec).source == exported
    assert errors(result.spec) == []


def test_code_the_app_compiled_round_trips_too():
    # The app sends flows as JSON, where a default like a timeout of 30 comes back as 30.0.
    spec = FlowSpec.model_validate(spec_json(load_spec(TEMPLATES / "summarise-url.flow.yaml")))
    exported = compile_flow(spec).source
    result = import_text(exported, "summarise_a_url.py")
    assert result.notes == []
    assert compile_flow(result.spec).source == exported


def test_a_step_changed_by_hand_after_export_keeps_its_code():
    spec = load_spec(TEMPLATES / "summarise-url.flow.yaml")
    exported = compile_flow(spec).source
    changed = exported.replace(
        '    reply = model.invoke(data["prompt"])\n    return {"summary": reply.text}',
        '    reply = model.invoke(data["prompt"])\n    return {"summary": reply.text.upper()}',
    )
    assert changed != exported
    result = import_text(changed, "summarise_a_url.py")
    assert result.format == "easychain"
    summarise = result.spec.step("summarise")
    assert summarise.type == "code"
    assert "reply.text.upper()" in summarise.settings.code
    assert summarise.settings.writes == ["summary"]
    assert "was changed after it was exported" in note_text(result)
    # The other steps are read as before.
    assert [s.type for s in result.spec.steps] == [
        "input",
        "http_request",
        "instructions",
        "code",
        "output",
    ]
    assert errors(result.spec) == []


def test_an_export_that_no_longer_reads_like_one_is_read_as_langgraph():
    spec = load_spec(TEMPLATES / "summarise-url.flow.yaml")
    exported = compile_flow(spec).source
    changed = exported.replace('"""AI Model · Summarise', '"""Summarise')
    result = import_text(changed, "summarise_a_url.py")
    assert result.format == "langgraph"
    assert "exported from Easy Chain and then changed" in note_text(result)
    assert errors(result.spec) == []


def test_imported_easychain_yaml_is_just_loaded():
    text = (TEMPLATES / "summarise-url.flow.yaml").read_text(encoding="utf-8")
    result = import_text(text, "summarise-url.flow.yaml")
    assert result.format == "flow_spec"
    assert result.spec == load_spec(TEMPLATES / "summarise-url.flow.yaml")


# ── LangGraph code ───────────────────────────────────────────────────────────


def test_model_and_tool_node_loop_becomes_one_agent():
    result = import_text(*fixture("langgraph", "tool_agent_loop.py"))
    spec = result.spec
    assert result.format == "langgraph"
    assert spec.name == "Weather helper"
    assert [s.type for s in spec.steps] == ["input", "agent", "code", "code", "output"]
    agent = spec.step("agent")
    assert agent.settings.model == "anthropic:claude-3-5-haiku-latest"
    assert agent.settings.temperature == 0
    assert agent.settings.tools == ["get_weather", "get_coolest_cities"]
    assert "weather assistant" in agent.settings.instructions
    assert spec.step("input").settings.mode == "chat"
    assert agent.settings.save_as == "messages"
    assert [(c.source, c.target) for c in spec.connections] == [
        ("input", "agent"),
        ("agent", "output"),
    ]
    # The tool keeps its code and runs on its own; its argument is described.
    tool = spec.step("get_weather")
    assert tool.description == "Get the current weather for a city."
    namespace: dict[str, Any] = {}
    exec(tool.settings.code, namespace)  # the test runs what the importer wrote
    assert namespace["run"]({"city": "sf"}) == {"get_weather_result": "It's 60 degrees and foggy."}
    assert {d.name: d.description for d in spec.data}["city"] == "The name of the city, e.g. Paris"
    assert "one Agent step" in note_text(result)
    assert errors(spec) == []


def test_prebuilt_react_agent_with_an_unknown_tool():
    result = import_text(*fixture("langgraph", "prebuilt_agent.py"))
    spec = result.spec
    agent = next(s for s in spec.steps if s.type == "agent")
    assert agent.settings.model == "openai:gpt-4o-mini"
    assert agent.settings.tools == ["fetch_page"]
    assert agent.settings.instructions.startswith("You are a careful researcher")
    fetch = spec.step("fetch_page")
    assert fetch.settings.network is True
    assert "httpx" in fetch.settings.requirements
    assert "The tool search isn't defined in this file" in note_text(result)
    assert errors(spec) == []


async def test_router_flow_maps_onto_steps_and_runs():
    result = import_text(*fixture("langgraph", "support_router.py"))
    spec = result.spec
    types = {s.id: s.type for s in spec.steps}
    assert types == {
        "input": "input",
        "classify_prompt": "instructions",
        "classify": "ai_model",
        "write_draft_prompt": "instructions",
        "write_draft": "ai_model",
        "count_words": "code",
        "human_review": "ask_human",
        "route_by_urgency": "decision",
        "output": "output",
    }
    # Structured output, spread into Flow Data.
    classify = spec.step("classify").settings
    assert classify.model == "openai:gpt-4o-mini"
    assert classify.output.spread is True
    assert [f.name for f in classify.output.fields] == ["category", "urgency"]
    assert classify.output.fields[0].options == ["billing", "orders", "other"]
    # A prompt | model chain: the template's variables are the fields that filled them.
    prompt = spec.step("write_draft_prompt").settings
    assert "{category}" in prompt.user and "{message}" in prompt.user
    assert spec.step("write_draft").settings.save_as == "draft"
    # The router's comparison is the Decision's rule.
    decision = spec.step("route_by_urgency").settings
    assert decision.exits[0].label == "Human review"
    assert decision.exits[0].when.expression == "urgency == 'urgent'"
    assert decision.otherwise == "End"
    assert spec.step("human_review").settings.question.startswith("This message is urgent")
    assert spec.step("input").settings.fields[0].name == "message"
    assert errors(spec) == []
    # It runs, with the stand-in AI.
    final, events = await run_flow(
        spec, {"message": "Where is my order?"}, RunOptions(stand_in=True)
    )
    finished = [e["step"] for e in events if e["type"] == "step_finished" and e["step"] != "input"]
    assert finished[:5] == [
        "classify_prompt",
        "classify",
        "write_draft_prompt",
        "write_draft",
        "count_words",
    ]
    assert final["status"] in ("done", "paused")  # paused: the stand-in called it urgent


def test_map_reduce_and_pydantic_state_become_code_and_notes():
    result = import_text(*fixture("langgraph", "map_reduce.py"))
    spec = result.spec
    text = note_text(result)
    assert "For Each" in text  # Send
    assert "interrupt_before" in text
    assert "Pydantic model" in text
    best = spec.step("best_joke")
    assert best.settings.writes == ["best_selected_joke"]
    assert 'state["jokes"]' in best.settings.code
    assert "OverallState" not in best.settings.code  # type hints naming the state are dropped
    jokes = {d.name: d for d in spec.data}["jokes"]
    assert (jokes.type, jokes.update) == ("list", "append")
    # Names the generated flow uses are renamed in Code steps.
    topics = spec.step("generate_topics").settings.code
    assert "init_chat_model as init_chat_model_" in topics
    assert errors(spec) == []


def test_imported_code_is_never_run(tmp_path):
    marker = tmp_path / "ran.txt"
    code = f"""
from pathlib import Path
from typing_extensions import TypedDict
from langgraph.graph import StateGraph, START, END

Path({str(marker)!r}).write_text("it ran")


class State(TypedDict):
    text: str


def shout(state: State):
    Path({str(marker)!r}).write_text("it ran")
    return {{"text": state["text"].upper()}}


builder = StateGraph(State)
builder.add_node("shout", shout)
builder.add_edge(START, "shout")
builder.add_edge("shout", END)
graph = builder.compile()
"""
    result = import_text(code, "shout.py")
    assert not marker.exists()
    assert [s.type for s in result.spec.steps] == ["input", "code", "output"]
    assert result.spec.step("input").settings.fields[0].name == "text"


def test_lambda_nodes_sequences_and_joins():
    code = """
from typing_extensions import TypedDict
from langgraph.graph import StateGraph, START, END
from langgraph.types import RetryPolicy


class State(TypedDict):
    a: str
    b: str
    c: str


def first(state):
    return {"a": "1"}


def second(state):
    return {"b": "2"}


builder = StateGraph(State)
builder.add_sequence([first, second])
builder.add_node("third", lambda s: {"c": s["a"] + s["b"]}, retry_policy=RetryPolicy(max_attempts=3))
builder.add_edge(START, "first")
builder.add_edge(["first", "second"], "third")
builder.add_edge("third", END)
graph = builder.compile()
"""
    result = import_text(code, "joins.py")
    spec = result.spec
    third = spec.step("third")
    assert third.type == "code"
    assert third.run.retries == 2
    assert third.run.wait_for_all is True
    assert "def run(s):" in third.settings.code
    assert ("first", "second") in [(c.source, c.target) for c in spec.connections]
    assert errors(spec) == []


def test_router_that_cant_be_read_runs_as_code_before_a_decision():
    code = """
from typing_extensions import TypedDict
from langgraph.graph import StateGraph, START, END


class State(TypedDict):
    text: str


def check(state):
    return {"text": state["text"]}


def pick(state):
    for word in ("yes", "ok"):
        if word in state["text"]:
            return "agree"
    return "disagree"


def agree(state):
    return {"text": "agreed"}


def disagree(state):
    return {"text": "no"}


builder = StateGraph(State)
builder.add_node("check", check)
builder.add_node("agree", agree)
builder.add_node("disagree", disagree)
builder.add_edge(START, "check")
builder.add_conditional_edges("check", pick, ["agree", "disagree"])
builder.add_edge("agree", END)
builder.add_edge("disagree", END)
graph = builder.compile()
"""
    result = import_text(code, "pick.py")
    spec = result.spec
    assert spec.step("pick_check").type == "code"
    decision = spec.step("pick").settings
    assert decision.exits[0].when.field == "pick_choice"
    assert decision.exits[0].when.value == "agree"
    assert decision.otherwise == "Disagree"
    namespace: dict[str, Any] = {}
    exec(spec.step("pick_check").settings.code, namespace)
    assert namespace["run"]({"text": "ok then"}) == {"pick_choice": "agree"}
    assert "Code step and the Decision follows its answer" in note_text(result)
    assert errors(spec) == []


def test_files_that_arent_a_graph_say_what_was_expected():
    with pytest.raises(ImportProblem, match="couldn't find a LangGraph graph"):
        import_text("import langgraph\nprint('hello')\n", "nothing.py")
    with pytest.raises(ImportProblem, match="isn't Python that can be read"):
        import_text("def broken(:\n  StateGraph\n", "broken.py")


# ── Langflow ─────────────────────────────────────────────────────────────────


def test_langflow_basic_prompting():
    result = import_text(*fixture("langflow", "basic_prompting.json"))
    spec = result.spec
    assert result.format == "langflow"
    assert spec.name == "Basic Prompting"
    assert "Langflow" in spec.description and "1.1.1" in spec.description
    assert [s.type for s in spec.steps] == ["input", "instructions", "ai_model", "output"]
    instructions = spec.step("prompt").settings
    assert instructions.system.startswith("Answer the user as if you were a GenAI expert")
    assert "under 120 words" in instructions.system  # a fixed variable is written in
    assert instructions.history == "messages"
    model = spec.step("open_ai").settings
    assert (model.model, model.temperature, model.save_as) == (
        "openai:gpt-4o-mini",
        0.1,
        "messages",
    )
    # Langflow's note stays a note, where it was.
    note = spec.canvas.notes[0]
    assert note.text.startswith("# Basic Prompting")
    assert (note.x, note.y) == (-400, 0)
    assert spec.canvas.steps["open_ai"].x == 520
    assert errors(spec) == []


def test_langflow_rag_router_and_agent():
    text, name = fixture("langflow", "rag_router_agent.json")
    result = import_text(text, name)
    spec = result.spec
    decision = spec.step("if_else").settings
    assert decision.exits[0].when.model_dump(exclude_none=True) == {
        "field": "message",
        "op": "contains",
        "value": "order",
    }
    assert decision.otherwise == "False"
    agent = spec.step("agent").settings
    assert agent.model == "openai:gpt-4o"
    assert [spec.step(t).type for t in agent.tools] == ["http_request"]
    search = spec.step("astra_db").settings
    assert search.query == "messages"
    prompt = spec.step("prompt").settings
    assert "{context}" in prompt.user and "{message}" in prompt.user
    assert prompt.system.startswith("You are the help desk")
    connections = {(c.source, c.target, c.exit) for c in spec.connections}
    assert {
        ("input", "latest_message", None),
        ("latest_message", "if_else", None),
        ("if_else", "agent", "True"),
        ("if_else", "astra_db", "False"),
        ("astra_db", "prompt", None),
        ("prompt", "anthropic", None),
    } <= connections
    notes = note_text(result)
    for part in ("Calculator", "File", "Split Text", "OpenAI Embeddings", "Knowledge Base"):
        assert part in notes
    # A key typed into a component never reaches the flow.
    assert "sk-proj-not-a-real-key" not in dumps_spec(spec)
    assert "had a key typed into it" in notes
    assert [e for e in errors(spec) if "Knowledge Base" not in e] == []


# ── Flowise ──────────────────────────────────────────────────────────────────


def test_flowise_conversational_retrieval_chain():
    result = import_text(*fixture("flowise", "conversational_rag.json"))
    spec = result.spec
    assert result.format == "flowise"
    assert spec.name == "Conversational rag"
    assert [s.type for s in spec.steps] == [
        "input",
        "memory",
        "knowledge_search",
        "instructions",
        "ai_model",
        "output",
    ]
    assert spec.step("keep_recent_messages").settings.keep == 10  # k=5 back-and-forths
    assert spec.step("in_memory_vector_store").settings.top_k == 3
    instructions = spec.step("instructions").settings
    assert "{context}" in instructions.system and instructions.history == "messages"
    model = next(s for s in spec.steps if s.type == "ai_model").settings
    assert (model.model, model.temperature) == ("openai:gpt-4o-mini", 0.2)
    assert any("Upload the help centre PDF" in n.text for n in spec.canvas.notes)
    assert "Pdf File" in note_text(result)
    assert [e for e in errors(spec) if "Knowledge Base" not in e] == []


def test_flowise_tool_agent():
    result = import_text(*fixture("flowise", "tool_agent.json"))
    spec = result.spec
    agent = spec.step("tool_agent").settings
    assert agent.model == "anthropic:claude-3-5-haiku-latest"
    assert agent.instructions.startswith("You are the order desk")
    request = spec.step(agent.tools[0])
    assert request.type == "http_request"
    assert request.settings.headers == {"Accept": "application/json"}
    assert request.description.startswith("Looks up an order")
    text = note_text(result)
    assert "Calculator" in text and "JavaScript" in text
    assert errors(spec) == []


def test_flowise_agentflow_v2():
    result = import_text(*fixture("flowise", "agentflow_v2.json"))
    spec = result.spec
    decision = spec.step("is_it_a_refund").settings
    assert decision.exits[0].when.model_dump(exclude_none=True) == {
        "field": "sort_the_request_output",
        "op": "contains",
        "value": "refund",
    }
    request = spec.step("open_a_refund_case").settings
    assert (request.method, request.response) == ("POST", "json")
    assert request.body == '{"message": "{message}"}'
    assert spec.step("check_the_refund").type == "ask_human"
    assert spec.step("help_desk_agent").settings.save_as == "messages"
    connections = {(c.source, c.target, c.exit) for c in spec.connections}
    assert ("is_it_a_refund", "open_a_refund_case", "Condition 1") in connections
    assert ("is_it_a_refund", "help_desk_agent", "Else") in connections
    assert ("check_the_refund", "confirm", "Approved") in connections
    assert "JavaScript" in note_text(result)
    assert errors(spec) == []


# ── the command line ─────────────────────────────────────────────────────────


def test_cli_import_writes_a_flow_and_lists_the_notes(tmp_path, capsys):
    from easychain.cli import main

    out = tmp_path / "triage.flow.yaml"
    source = FIXTURES / "langgraph" / "map_reduce.py"
    assert main(["import", str(source), "-o", str(out)]) == 0
    printed = capsys.readouterr().out
    assert "Imported LangGraph Python code: “Joke generator”" in printed
    assert f"Wrote {out}" in printed
    assert "note(s) about what didn't map" in printed and "For Each" in printed
    assert load_spec(out).name == "Joke generator"
    # It won't overwrite without --force, and it validates what it wrote.
    assert main(["import", str(source), "-o", str(out)]) == 1
    assert "already exists" in capsys.readouterr().err
    assert main(["import", str(source), "-o", str(out), "--force"]) == 0
    assert main(["validate", str(out)]) == 0


def test_cli_import_prints_yaml_and_explains_problems(tmp_path, capsys):
    from easychain.cli import main

    assert main(["import", str(FIXTURES / "flowise" / "tool_agent.json")]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("version: 1\nname: Tool agent")
    assert "Flowise export (JSON)" in captured.err
    bad = tmp_path / "bad.json"
    bad.write_text('{"nodes": 1}', encoding="utf-8")
    assert main(["import", str(bad)]) == 1
    assert "isn't a Langflow or Flowise export" in capsys.readouterr().err
    assert main(["import", str(tmp_path / "missing.py")]) == 1
    assert "Can't read" in capsys.readouterr().err


# ── formats, limits and helpers ──────────────────────────────────────────────


def test_detect_format():
    assert detect_format(fixture("langgraph", "support_router.py")[0], "x.py") == "langgraph"
    assert detect_format(fixture("langflow", "basic_prompting.json")[0]) == "langflow"
    assert detect_format(fixture("flowise", "tool_agent.json")[0]) == "flowise"
    exported = compile_flow(load_spec(TEMPLATES / "summarise-url.flow.yaml")).source
    assert detect_format(exported) == "easychain"
    assert detect_format("version: 1\nname: x\nsteps: []\n") == "flow_spec"
    with pytest.raises(ImportProblem, match="isn't a Langflow or Flowise export"):
        detect_format(json.dumps({"hello": "world"}))
    with pytest.raises(ImportProblem, match="can't be read as JSON"):
        detect_format("{not json", "x.json")
    with pytest.raises(ImportProblem, match="can't tell what this is"):
        detect_format("just some words")
    with pytest.raises(ImportProblem, match="nothing to import"):
        import_text("   ")
    with pytest.raises(ImportProblem, match="too big"):
        import_text("x" * 2_000_001)


@pytest.mark.parametrize(
    "data",
    [
        {"data": {"nodes": [{"id": "a", "data": {"node": {"template": "x"}}}], "edges": "y"}},
        {"data": {"nodes": [{"id": "a", "data": {"type": "Prompt", "node": {"template": {}}}}, 1]}},
        {
            "nodes": [{"id": ["a"], "data": {"name": "llmChain", "inputs": []}}],
            "edges": [{"source": {}}],
        },
        {"nodes": [{"id": "s", "data": {"name": "startAgentflow", "inputs": None}}], "edges": None},
        {
            "nodes": [
                {
                    "id": "c",
                    "data": {
                        "name": "conversationChain",
                        "category": "Chains",
                        "inputs": {"model": 3},
                    },
                }
            ]
        },
    ],
)
def test_odd_exports_import_or_say_why_never_crash(data):
    try:
        result = import_text(json.dumps(data))
    except ImportProblem as exc:
        assert str(exc)
    else:
        assert result.spec.steps[0].type == "input"


def test_an_unexpected_failure_is_still_a_plain_message(monkeypatch):
    from easychain.importers import langflow

    def broken(data, name=None):
        raise KeyError("boom")

    monkeypatch.setattr(langflow, "import_langflow", broken)
    with pytest.raises(ImportProblem, match="couldn't read this file .KeyError"):
        import_text(fixture("langflow", "basic_prompting.json")[0])


def test_notes_are_on_the_canvas():
    result = import_text(*fixture("langgraph", "map_reduce.py"))
    texts = [n.text for n in result.spec.canvas.notes]
    assert texts == result.note_texts()
    ids = [n.id for n in result.spec.canvas.notes]
    assert len(set(ids)) == len(ids)


def test_ids_and_renaming_helpers():
    assert ident("Agent Node") == "agent_node"
    assert ident("callModel") == "call_model"
    assert ident("123") == "step_123"
    ids = Ids({"input"})
    assert [ids.claim("input"), ids.claim("input"), ids.claim("a__b")] == [
        "input_2",
        "input_3",
        "a_b",
    ]
    source = (
        'from x import END\n\n\ndef END_check(v):\n    return "é" + END  # END stays in comments\n'
    )
    renamed = rename(source, {"END": "END_"})
    assert "from x import END as END_" in renamed
    assert 'return "é" + END_' in renamed
    assert "END stays in comments" in renamed
    assert _reduce({("a", "b"), ("b", "c"), ("a", "c")}) == {("a", "b"), ("b", "c")}
    # A decision's exit counts as a way there but is never dropped.
    assert _reduce({("a", "c")}, [("a", "d"), ("d", "c")]) == set()
