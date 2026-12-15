"""Test Sets prove what they say: answers must be asked for, and the model can be chosen."""

from __future__ import annotations

from pathlib import Path

from easychain.testsets import run_test_set

from .conftest import ROOT

HELLO = ROOT / "examples" / "hello.flow.yaml"


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "hello.tests.yaml"
    path.write_text(f"flow: {HELLO.as_posix()}\n" + text, encoding="utf-8", newline="\n")
    return path


async def test_an_answer_the_run_never_asked_for_fails_the_case(tmp_path):
    path = write(
        tmp_path,
        "stand_in: true\ncases:\n"
        "- name: expects an approval that never comes\n"
        "  inputs: {question: hi}\n"
        "  answers: [{action: approve}]\n",
    )
    [result] = await run_test_set(path)
    assert not result.passed
    assert any("weren't used" in f for f in result.failures), result.failures


async def test_the_real_model_can_be_used_even_if_the_file_says_stand_in(tmp_path, fake_openai):
    path = write(
        tmp_path,
        "stand_in: true\ncases:\n- name: says something\n  inputs: {question: hi}\n",
    )
    [stand_in] = await run_test_set(path)
    assert stand_in.passed and stand_in.output["answer"].startswith("[Stand-in AI")
    [real] = await run_test_set(path, stand_in=False)
    assert real.passed, real.failures
    assert not real.output["answer"].startswith("[Stand-in AI")


def test_one_model_can_stand_in_for_every_flow_model(tmp_path, fake_openai, capsys):
    """`--model` swaps every AI step's model (a local one, say) without editing the flows."""
    from easychain.cli import main
    from easychain.environments import ANY_MODEL, Environment, model_for, using

    with using(Environment("test", {ANY_MODEL: "ollama:qwen2.5:7b", "openai:a": "openai:b"})):
        assert model_for("openai:a") == "openai:b"  # a swap for that model wins
        assert model_for("anthropic:claude-x") == "ollama:qwen2.5:7b"
    assert model_for("anthropic:claude-x") == "anthropic:claude-x"

    path = write(
        tmp_path,
        "stand_in: true\ncases:\n- name: says something\n  inputs: {question: hi}\n"
        "  expect:\n    output.answer: {contains: '[fake gpt-swapped]'}\n",
    )
    assert main(["test", str(path), "--model", "openai:gpt-swapped"]) == 0, capsys.readouterr()
    capsys.readouterr()
    # The swap is Python-only for now: the LangGraph.js export says so instead of ignoring it.
    for command in ("test", "eval"):
        assert main([command, str(path), "--model", "openai:x", "--target", "js"]) == 2
        assert "--model works with the Python export only" in capsys.readouterr().err
