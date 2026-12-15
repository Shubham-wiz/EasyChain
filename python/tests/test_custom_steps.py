"""Custom steps (Phase 6.2, docs/custom-steps.md): the package, the library of installed
versions, the step's checks and code (Python and TypeScript), its Test Set, and the CLI.

The registry, publishing and installing through the API are in test_custom_steps_api.py.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from easychain import custom_steps
from easychain.cli import main
from easychain.compiler import CompileError, compile_flow, validate
from easychain.compiler.ts import compile_flow_ts, js_issues
from easychain.custom_steps import (
    PackageError,
    StepLibrary,
    StepPackage,
    carry_values,
    form_diff,
    starter,
    steps_key,
    version_key,
)
from easychain.custom_steps.package import parse_manifest
from easychain.custom_steps.testing import case_flow, run_package_tests, summary
from easychain.runtime import RunOptions, run_flow
from easychain.spec import SpecError, load_spec, parse_spec
from easychain.steps import catalog

from .conftest import GOLDEN_STEPS, input_step, make_spec, output_step

GOLDEN_FLOW = Path(__file__).parent / "golden" / "cases" / "custom_steps.flow.yaml"


def package(**changes: Any) -> StepPackage:
    """The starter package (counts words), with ``changes`` to its manifest or files."""
    base = starter("word-count").to_dict()
    manifest = {**base["manifest"], **changes.pop("manifest", {})}
    return StepPackage.from_dict({**base, "manifest": manifest, **changes})


def codes(spec: Any) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for issue in validate(spec):
        out.setdefault(issue.code, []).append(issue)
    return out


def custom(step_id: str = "count", pkg: str = "word-count", version: str = "0.1.0", **values):
    return {
        "id": step_id,
        "type": "custom",
        "settings": {"package": pkg, "version": version, "values": values},
    }


def flow(*steps: dict, fields: tuple[str, ...] = ("answer",), out: tuple[str, ...] = ()) -> Any:
    chain = [input_step(*fields), *steps, output_step(*out)]
    ids = [s["id"] for s in chain]
    return make_spec(chain, list(zip(ids, ids[1:], strict=False)))


@pytest.fixture
def lib(tmp_path: Path) -> StepLibrary:
    """A workspace's custom steps, with the starter installed."""
    library = StepLibrary(tmp_path / "steps")
    library.install(starter("word-count"))
    custom_steps.use_library(library)
    return library


# ── the package ──────────────────────────────────────────────────────────────


def test_the_starter_is_a_working_package():
    pkg = starter("word-count", "Word count")
    assert pkg.problems() == []
    assert pkg.manifest.name == "Word count" and pkg.version == "0.1.0"
    assert pkg.defaults() == {"source": "answer", "save_as": "word_count"}
    assert len(pkg.tests) == 2
    assert starter("page-tools").manifest.name == "Page tools"


def test_a_package_reads_the_same_from_a_folder_a_file_and_the_registry(tmp_path: Path):
    pkg = starter("word-count")
    pkg.write_folder(tmp_path / "pkg")
    assert sorted(p.name for p in (tmp_path / "pkg").iterdir()) == [
        "step.js",
        "step.py",
        "step.yaml",
        "tests.yaml",
    ]
    from_folder = StepPackage.read_folder(tmp_path / "pkg")
    from_zip = StepPackage.from_zip(pkg.to_zip())
    from_dict = StepPackage.from_dict(json.loads(json.dumps(pkg.to_dict())))
    assert {p.checksum() for p in (pkg, from_folder, from_zip, from_dict)} == {pkg.checksum()}
    # The file is the same bytes every time (no dates in it), so it can be compared.
    assert pkg.to_zip() == from_folder.to_zip()
    # Files are written with LF line endings, on Windows too.
    assert b"\r\n" not in (tmp_path / "pkg" / "step.py").read_bytes()


def test_a_zipped_folder_and_crlf_files_read_the_same():
    pkg = starter("word-count")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in pkg.files().items():
            archive.writestr(f"word-count/{name}", text.replace("\n", "\r\n"))
        archive.writestr("word-count/README.md", "ignored")
    assert StepPackage.from_zip(buffer.getvalue()).checksum() == pkg.checksum()


def test_a_package_without_javascript_has_no_step_js():
    pkg = package(code_js="  \n")
    assert pkg.code_js == ""
    assert "step.js" not in pkg.files()


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"not a zip", "isn't a .easystep file"),
        (b"x" * 2_000_001, "too big"),
    ],
    ids=["not-a-zip", "too-big"],
)
def test_files_that_arent_packages_are_refused(data: bytes, message: str):
    with pytest.raises(PackageError, match=message):
        StepPackage.from_zip(data)


def _zip(files: dict[str, bytes | str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"step.py": "def run(data, settings):\n    return {}\n"}, "no step.yaml"),
        ({"step.yaml": "id: a\nname: A\nversion: 1.0.0\n"}, "no step.py"),
        ({"step.yaml": "id: [", "step.py": ""}, "step.yaml isn't valid YAML"),
        (
            {"step.yaml": "id: a\nname: A\nversion: 1.0.0\n", "step.py": "", "tests.yaml": "["},
            "tests.yaml isn't valid YAML",
        ),
        (
            {"step.yaml": "id: a\nname: A\nversion: 1.0.0\n", "step.py": "", "tests.yaml": "7"},
            "list of cases",
        ),
        ({"step.yaml": b"id: \xff", "step.py": ""}, "isn't UTF-8"),
    ],
)
def test_broken_package_files_say_what_is_wrong(files: dict, message: str):
    with pytest.raises(PackageError, match=message):
        StepPackage.from_zip(_zip(files))


def test_a_missing_folder_is_explained(tmp_path: Path):
    with pytest.raises(PackageError, match="no package folder"):
        StepPackage.read_folder(tmp_path / "nothing")


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"id": "Word_Count"}, "id: use lowercase letters, digits and dashes"),
        ({"version": "1.0"}, "version: use three numbers"),
        ({"version": "01.0.0"}, "version: use three numbers"),
        ({"icon": "Big Icon"}, "icon: use an icon name"),
        ({"name": ""}, "name"),
        ({"colour": "red"}, "colour: this isn't recognised"),
        ({"reads": ["{nothing}"]}, "reads: {nothing} isn't one of the form's fields"),
        ({"writes": ["Bad Name"]}, "writes: “Bad Name” should be a field name"),
        (
            {"form": [{"key": "n", "label": "N", "kind": "number"}], "reads": ["{n}"]},
            "should be a field picker or a field name",
        ),
        (
            {"form": [{"key": "a", "label": "A"}, {"key": "a", "label": "B"}]},
            "two form fields share the key a",
        ),
        ({"form": [{"key": "a", "label": "A", "kind": "select"}]}, "needs options"),
        (
            {
                "form": [
                    {
                        "key": "a",
                        "label": "A",
                        "kind": "select",
                        "options": [{"value": "x"}],
                        "default": "y",
                    }
                ]
            },
            "isn't one of its options",
        ),
        (
            {"form": [{"key": "a", "label": "A", "kind": "field_name", "default": "Not ok"}]},
            "should be a field name",
        ),
        (
            {"form": [{"key": "a", "label": "A", "show_if": {"b": True}}]},
            "names b, which isn't a form field",
        ),
    ],
)
def test_step_yaml_problems_are_plain(changes: dict, problem: str):
    manifest = {"id": "word-count", "name": "Word count", "version": "1.0.0", **changes}
    with pytest.raises(PackageError) as caught:
        parse_manifest(manifest)
    assert any(problem in p for p in caught.value.problems), caught.value.problems


def test_missing_manifest_parts_are_named():
    with pytest.raises(PackageError) as caught:
        parse_manifest({"name": "X"})
    assert "id: this is needed" in caught.value.problems
    assert "version: this is needed" in caught.value.problems
    with pytest.raises(PackageError, match="should be a mapping"):
        parse_manifest(["id"])
    with pytest.raises(PackageError, match="should be a mapping"):
        StepPackage.from_dict("nope")
    with pytest.raises(PackageError, match="no Python code"):
        StepPackage.from_dict({"manifest": starter("a").to_dict()["manifest"]})
    with pytest.raises(PackageError, match="should be text"):
        StepPackage.from_dict({**starter("a").to_dict(), "code_js": 4})
    with pytest.raises(PackageError, match="list of cases"):
        StepPackage.from_dict({**starter("a").to_dict(), "tests": {}})


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"code": "def go(data, settings):\n    return {}\n"}, "run(data, settings)"),
        ({"code": "def run(data):\n    return {}\n"}, "exactly two arguments"),
        ({"code": "def run(data, settings)\n"}, "step.py:"),
        (
            {"code": "def fill(x):\n    return x\n\ndef run(data, settings):\n    return {}\n"},
            "step.py defines fill",
        ),
        (
            {"code": "from os import *\n\ndef run(data, settings):\n    return {}\n"},
            "import *",
        ),
        ({"code_js": "function go() {}\n"}, "step.js needs a function called run"),
        ({"manifest": {"spec_version": 99}}, "flow spec version 99"),
        ({"code": "x = 1\n" * 40_000 + "def run(data, settings):\n    return {}\n"}, "too long"),
        ({"tests": [{"name": "A", "settings": {"colour": "red"}}]}, "sets colour"),
        ({"tests": [{"name": "A", "when": 1}]}, "unknown part when"),
        ({"tests": [{"name": "A"}, {"name": "A"}]}, "two cases are called “A”"),
        ({"tests": [{"inputs": {}}]}, "case 1 needs a name"),
        ({"tests": ["no"]}, "case 1 isn't a mapping"),
        ({"tests": [{"name": "A", "inputs": []}]}, "inputs should be a mapping"),
        ({"tests": [{"name": "A", "inputs": {"Bad key": 1}}]}, "can't be a Flow Data field"),
        ({"tests": [{"name": "A", "expect": {"output.x": {"near": 1}}}]}, "unknown check near"),
    ],
)
def test_package_problems_are_found_before_publishing(changes: dict, problem: str):
    problems = package(**changes).problems()
    assert any(problem in p for p in problems), problems


def test_form_fields_become_the_step_form():
    field = parse_manifest(
        {
            "id": "a",
            "name": "A",
            "version": "1.0.0",
            "form": [
                {"key": "mode", "label": "Mode", "kind": "select", "options": [{"value": "x"}]},
                {
                    "key": "n",
                    "label": "N",
                    "kind": "number",
                    "min": 1,
                    "help": "How many",
                    "advanced": True,
                    "show_if": {"mode": "x"},
                },
            ],
        }
    ).form
    assert field[0].to_form() == {
        "key": "values.mode",
        "label": "Mode",
        "kind": "select",
        "options": [{"value": "x", "label": "x"}],
    }
    assert field[1].to_form() == {
        "key": "values.n",
        "label": "N",
        "kind": "number",
        "help": "How many",
        "min": 1,
        "advanced": True,
        "show_if": {"values.mode": "x"},
    }
    kinds = {"switch": False, "string_list": [], "key_value": {}, "number": None, "text": ""}
    for kind, empty in kinds.items():
        made = parse_manifest(
            {
                "id": "a",
                "name": "A",
                "version": "1.0.0",
                "form": [{"key": "k", "label": "K", "kind": kind}],
            }
        )
        assert made.form[0].default_value() == empty


def test_versions_sort_by_number():
    assert sorted(["1.10.0", "1.9.0", "0.2.0", "1.9.10"], key=version_key) == [
        "0.2.0",
        "1.9.0",
        "1.9.10",
        "1.10.0",
    ]
    assert version_key("nope") == (-1, -1, -1)


def test_the_form_diff_says_what_changes_for_a_step():
    old = starter("word-count")
    new_manifest = old.to_dict()["manifest"] | {
        "version": "0.2.0",
        "form": [
            {"key": "source", "label": "Text", "kind": "field", "default": "page"},
            {"key": "limit", "label": "Most words", "kind": "number", "default": 10},
        ],
        "writes": ["word_count"],
        "network": True,
    }
    new = StepPackage.from_dict(
        {
            **old.to_dict(),
            "manifest": new_manifest,
            "code": "def run(data, settings):\n    return {}\n",
        }
    )
    diff = form_diff(old, new)
    assert diff["from"] == "0.1.0" and diff["to"] == "0.2.0"
    assert [f["key"] for f in diff["added"]] == ["limit"]
    assert [f["key"] for f in diff["removed"]] == ["save_as"]
    (changed,) = diff["changed"]
    assert changed["key"] == "source"
    assert "label “Text to count” → “Text”" in changed["changes"]
    assert 'default "answer" → "page"' in changed["changes"]
    assert "no longer required" in changed["changes"]
    assert diff["writes"] == {"before": ["{save_as}"], "after": ["word_count"]}
    assert diff["code_changed"] and not diff["code_js_changed"]
    assert diff["network"] == {"before": False, "after": True}
    # A step moving to the new version keeps what is still on the form.
    assert carry_values({"source": "text", "save_as": "n"}, new) == {"source": "text", "limit": 10}


# ── the library ──────────────────────────────────────────────────────────────


def test_installing_writes_the_version_next_to_the_flows(tmp_path: Path):
    library = StepLibrary(tmp_path / "steps")
    pkg = starter("word-count")
    assert library.install(pkg) is True
    assert (tmp_path / "steps" / "word-count" / "0.1.0" / "step.yaml").is_file()
    assert library.install(pkg) is False  # the same files: nothing to do
    assert library.get("word-count", "0.1.0").checksum() == pkg.checksum()
    other = package(code="def run(data, settings):\n    return {}\n")
    with pytest.raises(PackageError, match="already installed here, with other code"):
        library.install(other)
    newer = package(manifest={"version": "0.10.0"})
    library.install(newer)
    library.install(package(manifest={"version": "0.9.0"}))
    assert library.versions("word-count") == ["0.1.0", "0.9.0", "0.10.0"]
    assert library.installed()[-1] == ("word-count", "0.10.0")
    assert [p.version for p in library.packages()] == ["0.1.0", "0.9.0", "0.10.0"]
    assert library.uninstall("word-count", "0.9.0") is True
    assert library.uninstall("word-count", "0.9.0") is False
    assert library.versions("word-count") == ["0.1.0", "0.10.0"]
    library.uninstall("word-count", "0.1.0")
    library.uninstall("word-count", "0.10.0")
    assert not (tmp_path / "steps" / "word-count").exists()
    assert library.get("Bad Id", "1.0.0") is None and library.versions("Bad Id") == []


def test_an_installed_copy_that_cant_be_read_is_explained(tmp_path: Path):
    library = StepLibrary(tmp_path / "steps")
    library.install(starter("word-count"))
    folder = tmp_path / "steps" / "word-count" / "0.1.0"
    # Renamed by hand: the folder says one version, step.yaml another.
    moved = tmp_path / "steps" / "word-count" / "0.2.0"
    folder.rename(moved)
    assert library.get("word-count", "0.2.0") is None
    assert "says word-count 0.1.0" in library.problem("word-count", "0.2.0")
    (moved / "step.yaml").write_text("id: [", encoding="utf-8")
    assert library.get("word-count", "0.2.0") is None
    assert "isn't valid YAML" in library.problem("word-count", "0.2.0")
    assert library.problem("word-count", "9.9.9") is None
    # Fixed on disk: read again (the cache follows the files).
    (moved / "step.yaml").write_text(
        starter("word-count").files()["step.yaml"].replace("0.1.0", "0.2.0"), encoding="utf-8"
    )
    assert library.get("word-count", "0.2.0").version == "0.2.0"
    with pytest.raises(PackageError, match="no workspace folder"):
        StepLibrary(None).install(starter("x"))


def test_a_draft_being_tested_overlays_the_library(tmp_path: Path):
    library = StepLibrary(tmp_path / "steps")
    draft = package(manifest={"version": "2.0.0"})
    overlay = library.with_package(draft)
    assert overlay.get("word-count", "2.0.0") is draft
    assert overlay.versions("word-count") == ["2.0.0"]
    assert library.get("word-count", "2.0.0") is None


def test_the_library_in_hand_is_the_workspaces(tmp_path: Path):
    mine, theirs = StepLibrary(tmp_path / "a"), StepLibrary(tmp_path / "b")
    custom_steps.use_library(mine)
    assert custom_steps.library() is mine
    token = custom_steps.use_library_here(theirs)
    try:
        assert custom_steps.library() is theirs
    finally:
        custom_steps.reset_library_here(token)
    custom_steps.use_library(None)
    assert custom_steps.library().folder == custom_steps.library.__globals__["default_folder"]()


def test_the_compile_cache_key_follows_the_installed_files(lib: StepLibrary):
    spec = flow(custom(), out=("word_count",))
    before = steps_key(spec)
    assert before.startswith("word-count@0.1.0:")
    lib.uninstall("word-count", "0.1.0")
    assert steps_key(spec) == "word-count@0.1.0:-"
    assert steps_key(flow(out=())) == ""


# ── in a flow: catalog, checks, code ─────────────────────────────────────────


def test_installed_steps_are_in_the_step_library(lib: StepLibrary):
    lib.install(package(manifest={"version": "0.2.0", "icon": "sigma", "category": "logic"}))
    steps = catalog()["steps"]
    base = next(s for s in steps if s["type"] == "custom" and "key" not in s)
    assert base["in_palette"] is False
    entries = {s["key"]: s for s in steps if s.get("key", "").startswith("custom:")}
    assert set(entries) == {"custom:word-count@0.1.0", "custom:word-count@0.2.0"}
    old, new = entries["custom:word-count@0.1.0"], entries["custom:word-count@0.2.0"]
    assert (old["in_palette"], new["in_palette"]) == (False, True)
    assert new["icon"] == "sigma" and new["category"] == "logic"
    assert new["defaults"] == {
        "package": "word-count",
        "version": "0.2.0",
        "values": {"source": "answer", "save_as": "word_count"},
    }
    assert [f["key"] for f in new["form"]] == ["values.source", "values.save_as"]
    assert new["has_js"] is True


def test_a_flow_runs_a_custom_step(lib: StepLibrary):
    spec = flow(custom(source="answer", save_as="n"), out=("n",))
    assert validate(spec) == []
    final, _ = _run(spec, {"answer": "one two three four"})
    assert final["status"] == "ok", final
    assert final["output"] == {"n": 4}


def _run(spec: Any, inputs: dict, **options: Any) -> tuple[dict, list]:
    import asyncio

    return asyncio.run(run_flow(spec, inputs, RunOptions(**options)))


def test_settings_left_out_take_the_package_defaults(lib: StepLibrary):
    spec = flow(custom(), out=("word_count",))
    final, _ = _run(spec, {"answer": "a b"})
    assert final["output"] == {"word_count": 2}


def test_the_golden_flow_runs_and_its_export_runs_without_easy_chain(
    golden_steps: Path, tmp_path: Path
):
    spec = load_spec(GOLDEN_FLOW)
    final, _ = _run(spec, {"text": "hello big world", "who": "ops"})
    assert final["status"] == "ok", final
    output = final["output"]
    assert output["title"] == "For ops: Hello Big World"
    assert output["loud"] == "HELLO BIG WORLD"
    assert len(output["note_id"]) == 12
    # The exported module is plain LangGraph: it runs in a fresh Python with no Easy Chain.
    compiled = compile_flow(spec)
    path = tmp_path / f"{compiled.module_name}.py"
    path.write_text(compiled.source, encoding="utf-8", newline="\n")
    done = subprocess.run(
        [sys.executable, "-I", str(path), json.dumps({"text": "hello big world", "who": "ops"})],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["loud"] == "HELLO BIG WORLD"
    assert "easychain" not in compiled.source.replace("Easy Chain", "")
    assert "python-slugify==8.0.4" in compiled.requirements


def test_a_side_effect_package_runs_once_per_run(lib: StepLibrary):
    calls = Path(lib.folder) / "calls.txt"
    code = (
        "def run(data, settings):\n"
        f"    with open({str(calls)!r}, 'a', encoding='utf-8') as f:\n"
        "        f.write('x')\n"
        "    return {'sent': True}\n"
    )
    pkg = StepPackage.from_dict(
        {
            "manifest": {
                "id": "send-it",
                "name": "Send it",
                "version": "1.0.0",
                "writes": ["sent"],
                "side_effect": True,
            },
            "code": code,
        }
    )
    lib.install(pkg)
    spec = flow(custom("send", "send-it", "1.0.0"), out=("sent",))
    final, _ = _run(spec, {"answer": "x"}, thread_id="once")
    assert final["output"] == {"sent": True}
    assert "run_once(" in compile_flow(spec).source
    assert calls.read_text(encoding="utf-8") == "x"


def test_the_spec_needs_a_package_and_a_version():
    for settings, problem in [
        ({"version": "1.0.0"}, "package"),
        ({"package": "word-count"}, "version"),
        ({"package": "Word Count", "version": "1.0.0"}, "package"),
        ({"package": "word-count", "version": "latest"}, "version"),
    ]:
        with pytest.raises(SpecError) as caught:
            parse_spec(
                {"name": "x", "steps": [{"id": "s", "type": "custom", "settings": settings}]}
            )
        assert any(problem in p for p in caught.value.problems), caught.value.problems


def test_a_package_that_isnt_installed_is_an_error_with_a_way_out(tmp_path: Path):
    custom_steps.use_library(StepLibrary(tmp_path / "steps"))
    spec = flow(custom(), out=())
    (issue,) = codes(spec)["custom_package_missing"]
    assert issue.level == "error" and issue.setting == "package"
    assert "isn't installed in this workspace" in issue.message
    assert issue.fix.kind == "open_custom_steps"
    with pytest.raises(CompileError):
        compile_flow(spec)
    # The code view still shows something (allow_errors), and it says why it can't run.
    shown = compile_flow(spec, allow_errors=True).source
    assert 'raise RuntimeError("The custom step word-count 0.1.0 isn\'t installed.")' in shown


def test_a_version_that_isnt_installed_offers_one_that_is(lib: StepLibrary):
    lib.install(package(manifest={"version": "0.3.0"}))
    spec = flow(custom(version="0.2.0"), out=())
    (issue,) = codes(spec)["custom_version_missing"]
    assert "installed: 0.1.0, 0.3.0" in issue.message
    assert issue.fix.kind == "set_setting"
    assert issue.fix.params == {"key": "version", "value": "0.3.0"}


def test_a_broken_install_is_explained(lib: StepLibrary):
    (Path(lib.folder) / "word-count" / "0.1.0" / "step.yaml").write_text("id: [", "utf-8")
    (issue,) = codes(flow(custom(), out=()))["custom_package_broken"]
    assert "can't be read" in issue.message and issue.fix.kind == "open_custom_steps"


def test_an_installed_package_with_problems_cant_be_used(lib: StepLibrary):
    bad = package(manifest={"version": "0.5.0"}, code="def run(data):\n    return {}\n")
    lib.install(bad)
    (issue,) = codes(flow(custom(version="0.5.0"), out=()))["custom_package_invalid"]
    assert "exactly two arguments" in issue.message


def _typed(tmp_path: Path) -> StepLibrary:
    library = StepLibrary(tmp_path / "steps")
    library.install(
        StepPackage.from_dict(
            {
                "manifest": {
                    "id": "typed",
                    "name": "Typed",
                    "version": "1.0.0",
                    "form": [
                        {"key": "src", "label": "Source", "kind": "field", "required": True},
                        {"key": "dest", "label": "Save as", "kind": "field_name"},
                        {
                            "key": "mode",
                            "label": "Mode",
                            "kind": "select",
                            "options": [{"value": "a"}, {"value": "b"}],
                        },
                        {"key": "n", "label": "How many", "kind": "number", "min": 1, "max": 5},
                        {"key": "say", "label": "Say", "kind": "template"},
                        {"key": "token", "label": "Token", "kind": "text", "required": True},
                    ],
                    "reads": ["{src}", "context"],
                    "writes": ["{dest}"],
                },
                "code": "def run(data, settings):\n    return {}\n",
            }
        )
    )
    custom_steps.use_library(library)
    return library


@pytest.mark.parametrize(
    ("values", "code", "setting", "words"),
    [
        (
            {"src": "answer", "token": ""},
            "custom_setting_missing",
            "values.token",
            "Fill in “Token”",
        ),
        (
            {"src": "answer", "token": "t", "dest": "Bad"},
            "custom_bad_field",
            "values.dest",
            "should be a Flow Data field name",
        ),
        (
            {"src": "answer", "token": "t", "mode": "c"},
            "custom_bad_choice",
            "values.mode",
            "isn't one of the choices for “Mode” (a, b)",
        ),
        (
            {"src": "answer", "token": "t", "n": "3"},
            "custom_not_a_number",
            "values.n",
            "should be a number",
        ),
        (
            {"src": "answer", "token": "t", "n": 9},
            "custom_out_of_range",
            "values.n",
            "between 1 and 5",
        ),
        ({"src": "answr", "token": "t"}, "missing_field", "values.src", "Did you mean"),
        (
            {"src": "answer", "token": "t", "say": "Hi {nobody}"},
            "missing_field",
            "values.say",
            "“Say” uses `nobody`",
        ),
        (
            {"src": "answer", "token": "t", "old": 1},
            "custom_unknown_setting",
            "values.old",
            "isn't a setting of Typed 1.0.0",
        ),
    ],
)
def test_a_steps_settings_are_checked_against_its_form(
    tmp_path: Path, values: dict, code: str, setting: str, words: str
):
    _typed(tmp_path)
    found = codes(flow(custom("t", "typed", "1.0.0", **values), fields=("answer", "context")))
    issues = [i for i in found.get(code, []) if i.setting == setting]
    assert issues, found
    text = issues[0].message + " " + (issues[0].hint or "")
    assert words in text


def test_a_field_the_package_always_reads_must_be_set_earlier(tmp_path: Path):
    _typed(tmp_path)
    found = codes(flow(custom("t", "typed", "1.0.0", src="answer", token="t")))
    (issue,) = found["missing_field"]
    assert "Typed reads `context`" in issue.message
    assert issue.setting is None and issue.fix is None


def test_a_steps_reads_and_writes_follow_its_settings(tmp_path: Path):
    _typed(tmp_path)
    spec = flow(
        custom("t", "typed", "1.0.0", src="answer", dest="out", token="t", say="{extra}"),
        fields=("answer", "context", "extra"),
        out=("out",),
    )
    assert validate(spec) == []
    from easychain.compiler import FlowAnalysis

    an = FlowAnalysis(spec)
    handler = an.handlers["t"]
    assert handler.reads(spec.steps[1], an) == {"answer", "context", "extra"}
    assert handler.writes(spec.steps[1], an) == {"out": "any"}
    assert handler.primary_output(spec.steps[1]) == "out"
    assert handler.title(spec.steps[1]) == "Typed · t"


def test_packages_whose_helpers_share_a_name_are_refused(lib: StepLibrary):
    helper = "def helper(x):\n    return x\n\ndef run(data, settings):\n    return {}\n"
    for pid in ("one", "two"):
        lib.install(
            StepPackage.from_dict(
                {"manifest": {"id": pid, "name": pid.title(), "version": "1.0.0"}, "code": helper}
            )
        )
    spec = flow(custom("a", "one", "1.0.0"), custom("b", "two", "1.0.0"))
    clashes = codes(spec)["custom_name_clash"]
    assert {i.step for i in clashes} == {"a", "b"}
    assert "both define helper" in clashes[0].message
    # A Code step defining the same name clashes too; the same package twice doesn't.
    code_step = {
        "id": "c",
        "type": "code",
        "settings": {"code": helper.replace("data, settings", "data")},
    }
    assert "custom_name_clash" in codes(flow(custom("a", "one", "1.0.0"), code_step))
    assert "custom_name_clash" not in codes(
        flow(custom("a", "one", "1.0.0"), custom("b", "one", "1.0.0"))
    )
    # A helper named like a step's function clashes with it.
    named = helper.replace("def helper", "def a")
    lib.install(
        StepPackage.from_dict(
            {"manifest": {"id": "three", "name": "Three", "version": "1.0.0"}, "code": named}
        )
    )
    assert "custom_name_clash" in codes(flow(custom("a", "three", "1.0.0")))


def test_a_newer_installed_version_doesnt_change_a_pinned_step(lib: StepLibrary):
    spec = flow(custom(source="answer", save_as="n"), out=("n",))
    lib.install(
        package(
            manifest={"version": "1.0.0"},
            code="def run(data, settings):\n    return {settings['save_as']: -1}\n",
        )
    )
    final, _ = _run(spec, {"answer": "one two"})
    assert final["output"] == {"n": 2}, "still runs 0.1.0"
    assert "custom_newer_version" not in codes(spec)


# ── TypeScript ───────────────────────────────────────────────────────────────


def test_the_typescript_export_carries_the_packages_javascript(golden_steps: Path):
    spec = load_spec(GOLDEN_FLOW)
    compiled = compile_flow_ts(spec, allow_errors=True)
    js = compiled.files["src/code/custom-text-tools-1-2-0.js"]
    assert js.startswith("// Custom step package text-tools 1.2.0")
    assert "export function run(data, settings)" in js
    assert (
        "run(data: Record<string, any>, settings: Record<string, any>)"
        in compiled.files["src/code/custom-text-tools-1-2-0.d.ts"]
    )
    assert 'import { run as runTextTools } from "./code/custom-text-tools-1-2-0.js";' in (
        compiled.source
    )
    # The package without JavaScript: the export says so, and refuses.
    (issue,) = [i for i in js_issues(spec) if i.code == "js_custom_step_no_js"]
    assert issue.step == "post" and "Post a note (post-note 0.1.0)" in issue.message
    assert "export the flow as Python" in issue.hint
    with pytest.raises(CompileError):
        compile_flow_ts(spec)


def test_javascript_without_a_run_function_is_refused_by_the_export(lib: StepLibrary):
    pkg = StepPackage.from_dict(
        {
            "manifest": {"id": "half", "name": "Half", "version": "1.0.0", "writes": ["x"]},
            "code": "def run(data, settings):\n    return {'x': 1}\n",
            "code_js": "function walk() {}\n",
        }
    )
    lib.install(pkg)  # installing never runs or judges the code; the checks do
    spec = flow(custom("h", "half", "1.0.0"), out=("x",))
    assert [i.code for i in js_issues(spec)] == ["js_custom_step_no_run"]


def test_javascript_without_export_gets_one(lib: StepLibrary):
    spec = flow(custom(), out=("word_count",))
    compiled = compile_flow_ts(spec)
    js = compiled.files["src/code/custom-word-count-0-1-0.js"]
    assert js.rstrip().endswith("export { run };")


# ── the package's Test Set ───────────────────────────────────────────────────


def test_each_case_runs_the_step_in_a_flow_of_its_own():
    pkg = StepPackage.read_folder(GOLDEN_STEPS / "text-tools" / "1.2.0")
    spec = case_flow(pkg, pkg.tests[1])
    assert [s.type for s in spec.steps] == ["input", "custom", "output"]
    assert spec.steps[1].settings.values["max_words"] == 3
    assert [f.name for f in spec.steps[0].settings.fields] == ["text"]
    assert spec.steps[2].settings.fields == ["clean_text"]


async def test_a_packages_tests_run_before_it_is_installed():
    pkg = StepPackage.read_folder(GOLDEN_STEPS / "text-tools" / "1.2.0")
    results = await run_package_tests(pkg)
    assert [(r.name, r.passed) for r in results] == [
        ("Lower case by default", True),
        ("Upper case, three words, with a start", True),
    ]
    only = await run_package_tests(pkg, cases=["Lower case by default"])
    assert [r.name for r in only] == ["Lower case by default"]
    assert summary(results)["passed"] == 2
    # Still not installed afterwards.
    assert custom_steps.library().get("text-tools", "1.2.0") is None


async def test_a_failing_case_says_why():
    pkg = package(
        tests=[{"name": "Wrong", "inputs": {"answer": "a b"}, "expect": {"output.word_count": 5}}]
    )
    (result,) = await run_package_tests(pkg)
    assert not result.passed
    assert any("word_count" in f for f in result.failures), result.failures
    erroring = package(
        code="def run(data, settings):\n    raise ValueError('no words here')\n",
        tests=[{"name": "Errors", "expect": {"status": "error"}}],
    )
    (result,) = await run_package_tests(erroring)
    assert result.passed, result.failures
    with pytest.raises(ValueError, match="Unknown target"):
        await run_package_tests(pkg, target="cobol")


@pytest.mark.js
async def test_a_packages_javascript_passes_the_same_tests():
    from easychain.js import node_version

    node = node_version()
    if node is None or node[0] < 22:
        pytest.skip("needs Node.js 22 or newer")
    pkg = StepPackage.read_folder(GOLDEN_STEPS / "text-tools" / "1.2.0")
    results = await run_package_tests(pkg, target="js")
    assert all(r.passed for r in results), [r.failures for r in results]


# ── the CLI ──────────────────────────────────────────────────────────────────


def test_the_cli_makes_tests_packs_installs_and_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    monkeypatch.chdir(tmp_path)
    assert main(["steps", "new", "word-count", "--name", "Word count"]) == 0
    assert (tmp_path / "word-count" / "step.py").is_file()
    assert main(["steps", "new", "word-count"]) == 1, "not over a folder with files"
    assert main(["steps", "new", "Bad_Id"]) == 2
    assert main(["steps", "test", "word-count", "--sandbox", "off"]) == 0
    assert "2/2 passed" in capsys.readouterr().out
    assert main(["steps", "pack", "word-count", "--sandbox", "off"]) == 0
    packed = tmp_path / "word-count-0.1.0.easystep"
    assert packed.is_file()
    assert main(["steps", "test", str(packed), "--sandbox", "off"]) == 0
    flows = tmp_path / "flows"
    assert main(["steps", "install", str(packed), "--flows", str(flows)]) == 0
    assert (flows / "steps" / "word-count" / "0.1.0" / "step.yaml").is_file()
    assert main(["steps", "install", str(packed), "--flows", str(flows)]) == 0
    assert "Already installed" in capsys.readouterr().out
    assert main(["steps", "list", "--flows", str(flows)]) == 0
    assert "word-count 0.1.0  Word count" in capsys.readouterr().out
    assert main(["steps", "list", "--flows", str(tmp_path / "none")]) == 0
    assert "No custom steps installed" in capsys.readouterr().out
    # A flow next to the steps folder compiles with them, offline.
    (flows / "count.flow.yaml").write_text(
        "version: 1\nname: Count\nsteps:\n"
        "  - {id: input, type: input, settings: {fields: [{name: answer}]}}\n"
        "  - {id: count, type: custom, settings: {package: word-count, version: 0.1.0}}\n"
        "  - {id: output, type: output, settings: {fields: [word_count]}}\n"
        "connections:\n  - {from: input, to: count}\n  - {from: count, to: output}\n",
        encoding="utf-8",
    )
    assert main(["validate", str(flows / "count.flow.yaml")]) == 0
    capsys.readouterr()
    assert (
        main(
            [
                "run",
                str(flows / "count.flow.yaml"),
                "--json",
                '{"answer": "a b c"}',
                "--sandbox",
                "off",
                "-q",
            ]
        )
        == 0
    )
    assert '"word_count": 3' in capsys.readouterr().out


def test_the_cli_refuses_what_it_cant_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("EASYCHAIN_SERVER", raising=False)
    assert main(["steps", "test", "nothing"]) == 1
    assert "no package folder" in capsys.readouterr().err
    starter("word-count").write_folder(tmp_path / "bad")
    (tmp_path / "bad" / "step.py").write_text("def run(data):\n    return {}\n", "utf-8")
    assert main(["steps", "test", "bad"]) == 1
    assert "exactly two arguments" in capsys.readouterr().err
    assert main(["steps", "pack", "bad"]) == 1
    starter("word-count").write_folder(tmp_path / "failing")
    (tmp_path / "failing" / "tests.yaml").write_text(
        "cases:\n- name: Wrong\n  inputs: {answer: a}\n  expect: {output.word_count: 9}\n", "utf-8"
    )
    assert main(["steps", "pack", "failing", "--sandbox", "off"]) == 1
    assert "nothing was packed" in capsys.readouterr().err
    assert main(["steps", "pack", "failing", "--skip-tests", "-o", "x.easystep"]) == 0
    (tmp_path / "failing" / "tests.yaml").write_text("cases: []\n", "utf-8")
    assert main(["steps", "test", "failing"]) == 1
    assert main(["steps", "pack", "failing"]) == 1
    assert "Add test cases" in capsys.readouterr().err
    assert main(["steps", "publish", "failing"]) == 2
    assert "Say which server" in capsys.readouterr().err
    assert main(["steps", "install", "word-count"]) == 2
    assert main(["steps", "install", "word-count@1.0.0"]) == 2
    assert main(["steps", "install", "missing.easystep"]) == 2
    # Installing a file over a different copy of the same version is refused.
    flows = tmp_path / "flows"
    (tmp_path / "a.easystep").write_bytes(starter("word-count").to_zip())
    other = package(code="def run(data, settings):\n    return {}\n")
    (tmp_path / "b.easystep").write_bytes(other.to_zip())
    assert main(["steps", "install", "a.easystep", "--flows", str(flows)]) == 0
    assert main(["steps", "install", "b.easystep", "--flows", str(flows)]) == 1
    assert "A version never changes" in capsys.readouterr().err


# ── the sandbox ──────────────────────────────────────────────────────────────


def _docker() -> bool:
    from easychain.runtime.sandbox import docker_status

    return bool(docker_status(refresh=True)["available"])


@pytest.mark.skipif(not _docker(), reason="Docker (Linux containers) isn't available")
async def test_a_packages_code_runs_in_the_sandbox_with_its_settings(lib: StepLibrary):
    from easychain.runtime.sandbox import SandboxSettings

    code = (
        "import os\n\n\n"
        "def run(data, settings):\n"
        "    return {settings['save_as']: [os.getuid(), settings['greeting'], data['answer']]}\n"
    )
    lib.install(
        StepPackage.from_dict(
            {
                "manifest": {
                    "id": "whoami",
                    "name": "Who am I",
                    "version": "1.0.0",
                    "form": [
                        {"key": "greeting", "label": "Greeting", "kind": "template"},
                        {
                            "key": "save_as",
                            "label": "Save as",
                            "kind": "field_name",
                            "default": "who",
                        },
                    ],
                    "reads": ["answer"],
                    "writes": ["{save_as}"],
                },
                "code": code,
            }
        )
    )
    spec = flow(custom("ask", "whoami", "1.0.0", greeting="Hi {answer}"), out=("who",))
    final, _ = await run_flow(
        spec, {"answer": "Ann"}, RunOptions(sandbox=SandboxSettings(mode="docker"))
    )
    assert final["status"] == "ok", final
    assert final["output"] == {"who": [65534, "Hi Ann", "Ann"]}  # nobody, in a container


def test_a_side_effect_package_runs_once_in_the_typescript_too(lib: StepLibrary):
    lib.install(
        StepPackage.from_dict(
            {
                "manifest": {
                    "id": "send-it",
                    "name": "Send it",
                    "version": "1.0.0",
                    "writes": ["sent"],
                    "side_effect": True,
                },
                "code": "def run(data, settings):\n    return {'sent': True}\n",
                "code_js": "export function run(data, settings) {\n  return { sent: true };\n}\n",
            }
        )
    )
    source = compile_flow_ts(flow(custom("send", "send-it", "1.0.0"), out=("sent",))).source
    assert "return await runOnce(idempotencyKey(), () => runSendIt(data, settings));" in source
