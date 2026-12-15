"""The custom step registry in the run database (Phase 6.2, migration 0012, docs/custom-steps.md).

- A **package** belongs to the workspace that made it; its id is unique on the server. It keeps
  the draft its Editors work on.
- A **version** is frozen when it is published (its Test Set passed, here) or imported from a
  ``.easystep`` file. It never changes.
- A **shared** version is in the server-wide registry: Editors of every workspace can review it
  and install it. Sharing is the owning workspace's Owners' to decide.

Installing writes the version's files next to a workspace's flows (``custom_steps.StepLibrary``);
nothing here is read when a flow runs.
"""

from __future__ import annotations

import time
from typing import Any

import sqlalchemy as sa

from ..custom_steps import StepPackage, version_key
from .db import Database, _row, step_package_versions, step_packages, workspaces


class RegistryError(Exception):
    """A change the registry refuses: ``status`` is the HTTP status to answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


async def get_package(db: Database, package_id: str) -> dict[str, Any] | None:
    async with db.reader.connect() as conn:
        row = (
            await conn.execute(sa.select(step_packages).where(step_packages.c.id == package_id))
        ).first()
    return _row(row)


async def packages_of(db: Database, workspace_id: str) -> list[dict[str, Any]]:
    """The packages a workspace owns, by name."""
    async with db.reader.connect() as conn:
        rows = await conn.execute(
            sa.select(step_packages)
            .where(step_packages.c.workspace_id == workspace_id)
            .order_by(step_packages.c.name, step_packages.c.id)
        )
        return [dict(r._mapping) for r in rows]


async def create_package(
    db: Database, workspace_id: str, package: StepPackage, by: str | None
) -> dict[str, Any]:
    now = time.time()
    async with db._tx() as conn:
        taken = (
            await conn.execute(
                sa.select(step_packages.c.workspace_id).where(step_packages.c.id == package.id)
            )
        ).first()
        if taken is not None:
            where = "this workspace" if taken[0] == workspace_id else "another workspace"
            raise RegistryError(
                409,
                f"A custom step called “{package.id}” already belongs to {where} on this "
                "server. Pick another id.",
            )
        row = {
            "id": package.id,
            "workspace_id": workspace_id,
            "name": package.manifest.name,
            "draft": package.to_dict(),
            "created_by": by,
            "created_at": now,
            "updated_by": by,
            "updated_at": now,
        }
        await conn.execute(step_packages.insert().values(**row))
    return row


async def save_draft(db: Database, package_id: str, package: StepPackage, by: str | None) -> None:
    async with db._tx() as conn:
        await conn.execute(
            step_packages.update()
            .where(step_packages.c.id == package_id)
            .values(
                name=package.manifest.name,
                draft=package.to_dict(),
                updated_by=by,
                updated_at=time.time(),
            )
        )


async def delete_package(db: Database, package_id: str) -> None:
    async with db._tx() as conn:
        await conn.execute(
            step_package_versions.delete().where(step_package_versions.c.package_id == package_id)
        )
        await conn.execute(step_packages.delete().where(step_packages.c.id == package_id))


def _version_row(row: Any, content: bool) -> dict[str, Any]:
    out = dict(row._mapping)
    if not content:
        out.pop("content", None)
    return out


async def versions_of(
    db: Database, package_id: str, *, shared_only: bool = False, content: bool = False
) -> list[dict[str, Any]]:
    """A package's versions, oldest first."""
    query = sa.select(step_package_versions).where(step_package_versions.c.package_id == package_id)
    if shared_only:
        query = query.where(step_package_versions.c.shared.is_(True))
    async with db.reader.connect() as conn:
        rows = [_version_row(r, content) for r in await conn.execute(query)]
    return sorted(rows, key=lambda r: version_key(r["version"]))


async def get_version(db: Database, package_id: str, version: str) -> dict[str, Any] | None:
    async with db.reader.connect() as conn:
        row = (
            await conn.execute(
                sa.select(step_package_versions).where(
                    step_package_versions.c.package_id == package_id,
                    step_package_versions.c.version == version,
                )
            )
        ).first()
    return _row(row)


async def add_version(
    db: Database,
    workspace_id: str,
    package: StepPackage,
    *,
    source: str,
    tests: dict[str, Any] | None,
    by: str | None,
) -> dict[str, Any]:
    """Freeze a version. The same version again is refused, unless it is the very same files
    (an import of a file already here), which changes nothing."""
    checksum = package.checksum()
    async with db._tx() as conn:
        existing = (
            await conn.execute(
                sa.select(step_package_versions.c.checksum).where(
                    step_package_versions.c.package_id == package.id,
                    step_package_versions.c.version == package.version,
                )
            )
        ).first()
        if existing is not None:
            if existing[0] == checksum and source == "imported":
                return {"package_id": package.id, "version": package.version, "added": False}
            raise RegistryError(
                409,
                f"Version {package.version} of {package.id} is already published, and a "
                "version never changes. Give it a new version number (for example "
                f"{next_version(package.version)}).",
            )
        row = {
            "package_id": package.id,
            "version": package.version,
            "workspace_id": workspace_id,
            "content": package.to_dict(),
            "checksum": checksum,
            "source": source,
            "tests": tests,
            "published_by": by,
            "published_at": time.time(),
            "shared": False,
            "shared_by": None,
            "shared_at": None,
        }
        await conn.execute(step_package_versions.insert().values(**row))
    return {"package_id": package.id, "version": package.version, "added": True}


async def set_shared(
    db: Database, package_id: str, version: str, shared: bool, by: str | None
) -> None:
    async with db._tx() as conn:
        await conn.execute(
            step_package_versions.update()
            .where(
                step_package_versions.c.package_id == package_id,
                step_package_versions.c.version == version,
            )
            .values(
                shared=shared,
                shared_by=by if shared else None,
                shared_at=time.time() if shared else None,
            )
        )


async def shared_versions(db: Database) -> list[dict[str, Any]]:
    """Every shared version on the server (the registry)."""
    async with db.reader.connect() as conn:
        rows = await conn.execute(
            sa.select(step_package_versions).where(step_package_versions.c.shared.is_(True))
        )
        found = [dict(r._mapping) for r in rows]
    return sorted(found, key=lambda r: (r["package_id"], version_key(r["version"])))


async def workspace_names(db: Database) -> dict[str, str]:
    async with db.reader.connect() as conn:
        rows = await conn.execute(sa.select(workspaces.c.id, workspaces.c.name))
        return {r[0]: r[1] or r[0] for r in rows}


def next_version(version: str) -> str:
    """The version after this one (its last number up by one)."""
    major, minor, patch = version_key(version)
    return f"{major}.{minor}.{patch + 1}"
