"""Prompt optimisation (Phase 6.5, docs/optimise.md): use a flow's Test Set to suggest better
instructions for one of its steps, and show each suggestion as a diff with its Test Run score.

Nothing here changes the flow. The person reads the suggestions and applies one (in the app,
an ordinary edit that can be undone, and an entry in the audit log).

How one optimisation goes:

1. **The current text is scored.** The Test Set runs against the flow, each case ``repeat``
   times, as a Test Run does (testruns.py).
2. **The cases are split** into ones the model is shown and ones **held out**. The model sees
   the shown cases' inputs, what they should give and how the current text did; it never sees
   a held-out case (not even its name), so a suggestion can't copy what those cases expect. The
   split keeps passing and failing cases in both groups, and is fixed by the cases' names, so
   the same Test Set splits the same way every time.
3. **A model writes rewrites**: clearer wording, rules, few-shot examples drawn from the shown
   cases. It is chosen by the copilot's rule (any model with a key, decision 4.3). With no key,
   or when the cases run with the stand-in AI and no model is named, the stand-in gives clearly
   labelled example rewrites, so the feature works offline and in tests. A rewrite that breaks
   the flow's checks, or drops a ``{field}`` the step uses, is left out, with why.
4. **Each rewrite is scored** on a copy of the flow, with the same cases, and the rewrites are
   ranked by their pass rate on the held-out cases, then on every case, then cost, then time.
   Each has a diff against the current text and a case-by-case comparison with it (better,
   same or worse, as in testruns.compare).

One optimisation runs at most ``max_case_runs()`` case runs: cases × (rewrites + the current
text) × repeats. Asking for more gets a plain message instead.
"""

from __future__ import annotations

import asyncio
import dataclasses
import difflib
import hashlib
import json
import math
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import yaml

from .compiler.templates import variables
from .runtime.model_policy import BudgetReached, price
from .spec import FlowSpec, parse_spec, spec_json
from .testruns import case_summary, compare, summary

# Step types whose text can be improved, and where it is.
TEXT_TYPES = ("instructions", "agent", "deep_agent", "helper")
# An AI Model step has no text of its own: its prompt comes from an Instructions step.
IMPROVABLE = (*TEXT_TYPES, "ai_model")
MAX_CANDIDATES = 5
MAX_REPEAT = 10
DEFAULT_MAX_CASE_RUNS = 200
DEFAULT_HOLD_OUT = 0.5
MAX_HOLD_OUT = 0.8
# How much of a case's input and output the model is shown.
SHOWN_CHARS = 800

STAND_IN_NOTE = (
    "These are example rewrites from the stand-in, made without a model (there is no API "
    "key, or the cases run with the stand-in AI). Add an API key in Settings, or name a model, "
    "for rewrites written for this flow."
)
NO_HOLD_OUT_NOTE = (
    "Every case was shown to the model, so the scores may flatter the rewrites: a rewrite can "
    "copy what a case expects. Hold some cases out for a fair score."
)


class OptimiseError(ValueError):
    """Something that stops an optimisation, said for people."""


def max_case_runs() -> int:
    """The most case runs one optimisation may make (``EASYCHAIN_OPTIMISE_MAX_RUNS``)."""
    try:
        return max(1, int(os.environ.get("EASYCHAIN_OPTIMISE_MAX_RUNS", "")))
    except ValueError:
        return DEFAULT_MAX_CASE_RUNS


def case_runs(cases: int, candidates: int, repeat: int) -> int:
    """How many case runs an optimisation makes: the current text and each rewrite."""
    return cases * (candidates + 1) * repeat


def too_big(cases: int, candidates: int, repeat: int) -> str | None:
    """Why an optimisation of this size isn't started (None: it may be)."""
    runs = case_runs(cases, candidates, repeat)
    limit = max_case_runs()
    if runs <= limit:
        return None
    times = f" × {repeat} repeats" if repeat > 1 else ""
    return (
        f"This would run {runs} cases: {cases} cases × ({candidates} suggestions + the current "
        f"text){times}. One optimisation may run at most {limit} "
        "(EASYCHAIN_OPTIMISE_MAX_RUNS). Ask for fewer suggestions or repeats, or use fewer "
        "cases."
    )


# ── which text, and how it reads ────────────────────────────────────────────


@dataclass
class Target:
    """The step whose text is improved (``step``), for the step the person picked (``asked``:
    an AI Model step's text is in the Instructions step that writes its prompt)."""

    step: str
    asked: str
    type: str
    name: str

    def to_dict(self) -> dict[str, Any]:
        return {"step": self.step, "asked": self.asked, "type": self.type, "name": self.name}


def _step(spec: FlowSpec, step_id: str) -> Any:
    return next((s for s in spec.steps if s.id == step_id), None)


def _label(step: Any) -> str:
    return step.name or step.id


def find_target(spec: FlowSpec, step_id: str) -> Target:
    """The text to improve for ``step_id``, or an OptimiseError that says why there's none."""
    step = _step(spec, step_id)
    if step is None:
        raise OptimiseError(f"There's no step “{step_id}” in this flow.")
    if step.type in TEXT_TYPES:
        return Target(step.id, step.id, step.type, _label(step))
    if step.type != "ai_model":
        raise OptimiseError(
            f"“{_label(step)}” has no instructions to improve. Pick an Instructions, AI Model "
            "or Agent step."
        )
    field = step.settings.prompt
    writers = [
        s
        for s in spec.steps
        if s.type == "instructions" and (field is None or s.settings.save_as == field)
    ]
    before = {c.source for c in spec.connections if c.target == step.id}
    direct = [s for s in writers if s.id in before]
    found = direct if len(direct) == 1 else (writers if field and len(writers) == 1 else [])
    if not found:
        raise OptimiseError(
            f"“{_label(step)}” doesn't get its prompt from one Instructions step, so there are "
            "no instructions to improve. Pick the Instructions step that writes its prompt."
        )
    return Target(found[0].id, step.id, "instructions", _label(found[0]))


def text_fields(spec: FlowSpec, step_id: str) -> dict[str, Any]:
    """The parts of a step's text a rewrite may change."""
    step = _step(spec, step_id)
    if step is None:
        raise OptimiseError(f"There's no step “{step_id}” in this flow (any more).")
    if step.type not in TEXT_TYPES:
        raise OptimiseError(f"“{_label(step)}” has no instructions to improve (any more).")
    s = step.settings
    if step.type == "instructions":
        return {
            "system": s.system,
            "user": s.user,
            "examples": [{"role": e.role, "content": e.content} for e in s.examples],
        }
    return {"instructions": s.instructions}


def render(fields: dict[str, Any]) -> str:
    """The text as one block, the way the diff shows it."""
    if "instructions" in fields:
        return str(fields["instructions"])
    parts = [f"Role and rules:\n{fields.get('system') or ''}"]
    examples = fields.get("examples") or []
    if examples:
        lines = [
            f"{'User' if e.get('role') == 'user' else 'Assistant'}: {e.get('content', '')}"
            for e in examples
        ]
        parts.append("Examples:\n" + "\n".join(lines))
    parts.append(f"Message:\n{fields.get('user') or ''}")
    return "\n\n".join(parts)


def with_fields(spec: FlowSpec, step_id: str, fields: dict[str, Any]) -> FlowSpec:
    """A copy of the flow with the step's text changed."""
    data = spec_json(spec)
    for step in data["steps"]:
        if step["id"] == step_id:
            step["settings"] = {**(step.get("settings") or {}), **fields}
    return parse_spec(data)


def placeholders(fields: dict[str, Any]) -> set[str]:
    texts = [fields.get("system"), fields.get("user"), fields.get("instructions")]
    texts += [e.get("content") for e in fields.get("examples") or []]
    return {name for text in texts if text for name in variables(str(text))}


# ── the diff ────────────────────────────────────────────────────────────────


def diff_rows(before: str, after: str) -> list[dict[str, Any]]:
    """Line by line, side by side: ``same``, ``changed``, ``removed`` or ``added``."""
    a, b = before.splitlines(), after.splitlines()
    rows: list[dict[str, Any]] = []
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            rows += [{"kind": "same", "before": line, "after": line} for line in a[i1:i2]]
            continue
        old, new = a[i1:i2], b[j1:j2]
        for k in range(max(len(old), len(new))):
            left = old[k] if k < len(old) else None
            right = new[k] if k < len(new) else None
            if left is not None and right is not None:
                kind = "changed"
            else:
                kind = "removed" if left is not None else "added"
            rows.append({"kind": kind, "before": left, "after": right})
    return rows


def unified(before: str, after: str, name: str) -> str:
    """A unified diff, for the command line."""
    lines = difflib.unified_diff(
        before.splitlines(), after.splitlines(), "now", name, n=2, lineterm=""
    )
    return "\n".join(lines)


# ── which cases the model sees ──────────────────────────────────────────────


def _order(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def _half_up(value: float) -> int:
    return math.floor(value + 0.5)


def split_cases(baseline: list[dict[str, Any]], hold_out: float) -> tuple[list[str], list[str]]:
    """(shown, held out) case names. About ``hold_out`` of the cases are held out, at least one
    (and at least one shown when there are two or more); failing and passing cases are held out
    in proportion, and which ones is fixed by their names."""
    names = [c["name"] for c in baseline]
    if hold_out <= 0 or not names:
        return names, []
    total = len(names)
    count = 1 if total == 1 else min(max(_half_up(total * hold_out), 1), total - 1)
    failing = sorted((c["name"] for c in baseline if c["pass_rate"] < 1), key=_order)
    passing = sorted((c["name"] for c in baseline if c["pass_rate"] >= 1), key=_order)
    from_failing = min(_half_up(count * len(failing) / total), len(failing))
    from_passing = min(count - from_failing, len(passing))
    from_failing = count - from_passing
    held = set(failing[:from_failing] + passing[:from_passing])
    return [n for n in names if n not in held], [n for n in names if n in held]


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def score(cases: list[dict[str, Any]], held_out: list[str]) -> dict[str, Any]:
    """Pass rates on the held-out cases and on every case, with the run's cost and time."""
    held = set(held_out)
    totals = summary(cases)
    return {
        "held_out": _mean([c["pass_rate"] for c in cases if c["name"] in held]),
        "all": _mean([c["pass_rate"] for c in cases]) or 0.0,
        "held_out_passed": sum(1 for c in cases if c["name"] in held and c["pass_rate"] >= 1),
        "held_out_total": sum(1 for c in cases if c["name"] in held),
        "passed": totals["passed"],
        "total": totals["total"],
        "cost": totals["cost"],
        "seconds": totals["seconds"],
    }


def _headline(s: dict[str, Any]) -> float:
    return s["held_out"] if s["held_out"] is not None else s["all"]


def rank_key(s: dict[str, Any]) -> tuple[float, float, float, float]:
    """Higher held-out pass rate first, then every case, then cheaper, then faster."""
    cost = s["cost"] if s["cost"] is not None else math.inf
    return (-_headline(s), -s["all"], cost, s["seconds"])


def verdict(candidate: dict[str, Any], baseline: dict[str, Any]) -> str:
    """better, same or worse than the current text, on the cases it is scored on."""
    mine, theirs = _headline(candidate), _headline(baseline)
    if mine > theirs:
        return "better"
    if mine < theirs:
        return "worse"
    return "same"


# ── asking for rewrites ─────────────────────────────────────────────────────


def suggestion_model(named: str | None, stand_in: bool, chosen: str | None = None) -> str | None:
    """Who writes the rewrites: the model the request names; else none (the stand-in) when the
    cases run with the stand-in AI, so offline runs stay free; else the copilot's choice or the
    first model with a key (copilot.copilot_model). None means the stand-in."""
    if named:
        return None if named == "stand-in" else named
    if stand_in:
        return None
    from .copilot import copilot_model

    return copilot_model(chosen)


SYSTEM = """You improve the instructions of one step in an Easy Chain flow (an app made of steps \
that call language models). You get the step's current text, what the flow is for, and test cases \
you are shown: each with its input, the checks it should pass, and what the current text gave. \
Write {n} different rewrites that would make more test cases pass, also cases you aren't shown. \
Try different ideas: clearer wording, explicit rules, a fixed answer format, and few-shot examples \
made from the cases you are shown. Keep each rewrite general: no rules about one case.

{fields}

Reply with JSON only, nothing else:
{{"candidates": [{{"summary": "one sentence: what this rewrite changes, and why", {keys}}}]}}"""

FIELDS_HELP = {
    "instructions": """The step is an Instructions step: it writes the prompt an AI Model step \
sends. Each rewrite has:
- "system": the role and rules (the system message);
- "user": the message itself. Keep every {placeholder} it has, like {question}: Easy Chain fills \
them in from the flow's data. Don't add new ones;
- "examples": few-shot example turns put before the message: a list of {"role": "user" or \
"assistant", "content": "..."}, in pairs (it may be empty).""",
    "agent": """The step is an agent: its instructions are its system prompt. Each rewrite has:
- "instructions": the new text. Keep every {placeholder} it has, like {customer}: Easy Chain \
fills them in from the flow's data. Put any examples inside this text.""",
}
KEYS = {
    "instructions": '"system": "...", "user": "...", "examples": []',
    "agent": '"instructions": "..."',
}


def _kind(target: Target) -> str:
    return "instructions" if target.type == "instructions" else "agent"


def _short(value: Any, size: int = SHOWN_CHARS) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= size else text[: size - 1] + "…"


def _case_input(case: dict[str, Any]) -> Any:
    return case["turns"] if case.get("turns") else case.get("inputs") or {}


def shown_cases(
    cases: list[dict[str, Any]], baseline: list[dict[str, Any]], shown: list[str]
) -> list[dict[str, Any]]:
    """What the model is told about each shown case (only those)."""
    by_name = {c["name"]: c for c in baseline}
    wanted = set(shown)
    out = []
    for case in cases:
        name = case.get("name")
        if name not in wanted:
            continue
        result = by_name.get(name, {})
        out.append(
            {
                "name": name,
                "input": _case_input(case),
                "expect": case.get("expect") or {"status": "ok"},
                "output": result.get("output"),
                "passed": result.get("pass_rate", 0) >= 1,
                "failures": result.get("failures") or [],
            }
        )
    return out


def request_text(
    spec: FlowSpec, target: Target, original: dict[str, Any], shown: list[dict[str, Any]], n: int
) -> str:
    total_note = "the other cases are held back to score your rewrites"
    lines = [
        f"The flow: {spec.name}." + (f" {spec.description}" if spec.description else ""),
        f"The step: “{target.name}”.",
        "",
        "The current text:",
        "```json",
        json.dumps(original, ensure_ascii=False, indent=2),
        "```",
        "",
    ]
    if shown:
        lines.append(f"Test cases you are shown ({total_note}):")
        for i, case in enumerate(shown, start=1):
            result = "passed" if case["passed"] else "failed: " + "; ".join(case["failures"])
            lines += [
                f"{i}. {case['name']}",
                f"   Input: {_short(case['input'])}",
                f"   Checks: {_short(case['expect'])}",
                f"   The current text gave: {_short(case['output'])}",
                f"   Result: {_short(result, 400)}",
            ]
    else:
        lines.append(f"No test cases are shown to you: {total_note}.")
    lines += ["", f"Write {n} rewrites."]
    return "\n".join(lines)


_JSON_BLOCK = re.compile(r"```(?:json|ya?ml)?\s*\n(.*?)```", re.S)


def read_candidates(
    text: str, original: dict[str, Any], n: int
) -> tuple[list[dict[str, Any]], list[str]]:
    """The rewrites in a reply (each the full set of fields, with a summary), or the problems
    that kept it from being read."""
    found = _JSON_BLOCK.search(text)
    body = found.group(1) if found else text
    if not found and "{" in body and "}" in body:
        body = body[body.index("{") : body.rindex("}") + 1]
    try:
        data = json.loads(body)
    except ValueError:
        try:
            data = yaml.safe_load(body)
        except yaml.YAMLError:
            return [], ["The reply isn't JSON."]
    items = data.get("candidates") if isinstance(data, dict) else data
    if not isinstance(items, list) or not items:
        return [], ['The reply must be {"candidates": [...]} with at least one rewrite.']
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        fields: dict[str, Any] = {}
        for key, value in original.items():
            got = item.get(key, value)
            if key == "examples":
                got = [
                    {"role": e["role"], "content": str(e["content"])}
                    for e in (got if isinstance(got, list) else [])
                    if isinstance(e, dict)
                    and e.get("role") in ("user", "assistant")
                    and isinstance(e.get("content"), (str, int, float))
                ]
            elif not isinstance(got, str):
                got = value
            fields[key] = got
        summary_text = str(item.get("summary") or "A rewrite of the text.").strip()
        out.append({"summary": summary_text[:500], "fields": fields})
    if not out:
        return [], ["The reply has no rewrites in the asked shape."]
    return out[:n], []


# Example rewrites from the stand-in (no model): plain, general improvements.
RULES = (
    "Rules:\n"
    "- Answer only what is asked, using the facts you are given.\n"
    "- Keep to the format asked for.\n"
    "- If something you need is missing, say what is missing instead of guessing."
)
ANSWER_ONLY = "Reply with the answer only: no greeting, no preamble, no notes about yourself."


def _good_answer(case: dict[str, Any]) -> str | None:
    """A good answer to a shown case: its output when it passed, else a value its checks say
    exactly."""
    if case["passed"] and isinstance(case["output"], dict):
        texts = [v for v in case["output"].values() if isinstance(v, str) and v.strip()]
        if len(texts) == 1:
            return texts[0]
    for key, rule in (case["expect"] or {}).items():
        if not str(key).startswith("output."):
            continue
        value = rule.get("equals") if isinstance(rule, dict) else rule
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            return str(value)
    return None


def _example_input(case: dict[str, Any], user: str | None) -> str | None:
    """The message a shown case sends: the step's message filled with its inputs."""
    inputs = case["input"]
    if not isinstance(inputs, dict):
        return None
    messages = inputs.get("messages")
    if isinstance(messages, list) and messages and isinstance(messages[-1], dict):
        return str(messages[-1].get("content") or "") or None
    if user is None:
        texts = [str(v) for v in inputs.values() if isinstance(v, (str, int, float))]
        return texts[0] if len(texts) == 1 else json.dumps(inputs, ensure_ascii=False)
    if any(name not in inputs for name in variables(user)):
        return None
    return re.sub(
        r"\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: str(inputs.get(m.group(1), m.group(0))), user
    )


def canned(
    target: Target, original: dict[str, Any], shown: list[dict[str, Any]], n: int
) -> list[dict[str, Any]]:
    """The stand-in's example rewrites: rules, few-shot examples from the shown cases (never
    held-out ones), and a plain answer format. Each says it is an example."""
    key = "system" if _kind(target) == "instructions" else "instructions"
    base = str(original[key]).rstrip()

    def joined(extra: str) -> str:
        return f"{base}\n\n{extra}" if base else extra

    out = [
        {
            "summary": "Stand-in example: adds clear rules about what to answer, and what to do "
            "when something is missing.",
            "fields": {**original, key: joined(RULES)},
        }
    ]
    pairs = []
    # Failing cases teach the most; then passing ones.
    for case in sorted(shown, key=lambda c: c["passed"]):
        asked = _example_input(case, original.get("user") if key == "system" else None)
        answer = _good_answer(case)
        if asked and answer:
            pairs.append((asked, answer))
        if len(pairs) == 2:
            break
    if pairs:
        if key == "system":
            examples = list(original.get("examples") or [])
            for asked, answer in pairs:
                examples += [
                    {"role": "user", "content": asked},
                    {"role": "assistant", "content": answer},
                ]
            fields = {**original, "examples": examples}
        else:
            shown_pairs = "\n\n".join(f"Request: {a}\nAnswer: {b}" for a, b in pairs)
            fields = {**original, key: joined(f"Examples of good answers:\n\n{shown_pairs}")}
        out.append(
            {
                "summary": f"Stand-in example: adds {len(pairs)} few-shot example(s) made from "
                "the test cases shown to it (their inputs and good answers).",
                "fields": fields,
            }
        )
    out.append(
        {
            "summary": "Stand-in example: asks for the answer only, with no preamble.",
            "fields": {**original, key: joined(ANSWER_ONLY)},
        }
    )
    return out[:n]


@dataclass
class Suggestions:
    candidates: list[dict[str, Any]]
    model: str
    canned: bool
    cost: float | None = 0.0


def suggest(
    spec: FlowSpec,
    target: Target,
    original: dict[str, Any],
    shown: list[dict[str, Any]],
    n: int,
    *,
    model: str | None,
    script: Any = None,
    gateway: Any = None,
) -> Suggestions:
    """Ask a model for ``n`` rewrites (the stand-in's examples when ``model`` is None and no
    ``script`` plays the model, in tests). It runs in a thread: the call blocks."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    from . import environments
    from .runtime.gateway import (
        RunSettings,
        gateway_init_chat_model,
        reset_settings,
        use_settings,
    )

    if model is None and script is None:
        return Suggestions(canned(target, original, shown, n), "stand-in", True)
    kind = _kind(target)
    name = model or "stand-in"
    if gateway is not None and gateway.cache is not None:
        # Asking again should give new rewrites, not the ones a cache kept.
        gateway = dataclasses.replace(gateway, cache=None)
    token = use_settings(RunSettings(stand_in=model is None, script=script, gateway=gateway))
    try:
        # The model asked for, as it is: --model swaps the flow's models, not this one.
        with environments.using(None):
            chat = gateway_init_chat_model(name)
        messages: list[Any] = [
            SystemMessage(SYSTEM.format(n=n, fields=FIELDS_HELP[kind], keys=KEYS[kind])),
            HumanMessage(request_text(spec, target, original, shown, n)),
        ]
        cost: float | None = 0.0
        problems: list[str] = []
        for _ in range(2):
            reply = chat.invoke(messages)
            usage = getattr(reply, "usage_metadata", None) or {}
            if usage and model is not None and cost is not None:
                spent = price(
                    gateway,
                    model,
                    int(usage.get("input_tokens") or 0),
                    int(usage.get("output_tokens") or 0),
                )
                cost = None if spent is None else cost + spent
            text = reply.text if hasattr(reply, "text") else str(reply.content)
            found, problems = read_candidates(text, original, n)
            if found:
                return Suggestions(found, name, False, cost)
            messages += [
                AIMessage(text),
                HumanMessage(
                    f"{' '.join(problems)} Reply with the JSON only, in the shape asked for."
                ),
            ]
        raise OptimiseError(
            f"The suggestions from {name} couldn't be read: {' '.join(problems)} Try again, or "
            "pick another model."
        )
    finally:
        reset_settings(token)


def check_candidate(
    spec: FlowSpec,
    target: Target,
    original: dict[str, Any],
    fields: dict[str, Any],
    resolve: Any = None,
) -> tuple[FlowSpec | None, str | None]:
    """The flow with this rewrite, or why it can't be used."""
    from .compiler.analysis import FlowAnalysis
    from .compiler.validate import validate
    from .spec import SpecError

    if fields == original:
        return None, "it is the same as the current text"
    dropped = sorted(placeholders(original) - placeholders(fields))
    if dropped:
        names = ", ".join("{" + d + "}" for d in dropped)
        return None, f"it leaves out {names}, which the step uses"
    try:
        changed = with_fields(spec, target.step, fields)
    except SpecError as exc:
        return None, f"it isn't valid: {'; '.join(exc.problems)}"

    def errors(flow: FlowSpec) -> set[str]:
        found = validate(flow, FlowAnalysis(flow, resolve=resolve))
        return {i.message for i in found if i.level == "error"}

    new = sorted(errors(changed) - errors(spec))
    if new:
        return None, f"it gives the flow a problem: {new[0]}"
    return changed, None


# ── one optimisation ────────────────────────────────────────────────────────


@dataclass
class Settings:
    """What was asked. ``model`` writes the rewrites (None: the stand-in's examples);
    ``stand_in``: the cases run with the stand-in AI."""

    step: str
    candidates: int = 3
    repeat: int = 1
    hold_out: float = DEFAULT_HOLD_OUT
    model: str | None = None
    stand_in: bool = False
    judge_model: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "candidates": self.candidates,
            "repeat": self.repeat,
            "hold_out": self.hold_out,
            "model": self.model,
            "stand_in": self.stand_in,
            "judge_model": self.judge_model,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Settings:
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


RunCase = Callable[[FlowSpec, dict[str, Any]], Awaitable[Any]]


def named(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The cases, each with its own name (the split and the comparison go by name)."""
    out, seen = [], set()
    for n, case in enumerate(cases, start=1):
        base = str(case.get("name") or f"Case {n}")
        name, k = base, 2
        while name in seen:
            name, k = f"{base} ({k})", k + 1
        seen.add(name)
        out.append(case if name == case.get("name") else {**case, "name": name})
    return out


def _never() -> bool:
    return False


class Optimisation:
    """Runs one optimisation, keeping what it has found in ``state`` (a JSON-able dict). Given
    the state an earlier try kept, it carries on: a finished baseline, the rewrites and the
    rewrites already scored are kept, so a worker that took over doesn't pay for them again."""

    def __init__(
        self,
        spec: FlowSpec,
        cases: list[dict[str, Any]],
        settings: Settings,
        *,
        run_case: RunCase,
        state: dict[str, Any] | None = None,
        save: Callable[[dict[str, Any], str], Awaitable[None]] | None = None,
        progress: Callable[[int], Awaitable[None]] | None = None,
        stopped: Callable[[], bool] = _never,
        check_budget: Callable[[], Awaitable[None]] | None = None,
        keep_baseline: Callable[[list[dict[str, Any]]], Awaitable[str | None]] | None = None,
        gateway: Any = None,
        script: Any = None,
        resolve: Any = None,
    ):
        self.spec = spec
        self.cases = named(cases)
        self.settings = settings
        self.run_case = run_case
        self.state: dict[str, Any] = dict(state or {})
        self._save = save
        self._progress = progress
        self.stopped = stopped
        self.check_budget = check_budget
        self.keep_baseline = keep_baseline
        self.gateway = gateway
        self.script = script
        self.resolve = resolve
        self.per_set = len(cases) * max(1, settings.repeat)
        self.done = 0

    @property
    def total(self) -> int:
        """Case runs in all (fewer once a rewrite is left out)."""
        planned = case_runs(len(self.cases), self.settings.candidates, max(1, self.settings.repeat))
        return int(self.state.get("total") or planned)

    async def save(self, phase: str) -> None:
        self.state["phase"] = phase
        if self._save is not None:
            await self._save(self.state, phase)

    async def _budget(self) -> None:
        """Stop with a plain message when a model gateway budget is used up."""
        if self.check_budget is None:
            return
        try:
            await self.check_budget()
        except BudgetReached as exc:
            raise OptimiseError(
                f"{exc} The results so far are kept. An Owner can raise the budget in Settings → "
                "Model gateway."
            ) from None

    async def _tick(self) -> None:
        self.done += 1
        if self._progress is not None:
            await self._progress(self.done)

    async def _score(self, flow: FlowSpec) -> list[dict[str, Any]] | None:
        """Every case, ``repeat`` times, on ``flow``; None when stopped part way."""
        out = []
        spent = self.state.setdefault("spent", {"cost": 0.0, "case_runs": 0})
        for case in self.cases:
            runs = []
            for _ in range(max(1, self.settings.repeat)):
                if self.stopped():
                    return None
                await self._budget()
                result = await self.run_case(flow, case)
                runs.append(result.to_dict())
                cost = result.metrics.get("cost")
                spent["case_runs"] += 1
                if spent["cost"] is not None:
                    # A run whose price isn't known makes the whole cost unknown.
                    spent["cost"] = None if cost is None else round(spent["cost"] + cost, 6)
                await self._tick()
            out.append(case_summary(case["name"], runs))
        return out

    async def run(self) -> str:
        """``done``, or ``stopped`` (``stopped()`` said so). Raises OptimiseError."""
        settings, state = self.settings, self.state
        target = find_target(self.spec, settings.step)
        original = text_fields(self.spec, target.step)
        state.setdefault("target", target.to_dict())
        state.setdefault("original", {"fields": original, "text": render(original)})
        state.setdefault("notes", [])
        # 1. The current text.
        if not (state.get("baseline") or {}).get("cases"):
            await self.save("baseline")
            cases = await self._score(self.spec)
            if cases is None:
                return "stopped"
            state["baseline"] = {"cases": cases, "totals": summary(cases)}
            if self.keep_baseline is not None:
                state["baseline"]["test_run_id"] = await self.keep_baseline(cases)
        else:
            self.done = self.per_set
        baseline = state["baseline"]
        # 2. Which cases the model sees.
        if "split" not in state:
            shown_names, held = split_cases(baseline["cases"], settings.hold_out)
            state["split"] = {"shown": shown_names, "held_out": held}
            if not held:
                state["notes"].append(NO_HOLD_OUT_NOTE)
        split = state["split"]
        baseline["score"] = score(baseline["cases"], split["held_out"])
        # 3. The rewrites.
        if "candidates" not in state:
            await self.save("suggesting")
            if self.stopped():
                return "stopped"
            if settings.model is not None:
                await self._budget()
            shown = shown_cases(self.cases, baseline["cases"], split["shown"])
            found = await asyncio.to_thread(
                suggest,
                self.spec,
                target,
                original,
                shown,
                settings.candidates,
                model=settings.model,
                script=self.script,
                gateway=self.gateway,
            )
            state["model"], state["canned"] = found.model, found.canned
            state["suggestion_cost"] = found.cost
            spent = state.setdefault("spent", {"cost": 0.0, "case_runs": 0})
            if spent["cost"] is not None:
                spent["cost"] = None if found.cost is None else round(spent["cost"] + found.cost, 6)
            if found.canned:
                state["notes"].append(STAND_IN_NOTE)
            candidates, left_out = [], []
            for n, item in enumerate(found.candidates, start=1):
                _flow, problem = check_candidate(
                    self.spec, target, original, item["fields"], self.resolve
                )
                if problem:
                    left_out.append(f"Suggestion {n} was left out: {problem}.")
                    continue
                text = render(item["fields"])
                candidates.append(
                    {
                        "number": n,
                        "summary": item["summary"],
                        "fields": item["fields"],
                        "text": text,
                        "diff": diff_rows(state["original"]["text"], text),
                        "status": "waiting",
                    }
                )
            state["candidates"], state["left_out"] = candidates, left_out
            # The rewrites left out aren't run.
            state["total"] = self.per_set * (1 + len(candidates))
            if not candidates:
                await self.save("suggesting")
                raise OptimiseError("None of the suggestions could be used. " + " ".join(left_out))
        # 4. Score each rewrite.
        for candidate in state["candidates"]:
            if candidate["status"] == "done":
                self.done += self.per_set
                continue
            candidate["status"] = "running"
            await self.save("scoring")
            flow, problem = check_candidate(
                self.spec, target, original, candidate["fields"], self.resolve
            )
            if flow is None:  # pragma: no cover - checked when the rewrites came in
                raise OptimiseError(f"Suggestion {candidate['number']}: {problem}.")
            cases = await self._score(flow)
            if cases is None:
                candidate["status"] = "waiting"
                self._rank()
                await self.save("stopped")
                return "stopped"
            mark = set(split["held_out"])
            comparison = compare(cases, baseline["cases"])
            for row in comparison["cases"]:
                row["held_out"] = row["name"] in mark
            candidate.update(
                cases=cases,
                totals=summary(cases),
                score=score(cases, split["held_out"]),
                comparison=comparison,
                status="done",
            )
            candidate["verdict"] = verdict(candidate["score"], baseline["score"])
            self._rank()
            await self.save("scoring")
        self._rank()
        await self.save("done")
        return "done"

    def _rank(self) -> None:
        """Scored rewrites first, best first; then the others in the order they came."""
        candidates = self.state.get("candidates") or []
        scored = sorted(
            (c for c in candidates if c["status"] == "done"), key=lambda c: rank_key(c["score"])
        )
        rest = [c for c in candidates if c["status"] != "done"]
        for i, c in enumerate(scored, start=1):
            c["rank"] = i
        for c in rest:
            c["rank"] = None
        self.state["candidates"] = scored + rest
        best = scored[0] if scored and scored[0].get("verdict") == "better" else None
        self.state["best"] = best["number"] if best else None


async def optimise(
    spec: FlowSpec, cases: list[dict[str, Any]], settings: Settings, **kwargs: Any
) -> tuple[dict[str, Any], str]:
    """Run an optimisation; returns its state and ``done`` or ``stopped``."""
    job = Optimisation(spec, cases, settings, **kwargs)
    outcome = await job.run()
    return job.state, outcome


# ── for people ──────────────────────────────────────────────────────────────


def _percent(rate: float | None) -> str:
    return "–" if rate is None else f"{round(rate * 100)}%"


def describe_score(s: dict[str, Any], held: bool) -> str:
    parts = []
    if held:
        parts.append(f"held out {s['held_out_passed']}/{s['held_out_total']}")
    parts.append(f"all {s['passed']}/{s['total']}")
    if s["cost"] is not None:
        parts.append(f"${s['cost']:.4f}")
    parts.append(f"{s['seconds']:.1f} s")
    return " · ".join(parts)


def format_results(state: dict[str, Any]) -> str:
    """The ranked rewrites with their diffs, for the command line."""
    lines: list[str] = []
    split = state.get("split") or {"shown": [], "held_out": []}
    held = bool(split["held_out"])
    baseline = state.get("baseline") or {}
    if baseline.get("score"):
        lines.append(f"Now: {describe_score(baseline['score'], held)}")
    lines.append(
        f"{len(split['shown'])} case(s) shown to the model, {len(split['held_out'])} held out "
        "to score the suggestions."
    )
    if state.get("model"):
        who = "the stand-in (examples)" if state.get("canned") else state["model"]
        lines.append(f"Suggestions by {who}.")
    lines += [f"Note: {n}" for n in state.get("notes") or []]
    lines += state.get("left_out") or []
    for c in state.get("candidates") or []:
        lines.append("")
        if c["status"] != "done":
            lines.append(f"Suggestion {c['number']}: not scored. {c['summary']}")
            continue
        mark = " (best)" if state.get("best") == c["number"] else ""
        lines.append(
            f"{c['rank']}. Suggestion {c['number']}{mark}: {c['verdict']} · "
            f"{describe_score(c['score'], held)}"
        )
        lines.append(f"   {c['summary']}")
        changes = [r for r in c["comparison"]["cases"] if r["change"] != "same"]
        for row in changes:
            tag = " (held out)" if row.get("held_out") else ""
            before = _percent(row.get("before"))
            lines.append(
                f"   {row['name']}{tag}: {row['change']} ({before} → {_percent(row.get('after'))})"
            )
        diff = unified(state["original"]["text"], c["text"], f"suggestion {c['number']}")
        lines += ["   " + line for line in diff.splitlines()]
    if state.get("candidates") and state.get("best") is None:
        lines += [
            "",
            "None of the suggestions did better than the current text on the held-out cases."
            if held
            else "None of the suggestions did better than the current text.",
        ]
    return "\n".join(lines)
