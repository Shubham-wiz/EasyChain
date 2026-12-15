"""Custom steps (Phase 6.2, docs/custom-steps.md): a step from the custom step registry.

A flow names the package and its exact version (``type: custom``); the package comes from the
workspace's installed custom steps (``custom_steps.library()``). It compiles like a Code step
whose code is the package's: the package's ``run(data, settings)`` goes into the module once
(renamed ``run_<package>``), and each step's function calls it with the step's settings. So it
runs in the Code step sandbox with the same egress rules, and exported code stays plain
LangGraph, with nothing from Easy Chain.
"""

from __future__ import annotations

import re
from typing import Any

from ..compiler.issues import Fix, Issue, error, warning
from ..compiler.pycode import RawCode, docstring, py_literal, py_str
from ..compiler.templates import secrets, variables
from ..custom_steps.library import library
from ..custom_steps.package import (
    FIELD_KINDS,
    IDENT_RE,
    REF_RE,
    StepPackage,
    ident_of,
    version_key,
)
from ..spec.models import SPEC_VERSION
from .actions import analyse_code
from .ai import missing_field_issue
from .base import FormField, StepCode, StepHandler

FIX_OPEN = "open_custom_steps"


class CustomStepHandler(StepHandler):
    type = "custom"
    label = "Custom step"
    technical = "Action · a packaged Python function"
    category = "actions"
    icon = "puzzle"
    summary = "A step from the custom step registry: packaged code with its own form."
    beginner = True
    form = [
        FormField(
            key="package",
            label="Package",
            kind="text",
            help="The custom step's package id. Install packages in Custom steps.",
        ),
        FormField(
            key="version",
            label="Version",
            kind="text",
            help="The exact version this step uses.",
        ),
    ]

    # ── the package ──────────────────────────────────────────────────────────

    def package(self, step: Any) -> StepPackage | None:
        return library().get(step.settings.package, step.settings.version)

    def values(self, step: Any, package: StepPackage) -> dict[str, Any]:
        out = package.defaults()
        out.update({k: v for k, v in step.settings.values.items() if package.field(k)})
        return out

    def _names(self, package: StepPackage, entries: list[str], values: dict[str, Any]) -> list[str]:
        names: list[str] = []
        for entry in entries:
            ref = REF_RE.match(entry)
            name = values.get(ref.group(1)) if ref else entry
            if isinstance(name, str) and IDENT_RE.match(name) and name not in names:
                names.append(name)
        return names

    def _templates(self, package: StepPackage, values: dict[str, Any]) -> list[tuple[str, str]]:
        return [
            (f.key, values[f.key])
            for f in package.manifest.form
            if f.kind == "template" and isinstance(values.get(f.key), str)
        ]

    # ── catalog ──────────────────────────────────────────────────────────────

    def catalog(self) -> dict[str, Any]:
        """The step type itself, for a step whose package isn't installed here: not in the
        Step library (each installed package is, with its own form)."""
        return {
            "type": self.type,
            "label": self.label,
            "technical": self.technical,
            "category": self.category,
            "icon": self.icon,
            "summary": self.summary,
            "beginner": self.beginner,
            "default_name": self.label,
            "defaults": {"package": "", "version": "", "values": {}},
            "form": [f.to_dict() for f in self.form],
            "docs": "docs/custom-steps.md",
            "in_palette": False,
        }

    def package_catalog(self, package: StepPackage, newest: bool) -> dict[str, Any]:
        """An installed package version as a step in the catalog (newest versions are in the
        Step library; older ones are for steps pinned to them)."""
        m = package.manifest
        return {
            "type": self.type,
            "key": f"custom:{m.id}@{m.version}",
            "package": m.id,
            "version": m.version,
            "label": m.name,
            "technical": f"Custom step · {m.id} {m.version}",
            "category": m.category,
            "icon": m.icon,
            "summary": m.description or f"The custom step {m.name}.",
            "beginner": True,
            "default_name": m.name,
            "defaults": {"package": m.id, "version": m.version, "values": package.defaults()},
            "form": [f.to_form() for f in m.form],
            "docs": "docs/custom-steps.md",
            "in_palette": newest,
            "reads": m.reads,
            "writes": m.writes,
            "network": m.network,
            "has_js": bool(package.code_js.strip()),
            "checksum": package.checksum(),
        }

    # ── data flow ────────────────────────────────────────────────────────────

    def title(self, step: Any) -> str:
        package = self.package(step)
        label = package.manifest.name if package else self.label
        return " ".join(f"{label} · {step.name or step.id}".split())

    def primary_output(self, step: Any) -> str | None:
        writes = list(self.writes(step, None))
        return writes[0] if writes else None

    def writes(self, step: Any, an: Any) -> dict[str, str]:
        package = self.package(step)
        if package is None:
            return {}
        values = self.values(step, package)
        return {name: "any" for name in self._names(package, package.manifest.writes, values)}

    def reads(self, step: Any, an: Any) -> set[str]:
        package = self.package(step)
        if package is None:
            return set()
        values = self.values(step, package)
        found = set(self._names(package, package.manifest.reads, values))
        for _, text in self._templates(package, values):
            found |= set(variables(text))
        return found

    # ── checks ───────────────────────────────────────────────────────────────

    def check(self, step: Any, an: Any) -> list[Issue]:
        s = step.settings
        lib = library()
        package = self.package(step)
        if package is None:
            return [self._missing(step, lib)]
        issues: list[Issue] = []
        problems = package.problems()
        if problems:
            issues.append(
                error(
                    "custom_package_invalid",
                    f"The custom step package {package.label} can't be used: {problems[0]}",
                    step=step.id,
                    setting="version",
                    hint="Install a version that works, or ask its author to fix it."
                    if len(problems) == 1
                    else f"And {len(problems) - 1} more problem(s) in the package.",
                )
            )
            return issues
        values = self.values(step, package)
        for key in sorted(set(s.values) - {f.key for f in package.manifest.form}):
            issues.append(
                warning(
                    "custom_unknown_setting",
                    f"“{key}” isn't a setting of {package.manifest.name} {package.version}; it "
                    "is left out.",
                    step=step.id,
                    setting=f"values.{key}",
                    hint="It may be from another version of the package.",
                )
            )
        available = an.available_fields(step.id)
        for f in package.manifest.form:
            value = values.get(f.key)
            setting = f"values.{f.key}"
            empty = value is None or value == "" or value == [] or value == {}
            if f.required and empty:
                issues.append(
                    error(
                        "custom_setting_missing",
                        f"Fill in “{f.label}”.",
                        step=step.id,
                        setting=setting,
                    )
                )
                continue
            if empty:
                continue
            if f.kind in FIELD_KINDS and not (isinstance(value, str) and IDENT_RE.match(value)):
                issues.append(
                    error(
                        "custom_bad_field",
                        f"“{f.label}” should be a Flow Data field name like page_text.",
                        step=step.id,
                        setting=setting,
                    )
                )
            elif f.kind == "field" and value not in available:
                issues.append(missing_field_issue(step, value, an, setting, f"“{f.label}” is"))
            elif f.kind == "select" and value not in [o.value for o in f.options]:
                choices = ", ".join(o.value for o in f.options)
                issues.append(
                    error(
                        "custom_bad_choice",
                        f"“{value}” isn't one of the choices for “{f.label}” ({choices}).",
                        step=step.id,
                        setting=setting,
                    )
                )
            elif f.kind == "number":
                if isinstance(value, bool) or not isinstance(value, int | float):
                    issues.append(
                        error(
                            "custom_not_a_number",
                            f"“{f.label}” should be a number.",
                            step=step.id,
                            setting=setting,
                        )
                    )
                elif (f.min is not None and value < f.min) or (f.max is not None and value > f.max):
                    issues.append(
                        error(
                            "custom_out_of_range",
                            f"“{f.label}” should be between {_num(f.min)} and {_num(f.max)}.",
                            step=step.id,
                            setting=setting,
                        )
                    )
            elif f.kind == "template":
                for name in variables(str(value)):
                    if name not in available:
                        issues.append(
                            missing_field_issue(step, name, an, setting, f"“{f.label}” uses")
                        )
        for name in self._names(package, package.manifest.reads, values):
            if name not in available and not any(
                f.kind == "field" and values.get(f.key) == name for f in package.manifest.form
            ):
                # A field the package always reads: nothing on the step to change.
                issue = missing_field_issue(
                    step, name, an, "package", f"{package.manifest.name} reads"
                )
                issue.setting, issue.fix = None, None
                issues.append(issue)
        issues += self._name_clashes(step, package, an)
        return issues

    def _missing(self, step: Any, lib: Any) -> Issue:
        s = step.settings
        problem = lib.problem(s.package, s.version)
        if problem:
            return error(
                "custom_package_broken",
                f"The installed copy of {s.package} {s.version} can't be read: {problem}",
                step=step.id,
                setting="version",
                hint="Install it again from Custom steps.",
                fix=Fix(FIX_OPEN, "Open Custom steps", {"package": s.package}),
            )
        installed = lib.versions(s.package)
        if not installed:
            return error(
                "custom_package_missing",
                f"The custom step “{s.package}” isn't installed in this workspace.",
                step=step.id,
                setting="package",
                hint=f"Install {s.package} {s.version} from the registry in Custom steps, or "
                "import its .easystep file.",
                fix=Fix(FIX_OPEN, "Open Custom steps", {"package": s.package}),
            )
        newest = installed[-1]
        return error(
            "custom_version_missing",
            f"Version {s.version} of “{s.package}” isn't installed here (installed: "
            f"{', '.join(installed)}).",
            step=step.id,
            setting="version",
            hint=f"Install {s.version} in Custom steps, or switch this step to {newest} "
            "(its settings may differ).",
            fix=Fix("set_setting", f"Use version {newest}", {"key": "version", "value": newest}),
        )

    def _name_clashes(self, step: Any, package: StepPackage, an: Any) -> list[Issue]:
        """The package's top-level names land in the flow's module: they mustn't collide with
        another package's, a Code step's, or a step's function."""
        mine = analyse_code(package.code, 2).top_level_names - {"run"}
        if not mine:
            return []
        clash: set[str] = mine & set(an.steps)
        others: list[str] = []
        for other in an.spec.steps:
            if other.id == step.id:
                continue
            if other.type == "code":
                theirs = analyse_code(other.settings.code).top_level_names
            elif other.type == "custom":
                pkg = self.package(other)
                if pkg is None or (pkg.id, pkg.version) == (package.id, package.version):
                    continue
                theirs = analyse_code(pkg.code, 2).top_level_names - {"run"}
            else:
                continue
            shared = {n for n in theirs & mine if n not in _SHARED_OK}
            if shared:
                clash |= shared
                others.append(other.name or other.id)
        if not clash:
            return []
        where = f" and “{others[0]}”" if others else ""
        return [
            error(
                "custom_name_clash",
                f"{package.manifest.name}{where} both define {', '.join(sorted(clash))}, and a "
                "flow's code is one Python file.",
                step=step.id,
                setting="package",
                hint="Rename the step, or ask the package's author to keep helpers inside "
                "run() or give them a name of their own.",
            )
        ]

    # ── code ─────────────────────────────────────────────────────────────────

    def _function(
        self, package: StepPackage, ctx: Any, timeout: float | None
    ) -> tuple[str, str | None]:
        """The package's run(), once per module: renamed run_<package>, imports hoisted.
        Returns its name, and its code the first time (it goes before the first step using it)."""
        key = (package.id, package.version)
        found = ctx.module.custom_functions.get(key)
        if found is not None:
            info = ctx.module.code_functions[found]
            if info["timeout"] is not None:
                info["timeout"] = None if timeout is None else max(info["timeout"], timeout)
            return found, None
        name = ctx.module.names.claim(f"run_{ident_of(package.id)}")
        ctx.module.custom_functions[key] = name
        info = analyse_code(package.code, 2)
        lines: list[str | None] = list(package.code.split("\n"))
        if info.func is not None:
            idx = info.func.lineno - 1
            lines[idx] = re.sub(r"\bdef\s+run\s*\(", f"def {name}(", lines[idx] or "", count=1)
            for start, end, specs in info.imports:
                for module, imported, alias in specs:
                    if imported is None:
                        ctx.imports.add(module, alias)
                    else:
                        ctx.imports.add_from(
                            module, f"{imported} as {alias}" if alias else imported
                        )
                for i in range(start - 1, end):
                    lines[i] = None
        code = "\n".join(line for line in lines if line is not None).strip("\n")
        m = package.manifest
        header = f"# Custom step package {m.id} {m.version}: {' '.join(m.name.split())}"
        for req in m.requirements:
            if req not in ctx.extra_requirements:
                ctx.extra_requirements.append(req)
        # Easy Chain runs this function's code in the sandbox; exported code runs it here.
        ctx.module.code_functions[name] = {
            "step": f"custom:{m.id}@{m.version}",
            "code": package.code,
            "requirements": list(m.requirements),
            "network": m.network,
            "timeout": timeout,
            "side_effect": m.side_effect,
            "settings": True,
        }
        return name, header + "\n" + code

    def settings_code(self, package: StepPackage, values: dict[str, Any], ctx: Any) -> str:
        """The step's settings as a dict literal; template settings are filled with Flow Data
        (and {secret:NAME}) when the step runs."""
        shown: dict[str, Any] = {}
        for f in package.manifest.form:
            value = values.get(f.key)
            if (
                f.kind == "template"
                and isinstance(value, str)
                and (variables(value) or secrets(value))
            ):
                value = RawCode(f"{ctx.helper('fill')}({py_str(value)}, data)")
            shown[f.key] = value
        return py_literal(shown, 4)

    def emit(self, step: Any, ctx: Any) -> StepCode:
        fn = ctx.fn(step.id)
        package = self.package(step)
        if package is None:
            # Only with allow_errors (the code view): the checks stop a real compile first.
            message = (
                f"The custom step {step.settings.package} {step.settings.version} isn't installed."
            )
            code = (
                f"def {fn}(data: {ctx.data_class}) -> dict[str, Any]:\n"
                + docstring(self.title(step))
                + f"\n    raise RuntimeError({py_str(message)})"
            )
            return StepCode([code], node=fn)
        run_fn, definition = self._function(package, ctx, step.run.timeout)
        m = package.manifest
        values = self.values(step, package)
        sets = ", ".join(self.writes(step, ctx.an)) or "no fields"
        detail = f"Runs the custom step {m.name} ({m.id} {m.version}) with this step's settings; it sets {sets}."
        if m.side_effect:
            detail += (
                " It changes something elsewhere, so it runs at most once: a retry or a resume "
                "after a crash reuses its first result."
            )
        body = f"    settings = {self.settings_code(package, values, ctx)}\n"
        if m.side_effect:
            once = ctx.helper("run_once")
            key = ctx.helper("idempotency_key")
            body += f"    return {once}({key}(), lambda: {run_fn}(data, settings))"
        else:
            body += f"    return {run_fn}(data, settings)"
        code = (
            f"def {fn}(data: {ctx.data_class}) -> dict[str, Any]:\n"
            + docstring(f"{self.title(step)}\n\n{detail}")
            + "\n"
            + body
        )
        return StepCode([definition, code] if definition else [code], node=fn)


# Names two pieces of code may both bind: the same module or object.
_SHARED_OK = {"json", "re", "math", "datetime", "os", "sys", "Any", "httpx", "operator"}


def _num(value: float | None) -> str:
    if value is None:
        return "any"
    return str(int(value)) if float(value).is_integer() else str(value)


def custom_catalog() -> list[dict[str, Any]]:
    """Every custom step installed in the workspace of the work in hand, for the catalog."""
    handler = CustomStepHandler()
    lib = library()
    entries = []
    newest: dict[str, str] = {}
    for package_id, version in lib.installed():
        if version_key(version) >= version_key(newest.get(package_id, "")):
            newest[package_id] = version
    for package_id, version in lib.installed():
        package = lib.get(package_id, version)
        if package is None or package.manifest.spec_version > SPEC_VERSION:
            continue
        entries.append(handler.package_catalog(package, newest.get(package_id) == version))
    return entries
