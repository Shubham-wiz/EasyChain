"""Custom steps in TypeScript: the package's JavaScript in its own file, called with the step's
settings."""

from __future__ import annotations

from typing import Any

from ....custom_steps.package import StepPackage, ident_of
from ...templates import secrets, variables
from ..codegen import TsContext, TsStepCode
from ..tscode import RawTs, doc_comment, line_comment, ts_literal, ts_str
from .actions import EXPORTED_RUN
from .ai import function, step_doc


def package_file(package: StepPackage) -> str:
    """Where a package's JavaScript goes: src/code/custom-<id>-<version>.js."""
    return f"src/code/custom-{package.id}-{package.version.replace('.', '-')}.js"


def _function(package: StepPackage, ctx: TsContext) -> str:
    """The package's run(), imported once per module (its own file, plain JavaScript)."""
    key = (package.id, package.version)
    found = ctx.module.custom_functions.get(key)
    if found is not None:
        return found
    name = ctx.names.claim(f"run{ident_of(package.id).title().replace('_', '')}")
    ctx.module.custom_functions[key] = name
    m = package.manifest
    path = package_file(package)
    source = package.code_js.strip("\n")
    if not EXPORTED_RUN.search(source):
        source += "\n\nexport { run };"
    header = line_comment(
        f"Custom step package {m.id} {m.version}: {m.name}, for the LangGraph.js export."
    )
    ctx.module.code_files[path] = f"{header}\n{source}\n"
    ctx.module.code_files[path[:-3] + ".d.ts"] = (
        doc_comment(
            f"{m.name} ({m.id} {m.version}): run(data, settings) returns the Flow Data "
            "fields to set."
        )
        + "\nexport function run(data: Record<string, any>, settings: Record<string, any>): any;\n"
    )
    ctx.imports.add("./" + path.removeprefix("src/"), f"run as {name}")
    return name


def emit_custom(step: Any, ctx: TsContext) -> TsStepCode:
    fn = ctx.fn(step.id)
    handler = ctx.an.handlers[step.id]
    package = handler.package(step)
    if package is None or not package.code_js.strip():
        # The checks stop an export first; the step says why if it runs anyway.
        what = (
            f"The custom step {step.settings.package} {step.settings.version} isn't installed."
            if package is None
            else f"The custom step {package.manifest.name} has no JavaScript version."
        )
        code = (
            step_doc(step, ctx, "Can't run in the LangGraph.js export.")
            + f"\nexport async function {fn}(_data: FlowState): Promise<FlowUpdate> {{\n"
            + f"  throw new Error({ts_str(what)});\n}}"
        )
        return TsStepCode([code], node=fn)
    run = _function(package, ctx)
    m = package.manifest
    values = handler.values(step, package)
    shown: dict[str, Any] = {}
    for f in m.form:
        value = values.get(f.key)
        if f.kind == "template" and isinstance(value, str) and (variables(value) or secrets(value)):
            value = RawTs(f"{ctx.helper('fill')}({ts_str(value)}, data)")
        shown[f.key] = value
    sets = ", ".join(handler.writes(step, ctx.an)) or "no fields"
    detail = (
        f"Runs the custom step {m.name} ({m.id} {m.version}, in "
        f"{package_file(package).removeprefix('src/')}) with this step's settings; it sets {sets}."
    )
    body = [f"const settings = {ts_literal(shown)};"]
    if m.side_effect:
        detail += (
            " It changes something elsewhere, so it runs at most once: a retry or a resume after "
            "a crash reuses its first result."
        )
        key = ctx.helper("idempotencyKey")
        run_once = ctx.helper("runOnce")
        body.append(f"return await {run_once}({key}(), () => {run}(data, settings));")
    else:
        body.append(f"return await {run}(data, settings);")
    return TsStepCode([function(fn, step_doc(step, ctx, detail), body)], node=fn)


__all__ = ["emit_custom", "package_file"]
