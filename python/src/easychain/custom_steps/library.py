"""The custom steps installed in a workspace: package folders next to its flows.

Installing a package version writes it to ``<flows>/steps/<id>/<version>/`` (``step.yaml``,
``step.py``, ``step.js``, ``tests.yaml``), so a flows folder kept in git carries the custom steps
its flows use, and ``easychain compile`` finds them without a server (as it finds Sub-flows and
skills next to the flow). The registry of packages and their published versions is in the
server's database (server/step_registry.py); installing copies a version from there.

Versions are never changed once installed: installing the same version again with other
content is refused, so a flow pinned to a version keeps running the code it was tested with.
"""

from __future__ import annotations

import os
import shutil
import threading
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .package import ID_RE, VERSION_RE, PackageError, StepPackage, version_key


class StepLibrary:
    """A workspace's installed custom steps (a ``steps`` folder), plus packages being tested."""

    def __init__(
        self, folder: Path | None, extra: dict[tuple[str, str], StepPackage] | None = None
    ):
        self.folder = folder
        self.extra = dict(extra or {})
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str], tuple[Any, StepPackage | None]] = {}

    def __repr__(self) -> str:
        return f"StepLibrary({self.folder})"

    def with_package(self, package: StepPackage) -> StepLibrary:
        """This library, with one more package that isn't installed (a draft being tested)."""
        extra = {**self.extra, (package.id, package.version): package}
        return StepLibrary(self.folder, extra)

    def _path(self, package_id: str, version: str) -> Path | None:
        if self.folder is None or not ID_RE.match(package_id) or not VERSION_RE.match(version):
            return None
        return self.folder / package_id / version

    def get(self, package_id: str, version: str) -> StepPackage | None:
        """An installed version (None: not installed, or its files can't be read)."""
        found = self.extra.get((package_id, version))
        if found is not None:
            return found
        path = self._path(package_id, version)
        if path is None:
            return None
        stamp = _stamp(path)
        if stamp is None:
            return None
        key = (package_id, version)
        cached = self._cache.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        try:
            package: StepPackage | None = StepPackage.read_folder(path)
        except (PackageError, OSError, UnicodeDecodeError):
            package = None
        if package is not None and (package.id, package.version) != key:
            package = None  # a folder renamed by hand
        self._cache[key] = (stamp, package)
        return package

    def problem(self, package_id: str, version: str) -> str | None:
        """Why an installed version can't be read (None: it can, or it isn't installed)."""
        path = self._path(package_id, version)
        if path is None or (package_id, version) in self.extra or not path.is_dir():
            return None
        try:
            package = StepPackage.read_folder(path)
        except PackageError as exc:
            return " ".join([str(exc), *exc.problems])
        except (OSError, UnicodeDecodeError) as exc:
            return f"Its files can't be read: {exc}"
        if (package.id, package.version) != (package_id, version):
            return f"Its step.yaml says {package.id} {package.version}, not {package_id} {version}."
        return None

    def versions(self, package_id: str) -> list[str]:
        """The installed versions of a package, oldest first."""
        found = {v for (p, v) in self.extra if p == package_id}
        if self.folder is not None and ID_RE.match(package_id):
            folder = self.folder / package_id
            if folder.is_dir():
                found |= {
                    child.name
                    for child in folder.iterdir()
                    if child.is_dir() and VERSION_RE.match(child.name)
                }
        return sorted(found, key=version_key)

    def installed(self) -> list[tuple[str, str]]:
        """(package id, version) of everything installed, by id then version."""
        out: set[tuple[str, str]] = set()
        if self.folder is not None and self.folder.is_dir():
            for folder in self.folder.iterdir():
                if folder.is_dir() and ID_RE.match(folder.name):
                    out |= {(folder.name, v) for v in self.versions(folder.name)}
        return sorted(out, key=lambda pv: (pv[0], version_key(pv[1])))

    def packages(self) -> list[StepPackage]:
        return [p for pv in self.installed() if (p := self.get(*pv)) is not None]

    def install(self, package: StepPackage) -> bool:
        """Write a version into the folder. False: it was already there, the same. A version
        already there with other content is refused (versions never change)."""
        path = self._path(package.id, package.version)
        if path is None:
            raise PackageError("This Easy Chain has no workspace folder to install steps in.")
        with self._lock:
            existing = self.get(package.id, package.version) if path.is_dir() else None
            if existing is not None:
                if existing.checksum() == package.checksum():
                    return False
                raise PackageError(
                    f"Version {package.version} of {package.id} is already installed here, with "
                    "other code. A version never changes: give the package a new version "
                    "number to install it."
                )
            tmp = path.with_name(f".{package.version}.installing")
            shutil.rmtree(tmp, ignore_errors=True)
            package.write_folder(tmp)
            shutil.rmtree(path, ignore_errors=True)
            tmp.replace(path)
            self._cache.pop((package.id, package.version), None)
        return True

    def uninstall(self, package_id: str, version: str) -> bool:
        path = self._path(package_id, version)
        if path is None or not path.is_dir():
            return False
        with self._lock:
            shutil.rmtree(path)
            self._cache.pop((package_id, version), None)
            parent = path.parent
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        return True


def _stamp(path: Path) -> Any:
    """What changes when an installed version's files change (None: it isn't there)."""
    try:
        entries = [(p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in path.iterdir()]
    except OSError:
        return None
    return tuple(sorted(entries))


def used_packages(spec: Any) -> list[tuple[str, str]]:
    """(package id, version) of the custom steps a flow uses."""
    return sorted(
        {(s.settings.package, s.settings.version) for s in spec.steps if s.type == "custom"}
    )


def steps_key(spec: Any) -> str:
    """What a flow's custom steps are now: part of the compile cache's key, so a package
    installed afresh compiles the flow again."""
    lib = library()
    parts = []
    for package_id, version in used_packages(spec):
        package = lib.get(package_id, version)
        parts.append(f"{package_id}@{version}:{package.checksum() if package else '-'}")
    return "|".join(parts)


# ── the library of the work in hand ──────────────────────────────────────────

_library: StepLibrary | None = None
# A workspace's library (set with the workspace, server/spaces.py); wins over ``_library``.
_here: ContextVar[StepLibrary | None] = ContextVar("easychain_steps", default=None)


def default_folder() -> Path:
    home = Path(os.environ.get("EASYCHAIN_HOME") or Path.home() / ".easychain")
    return Path(os.environ.get("EASYCHAIN_WORKSPACE") or home / "flows") / "steps"


def library() -> StepLibrary:
    """The custom steps of the work in hand (its workspace's), else the process's
    (``use_library``: the CLI sets the flow file's folder), else the default workspace's."""
    return _here.get() or _library or StepLibrary(default_folder())


def use_library_here(lib: StepLibrary | None) -> Any:
    """The library for the current request, run or test only (a context variable)."""
    return _here.set(lib)


def reset_library_here(token: Any) -> None:
    _here.reset(token)


def use_library(lib: StepLibrary | None) -> None:
    """Make ``lib`` the library flows are checked and compiled with (None: the default)."""
    global _library
    _library = lib


def describe(package: StepPackage) -> dict[str, Any]:
    """A short summary of a package, for lists."""
    m = package.manifest
    return {
        "id": m.id,
        "name": m.name,
        "version": m.version,
        "description": m.description,
        "icon": m.icon,
        "category": m.category,
        "author": m.author,
        "reads": m.reads,
        "writes": m.writes,
        "network": m.network,
        "side_effect": m.side_effect,
        "requirements": m.requirements,
        "has_js": bool(package.code_js.strip()),
        "checksum": package.checksum(),
    }


def full(package: StepPackage) -> dict[str, Any]:
    """Everything about a package, for review before installing: its code included."""
    return {**describe(package), "package": package.to_dict(), "files": package.files()}


__all__ = [
    "StepLibrary",
    "describe",
    "full",
    "library",
    "reset_library_here",
    "steps_key",
    "use_library",
    "use_library_here",
    "used_packages",
]
