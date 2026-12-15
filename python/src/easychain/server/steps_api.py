"""The custom steps API (Phase 6.2, docs/custom-steps.md): make a step, test it, publish it,
share it server-wide, and install it into a workspace.

Who may do what:

- **Viewers** see the workspace's custom steps and the server's registry, review a version's
  code, and download a package file.
- **Editors** make and change packages (drafts), run their tests, publish a version (its tests
  must pass), install and remove versions, and import package files.
- **Owners** of the workspace that owns a package share a version with every workspace on the
  server, or stop sharing it. (Sharing puts code in front of other teams: it is the Owner's
  call, as adding people is.)

Installing writes the version's files next to the workspace's flows; nothing runs the package's
code then. Its code runs only in a flow (or its tests), as a Code step's does: in the sandbox
when it is on, with the egress policy.
"""

from __future__ import annotations

import base64
import binascii
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..custom_steps import (
    PackageError,
    StepPackage,
    describe,
    form_diff,
    full,
    starter,
    used_packages,
    version_key,
)
from ..custom_steps.package import ID_RE, MAX_ZIP_BYTES, VERSION_RE
from ..custom_steps.testing import run_package_tests, summary
from ..spec import SpecError
from . import step_registry as registry
from .audit import note
from .auth import principal_of, require
from .network import policy as network_policy
from .spaces import Space, space_of
from .step_registry import RegistryError
from .worker import sandbox_settings


class CreateBody(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=80)
    # A whole package to start from (a copy of another one, say); the starter when left out.
    package: dict[str, Any] | None = None


class _Given(BaseModel):
    # The package as data, or as its files (step.yaml, step.py, step.js, tests.yaml: what the
    # web editor edits).
    package: dict[str, Any] | None = None
    files: dict[str, str] | None = None


class DraftBody(_Given):
    pass


class TestBody(_Given):
    # The package as it is in the editor (not saved yet); the saved draft when left out.
    cases: list[str] | None = None
    target: str = Field(default="python", pattern="^(python|js)$")


class PublishBody(_Given):
    # Save this draft first (what the editor shows), then publish it.
    pass


class FileBody(BaseModel):
    # The .easystep file, base64-encoded (or upload it as the multipart field ``file``).
    data: str = Field(min_length=1, max_length=MAX_ZIP_BYTES * 2)
    install: bool = True


# Paths under /api/custom-steps that aren't packages.
RESERVED_IDS = {"registry", "import"}


def _fail(status: int, message: str, **more: Any) -> HTTPException:
    return HTTPException(status, detail={"message": message, **more})


def _package(data: Any) -> StepPackage:
    try:
        return StepPackage.from_dict(data)
    except PackageError as exc:
        raise _fail(422, str(exc), problems=exc.problems) from None


def _given(body: _Given, saved: Any = None) -> StepPackage:
    """The package a request gives (as data or files), else ``saved`` (the draft)."""
    if body.files is not None:
        try:
            return StepPackage.from_files(body.files)
        except PackageError as exc:
            raise _fail(422, str(exc), problems=exc.problems) from None
    if body.package is not None:
        return _package(body.package)
    if saved is None:
        raise _fail(422, "Send the package (or its files).")
    return _package(saved)


def form_preview(package: StepPackage) -> dict[str, Any]:
    """The step's form as the Step library will show it, with its defaults."""
    return {
        "form": [f.to_form() for f in package.manifest.form],
        "defaults": {"values": package.defaults()},
    }


def _by(request: Request) -> str | None:
    principal = principal_of(request)
    return principal.label if principal is not None else None


def _check_ids(package_id: str, version: str | None = None) -> None:
    if not ID_RE.match(package_id) or (version is not None and not VERSION_RE.match(version)):
        raise _fail(404, "There's no custom step like that.")


def flows_using(space: Space, package_id: str, version: str | None = None) -> list[dict[str, str]]:
    """The workspace's flows with a step from this package (this version, when given)."""
    found = []
    for entry in space.flows.list():
        try:
            spec = space.flows.get(entry["id"])
        except (SpecError, OSError, KeyError):
            continue
        versions = {v for (p, v) in used_packages(spec) if p == package_id}
        if versions and (version is None or version in versions):
            found.append({"id": entry["id"], "name": spec.name, "versions": sorted(versions)})
    return found


async def _read_file(request: Request) -> tuple[bytes, bool]:
    """The uploaded .easystep file (multipart ``file``, or JSON ``data`` in base64)."""
    kind = request.headers.get("content-type", "")
    if kind.startswith("multipart/form-data"):
        form = await request.form()
        upload = form.get("file")
        if upload is None or isinstance(upload, str):
            raise _fail(422, "Upload the .easystep file as `file`.")
        raw = await upload.read(MAX_ZIP_BYTES + 1)
        install = str(form.get("install") or "true").lower() not in ("false", "0", "no")
    else:
        try:
            body = FileBody.model_validate(await request.json())
            raw = base64.b64decode(body.data, validate=True)
        except (ValueError, binascii.Error):
            raise _fail(
                422, "Send the .easystep file as base64 `data`, or upload it as `file`."
            ) from None
        install = body.install
    if len(raw) > MAX_ZIP_BYTES:
        raise _fail(422, f"This file is too big (the most is {MAX_ZIP_BYTES // 1_000_000} MB).")
    return raw, install


def add_custom_step_routes(app: FastAPI) -> None:
    def db() -> Any:
        return app.state.hub.db

    async def _names() -> dict[str, str]:
        return await registry.workspace_names(db())

    async def _own(request: Request, package_id: str) -> dict[str, Any]:
        """A package of this workspace (404 for another's: review its shared versions)."""
        _check_ids(package_id)
        row = await registry.get_package(db(), package_id)
        if row is None or row["workspace_id"] != space_of(request).id:
            raise _fail(404, f"This workspace has no custom step called “{package_id}”.")
        return row

    async def _version(request: Request, package_id: str, version: str) -> StepPackage:
        """A version this workspace may see: its own, a shared one, or one installed here."""
        _check_ids(package_id, version)
        space = space_of(request)
        row = await registry.get_version(db(), package_id, version)
        if row is not None and (row["shared"] or row["workspace_id"] == space.id):
            return _package(row["content"])
        installed = space.steps.get(package_id, version)
        if installed is not None:
            return installed
        raise _fail(404, f"Version {version} of “{package_id}” isn't available to this workspace.")

    async def _test(request: Request, package: StepPackage, body: TestBody | None) -> list[Any]:
        space = space_of(request)
        options = {
            "egress": await network_policy(app),
            "redact": space.vault.values() if space.vault is not None else [],
        }
        sandbox = sandbox_settings(await db().get_setting("sandbox", {}))
        try:
            return await run_package_tests(
                package,
                cases=body.cases if body else None,
                sandbox=sandbox,
                options=options,
                target=body.target if body else "python",
            )
        except Exception as exc:  # a JS export that can't be built, Node.js missing
            raise _fail(422, f"The tests couldn't run: {exc}") from exc

    def _installed(space: Space) -> list[dict[str, Any]]:
        out = []
        for package_id, version in space.steps.installed():
            package = space.steps.get(package_id, version)
            if package is None:
                problem = space.steps.problem(package_id, version) or "Its files can't be read."
                out.append({"id": package_id, "version": version, "problem": problem})
                continue
            out.append(describe(package))
        return out

    # ── reading ──────────────────────────────────────────────────────────────

    @app.get("/api/custom-steps")
    async def list_custom_steps(request: Request) -> dict[str, Any]:
        """This workspace's packages (with their versions) and what is installed here."""
        space = space_of(request)
        packages = []
        for row in await registry.packages_of(db(), space.id):
            draft = row["draft"] or {}
            manifest = draft.get("manifest") or {}
            packages.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "description": manifest.get("description", ""),
                    "icon": manifest.get("icon", "puzzle"),
                    "draft_version": manifest.get("version"),
                    "updated_at": row["updated_at"],
                    "updated_by": row["updated_by"],
                    "versions": await registry.versions_of(db(), row["id"]),
                }
            )
        installed = _installed(space)
        for item in installed:
            item["flows"] = flows_using(space, item["id"], item["version"])
        return {"workspace": space.id, "packages": packages, "installed": installed}

    @app.get("/api/custom-steps/registry")
    async def registry_list(request: Request) -> dict[str, Any]:
        """Every version shared on this server, by package, newest last; and what is
        installed here."""
        space = space_of(request)
        names = await _names()
        found: dict[str, dict[str, Any]] = {}
        for row in await registry.shared_versions(db()):
            package = _package(row.pop("content"))
            entry = found.setdefault(
                row["package_id"],
                {
                    "id": row["package_id"],
                    "workspace": row["workspace_id"],
                    "workspace_name": names.get(row["workspace_id"], row["workspace_id"]),
                    "mine": row["workspace_id"] == space.id,
                    "versions": [],
                },
            )
            entry.update(
                {k: v for k, v in describe(package).items() if k not in ("version", "checksum")}
            )
            entry["versions"].append(
                {
                    **row,
                    "installed": space.steps.get(package.id, package.version) is not None,
                    "has_js": bool(package.code_js.strip()),
                }
            )
        return {"packages": sorted(found.values(), key=lambda p: (p["name"].lower(), p["id"]))}

    @app.get("/api/custom-steps/{package_id}")
    async def get_custom_step(package_id: str, request: Request) -> dict[str, Any]:
        """A package of this workspace: its draft (every file), versions, and the flows here
        that use it."""
        row = await _own(request, package_id)
        draft = _package(row["draft"])
        return {
            "id": row["id"],
            "name": row["name"],
            "package": draft.to_dict(),
            "files": draft.files(),
            "problems": draft.problems(),
            **form_preview(draft),
            "versions": await registry.versions_of(db(), package_id),
            "installed": space_of(request).steps.versions(package_id),
            "flows": flows_using(space_of(request), package_id),
            "created_by": row["created_by"],
            "updated_by": row["updated_by"],
            "updated_at": row["updated_at"],
        }

    @app.get("/api/custom-steps/{package_id}/versions/{version}")
    async def get_version(package_id: str, version: str, request: Request) -> dict[str, Any]:
        """A version, its code included: to review before installing it."""
        package = await _version(request, package_id, version)
        row = await registry.get_version(db(), package_id, version)
        names = await _names()
        space = space_of(request)
        return {
            **full(package),
            "problems": package.problems(),
            "installed": space.steps.get(package_id, version) is not None,
            "flows": flows_using(space, package_id, version),
            "registry": None
            if row is None
            else {
                "workspace": row["workspace_id"],
                "workspace_name": names.get(row["workspace_id"], row["workspace_id"]),
                "mine": row["workspace_id"] == space.id,
                "shared": row["shared"],
                "source": row["source"],
                "tests": row["tests"],
                "published_by": row["published_by"],
                "published_at": row["published_at"],
            },
        }

    @app.get("/api/custom-steps/{package_id}/versions/{version}/file")
    async def download_version(package_id: str, version: str, request: Request) -> Response:
        """The version as a .easystep file (a zip of step.yaml, step.py, step.js, tests.yaml)."""
        package = await _version(request, package_id, version)
        return Response(
            package.to_zip(),
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{package_id}-{version}.easystep"'
            },
        )

    @app.get("/api/custom-steps/{package_id}/diff")
    async def diff_versions(
        package_id: str, request: Request, before: str, after: str
    ) -> dict[str, Any]:
        """What changes for a step moving from one version to another: the form, what it reads
        and writes, the code."""
        old = await _version(request, package_id, before)
        new = await _version(request, package_id, after)
        return form_diff(old, new)

    # ── making and testing ───────────────────────────────────────────────────

    @app.post("/api/custom-steps", status_code=201)
    async def create_custom_step(body: CreateBody, request: Request) -> dict[str, Any]:
        """A new package in this workspace: a working example to change, or the package given."""
        if body.id in RESERVED_IDS:
            raise _fail(422, f"“{body.id}” is a word the custom steps pages use; pick another id.")
        if not ID_RE.match(body.id):
            raise _fail(
                422,
                "A custom step's id is lowercase letters, digits and dashes, starting with a "
                "letter (like word-count).",
            )
        if body.package is not None:
            package = _package(body.package)
            if package.id != body.id:
                raise _fail(422, f"The package's step.yaml says its id is “{package.id}”.")
        else:
            package = starter(body.id, body.name)
        try:
            await registry.create_package(db(), space_of(request).id, package, _by(request))
        except RegistryError as exc:
            raise _fail(exc.status, exc.message) from None
        note(request, package.id, name=package.manifest.name)
        return {"id": package.id, "package": package.to_dict(), "files": package.files()}

    @app.put("/api/custom-steps/{package_id}")
    async def save_custom_step(
        package_id: str, body: DraftBody, request: Request
    ) -> dict[str, Any]:
        """Save the draft. It may still have problems (they come back); publishing checks."""
        await _own(request, package_id)
        package = _given(body)
        if package.id != package_id:
            raise _fail(
                422, f"The id can't change (it is “{package_id}”); make a new step instead."
            )
        await registry.save_draft(db(), package_id, package, _by(request))
        note(request, package_id, version=package.version)
        return {
            "saved": True,
            "problems": package.problems(),
            "files": package.files(),
            "package": package.to_dict(),
            **form_preview(package),
        }

    @app.delete("/api/custom-steps/{package_id}")
    async def delete_custom_step(package_id: str, request: Request) -> dict[str, Any]:
        """Delete the package and its versions from the registry. Workspaces that installed it
        keep their copies; flows using it keep working. One with shared versions needs an Owner."""
        await _own(request, package_id)
        versions = await registry.versions_of(db(), package_id)
        if any(v["shared"] for v in versions):
            require(request, "owner")
        await registry.delete_package(db(), package_id)
        note(request, package_id, versions=len(versions))
        return {"deleted": True}

    @app.post("/api/custom-steps/{package_id}/test")
    async def test_custom_step(package_id: str, body: TestBody, request: Request) -> dict[str, Any]:
        """Run the package's Test Set (the draft as given, or as saved)."""
        row = await _own(request, package_id)
        package = _given(body, row["draft"])
        if package.id != package_id:
            raise _fail(422, f"The package's id should stay “{package_id}”.")
        if problems := package.problems():
            raise _fail(422, "Fix the package's problems before testing it.", problems=problems)
        if not package.tests:
            raise _fail(422, "Add a test case first (in Tests).")
        results = await _test(request, package, body)
        passed = sum(r.passed for r in results)
        note(request, package_id, passed=passed, total=len(results), language=body.target)
        return {
            "results": [r.to_dict() for r in results],
            "passed": passed,
            "total": len(results),
            "target": body.target,
        }

    @app.post("/api/custom-steps/{package_id}/publish", status_code=201)
    async def publish_custom_step(
        package_id: str, body: PublishBody, request: Request
    ) -> dict[str, Any]:
        """Freeze the draft as a version: its tests must pass first. The version is installed in
        this workspace; an Owner can then share it with the server."""
        row = await _own(request, package_id)
        package = _given(body, row["draft"])
        if package.id != package_id:
            raise _fail(422, f"The package's id should stay “{package_id}”.")
        if problems := package.problems():
            raise _fail(422, "Fix the package's problems before publishing it.", problems=problems)
        if not package.tests:
            raise _fail(
                422,
                "Add at least one test case before publishing: a version is published only "
                "when its tests pass.",
            )
        if await registry.get_version(db(), package_id, package.version) is not None:
            raise _fail(
                409,
                f"Version {package.version} is already published, and a version never "
                f"changes. Give this one a new version number (for example "
                f"{registry.next_version(package.version)}).",
                suggestion=registry.next_version(package.version),
            )
        if body.package is not None or body.files is not None:
            await registry.save_draft(db(), package_id, package, _by(request))
        results = await _test(request, package, None)
        failed = [r for r in results if not r.passed]
        if failed:
            raise _fail(
                422,
                f"{len(failed)} of {len(results)} test case(s) failed, so this version wasn't "
                "published. Fix them and publish again.",
                results=[r.to_dict() for r in results],
            )
        space = space_of(request)
        try:
            await registry.add_version(
                db(),
                space.id,
                package,
                source="published",
                tests=summary(results),
                by=_by(request),
            )
            space.steps.install(package)
        except (RegistryError, PackageError) as exc:
            status = exc.status if isinstance(exc, RegistryError) else 409
            raise _fail(status, getattr(exc, "message", str(exc))) from None
        note(request, package_id, version=package.version, tests=len(results))
        return {
            "id": package_id,
            "version": package.version,
            "tests": summary(results),
            "installed": True,
            "next_version": registry.next_version(package.version),
        }

    # ── sharing ──────────────────────────────────────────────────────────────

    async def _share(request: Request, package_id: str, version: str, shared: bool) -> None:
        await _own(request, package_id)
        _check_ids(package_id, version)
        if await registry.get_version(db(), package_id, version) is None:
            raise _fail(404, f"Version {version} of “{package_id}” isn't published.")
        await registry.set_shared(db(), package_id, version, shared, _by(request))
        note(request, package_id, version=version)

    @app.post("/api/custom-steps/{package_id}/versions/{version}/share")
    async def share_version(package_id: str, version: str, request: Request) -> dict[str, Any]:
        """Put the version in the server's registry, for every workspace to install."""
        await _share(request, package_id, version, True)
        return {"shared": True}

    @app.delete("/api/custom-steps/{package_id}/versions/{version}/share")
    async def unshare_version(package_id: str, version: str, request: Request) -> dict[str, Any]:
        """Take it out of the registry. Workspaces that installed it keep their copies."""
        await _share(request, package_id, version, False)
        return {"shared": False}

    # ── installing ───────────────────────────────────────────────────────────

    @app.post("/api/custom-steps/{package_id}/versions/{version}/install")
    async def install_version(package_id: str, version: str, request: Request) -> dict[str, Any]:
        """Install a version from the registry (shared, or this workspace's own): its files are
        written next to the flows. Its code doesn't run now."""
        _check_ids(package_id, version)
        space = space_of(request)
        row = await registry.get_version(db(), package_id, version)
        if row is None or not (row["shared"] or row["workspace_id"] == space.id):
            raise _fail(
                404,
                f"Version {version} of “{package_id}” isn't in the registry for this "
                "workspace (its Owner may not have shared it).",
            )
        package = _package(row["content"])
        try:
            added = space.steps.install(package)
        except PackageError as exc:
            raise _fail(409, str(exc)) from None
        note(request, package_id, version=version, workspace_from=row["workspace_id"])
        return {"installed": True, "added": added, "step": describe(package)}

    @app.delete("/api/custom-steps/{package_id}/versions/{version}/install")
    async def uninstall_version(package_id: str, version: str, request: Request) -> dict[str, Any]:
        """Remove an installed version, unless a flow here uses it."""
        _check_ids(package_id, version)
        space = space_of(request)
        if space.steps.get(package_id, version) is None and not space.steps.problem(
            package_id, version
        ):
            raise _fail(404, f"Version {version} of “{package_id}” isn't installed here.")
        if using := flows_using(space, package_id, version):
            names = ", ".join(f"“{f['name']}”" for f in using[:3])
            raise _fail(
                409,
                f"{len(using)} flow(s) use this version ({names}). Update or remove their "
                "steps first.",
                flows=using,
            )
        space.steps.uninstall(package_id, version)
        note(request, package_id, version=version)
        return {"removed": True}

    # ── files ────────────────────────────────────────────────────────────────

    async def _from_file(request: Request) -> tuple[StepPackage, bool, dict[str, Any]]:
        raw, install = await _read_file(request)
        try:
            package = StepPackage.from_zip(raw)
        except PackageError as exc:
            raise _fail(422, str(exc), problems=exc.problems) from None
        space = space_of(request)
        owner = await registry.get_package(db(), package.id)
        existing = await registry.get_version(db(), package.id, package.version)
        if existing is not None and existing["checksum"] == package.checksum():
            outcome = "same"  # this very version is already in the registry
        elif existing is not None:
            outcome = "conflict"
        elif owner is not None and owner["workspace_id"] != space.id:
            outcome = "owned_elsewhere"
        elif owner is None:
            outcome = "new_package"
        else:
            outcome = "new_version"
        installed = space.steps.get(package.id, package.version)
        if installed is not None and installed.checksum() != package.checksum():
            outcome = "conflict"
        return package, install, {"outcome": outcome, "owner": owner}

    _OUTCOMES = {
        "same": "This version is already in the registry; importing installs it here.",
        "new_package": "A new custom step: it will belong to this workspace.",
        "new_version": "A new version of this workspace's custom step.",
        "owned_elsewhere": "This custom step belongs to another workspace on this server. Ask "
        "its Owner to share the version, then install it from the registry.",
        "conflict": "A different version with this number is already here, and a version "
        "never changes. Ask its author for a new version number.",
    }

    @app.post("/api/custom-steps/import/preview")
    async def import_preview(request: Request) -> dict[str, Any]:
        """What a .easystep file holds (its code, form, reads and writes) and what importing it
        would do, without changing anything or running its code."""
        package, _, found = await _from_file(request)
        return {
            **full(package),
            "problems": package.problems(),
            "outcome": found["outcome"],
            "message": _OUTCOMES[found["outcome"]],
            "can_import": found["outcome"] in ("same", "new_package", "new_version"),
        }

    @app.post("/api/custom-steps/import", status_code=201)
    async def import_file(request: Request) -> dict[str, Any]:
        """Add a .easystep file's version to the registry (owned by this workspace) and install
        it here. Its tests aren't run: the version is marked as imported."""
        package, install, found = await _from_file(request)
        outcome = found["outcome"]
        if outcome in ("owned_elsewhere", "conflict"):
            raise _fail(409, _OUTCOMES[outcome])
        if problems := package.problems():
            raise _fail(
                422, "This package has problems, so it can't be imported.", problems=problems
            )
        space = space_of(request)
        try:
            if found["owner"] is None:
                await registry.create_package(db(), space.id, package, _by(request))
            await registry.add_version(
                db(), space.id, package, source="imported", tests=None, by=_by(request)
            )
            if install:
                space.steps.install(package)
        except RegistryError as exc:
            raise _fail(exc.status, exc.message) from None
        except PackageError as exc:
            raise _fail(409, str(exc)) from None
        note(request, package.id, version=package.version, outcome=outcome)
        return {
            "id": package.id,
            "version": package.version,
            "outcome": outcome,
            "installed": install,
            "step": describe(package),
        }


__all__ = ["add_custom_step_routes", "flows_using", "version_key"]
