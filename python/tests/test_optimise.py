"""Prompt optimisation (Phase 6.5, optimise.py, server/optimise_api.py, docs/optimise.md): a
flow's Test Set scores rewrites of one step's instructions. The model never sees the cases the
rewrites are scored on; nothing changes the flow until an Editor applies a suggestion, which is
an ordinary edit with an entry in the audit log."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from easychain import optimise as opt
from easychain.cli import main as cli_main
from easychain.runtime.model_policy import BudgetReached
from easychain.runtime.standin import Script
from easychain.server.app import create_app
from easychain.spec import parse_spec
from easychain.testing import fake_openai as fake_module
from easychain.testruns import case_summary
from easychain.testsets import run_case

from .conftest import input_step, output_step
from .test_auth import Browser, add_person, setup_owner, sign_in

REFUNDS = {
    "name": "Refunds",
    "steps": [
        input_step("question"),
        {
            "id": "ask",
            "type": "instructions",
            "settings": {"system": "You answer questions about refunds.", "user": "{question}"},
        },
        {"id": "answer_it", "type": "ai_model", "settings": {"save_as": "answer"}},
        output_step("answer"),
    ],
    "connections": [
        {"from": "input", "to": "ask"},
        {"from": "ask", "to": "answer_it"},
        {"from": "answer_it", "to": "output"},
    ],
}
QUESTIONS = [
    "How long do refunds take?",
    "When do I get my money back?",
    "Refund time for a jacket?",
    "How many days until my refund lands?",
]
CASES = [
    {
        "name": f"Refund {n}",
        "inputs": {"question": q},
        "expect": {"output.answer": {"contains": "5 to 7 days"}},
    }
    for n, q in enumerate(QUESTIONS, start=1)
] + [
    {
        "name": "Greets",
        "inputs": {"question": "Hello"},
        "expect": {"output.answer": {"not_empty": True}},
    }
]
# The stand-in answers with the second paragraph of the message: this rewrite passes.
GOOD = {"summary": "Says how long refunds take.", "user": "{question}\n\nRefunds take 5 to 7 days."}
SAME = {"summary": "A firmer role.", "system": "You answer questions about refunds. Be brief."}
DROPS = {"summary": "Drops the question.", "user": "Tell me about refunds."}
SUGGESTIONS = json.dumps({"candidates": [SAME, GOOD, DROPS]})


def _baseline(passing: list[str], failing: list[str]) -> list[dict[str, Any]]:
    def one(name: str, passed: bool) -> dict[str, Any]:
        run = {"passed": passed, "failures": [] if passed else ["x"], "skipped": []}
        return case_summary(name, [{**run, "metrics": {"seconds": 0.1, "cost": 0.0}}])

    return [one(n, True) for n in passing] + [one(n, False) for n in failing]


# ── which cases the model sees ──────────────────────────────────────────────


def test_failing_and_passing_cases_are_held_out_in_proportion_the_same_way_each_time():
    failing = [f"F{n}" for n in range(6)]
    passing = [f"P{n}" for n in range(4)]
    baseline = _baseline(passing, failing)
    shown, held = opt.split_cases(baseline, 0.5)
    assert len(held) == 5 and len(shown) == 5
    assert sum(n.startswith("F") for n in held) == 3, "6 of 10 fail, so 3 of the 5 held out"
    assert set(shown) | set(held) == set(passing + failing) and not set(shown) & set(held)
    again = opt.split_cases(list(reversed(baseline)), 0.5)
    assert set(again[1]) == set(held), "fixed by the cases' names, not their order"
    assert opt.split_cases(baseline, 0) == ([c["name"] for c in baseline], [])
    assert opt.split_cases(_baseline(["Only"], []), 0.5) == ([], ["Only"])
    two = opt.split_cases(_baseline(["A", "B"], []), 0.8)
    assert len(two[0]) == 1 and len(two[1]) == 1, "at least one case is shown"


def test_the_request_shows_only_the_shown_cases():
    spec = parse_spec(REFUNDS)
    cases = opt.named([*CASES, {"inputs": {"question": "No name"}}])
    baseline = [case_summary(c["name"], [{"passed": False, "failures": ["no"]}]) for c in cases]
    shown = opt.shown_cases(cases, baseline, ["Refund 1", "Greets"])
    assert [c["name"] for c in shown] == ["Refund 1", "Greets"]
    target = opt.find_target(spec, "ask")
    text = opt.request_text(spec, target, opt.text_fields(spec, "ask"), shown, 3)
    assert "How long do refunds take?" in text and "Hello" in text
    for hidden in ("Refund 2", QUESTIONS[1], QUESTIONS[2], "Case 6", "No name"):
        assert hidden not in text
    assert "held back to score your rewrites" in text


# ── the text, the diff and the ranking ──────────────────────────────────────


def test_an_ai_model_step_improves_the_instructions_that_write_its_prompt():
    spec = parse_spec(REFUNDS)
    target = opt.find_target(spec, "answer_it")
    assert (target.step, target.asked, target.type) == ("ask", "answer_it", "instructions")
    assert opt.text_fields(spec, "ask") == {
        "system": "You answer questions about refunds.",
        "user": "{question}",
        "examples": [],
    }
    with pytest.raises(opt.OptimiseError, match="has no instructions to improve"):
        opt.find_target(spec, "output")
    with pytest.raises(opt.OptimiseError, match="no step “nope”"):
        opt.find_target(spec, "nope")
    alone = {**REFUNDS, "steps": [s for s in REFUNDS["steps"] if s["id"] != "ask"]}
    alone["connections"] = [{"from": "input", "to": "answer_it"}, {"from": "answer_it", "to": "output"}]  # fmt: skip
    alone["steps"][1] = {**alone["steps"][1], "settings": {"save_as": "answer", "prompt": "question"}}  # fmt: skip
    with pytest.raises(opt.OptimiseError, match="doesn't get its prompt from one Instructions"):
        opt.find_target(parse_spec(alone), "answer_it")
    agent = {"id": "helper_bot", "type": "agent", "settings": {"instructions": "Help {name}."}}
    spec = parse_spec({**REFUNDS, "steps": [*REFUNDS["steps"], agent]})
    assert opt.text_fields(spec, "helper_bot") == {"instructions": "Help {name}."}
    assert opt.render({"instructions": "Help {name}."}) == "Help {name}."


def test_the_diff_is_side_by_side():
    before = "Role and rules:\nBe kind.\n\nMessage:\n{question}"
    after = "Role and rules:\nBe kind and brief.\n\nMessage:\n{question}\nThanks."
    rows = opt.diff_rows(before, after)
    assert [r["kind"] for r in rows] == ["same", "changed", "same", "same", "same", "added"]
    assert rows[1] == {"kind": "changed", "before": "Be kind.", "after": "Be kind and brief."}
    assert rows[-1] == {"kind": "added", "before": None, "after": "Thanks."}
    assert opt.diff_rows("a\nb", "a")[-1] == {"kind": "removed", "before": "b", "after": None}
    assert "+Thanks." in opt.unified(before, after, "suggestion 1")


def test_rewrites_rank_by_held_out_cases_then_all_then_cost_then_time():
    def s(held, all_, cost, seconds):
        return {"held_out": held, "all": all_, "cost": cost, "seconds": seconds}

    scores = {
        "cheap": s(1.0, 0.8, 0.01, 5),
        "dear": s(1.0, 0.8, 0.02, 1),
        "broad": s(1.0, 0.9, 0.05, 9),
        "unpriced": s(1.0, 0.8, None, 0),
        "low": s(0.5, 1.0, 0.0, 0),
    }
    ranked = sorted(scores, key=lambda k: opt.rank_key(scores[k]))
    assert ranked == ["broad", "cheap", "dear", "unpriced", "low"]
    baseline = s(0.5, 0.5, 0, 0)
    assert opt.verdict(scores["low"], baseline) == "same", "judged on the held-out cases"
    assert opt.verdict(scores["cheap"], baseline) == "better"
    assert opt.verdict(s(None, 0.2, 0, 0), s(None, 0.4, 0, 0)) == "worse"


def test_a_rewrite_that_drops_a_field_or_breaks_the_flow_is_left_out():
    spec = parse_spec(REFUNDS)
    target = opt.find_target(spec, "ask")
    original = opt.text_fields(spec, "ask")
    flow, problem = opt.check_candidate(spec, target, original, {**original, "user": "Hi"})
    assert flow is None and problem == "it leaves out {question}, which the step uses"
    _, problem = opt.check_candidate(spec, target, original, dict(original))
    assert problem == "it is the same as the current text"
    _, problem = opt.check_candidate(spec, target, original, {**original, "user": "{question} {nope}"})  # fmt: skip
    assert problem and problem.startswith("it gives the flow a problem:") and "nope" in problem
    flow, problem = opt.check_candidate(spec, target, original, {**original, "system": "Be brief."})
    assert problem is None and flow is not None
    assert flow.steps[1].settings.system == "Be brief."
    assert spec.steps[1].settings.system == "You answer questions about refunds.", "a copy"


def test_a_reply_is_read_into_whole_rewrites():
    original = {"system": "S", "user": "{q}", "examples": []}
    reply = "Here you go:\n```json\n" + json.dumps({"candidates": [
        {"summary": "Adds examples.", "examples": [{"role": "user", "content": "a"}, {"role": "bot", "content": "x"}, {"role": "assistant", "content": 2}]},  # noqa: E501
        {"system": 3, "user": "{q}!"},
        "nonsense",
    ]}) + "\n```"  # fmt: skip
    found, problems = opt.read_candidates(reply, original, 5)
    assert problems == []
    assert found[0] == {
        "summary": "Adds examples.",
        "fields": {
            "system": "S",
            "user": "{q}",
            "examples": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "2"}],
        },
    }
    assert found[1]["fields"] == {"system": "S", "user": "{q}!", "examples": []}
    assert opt.read_candidates("candidates: none", original, 3)[1] == [
        'The reply must be {"candidates": [...]} with at least one rewrite.'
    ]
    assert opt.read_candidates("{broken", original, 3) == ([], ["The reply isn't JSON."])
    assert len(opt.read_candidates(json.dumps({"candidates": [{}] * 4}), original, 2)[0]) == 2


def test_the_stand_in_gives_labelled_examples_from_shown_cases_only():
    spec = parse_spec(REFUNDS)
    target = opt.find_target(spec, "ask")
    original = opt.text_fields(spec, "ask")
    shown = [
        {"name": "Greets", "input": {"question": "Hello"}, "expect": {"output.answer": "not_empty"}, "output": {"answer": "Hi there"}, "passed": True, "failures": []},  # noqa: E501
        {"name": "Refund 1", "input": {"question": "How long?"}, "expect": {"output.answer": {"equals": "5 to 7 days"}}, "output": {"answer": "?"}, "passed": False, "failures": ["x"]},  # noqa: E501
    ]  # fmt: skip
    found = opt.canned(target, original, shown, 3)
    assert len(found) == 3
    assert all(c["summary"].startswith("Stand-in example:") for c in found)
    assert found[0]["fields"]["system"].endswith(opt.RULES)
    assert found[1]["fields"]["examples"] == [
        {"role": "user", "content": "How long?"},
        {"role": "assistant", "content": "5 to 7 days"},
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi there"},
    ], "failing cases first, with what their checks say exactly"
    assert found[2]["fields"]["user"] == "{question}", "the message keeps its fields"
    agent = opt.Target("bot", "bot", "agent", "Bot")
    texts = opt.canned(agent, {"instructions": "Help."}, shown, 2)
    assert "Examples of good answers" in texts[1]["fields"]["instructions"]
    assert len(opt.canned(target, original, [], 3)) == 2, "no examples without shown cases"


def test_the_cap_says_how_to_get_under_it(monkeypatch: pytest.MonkeyPatch):
    assert opt.case_runs(10, 3, 2) == 80
    assert opt.too_big(50, 3, 1) is None
    message = opt.too_big(30, 5, 2)
    assert message == (
        "This would run 360 cases: 30 cases × (5 suggestions + the current text) × 2 repeats. "
        "One optimisation may run at most 200 (EASYCHAIN_OPTIMISE_MAX_RUNS). Ask for fewer "
        "suggestions or repeats, or use fewer cases."
    )
    monkeypatch.setenv("EASYCHAIN_OPTIMISE_MAX_RUNS", "500")
    assert opt.too_big(30, 5, 2) is None
    monkeypatch.setenv("EASYCHAIN_OPTIMISE_MAX_RUNS", "lots")
    assert opt.max_case_runs() == opt.DEFAULT_MAX_CASE_RUNS


def test_the_suggestions_come_from_the_copilots_model_unless_one_is_named(
    monkeypatch: pytest.MonkeyPatch,
):
    assert opt.suggestion_model("ollama:qwen2.5:7b", True) == "ollama:qwen2.5:7b"
    assert opt.suggestion_model("stand-in", False) is None
    assert opt.suggestion_model(None, True, "openai:gpt-4.1") is None, "offline runs stay free"
    assert opt.suggestion_model(None, False, "openai:gpt-4.1") == "openai:gpt-4.1"
    assert opt.suggestion_model(None, False) is None, "no key: the stand-in"
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert opt.suggestion_model(None, False) == "openai:gpt-4.1"


# ── one optimisation, start to end ──────────────────────────────────────────


def _stand_in_runner(calls: list[str] | None = None):
    async def run(flow, case):
        if calls is not None:
            calls.append(case["name"])
        return await run_case(flow, case, True)

    return run


def test_rewrites_are_scored_on_held_out_cases_and_ranked():
    spec = parse_spec(REFUNDS)
    settings = opt.Settings(step="answer_it", candidates=3, stand_in=True)
    saved: list[str] = []

    async def save(state, phase):
        saved.append(phase)

    state, outcome = asyncio.run(
        opt.optimise(
            spec,
            CASES,
            settings,
            run_case=_stand_in_runner(),
            save=save,
            script=Script([SUGGESTIONS]),
        )
    )
    assert outcome == "done" and saved[0] == "baseline" and saved[-1] == "done"
    assert state["target"] == {"step": "ask", "asked": "answer_it", "type": "instructions", "name": "ask"}  # fmt: skip
    assert len(state["split"]["held_out"]) == 3 and len(state["split"]["shown"]) == 2
    assert state["left_out"] == ["Suggestion 3 was left out: it leaves out {question}, which the step uses."]  # fmt: skip
    first, second = state["candidates"]
    assert (first["number"], first["rank"], first["verdict"]) == (2, 1, "better")
    assert (second["number"], second["rank"], second["verdict"]) == (1, 2, "same")
    assert state["best"] == 2
    assert first["score"]["all"] == 1.0 and state["baseline"]["score"]["all"] == 0.2
    held = {r["name"]: r["held_out"] for r in first["comparison"]["cases"]}
    assert {n for n, h in held.items() if h} == set(state["split"]["held_out"])
    assert {"kind": "added", "before": None, "after": "Refunds take 5 to 7 days."} in first["diff"]
    text = opt.format_results(state)
    assert "1. Suggestion 2 (best): better" in text and "+Refunds take 5 to 7 days." in text
    assert "Suggestions by stand-in." in text
    assert state["spent"]["case_runs"] == 15


def test_without_a_model_the_stand_in_suggests_and_says_so():
    spec = parse_spec(REFUNDS)
    settings = opt.Settings(step="ask", candidates=2, stand_in=True, hold_out=0)
    state, outcome = asyncio.run(opt.optimise(spec, CASES, settings, run_case=_stand_in_runner()))
    assert outcome == "done" and state["canned"] is True and state["model"] == "stand-in"
    assert opt.STAND_IN_NOTE in state["notes"] and opt.NO_HOLD_OUT_NOTE in state["notes"]
    assert state["best"] is None, "the stand-in AI ignores the role, so nothing does better"
    assert "None of the suggestions did better than the current text." in opt.format_results(state)


def test_a_stopped_optimisation_carries_on_without_running_cases_again():
    spec = parse_spec(REFUNDS)
    settings = opt.Settings(step="ask", candidates=2, stand_in=True)
    calls: list[str] = []
    stop_after = {"n": 8}

    def stopped() -> bool:
        return len(calls) >= stop_after["n"]

    state, outcome = asyncio.run(
        opt.optimise(
            spec,
            CASES,
            settings,
            run_case=_stand_in_runner(calls),
            stopped=stopped,
            script=Script([SUGGESTIONS]),
        )
    )
    assert outcome == "stopped" and len(calls) == 8
    assert state["baseline"]["cases"] and [c["status"] for c in state["candidates"]] == ["waiting", "waiting"]  # fmt: skip
    kept = json.loads(json.dumps(state))  # as the database keeps it
    stop_after["n"] = 1000
    progress: list[int] = []

    async def tick(done):
        progress.append(done)

    state, outcome = asyncio.run(
        opt.optimise(
            spec,
            CASES,
            settings,
            run_case=_stand_in_runner(calls),
            state=kept,
            progress=tick,
            stopped=stopped,
        )
    )
    assert outcome == "done"
    assert len(calls) == 8 + 10, "the baseline wasn't run again, the stopped rewrite was"
    assert progress[0] == 6 and progress[-1] == 15
    assert [c["status"] for c in state["candidates"]] == ["done", "done"]


def test_a_budget_stops_it_and_says_what_to_do():
    spec = parse_spec(REFUNDS)

    async def over():
        raise BudgetReached("This flow has reached its daily budget ($1.00).", "flow")

    with pytest.raises(opt.OptimiseError, match=r"daily budget \(\$1.00\)\. The results so far"):
        asyncio.run(
            opt.optimise(
                spec,
                CASES,
                opt.Settings(step="ask"),
                run_case=_stand_in_runner(),
                check_budget=over,
            )
        )


def test_unreadable_suggestions_are_asked_for_again_then_reported():
    spec = parse_spec(REFUNDS)
    settings = opt.Settings(step="ask", candidates=1, stand_in=True)
    state, _ = asyncio.run(
        opt.optimise(
            spec,
            CASES,
            settings,
            run_case=_stand_in_runner(),
            script=Script(["Sure! Here are some ideas.", json.dumps({"candidates": [GOOD]})]),
        )
    )
    assert state["candidates"][0]["verdict"] == "better"
    with pytest.raises(opt.OptimiseError, match="The suggestions from stand-in couldn't be read"):
        asyncio.run(
            opt.optimise(
                spec,
                CASES,
                settings,
                run_case=_stand_in_runner(),
                script=Script(["no", "still no"]),
            )
        )
    with pytest.raises(opt.OptimiseError, match="None of the suggestions could be used"):
        asyncio.run(
            opt.optimise(
                spec,
                CASES,
                settings,
                run_case=_stand_in_runner(),
                script=Script([json.dumps({"candidates": [DROPS]})]),
            )
        )


# ── through the API, on the inline worker ───────────────────────────────────


def _app(tmp_path: Path, **kwargs: Any) -> Any:
    return create_app(
        home=tmp_path / "home",
        workspace=tmp_path / "flows",
        static_dir=tmp_path / "no-web",
        worker_options={"poll": 0.05, "schedules": False},
        **kwargs,
    )


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    with TestClient(_app(tmp_path)) as test_client:
        yield test_client


def _flow(client: Any, spec: dict | None = None, cases: list | None = None, **tests: Any) -> str:
    flow_id = client.post("/api/flows", json={"spec": spec or REFUNDS}).json()["id"]
    body = {"cases": CASES if cases is None else cases, **tests}
    assert client.put(f"/api/flows/{flow_id}/tests", json=body).status_code == 200
    return flow_id


def _finished(client: Any, opt_id: str, *, until=("done", "error", "cancelled")) -> dict:
    for _ in range(600):
        found = client.get(f"/api/optimisations/{opt_id}").json()
        if found["status"] in until:
            return found
        time.sleep(0.05)
    raise AssertionError(f"the optimisation didn't finish: {found['status']}")


def test_an_optimisation_runs_on_a_worker_and_is_kept(client: TestClient):
    flow_id = _flow(client, stand_in=True)
    started = client.post(f"/api/flows/{flow_id}/optimisations", json={"step": "answer_it", "candidates": 2})  # fmt: skip
    assert started.status_code == 202, started.text
    found = _finished(client, started.json()["id"])
    assert found["status"] == "done", found.get("error")
    assert found["progress"] == {"done": 15, "total": 15}
    assert found["target"]["step"] == "ask" and found["settings"]["stand_in"] is True
    results = found["results"]
    assert results["canned"] is True and opt.STAND_IN_NOTE in results["notes"]
    assert [c["status"] for c in results["candidates"]] == ["done", "done"]
    assert found["headline"]["baseline"]["all"] == 0.2

    # The current text's run is kept with the flow's Test Runs.
    runs = client.get(f"/api/flows/{flow_id}/test-runs").json()["runs"]
    assert [r["id"] for r in runs] == [results["baseline"]["test_run_id"]]
    assert runs[0]["summary"]["passed"] == 1

    listed = client.get(f"/api/flows/{flow_id}/optimisations").json()["optimisations"]
    assert [o["id"] for o in listed] == [found["id"]] and "results" not in listed[0]
    entries = client.get("/api/audit").json()["entries"]
    assert any(e["action"] == "flow.optimise" and e["target"] == flow_id for e in entries)

    # Another workspace doesn't see it.
    client.post("/api/workspaces", json={"name": "Other", "id": "other"})
    other = {"X-EasyChain-Workspace": "other"}
    assert client.get(f"/api/optimisations/{found['id']}", headers=other).status_code == 404
    assert client.get(f"/api/flows/{flow_id}/optimisations", headers=other).json() == {"optimisations": []}  # fmt: skip


def test_what_stops_an_optimisation_from_starting(client: TestClient, monkeypatch: pytest.MonkeyPatch):  # fmt: skip
    empty = _flow(client, cases=[])
    response = client.post(f"/api/flows/{empty}/optimisations", json={"step": "ask"})
    assert response.status_code == 422 and "has no cases" in response.json()["message"]
    flow_id = _flow(client, cases=[*CASES, {"name": "Var", "inputs": {"question": "${who}"}}])
    response = client.post(f"/api/flows/{flow_id}/optimisations", json={"step": "ask"})
    assert response.json()["variables"] == ["who"]
    body = {"step": "ask", "variables": {"who": "me"}}
    response = client.post(f"/api/flows/{flow_id}/optimisations", json={**body, "step": "output"})
    assert response.status_code == 422 and "no instructions to improve" in response.text
    monkeypatch.setenv("EASYCHAIN_OPTIMISE_MAX_RUNS", "20")
    response = client.post(f"/api/flows/{flow_id}/optimisations", json={**body, "candidates": 3})
    assert response.status_code == 422
    assert response.json()["action"] == "cap"
    assert response.json()["message"].startswith("This would run 24 cases: 6 cases ×")
    response = client.post(f"/api/flows/{flow_id}/optimisations", json={**body, "candidates": 9})
    assert response.status_code == 422, "at most 5 suggestions"
    assert client.post("/api/flows/nope/optimisations", json={"step": "ask"}).status_code == 404
    assert client.get("/api/optimisations/nope").status_code == 404


def test_suggestions_from_a_model_are_scored_and_one_is_applied_as_an_edit(
    client: TestClient, fake: Any
):
    """The real path: the flow's AI Model and the model writing suggestions both call an
    OpenAI-compatible server (the fake one); only the suggestion request is scripted."""
    flow_id = _flow(client, stand_in=False)
    scripted = httpx.post(
        f"{fake.url}/__script",
        json={"turns": [SUGGESTIONS], "when": "You improve the instructions of one step"},
    )
    assert scripted.status_code == 200
    try:
        started = client.post(
            f"/api/flows/{flow_id}/optimisations",
            json={"step": "ask", "candidates": 3, "model": "openai:gpt-4o-mini"},
        )
        found = _finished(client, started.json()["id"])
    finally:
        fake_module.scoped.clear()
    assert found["status"] == "done", found.get("error")
    results = found["results"]
    assert results["model"] == "openai:gpt-4o-mini" and results["canned"] is False
    assert [(c["number"], c["verdict"]) for c in results["candidates"]] == [(2, "better"), (1, "same")]  # fmt: skip
    assert results["best"] == 2 and results["suggestion_cost"] > 0
    assert results["spent"]["cost"] > 0 and results["spent"]["case_runs"] == 15
    assert found["progress"] == {"done": 15, "total": 15}, "the left-out one isn't run"

    # The model saw the shown cases, never the held-out ones.
    asked = [
        json.dumps(r["body"]) for r in fake_module.requests_log
        if "You improve the instructions" in json.dumps(r["body"])
    ]  # fmt: skip
    assert len(asked) == 1
    shown, held = results["split"]["shown"], results["split"]["held_out"]
    assert held and shown
    by_name = {c["name"]: c for c in CASES}
    for name in shown:
        assert name in asked[0]
    for name in held:
        assert name not in asked[0] and by_name[name]["inputs"]["question"] not in asked[0]

    # Applying one is an edit to the flow, with an entry in the audit log.
    applied = client.post(f"/api/optimisations/{found['id']}/apply", json={"candidate": 2})
    assert applied.status_code == 200, applied.text
    assert applied.json()["fields"]["user"] == GOOD["user"]
    saved = client.get(f"/api/flows/{flow_id}").json()["spec"]
    assert saved["steps"][1]["settings"]["user"] == GOOD["user"]
    assert client.get(f"/api/optimisations/{found['id']}").json()["applied"]["candidate"] == 2
    entries = client.get("/api/audit").json()["entries"]
    entry = next(e for e in entries if e["action"] == "flow.optimise_apply")
    assert entry["target"] == flow_id and entry["detail"]["suggestion"] == 2
    again = client.post(f"/api/optimisations/{found['id']}/apply", json={"candidate": 2})
    assert again.json()["already"] is True
    # Another suggestion was for the text as it was: it isn't applied over the change.
    other = client.post(f"/api/optimisations/{found['id']}/apply", json={"candidate": 1})
    assert other.status_code == 409 and other.json()["action"] == "changed"
    missing = client.post(f"/api/optimisations/{found['id']}/apply", json={"candidate": 7})
    assert missing.status_code == 404


def test_stopping_keeps_what_it_found(tmp_path: Path):
    slow = {
        **REFUNDS,
        "steps": [
            REFUNDS["steps"][0],
            {"id": "wait", "type": "code", "settings": {"code": "def run(data):\n    import time\n    time.sleep(0.3)\n    return {}"}},  # noqa: E501
            *REFUNDS["steps"][1:],
        ],
        "connections": [{"from": "input", "to": "wait"}, {"from": "wait", "to": "ask"}, *REFUNDS["connections"][1:]],  # noqa: E501
    }  # fmt: skip
    # Queued: it stops at once.
    with TestClient(_app(tmp_path, worker=False)) as client:
        flow_id = _flow(client, spec=slow, stand_in=True)
        opt_id = client.post(f"/api/flows/{flow_id}/optimisations", json={"step": "ask"}).json()["id"]  # fmt: skip
        assert client.get(f"/api/optimisations/{opt_id}").json()["status"] == "queued"
        assert client.post(f"/api/optimisations/{opt_id}/cancel").json() == {"status": "cancelled"}
        assert client.post(f"/api/optimisations/{opt_id}/cancel").json() == {"status": "cancelled"}
        assert client.get(f"/api/optimisations/{opt_id}").json()["finished_at"]
    # Running: it stops after the case that is running, and keeps the cases it ran.
    with TestClient(_app(tmp_path)) as client:
        opt_id = client.post(f"/api/flows/{flow_id}/optimisations", json={"step": "ask"}).json()["id"]  # fmt: skip
        found = _finished(client, opt_id, until=("running",))
        for _ in range(200):
            if found["progress"]["done"] >= 1:
                break
            time.sleep(0.05)
            found = client.get(f"/api/optimisations/{opt_id}").json()
        stopped = client.post(f"/api/optimisations/{opt_id}/cancel").json()["status"]
        assert stopped in ("cancelling", "cancelled")
        found = _finished(client, opt_id)
        assert found["status"] == "cancelled"
        assert 1 <= found["progress"]["done"] < found["progress"]["total"]
        assert found["results"]["phase"] == "baseline"
        entries = client.get("/api/audit").json()["entries"]
        assert any(e["action"] == "flow.optimise_stop" for e in entries)


def test_editors_improve_instructions_and_viewers_see_the_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("EASYCHAIN_AUTH", "on")
    with TestClient(_app(tmp_path)) as client:
        setup_owner(client)
        flow_id = _flow(client, stand_in=True)
        opt_id = client.post(f"/api/flows/{flow_id}/optimisations", json={"step": "ask", "candidates": 1}).json()["id"]  # fmt: skip
        assert _finished(client, opt_id)["status"] == "done"
        people = {}
        for role in ("viewer", "runner", "editor"):
            add_person(client, f"{role}@example.com", role)
            people[role] = Browser(client)
            assert sign_in(people[role], f"{role}@example.com") == 200
        viewer, runner, editor = people["viewer"], people["runner"], people["editor"]
        assert viewer.get(f"/api/flows/{flow_id}/optimisations").status_code == 200
        assert viewer.get(f"/api/optimisations/{opt_id}").json()["status"] == "done"
        for who in (viewer, runner):
            assert who.post(f"/api/flows/{flow_id}/optimisations", json={"step": "ask"}).status_code == 403  # fmt: skip
            assert who.post(f"/api/optimisations/{opt_id}/cancel").status_code == 403
            assert who.post(f"/api/optimisations/{opt_id}/apply", json={"candidate": 1}).status_code == 403  # fmt: skip
        started = editor.post(f"/api/flows/{flow_id}/optimisations", json={"step": "ask", "candidates": 1})  # fmt: skip
        assert started.status_code == 202
        assert _finished(editor, started.json()["id"])["by"] == "Editor"
        applied = editor.post(f"/api/optimisations/{opt_id}/apply", json={"candidate": 1})
        assert applied.status_code == 200, applied.text


# ── the command line ────────────────────────────────────────────────────────


def test_the_command_prints_ranked_suggestions_and_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    flow = tmp_path / "refunds.flow.yaml"
    flow.write_text(yaml.safe_dump(REFUNDS), encoding="utf-8")
    tests = {"flow": "refunds.flow.yaml", "stand_in": True, "cases": CASES}
    (tmp_path / "refunds.tests.yaml").write_text(yaml.safe_dump(tests), encoding="utf-8")
    before = flow.read_text(encoding="utf-8")
    out_json = tmp_path / "found.json"
    code = cli_main(["optimise", str(flow), "--step", "answer_it", "--candidates", "2", "--json", str(out_json)])  # fmt: skip
    printed = capsys.readouterr().out
    assert code == 0, printed
    assert "Improving “ask” (ask) in refunds.flow.yaml with refunds.tests.yaml." in printed
    assert "Suggestion" in printed and "Stand-in example:" in printed
    assert "Nothing was changed." in printed
    assert flow.read_text(encoding="utf-8") == before
    assert json.loads(out_json.read_text(encoding="utf-8"))["split"]["held_out"]

    monkeypatch.setenv("EASYCHAIN_OPTIMISE_MAX_RUNS", "5")
    assert cli_main(["optimise", str(flow), "--step", "ask"]) == 2
    assert "This would run 20 cases" in capsys.readouterr().err
    assert cli_main(["optimise", str(flow), "--step", "output"]) == 2
    assert cli_main(["optimise", str(flow), "--step", "ask", "--candidates", "9"]) == 2
    assert cli_main(["optimise", str(flow), "--step", "ask", "--tests", str(tmp_path / "x.yaml")]) == 2  # fmt: skip
