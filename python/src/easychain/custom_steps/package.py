"""A custom step package (Phase 6.2, docs/custom-steps.md): a step's form, its code and its tests.

A package is a folder (or the same files zipped as a ``.easystep`` file)::

    word-count/
        step.yaml       the manifest: id, name, version, icon, category, the form, what it reads
                        and writes in Flow Data, packages, network
        step.py         the Python: def run(data, settings) -> dict of the fields to set
        step.js         the JavaScript (optional): the same function, for the LangGraph.js export
        tests.yaml      the Test Set: cases of settings, inputs and what to expect

A flow uses a package by id and exact version (``type: custom``). It compiles like a Code step
whose code is the package's, called with the step's settings, so it runs in the same sandbox with
the same egress rules, and exported code stays plain LangGraph.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ..spec.models import (
    IDENT_PATTERN,
    PACKAGE_ID_PATTERN,
    PACKAGE_VERSION_PATTERN,
    SPEC_VERSION,
)

ID_RE = re.compile(PACKAGE_ID_PATTERN)
VERSION_RE = re.compile(PACKAGE_VERSION_PATTERN)
IDENT_RE = re.compile(IDENT_PATTERN)
REF_RE = re.compile(r"^\{([a-z][a-z0-9_]{0,62})\}$")

# The form field kinds a package may use: the inspector's own controls, for plain values.
FORM_KINDS = (
    "text",
    "textarea",
    "template",
    "number",
    "select",
    "switch",
    "field",
    "field_name",
    "string_list",
    "key_value",
)
# Kinds whose value names a Flow Data field (so reads and writes can refer to them).
FIELD_KINDS = ("field", "field_name")
CATEGORY_IDS = ("ai", "knowledge", "actions", "logic", "people")
FILES = ("step.yaml", "step.py", "step.js", "tests.yaml")
CASE_KEYS = ("name", "settings", "inputs", "expect", "notes")
MAX_FILE_CHARS = 200_000
MAX_ZIP_BYTES = 2_000_000

PYTHON_TEMPLATE = '''def run(data, settings):
    """Count the words in a field."""
    text = str(data.get(settings["source"]) or "")
    return {settings["save_as"]: len(text.split())}
'''

JS_TEMPLATE = """function run(data, settings) {
  // Count the words in a field.
  const text = String(data[settings.source] ?? "");
  return { [settings.save_as]: text.split(/\\s+/).filter(Boolean).length };
}
"""


class PackageError(ValueError):
    """A package that can't be read, saved or installed; ``problems`` says what to change."""

    def __init__(self, message: str, problems: list[str] | None = None):
        super().__init__(message)
        self.problems = problems or []


def version_key(version: str) -> tuple[int, int, int]:
    """For sorting versions: 1.10.0 comes after 1.9.0."""
    match = VERSION_RE.match(version or "")
    if not match:
        return (-1, -1, -1)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def ident_of(package_id: str) -> str:
    """The package id as part of a Python or JavaScript name: word-count -> word_count."""
    return package_id.replace("-", "_")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Option(_Model):
    value: str
    label: str = ""


class PackageField(_Model):
    """One control on the step's form. Its value reaches the code as ``settings[key]``."""

    key: Annotated[str, Field(pattern=IDENT_PATTERN)]
    label: Annotated[str, Field(min_length=1, max_length=80)]
    kind: Literal[
        "text",
        "textarea",
        "template",
        "number",
        "select",
        "switch",
        "field",
        "field_name",
        "string_list",
        "key_value",
    ] = "text"
    help: str = ""
    example: str | None = None
    placeholder: str | None = None
    options: list[Option] = Field(default_factory=list)
    default: Any = None
    required: bool = False
    advanced: bool = False
    show_if: dict[str, Any] | None = None
    min: float | None = None
    max: float | None = None
    step: float | None = None

    @model_validator(mode="after")
    def _check(self) -> PackageField:
        if self.kind == "select":
            if not self.options:
                raise ValueError(f"the choice “{self.key}” needs options to pick from")
            values = [o.value for o in self.options]
            if self.default is not None and self.default not in values:
                raise ValueError(
                    f"the default of “{self.key}” ({self.default}) isn't one of its options"
                )
        if (
            self.kind in FIELD_KINDS
            and self.default not in (None, "")
            and (not isinstance(self.default, str) or not IDENT_RE.match(self.default))
        ):
            raise ValueError(f"the default of “{self.key}” should be a field name like page_text")
        return self

    def default_value(self) -> Any:
        if self.default is not None:
            return self.default
        return {
            "number": None,
            "switch": False,
            "string_list": [],
            "key_value": {},
        }.get(self.kind, "")

    def to_form(self) -> dict[str, Any]:
        """As a form field of the step catalog (the inspector draws it)."""
        out: dict[str, Any] = {"key": f"values.{self.key}", "label": self.label, "kind": self.kind}
        for name in ("help", "example", "placeholder", "min", "max", "step"):
            value = getattr(self, name)
            if value not in (None, ""):
                out[name] = value
        if self.options:
            out["options"] = [{"value": o.value, "label": o.label or o.value} for o in self.options]
        if self.advanced:
            out["advanced"] = True
        if self.show_if:
            out["show_if"] = {f"values.{k}": v for k, v in self.show_if.items()}
        return out


class StepManifest(_Model):
    """``step.yaml``: what the package is and what its step does to Flow Data."""

    id: Annotated[str, Field(pattern=PACKAGE_ID_PATTERN, max_length=64)]
    name: Annotated[str, Field(min_length=1, max_length=80)]
    version: Annotated[str, Field(pattern=PACKAGE_VERSION_PATTERN)]
    description: Annotated[str, Field(max_length=1000)] = ""
    icon: Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=40)] = "puzzle"
    category: Literal["ai", "knowledge", "actions", "logic", "people"] = "actions"
    author: Annotated[str, Field(max_length=200)] = ""
    form: list[PackageField] = Field(default_factory=list)
    # Flow Data fields the step reads and writes: a name, or {key} for a form field's value.
    reads: list[str] = Field(default_factory=list)
    writes: list[str] = Field(default_factory=list)
    requirements: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list
    )
    network: bool = False
    side_effect: bool = False
    # The flow spec version the package was made for (newer than this Easy Chain: refused).
    spec_version: int = SPEC_VERSION

    @field_validator("name")
    @classmethod
    def _one_line(cls, value: str) -> str:
        return " ".join(value.split())

    @model_validator(mode="after")
    def _check(self) -> StepManifest:
        keys = [f.key for f in self.form]
        twice = sorted({k for k in keys if keys.count(k) > 1})
        if twice:
            raise ValueError(f"two form fields share the key {', '.join(twice)}")
        kinds = {f.key: f.kind for f in self.form}
        for what in ("reads", "writes"):
            for entry in getattr(self, what):
                ref = REF_RE.match(entry)
                if ref:
                    key = ref.group(1)
                    if key not in kinds:
                        raise ValueError(f"{what}: {entry} isn't one of the form's fields")
                    if kinds[key] not in (*FIELD_KINDS, "text"):
                        raise ValueError(
                            f"{what}: {entry} should be a field picker or a field name, not "
                            f"{kinds[key]}"
                        )
                elif not IDENT_RE.match(entry):
                    raise ValueError(
                        f"{what}: “{entry}” should be a field name like page_text, or {{key}} for "
                        "a form field's value"
                    )
        for f in self.form:
            for key in f.show_if or {}:
                if key not in kinds:
                    raise ValueError(f"show_if of “{f.key}” names {key}, which isn't a form field")
        return self


@dataclass
class StepPackage:
    manifest: StepManifest
    code: str
    code_js: str = ""
    tests: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        # The same package reads the same from the registry, a folder and a .easystep file.
        self.code = _ends_with_newline(self.code)
        self.code_js = _ends_with_newline(self.code_js) if self.code_js.strip() else ""

    @property
    def id(self) -> str:
        return self.manifest.id

    @property
    def version(self) -> str:
        return self.manifest.version

    @property
    def label(self) -> str:
        return f"{self.manifest.id} {self.manifest.version}"

    # ── forms ────────────────────────────────────────────────────────────────

    def to_dict(self) -> dict[str, Any]:
        """The package as data (how the registry keeps it)."""
        return {
            "manifest": self.manifest.model_dump(mode="json", exclude_defaults=True),
            "code": self.code,
            "code_js": self.code_js,
            "tests": self.tests,
        }

    @classmethod
    def from_dict(cls, data: Any) -> StepPackage:
        if not isinstance(data, dict):
            raise PackageError("A package should be a mapping with a manifest and code.")
        manifest = parse_manifest(data.get("manifest"))
        code = data.get("code")
        if not isinstance(code, str):
            raise PackageError("The package has no Python code (step.py).")
        code_js = data.get("code_js") or ""
        tests = data.get("tests")
        tests = [] if tests is None else tests
        if not isinstance(code_js, str):
            raise PackageError("The JavaScript (step.js) should be text.")
        if not isinstance(tests, list):
            raise PackageError("The tests should be a list of cases.")
        return cls(manifest, _lf(code), _lf(code_js), tests)

    def checksum(self) -> str:
        """SHA-256 of the package's content: the same files give the same checksum."""
        text = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def files(self) -> dict[str, str]:
        out = {
            "step.yaml": _yaml(self.manifest.model_dump(mode="json", exclude_defaults=True)),
            "step.py": _ends_with_newline(self.code),
        }
        if self.code_js.strip():
            out["step.js"] = _ends_with_newline(self.code_js)
        out["tests.yaml"] = _yaml({"cases": self.tests})
        return out

    @classmethod
    def from_files(cls, files: dict[str, str]) -> StepPackage:
        if "step.yaml" not in files:
            raise PackageError("This isn't a step package: it has no step.yaml.")
        if "step.py" not in files:
            raise PackageError("The package has no step.py (its Python code).")
        try:
            manifest = yaml.safe_load(files["step.yaml"])
        except yaml.YAMLError as exc:
            raise PackageError(f"step.yaml isn't valid YAML: {exc}") from exc
        tests: list[Any] = []
        if files.get("tests.yaml", "").strip():
            try:
                data = yaml.safe_load(files["tests.yaml"]) or {}
            except yaml.YAMLError as exc:
                raise PackageError(f"tests.yaml isn't valid YAML: {exc}") from exc
            tests = data.get("cases") if isinstance(data, dict) else data
            if not isinstance(tests, list):
                raise PackageError("tests.yaml should hold a list of cases under cases:.")
        return cls(
            parse_manifest(manifest),
            _lf(files["step.py"]),
            _lf(files.get("step.js", "")),
            [c for c in tests if isinstance(c, dict)],
        )

    def write_folder(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        for name in FILES:
            (folder / name).unlink(missing_ok=True)
        for name, text in self.files().items():
            (folder / name).write_text(text, encoding="utf-8", newline="\n")

    @classmethod
    def read_folder(cls, folder: Path) -> StepPackage:
        if not folder.is_dir():
            raise PackageError(f"There's no package folder at {folder}.")
        files: dict[str, str] = {}
        for name in FILES:
            path = folder / name
            if path.is_file():
                files[name] = path.read_text(encoding="utf-8")
        return cls.from_files(files)

    def to_zip(self) -> bytes:
        """The ``.easystep`` file: the package's files, zipped."""
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, text in self.files().items():
                info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, text.encode("utf-8"))
        return buffer.getvalue()

    @classmethod
    def from_zip(cls, data: bytes) -> StepPackage:
        if len(data) > MAX_ZIP_BYTES:
            raise PackageError("This file is too big to be a step package (2 MB at most).")
        try:
            archive = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise PackageError("This isn't a .easystep file (it isn't a zip).") from None
        files: dict[str, str] = {}
        with archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                # A folder zipped with its name (word-count/step.yaml) reads the same.
                name = PurePosixPath(info.filename).name
                if name not in FILES:
                    continue
                if info.file_size > MAX_FILE_CHARS * 4:
                    raise PackageError(f"{name} is too big for a step package.")
                try:
                    files[name] = archive.read(info).decode("utf-8")
                except UnicodeDecodeError:
                    raise PackageError(f"{name} isn't UTF-8 text.") from None
        return cls.from_files(files)

    # ── what a step does with it ─────────────────────────────────────────────

    def defaults(self) -> dict[str, Any]:
        return {f.key: f.default_value() for f in self.manifest.form}

    def field(self, key: str) -> PackageField | None:
        return next((f for f in self.manifest.form if f.key == key), None)

    def problems(self) -> list[str]:
        """What stops the package being published or used, for people (empty: none)."""
        from ..steps.actions import analyse_code, code_clashes

        problems: list[str] = []
        if self.manifest.spec_version > SPEC_VERSION:
            problems.append(
                f"It was made for flow spec version {self.manifest.spec_version}; this Easy "
                f"Chain reads version {SPEC_VERSION}. Upgrade Easy Chain to use it."
            )
        if len(self.code) > MAX_FILE_CHARS or len(self.code_js) > MAX_FILE_CHARS:
            problems.append("The code is too long (200,000 characters at most).")
        info = analyse_code(self.code, 2)
        if info.error:
            line = f" (line {info.error_line})" if info.error_line else ""
            problems.append(f"step.py: {info.error}{line}")
        else:
            clash = code_clashes(info) - {"run"}
            if clash:
                problems.append(
                    f"step.py defines {', '.join(sorted(clash))}, which the generated flow "
                    "already uses. Rename it."
                )
            if "*" in info.top_level_names:
                problems.append("step.py: use named imports instead of `import *`.")
        if self.code_js.strip() and not JS_RUN.search(self.code_js):
            problems.append(
                "step.js needs a function called run(data, settings) that returns the fields "
                "to set."
            )
        problems += case_problems(self.tests, self)
        return problems


JS_RUN = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s+run\s*\(|^\s*(?:export\s+)?(?:const|let|var)\s+run\s*=",
    re.M,
)


def parse_manifest(data: Any) -> StepManifest:
    if not isinstance(data, dict):
        raise PackageError("step.yaml should be a mapping with an id, a name and a version.")
    try:
        return StepManifest.model_validate(data)
    except ValidationError as exc:
        problems = []
        for err in exc.errors():
            where = " › ".join(str(p) for p in err["loc"])
            message = err["msg"].removeprefix("Value error, ")
            if err["type"] == "string_pattern_mismatch":
                last = str(err["loc"][-1]) if err["loc"] else ""
                message = {
                    "id": "use lowercase letters, digits and dashes, starting with a letter "
                    "(for example word-count)",
                    "version": "use three numbers, MAJOR.MINOR.PATCH (for example 1.0.0)",
                    "icon": "use an icon name like puzzle or megaphone",
                }.get(last, "use lowercase letters, digits and underscores, starting with a letter")
            elif err["type"] == "extra_forbidden":
                message = "this isn't recognised (check the spelling)"
            elif err["type"] == "missing":
                message = "this is needed"
            problems.append(f"{where}: {message}" if where else message)
        raise PackageError("step.yaml has problems.", problems) from None


def case_problems(cases: list[Any], package: StepPackage | None = None) -> list[str]:
    """What's wrong with a package's test cases, each saying which case."""
    from ..checks import RUN_CHECKS, VALUE_RULES

    problems: list[str] = []
    seen: set[str] = set()
    keys = {f.key for f in package.manifest.form} if package else None
    for n, case in enumerate(cases, start=1):
        if not isinstance(case, dict):
            problems.append(f"tests.yaml: case {n} isn't a mapping.")
            continue
        name = str(case.get("name") or "").strip()
        label = f"“{name}”" if name else f"case {n}"
        if not name:
            problems.append(f"tests.yaml: {label} needs a name.")
        elif name in seen:
            problems.append(f"tests.yaml: two cases are called {label}.")
        seen.add(name)
        unknown = sorted(set(case) - set(CASE_KEYS))
        if unknown:
            problems.append(f"tests.yaml: {label} has an unknown part {', '.join(unknown)}.")
        for part in ("settings", "inputs", "expect"):
            if case.get(part) is not None and not isinstance(case.get(part), dict):
                problems.append(f"tests.yaml: {label}: {part} should be a mapping.")
        if keys is not None and isinstance(case.get("settings"), dict):
            for key in sorted(set(case["settings"]) - keys):
                problems.append(f"tests.yaml: {label} sets {key}, which isn't on the form.")
        if isinstance(case.get("inputs"), dict):
            for key in case["inputs"]:
                if not IDENT_RE.match(str(key)):
                    problems.append(f"tests.yaml: {label}: {key} can't be a Flow Data field.")
        for key, rule in (
            (case.get("expect") or {}).items() if isinstance(case.get("expect"), dict) else []
        ):
            if key in RUN_CHECKS:
                continue
            rules = rule if isinstance(rule, dict) else {"equals": rule}
            bad = sorted(set(rules) - set(VALUE_RULES))
            if bad:
                problems.append(
                    f"tests.yaml: {label}: {key} has an unknown check {', '.join(bad)}."
                )
    return problems


def starter(package_id: str, name: str | None = None) -> StepPackage:
    """A new package that works: counts the words in a field, with two test cases."""
    manifest = StepManifest(
        id=package_id,
        name=name or package_id.replace("-", " ").capitalize(),
        version="0.1.0",
        description="Counts the words in a Flow Data field.",
        icon="puzzle",
        form=[
            PackageField(
                key="source",
                label="Text to count",
                kind="field",
                help="The Flow Data field with the text.",
                default="answer",
                required=True,
            ),
            PackageField(
                key="save_as",
                label="Save the count as",
                kind="field_name",
                help="The Flow Data field that gets the number.",
                default="word_count",
                required=True,
            ),
        ],
        reads=["{source}"],
        writes=["{save_as}"],
    )
    tests = [
        {
            "name": "Counts the words",
            "inputs": {"answer": "one two three"},
            "expect": {"output.word_count": 3},
        },
        {
            "name": "Reads another field",
            "settings": {"source": "page", "save_as": "words"},
            "inputs": {"page": "a b"},
            "expect": {"output.words": 2},
        },
    ]
    return StepPackage(manifest, PYTHON_TEMPLATE, JS_TEMPLATE, tests)


def form_diff(old: StepPackage, new: StepPackage) -> dict[str, Any]:
    """What changes for a step moving from ``old`` to ``new``: its form, what it reads and
    writes, and whether the code changed (the editor shows this before "Update to …")."""
    before = {f.key: f for f in old.manifest.form}
    after = {f.key: f for f in new.manifest.form}
    added = [_field_summary(after[k]) for k in after if k not in before]
    removed = [_field_summary(before[k]) for k in before if k not in after]
    changed = []
    for key in after:
        if key not in before:
            continue
        a, b = before[key], after[key]
        what = []
        if a.label != b.label:
            what.append(f"label “{a.label}” → “{b.label}”")
        if a.kind != b.kind:
            what.append(f"kind {a.kind} → {b.kind}")
        if a.default_value() != b.default_value():
            what.append(
                f"default {json.dumps(a.default_value())} → {json.dumps(b.default_value())}"
            )
        if [o.value for o in a.options] != [o.value for o in b.options]:
            what.append("its choices")
        if a.required != b.required:
            what.append("now required" if b.required else "no longer required")
        if what:
            changed.append({"key": key, "label": b.label, "changes": what})
    m_old, m_new = old.manifest, new.manifest
    return {
        "from": old.version,
        "to": new.version,
        "added": added,
        "removed": removed,
        "changed": changed,
        "reads": {"before": m_old.reads, "after": m_new.reads},
        "writes": {"before": m_old.writes, "after": m_new.writes},
        "code_changed": old.code != new.code,
        "code_js_changed": old.code_js != new.code_js,
        "network": {"before": m_old.network, "after": m_new.network},
        "requirements": {"before": m_old.requirements, "after": m_new.requirements},
    }


def _field_summary(f: PackageField) -> dict[str, Any]:
    return {"key": f.key, "label": f.label, "kind": f.kind, "default": f.default_value()}


def carry_values(values: dict[str, Any], new: StepPackage) -> dict[str, Any]:
    """A step's settings moved to another version: keep those still on its form."""
    keys = {f.key for f in new.manifest.form}
    out = {k: v for k, v in values.items() if k in keys}
    for f in new.manifest.form:
        out.setdefault(f.key, f.default_value())
    return out


# ── files ─────────────────────────────────────────────────────────────────────


class _Dumper(yaml.SafeDumper):
    pass


def _str_block(dumper: yaml.SafeDumper, value: str) -> yaml.Node:
    if "\n" in value and not re.search(r"[ \t]$", value, flags=re.M):
        return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", value)


_Dumper.add_representer(str, _str_block)


def _yaml(data: Any) -> str:
    return yaml.dump(
        data,
        Dumper=_Dumper,
        sort_keys=False,
        allow_unicode=True,
        width=100,
        default_flow_style=False,
    )


def _lf(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n")


def _ends_with_newline(text: str) -> str:
    text = _lf(text)
    return text if text.endswith("\n") else text + "\n"
