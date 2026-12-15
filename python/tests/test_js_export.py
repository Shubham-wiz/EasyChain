"""The LangGraph.js export, run in Node.js: it type-checks, and every template passes the same
Test Set as the Python (Phase 6 "Done when" #1, decision 6.1).

These tests need Node.js 22 or newer; they are marked ``js`` and skipped without it. The npm
packages are downloaded once into the JS cache (EASYCHAIN_JS_CACHE, or the system's cache
folder), so later runs take seconds.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from easychain.compiler.ts import compile_flow_ts
from easychain.compiler.ts.codegen import TSCONFIG
from easychain.js import JsTarget, node_version
from easychain.js.project import ensure_packages, packages_for
from easychain.spec import load_spec
from easychain.templates import TEMPLATES as TEMPLATE_META
from easychain.testsets import run_case, run_test_set

from .conftest import TEMPLATES, input_step, make_spec, output_step
from .test_compiler_golden import CASES, _name, resolve

_node = node_version()
pytestmark = [
    pytest.mark.js,
    pytest.mark.usefixtures("golden_steps"),
    pytest.mark.skipif(
        _node is None or _node[0] < 22, reason="needs Node.js 22 or newer (the LangGraph.js export)"
    ),
]


@pytest.fixture
def sample_home(tmp_path, monkeypatch):
    """Sample data (shop database, help-centre Knowledge Base) built in a throwaway folder."""
    from easychain.integrations.sql import SQL_ENGINES
    from easychain.knowledge.search import KNOWLEDGE_ENGINES

    monkeypatch.setenv("EASYCHAIN_HOME", str(tmp_path))
    monkeypatch.setenv("EASYCHAIN_KNOWLEDGE_URL", f"sqlite:///{tmp_path / 'knowledge.db'}")
    yield tmp_path
    KNOWLEDGE_ENGINES.clear()
    SQL_ENGINES.clear()


def test_every_golden_flow_type_checks(tmp_path: Path):
    """tsc --noEmit (strict) over every golden case and template, in one program."""
    compiled = []
    packages: dict[str, str] = {}
    for path in CASES:
        found = compile_flow_ts(
            load_spec(path),
            allow_errors=True,
            resolve=resolve,
            flow_id=path.name.removesuffix(".flow.yaml"),
        )
        compiled.append((path, found))
        packages.update(packages_for(found))
    root = ensure_packages(dict(sorted(packages.items())))
    folder = root / "runs" / f"typecheck-{tmp_path.name}"
    shutil.rmtree(folder, ignore_errors=True)
    try:
        for path, found in compiled:
            for name, text in found.files.items():
                target = folder / _name(path) / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8", newline="\n")
        options = {**TSCONFIG["compilerOptions"], "noEmit": True, "rootDir": "."}
        options.pop("outDir", None)
        config = {"compilerOptions": options, "include": ["*/src"]}
        (folder / "tsconfig.json").write_text(json.dumps(config), encoding="utf-8")
        tsc = root / "node_modules" / "typescript" / "bin" / "tsc"
        result = subprocess.run(
            [shutil.which("node") or "node", str(tsc), "-p", str(folder)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=600,
        )
        assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-2000:]
    finally:
        shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.parametrize("template_id", [t["id"] for t in TEMPLATE_META])
async def test_template_passes_its_test_set_as_langgraph_js(template_id, fake_openai, sample_home):
    path = TEMPLATES / f"{template_id}.tests.yaml"
    results = await run_test_set(path, {"base_url": fake_openai.url}, target="js")
    assert len(results) >= 10
    failed = [(r.name, r.failures) for r in results if not r.passed]
    assert failed == []


async def test_events_match_a_python_run(fake_openai, sample_home):
    """The JS run reports the steps, routes, tools and the pause like the Python run does."""
    from easychain.runtime import RunOptions, run_flow
    from easychain.runtime.standin import Script

    spec = load_spec(TEMPLATES / "support-bot.flow.yaml")
    from easychain.templates.samples import ensure_sample_knowledge

    ensure_sample_knowledge()
    turn = {"messages": [{"role": "user", "content": "Can you recommend a good movie?"}]}

    def summary(events: list[dict]) -> list[tuple]:
        kept = []
        for e in events:
            if e["type"] in ("step_finished", "route", "tool_started", "step_paused"):
                kept.append((e["type"], e.get("step"), e.get("exit") or e.get("tool")))
        return kept

    python_final, python_events = await run_flow(
        spec, turn, RunOptions(stand_in=True, thread_id="py", script=Script([]))
    )
    async with JsTarget(spec, stand_in=True) as js:
        options = RunOptions(stand_in=True, thread_id="js", script=Script([]))
        js_final, js_events = await js.run(spec, turn, options)
        assert js_final["status"] == python_final["status"] == "paused"
        assert summary(js_events) == summary(python_events)
        (waiting,) = js_final["interrupts"]
        assert waiting["step"] == "ask_colleague"
        assert waiting["request"]["kind"] == "answer"
        # A resume answers the question the run waits on.
        options.action, options.resume = "resume", {waiting["id"]: {"value": "We take cards."}}
        done, more = await js.run(spec, None, options)
        assert done["status"] == "ok"
        assert done["output"]["messages"][-1] == {"role": "assistant", "content": "We take cards."}
        assert ("step_finished", "send_answer", None) in summary(more)
        # Nothing is waiting any more.
        options.action, options.resume = "resume", {"value": "again"}
        again, _ = await js.run(spec, None, options)
        assert again["status"] == "error" and again["error"]["kind"] == "not_waiting"


async def test_bad_inputs_and_failures_end_the_run_with_an_error(sample_home):
    spec = make_spec(
        [
            input_step("text"),
            {
                "id": "shout",
                "type": "code",
                "settings": {
                    "code": "def run(data):\n    return {'loud': data['text'].upper()}\n",
                    "code_js": "function run(data) {\n  throw new Error('The text is too quiet.');\n}",
                },
            },
            output_step("loud"),
        ],
        [("input", "shout"), ("shout", "output")],
    )
    case = {"name": "fails", "inputs": {"text": "hi"}, "expect": {"status": "error"}}
    async with JsTarget(spec, stand_in=True) as js:
        result = await run_case(spec, case, True, runner=js.run)
        assert result.passed, result.failures
        assert result.output is None
        missing = await run_case(
            spec,
            {"name": "no input", "inputs": {}, "expect": {"status": "error"}},
            True,
            runner=js.run,
        )
        assert missing.passed
        from easychain.runtime import RunOptions

        final, events = await js.run(spec, {"text": "hi"}, RunOptions(thread_id="t"))
        assert final["error"]["message"] == "The text is too quiet."
        assert final["step"] == "shout"
        assert any(e["type"] == "step_failed" and e["step"] == "shout" for e in events)


def test_cli_test_and_export_with_the_js_target(tmp_path, fake_openai, sample_home, capsys):
    from easychain.cli import main

    test_set = TEMPLATES / "reply-to-feedback.tests.yaml"
    assert main(["test", str(test_set), "--target", "js"]) == 0
    assert "10/10 passed" in capsys.readouterr().out
    out = tmp_path / "exported"
    assert (
        main(
            [
                "export",
                str(TEMPLATES / "reply-to-feedback.flow.yaml"),
                "--target",
                "js",
                "-o",
                str(out),
            ]
        )
        == 0
    )
    assert "npm install" in capsys.readouterr().out
    assert (out / "src" / "reply_to_customer_feedback.ts").exists()
    assert json.loads((out / "package.json").read_text(encoding="utf-8"))["type"] == "module"


def test_the_ci_gate_runs_against_the_langgraph_js_export(
    tmp_path, fake_openai, sample_home, capsys
):
    from easychain.cli import main

    summary = tmp_path / "summary.md"
    test_set = TEMPLATES / "chat-assistant.tests.yaml"
    assert main(["eval", str(test_set), "--target", "js", "--summary", str(summary)]) == 0
    assert "12/12 passed, against chat-assistant.baseline.json" in capsys.readouterr().out
    assert summary.read_text(encoding="utf-8")
