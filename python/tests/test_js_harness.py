"""The parts of the LangGraph.js export that don't need Node.js: turning what a JS run
streams into run events, the stand-in AI's answers over the fake server, setting up the npm
packages, and the export from the CLI and the API."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from easychain.compiler import compile_flow
from easychain.compiler.ts import compile_flow_ts
from easychain.export import export_project, export_to_dir, export_zip
from easychain.js import JsFlow, JsSetupError, project
from easychain.js.runner import _kind, js_request
from easychain.runtime import RunOptions
from easychain.runtime.standin import _SKILL
from easychain.spec import dumps_spec, load_spec
from easychain.testing import fake_openai

from .conftest import TEMPLATES, input_step, make_spec, output_step

# ── what a JS run streams, as run events ─────────────────────────────────────


class _Runner:
    """Stands in for JsRunner: hands back canned records and keeps the requests."""

    def __init__(self, spec: Any, records: list[list[dict[str, Any]]], stand_in: bool = True):
        self.project = SimpleNamespace(compiled=compile_flow_ts(spec))
        self.stand_in_url = "http://fake/v1" if stand_in else None
        self.records = records
        self.requests: list[dict[str, Any]] = []

    async def request(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        self.requests.append(request)
        return self.records.pop(0)


def _flow(spec: Any, *records: list[dict[str, Any]], stand_in: bool = True) -> tuple[JsFlow, Any]:
    runner = _Runner(spec, list(records), stand_in)
    return JsFlow(runner, compile_flow(spec)), runner  # type: ignore[arg-type]


def _types(events: list[dict[str, Any]]) -> list[tuple]:
    return [(e["type"], e.get("step"), e.get("exit") or e.get("tool")) for e in events]


async def test_steps_routes_and_the_end_of_a_run():
    spec = load_spec(TEMPLATES / "reply-to-feedback.flow.yaml")
    records = [
        {"t": "task_start", "ns": [], "id": "1", "name": "what_kind", "input": {}},
        {"t": "task_end", "ns": [], "id": "1", "name": "what_kind", "result": {"kind": "Praise"}},
        {"t": "route", "step": "what_kind", "exit": "Praise"},
        {"t": "task_start", "ns": [], "id": "2", "name": "thank", "input": {}},
        {"t": "task_end", "ns": [], "id": "2", "name": "thank", "result": {}},
        {"t": "task_start", "ns": [], "id": "3", "name": "draft_reply", "input": {}},
        {
            "t": "task_end",
            "ns": [],
            "id": "3",
            "name": "draft_reply",
            "result": {"reply": "Thanks!"},
        },
        {
            "t": "end",
            "values": {"feedback": "Love it", "kind": "Praise", "reply": "Thanks!"},
            "next": [],
            "interrupts": [],
            "usage": [{"model": "stand-in", "input_tokens": 10, "output_tokens": 3}],
        },
    ]
    flow, runner = _flow(spec, records)
    final, events = await flow.run({"feedback": "Love it"}, RunOptions(thread_id="t1"))
    assert final["status"] == "ok"
    assert final["output"] == {"kind": "Praise", "reply": "Thanks!"}
    assert final["usage"] == {"input_tokens": 10, "output_tokens": 3}
    assert final["cost"] == 0.0
    assert _types(events)[1:] == [
        ("step_started", "input", None),
        ("step_finished", "input", None),
        ("step_started", "what_kind", None),
        ("step_finished", "what_kind", None),
        ("route", "what_kind", "Praise"),
        ("step_started", "thank", None),
        ("step_finished", "thank", None),
        ("step_started", "draft_reply", None),
        ("step_finished", "draft_reply", None),
        ("step_started", "output", None),
        ("step_finished", "output", None),
        ("run_finished", None, None),
    ]
    request = runner.requests[0]
    assert request["input"] == {"feedback": "Love it"}
    assert request["routers"] == {"what_kind": "routeWhatKind"}
    assert request["recursion_limit"] == 25


async def test_for_each_jumps_and_tools():
    spec = load_spec(TEMPLATES / "plan-and-execute.flow.yaml")
    records = [
        {"t": "task_start", "ns": [], "id": "1", "name": "each_step", "input": {}},
        {"t": "task_end", "ns": [], "id": "1", "name": "each_step", "result": {}},
        {"t": "task_start", "ns": [], "id": "2", "name": "do_step", "input": {}},
        {
            "t": "tool_start",
            "ns": ["do_step:2"],
            "name": "find_prices",
            "call_id": "c1",
            "args": {"query": "rome"},
        },
        {
            "t": "tool_end",
            "ns": ["do_step:2"],
            "name": "find_prices",
            "call_id": "c1",
            "result": "89 euros",
        },
        {
            "t": "tool_end",
            "ns": ["do_step:2"],
            "name": None,
            "call_id": None,
            "error": {"name": "Error", "message": "boom"},
        },
        {
            "t": "task_end",
            "ns": ["do_step:2"],
            "id": "x",
            "name": "tools",
            "error": {"name": "Error", "message": "boom"},
        },
        {"t": "task_end", "ns": [], "id": "2", "name": "do_step", "result": {}},
        {"t": "task_start", "ns": [], "id": "3", "name": "each_step__next", "input": {}},
        {"t": "task_end", "ns": [], "id": "3", "name": "each_step__next", "result": {}},
        {"t": "task_start", "ns": [], "id": "4", "name": "each_step__done", "input": {}},
        {
            "t": "task_end",
            "ns": [],
            "id": "4",
            "name": "each_step__done",
            "result": {"results": ["a"]},
        },
        {"t": "something new", "ns": []},
        {"t": "end", "values": {"results": ["a"]}, "next": [], "interrupts": [], "usage": []},
    ]
    flow, _ = _flow(spec, records)
    final, events = await flow.run({"goal": "A trip"}, RunOptions(thread_id="t"))
    kinds = _types(events)
    assert ("route", "each_step", "Each item") in kinds
    assert ("route", "each_step", "When done") in kinds
    assert ("tool_started", "do_step", "find_prices") in kinds
    started = next(e for e in events if e["type"] == "tool_started")
    assert started["args"] == {"query": "rome"} and started["call_id"] == "c1"
    statuses = [e["status"] for e in events if e["type"] == "tool_finished"]
    assert statuses == ["success", "error"]
    # The "send the next items" node is bookkeeping, not a step.
    assert ("step_started", "each_step__next", None) not in kinds
    assert final["status"] == "ok"


async def test_a_deep_agent_handing_a_task_to_a_helper():
    spec = load_spec(TEMPLATES / "research-assistant.flow.yaml")
    records = [
        {"t": "task_start", "ns": [], "id": "1", "name": "lead", "input": {}},
        {
            "t": "tool_start",
            "ns": ["lead:1"],
            "name": "task",
            "call_id": "c",
            "args": {"subagent_type": "researcher"},
        },
        {"t": "task_end", "ns": [], "id": "1", "name": "lead", "result": {"answer": "ok"}},
        {"t": "end", "values": {"answer": "ok"}, "next": [], "interrupts": [], "usage": []},
    ]
    flow, _ = _flow(spec, records)
    _, events = await flow.run({"request": "Bees"}, RunOptions(thread_id="t"))
    handed = [e for e in events if e.get("to_helper")]
    assert handed[0]["to_helper"] == "researcher" and handed[0]["step"] == "lead"


async def test_a_jump_reports_the_exit_it_took():
    spec = load_spec(TEMPLATES / "handoff-chat.flow.yaml")
    flow, _ = _flow(spec)
    jump = next(sid for sid, s in spec.step_map().items() if s.type == "jump")
    target = next(node for node in flow.jumps[jump] if node != "__end__")
    records = [
        {"t": "task_start", "ns": [], "id": "1", "name": jump, "input": {}},
        {"t": "task_end", "ns": [], "id": "1", "name": jump, "result": {}},
        {"t": "task_start", "ns": [], "id": "2", "name": target, "input": {}},
        {"t": "task_end", "ns": [], "id": "2", "name": target, "result": {}},
        {"t": "end", "values": {}, "next": [], "interrupts": [], "usage": []},
    ]
    flow.runner.records = [records]
    turn = {"messages": [{"role": "user", "content": "Hi"}]}
    _, events = await flow.run(turn, RunOptions(thread_id="t"))
    assert ("route", jump, flow.jumps[jump][target]) in _types(events)


async def test_a_pause_for_a_tool_approval_and_the_answer():
    spec = load_spec(TEMPLATES / "sql-analyst.flow.yaml")
    approval = {
        "actionRequests": [{"name": "email_report", "args": {"report": "3 in Germany"}}],
        "reviewConfigs": [
            {"actionName": "email_report", "allowedDecisions": ["approve", "reject"]}
        ],
    }
    paused = [
        {"t": "task_start", "ns": [], "id": "1", "name": "analyst", "input": {}},
        {
            "t": "task_end",
            "ns": [],
            "id": "1",
            "name": "analyst",
            "interrupts": [{"id": "i1", "value": approval}],
        },
        {
            "t": "end",
            "values": {},
            "next": ["analyst"],
            "interrupts": [{"id": "i1", "value": approval, "step": "analyst"}],
            "usage": [],
        },
    ]
    resumed = [
        {"t": "task_start", "ns": [], "id": "2", "name": "analyst", "input": {}},
        {"t": "task_end", "ns": [], "id": "2", "name": "analyst", "result": {"answer": "Sent"}},
        {"t": "end", "values": {"answer": "Sent"}, "next": [], "interrupts": [], "usage": []},
    ]
    flow, runner = _flow(spec, paused, resumed)
    options = RunOptions(thread_id="t")
    final, events = await flow.run({"question": "Email it"}, options)
    assert final["status"] == "paused" and final["reason"] == "ask_human"
    (waiting,) = final["interrupts"]
    assert waiting["step"] == "analyst"
    assert waiting["request"]["kind"] == "approve_tool"
    assert waiting["request"]["actions"] == [
        {"tool": "email_report", "args": {"report": "3 in Germany"}}
    ]
    assert any(e["type"] == "step_paused" for e in events)
    options.action, options.resume = "resume", {"i1": {"action": "reject", "comment": "Not yet"}}
    done, _ = await flow.run(None, options)
    assert done["status"] == "ok"
    assert runner.requests[1]["resume"] == {
        "i1": {"decisions": [{"type": "reject", "message": "Not yet"}]}
    }


async def test_a_bare_answer_goes_to_the_only_question_waiting():
    spec = load_spec(TEMPLATES / "approve-reply.flow.yaml")
    question = {"step": "review", "kind": "edit", "question": "Send this?"}
    paused = [
        {
            "t": "end",
            "values": {},
            "next": ["review"],
            "interrupts": [{"id": "q", "value": question, "step": "review"}],
            "usage": [],
        }
    ]
    flow, runner = _flow(
        spec, paused, [{"t": "end", "values": {}, "next": [], "interrupts": [], "usage": []}]
    )
    options = RunOptions(thread_id="t")
    await flow.run({"email": "Hi"}, options)
    options.action, options.resume = "resume", {"action": "approve"}
    await flow.run(None, options)
    assert runner.requests[1]["resume"] == {"action": "approve"}


async def test_failures_say_what_happened():
    spec = load_spec(TEMPLATES / "supervisor-team.flow.yaml")
    records = [
        {"t": "task_start", "ns": [], "id": "1", "name": "billing", "input": {}},
        {
            "t": "task_end",
            "ns": ["billing:1"],
            "id": "m",
            "name": "model_request",
            "error": {"name": "Error", "message": "x"},
        },
        {"t": "error", "name": "GraphRecursionError", "message": "Recursion limit", "usage": []},
    ]
    flow, _ = _flow(spec, records)
    final, events = await flow.run({"request": "Help"}, RunOptions(thread_id="t"))
    assert final["status"] == "error" and final["step"] == "billing"
    assert final["error"]["kind"] == "too_many_steps"
    assert "Billing specialist" in final["error"]["message"]
    assert any(e["type"] == "step_failed" for e in events)
    # A loop that runs too long, outside an agent.
    flow.runner.records = [
        [{"t": "error", "name": "GraphRecursionError", "message": "x", "usage": []}]
    ]
    final, _ = await flow.run({"request": "Help"}, RunOptions(thread_id="t2"))
    assert final["error"]["kind"] == "too_many_steps" and "loop" in final["error"]["message"]
    # A step fails, and the run ends without a result.
    flow.runner.records = [
        [
            {"t": "task_start", "ns": [], "id": "1", "name": "supervisor", "input": {}},
            {
                "t": "task_end",
                "ns": [],
                "id": "1",
                "name": "supervisor",
                "error": {"name": "Error", "message": "bad"},
            },
        ]
    ]
    final, _ = await flow.run({"request": "Help"}, RunOptions(thread_id="t3"))
    assert final["status"] == "error" and final["step"] == "supervisor"


async def test_inputs_are_checked_before_the_run_and_only_start_and_resume_work():
    spec = load_spec(TEMPLATES / "reply-to-feedback.flow.yaml")
    flow, runner = _flow(spec)
    final, _ = await flow.run({}, RunOptions(thread_id="t"))
    assert final["status"] == "error" and final["error"]["kind"] == "bad_input"
    assert runner.requests == []
    with pytest.raises(ValueError):
        await flow.run(None, RunOptions(thread_id="t", action="fork"))


async def test_real_models_are_priced():
    spec = load_spec(TEMPLATES / "reply-to-feedback.flow.yaml")
    usage = [{"model": "gpt-4o-mini", "input_tokens": 1000, "output_tokens": 100}]
    end = {"t": "end", "values": {}, "next": [], "interrupts": [], "usage": usage}
    flow, _ = _flow(spec, [end], stand_in=False)
    final, _ = await flow.run({"feedback": "Hi"}, RunOptions(thread_id="t"))
    assert final["cost"] and final["cost"] > 0
    unknown = {**end, "usage": [{"model": "no-such-model", "input_tokens": 1, "output_tokens": 1}]}
    flow, _ = _flow(spec, [unknown], stand_in=False)
    final, _ = await flow.run({"feedback": "Hi"}, RunOptions(thread_id="t"))
    assert final["cost"] is None


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (
            {"name": "Error", "message": "The web request got “404 Not Found” from x."},
            "http_status",
        ),
        ({"name": "TimeoutError", "message": "The operation was aborted"}, "timeout"),
        ({"name": "AuthenticationError", "message": "Incorrect API key"}, "bad_key"),
        ({"name": "Error", "message": "Too many", "status": 429}, "rate_limit"),
        ({"name": "TypeError", "message": "fetch failed", "code": "ECONNREFUSED"}, "connect"),
        ({"name": "TypeError", "message": "Invalid URL"}, "bad_url"),
        ({"name": "SyntaxError", "message": "Unexpected token < in JSON"}, "not_json"),
        ({"name": "Error", "message": "Something else"}, "error"),
    ],
)
def test_error_kinds_match_the_python_runs(error, kind):
    assert _kind(error) == kind


def test_tool_approvals_in_camel_case_are_read():
    assert js_request({"kind": "answer"}) == {"kind": "answer"}
    found = js_request({"actionRequests": [{"name": "t", "args": {"a": 1}}], "reviewConfigs": []})
    assert found == {"action_requests": [{"name": "t", "args": {"a": 1}}], "review_configs": []}


# ── the stand-in AI behind the fake OpenAI server ────────────────────────────


def _post(server: Any, body: dict[str, Any]) -> dict[str, Any]:
    response = httpx.post(f"{server.base_url}/chat/completions", json=body, timeout=10)
    response.raise_for_status()
    return response.json()


def test_the_stand_in_model_answers_as_the_stand_in(fake_server):
    fake_openai.script.turns = []
    reply = _post(
        fake_server,
        {"model": "stand-in", "messages": [{"role": "user", "content": "Hello there"}]},
    )
    assert reply["choices"][0]["message"]["content"].startswith("[Stand-in AI")
    other = _post(
        fake_server, {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "Hi"}]}
    )
    assert other["choices"][0]["message"]["content"].startswith("[fake gpt-4o-mini]")
    # Each reply has its own id.
    assert reply["id"] != other["id"]


def test_structured_replies_go_the_way_easy_chain_makes_them(fake_server):
    schema = {
        "type": "object",
        "properties": {
            "sentiment": {"type": "string", "enum": ["positive", "negative"]},
            "score": {"type": ["number", "null"]},
        },
        "required": ["sentiment", "score"],
    }
    body = {
        "model": "stand-in",
        "messages": [{"role": "user", "content": "I love it, 5 stars"}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "Reply", "schema": schema},
        },
    }
    fake_openai.script.turns = []
    answer = json.loads(_post(fake_server, body)["choices"][0]["message"]["content"])
    assert answer["sentiment"] == "positive"
    assert answer["score"] == 5.0
    fake_openai.script.turns = [{"answer": {"sentiment": "negative", "score": 1}}]
    scripted = json.loads(_post(fake_server, body)["choices"][0]["message"]["content"])
    assert scripted == {"sentiment": "negative", "score": 1}
    assert fake_openai.script.turns == []
    # Tools with nullable arguments are read the same way.
    tool = {"type": "function", "function": {"name": "find", "parameters": schema}}
    fake_openai.script.turns = [{"call": "find", "args": {"sentiment": "positive"}}]
    called = _post(fake_server, {**body, "response_format": None, "tools": [tool]})
    assert called["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "find"


def test_the_stand_in_reads_skills_as_either_deepagents_lists_them():
    python = (
        "- **report**: Write reports\n  -> Read `/skills/a/report/SKILL.md` for full instructions"
    )
    javascript = (
        "- **report**: Write reports\n  → Read `/skills/a/report/SKILL.md` for full instructions"
    )
    for listing in (python, javascript):
        assert _SKILL.findall(listing) == [("report", "Write reports", "/skills/a/report/SKILL.md")]


# ── setting up Node.js and the packages ──────────────────────────────────────


def test_node_missing_or_too_old_says_what_to_do(monkeypatch):
    monkeypatch.setattr(project.shutil, "which", lambda name: None)
    assert project.node_version() is None
    with pytest.raises(JsSetupError, match="Node.js 22 or newer"):
        project.check_node()
    monkeypatch.setattr(project, "node_version", lambda: (20, 11))
    with pytest.raises(JsSetupError, match="this is 20.11"):
        project.check_node()


def test_packages_are_installed_once_per_set_of_versions(tmp_path, monkeypatch):
    monkeypatch.setenv("EASYCHAIN_JS_CACHE", str(tmp_path))
    calls: list[list[str]] = []
    monkeypatch.setattr(project, "_run", lambda command, cwd, timeout, what: calls.append(command))
    compiled = compile_flow_ts(load_spec(TEMPLATES / "chat-assistant.flow.yaml"))
    packages = project.packages_for(compiled)
    assert packages["@langchain/openai"] and packages["deepagents"] and packages["typescript"]
    folder = project.ensure_packages(packages)
    assert folder.parent == tmp_path
    manifest = json.loads((folder / "package.json").read_text(encoding="utf-8"))
    assert manifest["dependencies"] == packages
    assert len(calls) == 1 and "install" in calls[0]
    assert project.ensure_packages(packages) == folder
    assert len(calls) == 1  # ready: nothing downloaded again


def test_a_failed_download_says_why(tmp_path, monkeypatch):
    monkeypatch.setenv("EASYCHAIN_JS_CACHE", str(tmp_path))

    def failing(command, cwd, timeout, what):
        raise JsSetupError(f"Couldn't {what}: network down")

    monkeypatch.setattr(project, "_run", failing)
    with pytest.raises(JsSetupError, match="network down"):
        project.ensure_packages({"zod": "4.6.7"})
    # The lock is gone, so the next try can install.
    assert not list(tmp_path.glob("*/.easychain-installing"))


def test_commands_that_fail_or_are_missing_say_so(tmp_path):
    import sys

    with pytest.raises(JsSetupError, match="Couldn't do the thing"):
        project._run(
            [sys.executable, "-c", "import sys; sys.exit(3)"], tmp_path, 30, "do the thing"
        )
    with pytest.raises(JsSetupError, match="Couldn't start"):
        project._run([str(tmp_path / "no-such-program")], tmp_path, 30, "do the thing")


def test_building_needs_node(monkeypatch):
    monkeypatch.setattr(project, "node_version", lambda: None)
    with pytest.raises(JsSetupError):
        project.build_project(load_spec(TEMPLATES / "chat-assistant.flow.yaml"))


# ── the export, from the CLI and the API ─────────────────────────────────────


def test_export_project_and_zip_for_javascript(tmp_path):
    spec = load_spec(TEMPLATES / "inbox-triage.flow.yaml")
    files = export_project(spec, target="js")
    mod = "inbox_triage_supervisor"
    for name in (
        f"src/{mod}.ts",
        "src/code/create_ticket.js",
        "package.json",
        "tsconfig.json",
        "langgraph.json",
        ".env.example",
        ".gitignore",
        "README.md",
        f"{mod}.flow.yaml",
    ):
        assert name in files, name
    assert json.loads(files["langgraph.json"])["graphs"] == {mod: f"./src/{mod}.ts:graph"}
    readme = files["README.md"]
    assert "npm install" in readme and "node dist/" in readme and "--%" in readme
    assert "src/code/" in readme
    names = zipfile.ZipFile(io.BytesIO(export_zip(spec, target="js"))).namelist()
    assert f"{mod}/src/code/find_customer.js" in names
    written = export_to_dir(spec, tmp_path / "out", target="js")
    assert (tmp_path / "out" / "src" / "code" / "find_customer.d.ts") in written
    chat = export_project(load_spec(TEMPLATES / "chat-assistant.flow.yaml"), target="js")
    assert "`npm start` starts a chat in the terminal." in chat["README.md"]
    with pytest.raises(ValueError, match="Unknown export target"):
        export_project(spec, target="rust")


def _flow_file(tmp_path: Path, code_js: str = "") -> Path:
    spec = make_spec(
        [
            input_step("text"),
            {
                "id": "count",
                "type": "code",
                "settings": {
                    "code": "def run(data):\n    return {'n': len(data['text'])}\n",
                    **({"code_js": code_js} if code_js else {}),
                },
            },
            output_step("n"),
        ],
        [("input", "count"), ("count", "output")],
        name="Count letters",
    )
    path = tmp_path / "count.flow.yaml"
    path.write_text(dumps_spec(spec), encoding="utf-8")
    return path


def test_cli_compile_validate_and_export_for_javascript(tmp_path, capsys):
    from easychain.cli import main

    path = _flow_file(tmp_path)
    assert main(["validate", str(path)]) == 0
    capsys.readouterr()
    assert main(["validate", str(path), "--target", "js"]) == 1
    assert "JavaScript" in capsys.readouterr().out
    assert main(["compile", str(path), "--target", "js"]) == 1
    assert "JavaScript" in capsys.readouterr().err
    assert main(["export", str(path), "--target", "js", "-o", str(tmp_path / "nope")]) == 1
    good = _flow_file(tmp_path, "function run(data) {\n  return { n: data.text.length };\n}\n")
    assert main(["compile", str(good), "--target", "js"]) == 0
    assert "export const graph = buildGraph();" in capsys.readouterr().out
    out = tmp_path / "count.ts"
    assert main(["compile", str(good), "--target", "js", "-o", str(out)]) == 0
    assert out.read_text(encoding="utf-8").startswith("/**")
    zipped = tmp_path / "count.zip"
    assert main(["export", str(good), "--target", "js", "--zip", "-o", str(zipped)]) == 0
    assert "count_letters/package.json" in zipfile.ZipFile(zipped).namelist()


def test_cli_test_reports_setup_problems(tmp_path, capsys, monkeypatch):
    from easychain.cli import main

    monkeypatch.setattr(project, "node_version", lambda: None)
    path = _flow_file(tmp_path, "function run(data) {\n  return { n: data.text.length };\n}\n")
    tests = tmp_path / "count.tests.yaml"
    tests.write_text(
        "flow: count.flow.yaml\ncases:\n- name: one\n  inputs: {text: hi}\n", encoding="utf-8"
    )
    assert main(["test", str(tests), "--target", "js"]) == 2
    assert "Node.js 22" in capsys.readouterr().err
    python_only = _flow_file(tmp_path)
    assert python_only == path
    assert main(["test", str(tests), "--target", "js"]) == 1
    assert "JavaScript" in capsys.readouterr().err


def test_api_compiles_and_exports_javascript(tmp_path):
    from easychain.server.app import create_app

    app = create_app(home=tmp_path / "home", static_dir=tmp_path / "no-web", worker=False)
    with TestClient(app) as client:
        flow_id = client.post("/api/flows", json={"template": "inbox-triage"}).json()["id"]
        spec = client.get(f"/api/flows/{flow_id}").json()["spec"]
        compiled = client.post(f"/api/compile?flow_id={flow_id}&target=js", json=spec).json()
        assert compiled["target"] == "js"
        assert compiled["source"].startswith("/**")
        assert "src/code/find_customer.js" in compiled["files"]
        assert any(r.startswith("@langchain/langgraph@") for r in compiled["requirements"])
        assert compiled["issues"] == []
        # A Code step with only Python: the code is shown, and the check says what to do.
        for step in spec["steps"]:
            if step["id"] == "find_customer":
                step["settings"].pop("code_js")
        python_only = client.post("/api/compile?target=js", json=spec).json()
        assert "js_code_missing" in [i["code"] for i in python_only["issues"]]
        assert python_only["source"]
        refused = client.post("/api/export?target=js", json=spec)
        assert refused.status_code == 422
        zipped = client.get(f"/api/flows/{flow_id}/export?target=js")
        assert zipped.headers["content-type"] == "application/zip"
        names = zipfile.ZipFile(io.BytesIO(zipped.content)).namelist()
        assert "inbox_triage_supervisor/src/inbox_triage_supervisor.ts" in names
        assert client.get(f"/api/flows/{flow_id}/export?target=rust").status_code == 422
        broken = client.post(
            "/api/compile?target=js",
            json={
                "name": "x",
                "steps": [{"id": "a", "type": "input", "settings": {"fields": "bad"}}],
            },
        )
        assert broken.status_code in (200, 422)


def test_cli_eval_reports_setup_problems(tmp_path, capsys, monkeypatch):
    from easychain.cli import main

    monkeypatch.setattr(project, "node_version", lambda: None)
    _flow_file(tmp_path, "function run(data) {\n  return { n: data.text.length };\n}\n")
    tests = tmp_path / "count.tests.yaml"
    tests.write_text(
        "flow: count.flow.yaml\ncases:\n- name: one\n  inputs: {text: hi}\n", encoding="utf-8"
    )
    assert main(["eval", str(tests), "--target", "js"]) == 2
    assert "Node.js 22" in capsys.readouterr().err
    _flow_file(tmp_path)  # Python only: the JavaScript check stops it first
    assert main(["eval", str(tests), "--target", "js"]) == 2
    assert "JavaScript" in capsys.readouterr().err
