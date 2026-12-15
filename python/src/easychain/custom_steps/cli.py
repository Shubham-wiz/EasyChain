"""``easychain steps``: make, test, pack, publish, install and list custom steps
(docs/custom-steps.md).

A package being written is a folder (``step.yaml``, ``step.py``, ``step.js``, ``tests.yaml``):

    easychain steps new word-count            # a working example in ./word-count
    easychain steps test word-count           # run its Test Set (--target js: the JavaScript)
    easychain steps pack word-count           # word-count-0.1.0.easystep, once its tests pass
    easychain steps publish word-count --server https://… [--share]
    easychain steps install word-count@0.1.0 --server https://…   # into a server's workspace
    easychain steps install word-count-0.1.0.easystep --flows ./flows  # next to local flows
    easychain steps list [--server https://…]
"""

from __future__ import annotations

import argparse
import base64
import os
import sys
from pathlib import Path
from typing import Any

from .library import StepLibrary
from .package import ID_RE, PackageError, StepPackage, starter


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _read(folder: str) -> StepPackage | None:
    path = Path(folder)
    try:
        if path.is_file() and path.suffix == ".easystep":
            return StepPackage.from_zip(path.read_bytes())
        return StepPackage.read_folder(path)
    except FileNotFoundError:
        _err(f"No package in {folder}: it needs step.yaml and step.py.")
    except PackageError as exc:
        _err(str(exc))
        for problem in exc.problems:
            _err(f"  {problem}")
    return None


def _problems(package: StepPackage) -> bool:
    problems = package.problems()
    for problem in problems:
        _err(f"✗ {problem}")
    return bool(problems)


def _flows_folder(args: argparse.Namespace) -> Path:
    home = Path(os.environ.get("EASYCHAIN_HOME") or Path.home() / ".easychain")
    return Path(args.flows or os.environ.get("EASYCHAIN_WORKSPACE") or home / "flows")


def _client(args: argparse.Namespace) -> Any:
    import httpx

    server = args.server or os.environ.get("EASYCHAIN_SERVER")
    key = args.key or os.environ.get("EASYCHAIN_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    if args.workspace:
        headers["X-EasyChain-Workspace"] = args.workspace
    return httpx.Client(base_url=server.rstrip("/"), headers=headers, timeout=300)


def _detail(response: Any) -> str:
    try:
        detail = response.json()
    except ValueError:
        return f"The server answered {response.status_code}."
    if isinstance(detail, dict) and "message" not in detail:
        detail = detail.get("detail")
    if isinstance(detail, dict):
        lines = [str(detail.get("message") or detail)]
        lines += [f"  {p}" for p in detail.get("problems") or []]
        for result in detail.get("results") or []:
            mark = "✓" if result.get("passed") else "✗"
            lines.append(f"{mark} {result.get('name')}")
            lines += [f"    {f}" for f in result.get("failures") or []]
        return "\n".join(lines)
    return str(detail or f"The server answered {response.status_code}.")


def _print_results(results: list[Any]) -> int:
    passed = 0
    for r in results:
        data = r if isinstance(r, dict) else r.to_dict()
        passed += bool(data["passed"])
        print(f"{'✓' if data['passed'] else '✗'} {data['name']}")
        for failure in data.get("failures") or []:
            print(f"    {failure}")
        for note in data.get("skipped") or []:
            print(f"    – {note}")
    print(f"{passed}/{len(results)} passed")
    return 0 if results and passed == len(results) else 1


# ── commands ─────────────────────────────────────────────────────────────────


def cmd_new(args: argparse.Namespace) -> int:
    if not ID_RE.match(args.id):
        _err("A custom step's id is lowercase letters, digits and dashes, like word-count.")
        return 2
    folder = Path(args.dir or ".") / args.id
    if folder.exists() and any(folder.iterdir()):
        _err(f"{folder} already exists and isn't empty.")
        return 1
    starter(args.id, args.name).write_folder(folder)
    print(f"Made {folder}: change step.yaml (its form) and step.py, then")
    print(f"  easychain steps test {folder}")
    return 0


async def _run_tests(package: StepPackage, args: argparse.Namespace) -> list[Any]:
    from ..cli import _sandbox
    from .testing import run_package_tests

    return await run_package_tests(
        package,
        cases=args.case or None,
        sandbox=_sandbox(args),
        target=getattr(args, "target", "python"),
    )


def cmd_test(args: argparse.Namespace) -> int:
    from .. import _platform

    package = _read(args.folder)
    if package is None or _problems(package):
        return 1
    if not package.tests:
        _err("The package has no test cases: add some to tests.yaml.")
        return 1
    try:
        results = _platform.run(_run_tests(package, args))
    except RuntimeError as exc:
        from ..js import JsSetupError

        if not isinstance(exc, JsSetupError):
            raise
        _err(str(exc))
        return 2
    return _print_results(results)


def cmd_pack(args: argparse.Namespace) -> int:
    from .. import _platform

    package = _read(args.folder)
    if package is None or _problems(package):
        return 1
    if not args.skip_tests:
        if not package.tests:
            _err("Add test cases to tests.yaml first (or pack with --skip-tests).")
            return 1
        args.case, args.target = None, "python"
        results = _platform.run(_run_tests(package, args))
        if _print_results(results):
            _err("The tests didn't all pass, so nothing was packed.")
            return 1
    out = Path(args.output or f"{package.id}-{package.version}.easystep")
    out.write_bytes(package.to_zip())
    print(f"Wrote {out}")
    return 0


def _need_server(args: argparse.Namespace) -> bool:
    if args.server or os.environ.get("EASYCHAIN_SERVER"):
        return True
    _err("Say which server: --server https://… (or EASYCHAIN_SERVER)")
    return False


def cmd_publish(args: argparse.Namespace) -> int:
    package = _read(args.folder)
    if package is None or _problems(package):
        return 1
    if not _need_server(args):
        return 2
    with _client(args) as client:
        found = client.get(f"/api/custom-steps/{package.id}")
        if found.status_code == 404:
            made = client.post(
                "/api/custom-steps", json={"id": package.id, "package": package.to_dict()}
            )
            if made.status_code != 201:
                _err(_detail(made))
                return 1
        elif found.status_code != 200:
            _err(_detail(found))
            return 1
        published = client.post(
            f"/api/custom-steps/{package.id}/publish", json={"package": package.to_dict()}
        )
        if published.status_code != 201:
            _err(_detail(published))
            return 1
        tests = published.json()["tests"]
        print(
            f"Published {package.label} ({tests['passed']}/{tests['total']} test cases passed); "
            "it is installed in the workspace."
        )
        if args.share:
            shared = client.post(f"/api/custom-steps/{package.id}/versions/{package.version}/share")
            if shared.status_code != 200:
                _err(_detail(shared))
                return 1
            print("Shared it with every workspace on the server.")
    return 0


def cmd_install(args: argparse.Namespace) -> int:
    target = args.package
    if target.endswith(".easystep"):
        path = Path(target)
        if not path.is_file():
            _err(f"No such file: {target}")
            return 2
        if args.server or os.environ.get("EASYCHAIN_SERVER"):
            data = base64.b64encode(path.read_bytes()).decode("ascii")
            with _client(args) as client:
                done = client.post("/api/custom-steps/import", json={"data": data})
            if done.status_code != 201:
                _err(_detail(done))
                return 1
            print(f"Imported and installed {done.json()['id']} {done.json()['version']}.")
            return 0
        package = _read(target)
        if package is None or _problems(package):
            return 1
        library = StepLibrary(_flows_folder(args) / "steps")
        try:
            added = library.install(package)
        except PackageError as exc:
            _err(str(exc))
            return 1
        where = library.folder / package.id / package.version  # type: ignore[operator]
        print(f"{'Installed' if added else 'Already installed:'} {package.label} in {where}")
        return 0
    package_id, _, version = target.partition("@")
    if not ID_RE.match(package_id) or not version:
        _err("Name the version to install: word-count@1.0.0 (or give a .easystep file).")
        return 2
    if not _need_server(args):
        return 2
    with _client(args) as client:
        done = client.post(f"/api/custom-steps/{package_id}/versions/{version}/install")
    if done.status_code != 200:
        _err(_detail(done))
        return 1
    print(f"Installed {package_id} {version} in the workspace.")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    if args.server or os.environ.get("EASYCHAIN_SERVER"):
        with _client(args) as client:
            shared = client.get("/api/custom-steps/registry")
            here = client.get("/api/custom-steps")
        if shared.status_code != 200 or here.status_code != 200:
            _err(_detail(shared if shared.status_code != 200 else here))
            return 1
        print("Installed in the workspace:")
        for item in here.json()["installed"] or []:
            print(f"  {item['id']} {item['version']}  {item.get('name', '')}")
        print("In the registry:")
        for pkg in shared.json()["packages"]:
            versions = ", ".join(v["version"] for v in pkg["versions"])
            print(f"  {pkg['id']}  {pkg['name']}  ({versions}; from {pkg['workspace_name']})")
        return 0
    library = StepLibrary(_flows_folder(args) / "steps")
    installed = library.installed()
    if not installed:
        print(f"No custom steps installed in {library.folder}.")
        return 0
    for package_id, version in installed:
        package = library.get(package_id, version)
        name = package.manifest.name if package else "(can't be read)"
        print(f"{package_id} {version}  {name}")
    return 0


COMMANDS = {
    "new": cmd_new,
    "test": cmd_test,
    "pack": cmd_pack,
    "publish": cmd_publish,
    "install": cmd_install,
    "list": cmd_list,
}


def cmd_steps(args: argparse.Namespace) -> int:
    return COMMANDS[args.steps_command](args)


def _server_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--server", help="the server's address (or EASYCHAIN_SERVER)")
    p.add_argument("--key", help="a key for scripts, eck_… (or EASYCHAIN_KEY)")
    p.add_argument("--workspace", help="the workspace (a key works in its own)")


def _sandbox_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--sandbox",
        choices=["auto", "docker", "off"],
        help="where the step's code runs: auto (Docker when it's there; the default, or "
        "EASYCHAIN_SANDBOX), docker (always), off (in this process)",
    )


def add_parser(sub: Any) -> None:
    """``easychain steps …`` (called from cli.build_parser)."""
    p = sub.add_parser("steps", help="custom steps: make, test, pack, publish, install, list")
    steps = p.add_subparsers(dest="steps_command", required=True)

    q = steps.add_parser("new", help="make a custom step package folder (a working example)")
    q.add_argument("id", help="its id: lowercase letters, digits and dashes (word-count)")
    q.add_argument("--name", help="its name in the Step library")
    q.add_argument("--dir", help="where to make its folder (default: here)")

    q = steps.add_parser("test", help="run a package's Test Set")
    q.add_argument("folder", help="the package's folder (or a .easystep file)")
    q.add_argument("--case", action="append", help="only this case (by name; repeatable)")
    q.add_argument(
        "--target",
        choices=["python", "js"],
        default="python",
        help="test the Python (default) or the JavaScript (step.js, in Node.js)",
    )
    _sandbox_arg(q)

    q = steps.add_parser("pack", help="pack a package as a .easystep file, once its tests pass")
    q.add_argument("folder", help="the package's folder")
    q.add_argument("-o", "--output", help="the file to write (default: <id>-<version>.easystep)")
    q.add_argument("--skip-tests", action="store_true", help="pack without running the tests")
    _sandbox_arg(q)

    q = steps.add_parser("publish", help="publish a package's version on a server")
    q.add_argument("folder", help="the package's folder (or a .easystep file)")
    q.add_argument(
        "--share", action="store_true", help="and share it with every workspace (Owners)"
    )
    _server_args(q)

    q = steps.add_parser(
        "install", help="install a version: from a server's registry, or a .easystep file"
    )
    q.add_argument("package", help="id@version (from the server's registry) or a .easystep file")
    q.add_argument(
        "--flows",
        help="install a file next to these flows (default: EASYCHAIN_WORKSPACE or "
        "~/.easychain/flows), when no server is given",
    )
    _server_args(q)

    q = steps.add_parser("list", help="the custom steps installed (and a server's registry)")
    q.add_argument("--flows", help="the flows folder (when no server is given)")
    _server_args(q)

    p.set_defaults(func=cmd_steps)
