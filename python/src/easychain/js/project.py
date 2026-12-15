"""Build a flow's LangGraph.js export so Easy Chain can run it (``easychain test --target js``).

The npm packages are installed once, into a cache folder named after the pinned versions, and
each export is built in a folder inside it: Node and TypeScript find the packages by looking in
the folders above, so a second Test Set run needs no download. The cache is
``EASYCHAIN_JS_CACHE``, or ``easychain/js`` in the system's cache folder.

Building runs TypeScript's compiler (``tsc``) over the export, so a run also checks that the
generated code type-checks.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import _platform
from ..compiler.analysis import Resolver
from ..compiler.ts import CompiledTs, compile_flow_ts
from ..compiler.ts.packages import DEV_OPTIONAL, OPTIONAL, STAND_IN_PACKAGE
from ..spec import FlowSpec

ASSETS = Path(__file__).parent / "assets"
MIN_NODE = 22
_INSTALL_TIMEOUT = 900


class JsSetupError(RuntimeError):
    """Node.js or npm is missing, a download failed, or the export didn't build."""


def node_version() -> tuple[int, int] | None:
    """Node.js's version (major, minor), or None when it isn't installed."""
    node = shutil.which("node")
    if node is None:
        return None
    try:
        out = subprocess.run(
            [node, "--version"], capture_output=True, text=True, timeout=30, encoding="utf-8"
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.match(r"v(\d+)\.(\d+)", out.strip())
    return (int(found.group(1)), int(found.group(2))) if found else None


def check_node() -> None:
    """Raise JsSetupError, saying what to do, unless Node.js 22 or newer is installed."""
    version = node_version()
    if version is None:
        raise JsSetupError(
            "Running a flow as LangGraph.js needs Node.js 22 or newer, and it isn't installed "
            "(no `node` on the PATH). Install it from https://nodejs.org and try again."
        )
    if version[0] < MIN_NODE:
        raise JsSetupError(
            f"Running a flow as LangGraph.js needs Node.js {MIN_NODE} or newer; this is "
            f"{version[0]}.{version[1]}. Install a newer one from https://nodejs.org."
        )


def cache_root() -> Path:
    custom = os.environ.get("EASYCHAIN_JS_CACHE")
    return Path(custom) if custom else _platform.cache_dir() / "js"


def packages_for(compiled: CompiledTs) -> dict[str, str]:
    """Everything a run of this export may load: its own packages, the optional ones (so one
    download serves every flow) and the stand-in AI's chat model."""
    packages = {**compiled.dependencies, **compiled.dev_dependencies, **OPTIONAL, **DEV_OPTIONAL}
    packages.setdefault(STAND_IN_PACKAGE[0], STAND_IN_PACKAGE[1])
    return dict(sorted(packages.items()))


def _run(command: list[str], cwd: Path, timeout: float, what: str) -> None:
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise JsSetupError(f"Couldn't start {command[0]} to {what}: {exc}.") from exc
    except subprocess.TimeoutExpired as exc:
        raise JsSetupError(f"{what.capitalize()} took longer than {int(timeout)} s.") from exc
    if result.returncode != 0:
        output = (result.stdout + "\n" + result.stderr).strip()
        raise JsSetupError(f"Couldn't {what}:\n{output[-4000:]}")


def ensure_packages(packages: dict[str, str]) -> Path:
    """The cache folder with these packages installed (installed now when they aren't)."""
    key = hashlib.sha256(json.dumps(packages, sort_keys=True).encode()).hexdigest()[:16]
    folder = cache_root() / key
    ready = folder / ".easychain-ready"
    if ready.exists():
        return folder
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / ".easychain-installing"
    deadline = time.monotonic() + _INSTALL_TIMEOUT
    while True:
        try:
            handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            # Another process is installing the same packages; wait for it.
            if ready.exists():
                return folder
            if time.monotonic() > deadline or time.time() - lock.stat().st_mtime > _INSTALL_TIMEOUT:
                lock.unlink(missing_ok=True)  # left behind by an install that was cut off
                continue
            time.sleep(1)
    try:
        if ready.exists():
            return folder
        manifest = {
            "name": "easychain-langgraphjs-runs",
            "private": True,
            "type": "module",
            "description": "npm packages for running flows exported to LangGraph.js (a cache).",
            "dependencies": packages,
        }
        (folder / "package.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        _run(
            [*_platform.npm_command(), "install", "--no-audit", "--no-fund", "--loglevel=error"],
            folder,
            _INSTALL_TIMEOUT,
            "install the LangGraph.js packages with npm",
        )
        ready.write_text(json.dumps(packages, indent=2), encoding="utf-8", newline="\n")
    finally:
        os.close(handle)
        lock.unlink(missing_ok=True)
    return folder


@dataclass
class JsProject:
    """A flow exported to LangGraph.js and built (``tsc``), ready for ``JsRunner``."""

    folder: Path
    compiled: CompiledTs
    # dist/<module>.js: what the runner imports.
    module: Path

    @property
    def dist(self) -> Path:
        return self.folder / "dist"

    def remove(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


def build_project(
    spec: FlowSpec, resolve: Resolver | None = None, flow_id: str | None = None
) -> JsProject:
    """Export the flow to a new folder in the package cache and build it. Raises CompileError
    when the flow can't be exported, and JsSetupError when Node.js is missing or the build
    fails."""
    from ..export import export_files_js

    compiled = compile_flow_ts(spec, resolve=resolve, flow_id=flow_id)
    check_node()
    root = ensure_packages(packages_for(compiled))
    folder = root / "runs" / f"{compiled.module_name}-{uuid.uuid4().hex[:8]}"
    files: dict[str, Any] = export_files_js(spec, resolve, flow_id)
    for name, content in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
    helper = folder / ".easychain"
    helper.mkdir()
    for asset in ASSETS.glob("*.mjs"):
        shutil.copyfile(asset, helper / asset.name)
    tsc = root / "node_modules" / "typescript" / "bin" / "tsc"
    try:
        _run(
            [shutil.which("node") or "node", str(tsc), "-p", str(folder)],
            folder,
            300,
            "build the LangGraph.js export (TypeScript found problems in the generated code)",
        )
    except JsSetupError:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return JsProject(folder, compiled, folder / "dist" / f"{compiled.module_name}.js")
