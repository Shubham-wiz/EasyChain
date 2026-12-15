"""A custom step package's Test Set: each case runs the step in a small flow of its own.

A case gives the step's settings (over the form's defaults), the Flow Data it starts with, and
what to expect, with the same checks as a flow's Test Set (checks.py)::

    cases:
      - name: Counts the words
        settings: {source: answer}
        inputs: {answer: "one two three"}
        expect:
          output.word_count: 3
      - name: A missing field is an error
        settings: {source: nothing}
        expect: {status: error}

The flow is Input → the step → Output, compiled and run exactly as any flow that uses the
package: the code runs in the sandbox when it is on, with the egress policy. A package that isn't
installed yet (a draft) is tested by adding it to the library for the length of the test.
"""

from __future__ import annotations

import uuid
from typing import Any

from ..compiler.templates import variables
from ..spec import FlowSpec, parse_spec
from .library import library, reset_library_here, use_library_here
from .package import REF_RE, StepPackage

STEP_ID = "package_step"


def step_values(package: StepPackage, values: dict[str, Any] | None) -> dict[str, Any]:
    """The step's settings: the form's defaults, under what the step (or a case) sets."""
    out = package.defaults()
    out.update({k: v for k, v in (values or {}).items() if package.field(k) is not None})
    return out


def resolve_names(package: StepPackage, entries: list[str], values: dict[str, Any]) -> list[str]:
    """Reads or writes as field names: {key} becomes that form field's value."""
    names: list[str] = []
    for entry in entries:
        ref = REF_RE.match(entry)
        name = values.get(ref.group(1)) if ref else entry
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return names


def template_reads(package: StepPackage, values: dict[str, Any]) -> list[str]:
    """Fields put into the step's template settings with {field}."""
    found: list[str] = []
    for f in package.manifest.form:
        if f.kind == "template" and isinstance(values.get(f.key), str):
            found += [v for v in variables(values[f.key]) if v not in found]
    return found


def _input_type(value: Any) -> str:
    if isinstance(value, bool):
        return "yes_no"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "object"
    return "text"


def case_flow(package: StepPackage, case: dict[str, Any]) -> FlowSpec:
    """The flow a case runs: Input (the case's inputs and what the step reads) → the step →
    Output (what it writes)."""
    values = step_values(package, case.get("settings"))
    inputs = case.get("inputs") or {}
    reads = resolve_names(package, package.manifest.reads, values)
    reads += [name for name in template_reads(package, values) if name not in reads]
    fields = [
        {"name": name, "type": _input_type(inputs.get(name)), "required": False}
        for name in [*inputs, *(r for r in reads if r not in inputs)]
    ]
    writes = resolve_names(package, package.manifest.writes, values)
    return parse_spec(
        {
            "name": f"Test of {package.manifest.name}",
            "steps": [
                {"id": "input", "type": "input", "settings": {"fields": fields}},
                {
                    "id": STEP_ID,
                    "type": "custom",
                    "name": package.manifest.name,
                    "settings": {
                        "package": package.id,
                        "version": package.version,
                        "values": values,
                    },
                },
                {"id": "output", "type": "output", "settings": {"fields": writes}},
            ],
            "connections": [
                {"from": "input", "to": STEP_ID},
                {"from": STEP_ID, "to": "output"},
            ],
        }
    )


async def run_package_tests(
    package: StepPackage,
    *,
    cases: list[str] | None = None,
    sandbox: Any = None,
    options: dict[str, Any] | None = None,
    target: str = "python",
) -> list[Any]:
    """Run the package's cases (only those named in ``cases``, when given) and apply their
    checks. ``target`` "js" runs each case's flow as a LangGraph.js export in Node.js."""
    from ..testsets import run_case

    chosen = [
        c
        for c in package.tests
        if isinstance(c, dict) and (cases is None or c.get("name") in cases)
    ]
    token = use_library_here(library().with_package(package))
    try:
        results = []
        for case in chosen:
            spec = case_flow(package, case)
            flow_case = {
                "name": case.get("name") or "case",
                "inputs": case.get("inputs") or {},
                "expect": case.get("expect") or {},
                "thread": uuid.uuid4().hex,
            }
            if target == "js":
                from ..js import JsTarget

                async with JsTarget(spec, stand_in=True) as js:
                    results.append(await run_case(spec, flow_case, True, runner=js.run))
            elif target == "python":
                results.append(await run_case(spec, flow_case, True, sandbox, options=options))
            else:
                raise ValueError(f"Unknown target “{target}”: use python or js.")
        return results
    finally:
        reset_library_here(token)


def summary(results: list[Any]) -> dict[str, Any]:
    """What publishing keeps of a test run."""
    return {
        "passed": sum(r.passed for r in results),
        "total": len(results),
        "cases": [{"name": r.name, "passed": r.passed, "failures": r.failures} for r in results],
    }
