"""Flows edited together (Phase 6.4, docs/collaboration.md).

While people have a flow open, the server keeps a **room** for it: the flow as a shared Yjs
document (``collab/model.py``), who is in it, and where each of them is. Each browser connects
to ``/api/flows/{flow_id}/live`` (a WebSocket) and sends its changes as Yjs updates; the room
applies them, keeps them in the database, and passes them on to everyone else in the flow.

- **Every change is kept, in order** (``collab_updates``), under a per-room lock, so every API
  server builds the same document from the same rows. On Postgres a NOTIFY tells the other
  servers at once (``listen.py``); they also look every second, which is all SQLite has.
  Who is where (a person's selected steps and pointer) is never stored: it travels in the
  NOTIFY itself.
- **The flow file stays the source of truth.** A room is started from the file. Shortly after
  changes stop (or every few seconds while they don't), one server writes the document back
  to the file, as a normal save: checked, a new version, and (per person and flow every few
  minutes, as before) a ``flow.save`` entry in the audit log naming who contributed. The room
  row says how far the file has caught up, so only one server writes each change.
- **A file changed outside the app** (a git pull, the CLI, an editor) is noticed (the room
  looks at the file every few seconds and before every save) and brought into the document
  as a change from what Easy Chain last wrote, so nobody's edits are lost and nobody
  overwrites the file without reading it first. A file that can't be read isn't overwritten:
  saving waits, and everyone is told, until it is fixed.
- **Changes made by the server** (a save from an editor that isn't live, a suggestion from
  "Improve these instructions") go through the room too, so people in the flow see them at
  once and nothing they typed is overwritten.
- **Read-only roles** (Viewers and Runners) join, see everyone's changes live and show where
  they are; a change from them is refused.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import math
import re
import secrets
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from fastapi import WebSocket, WebSocketDisconnect

from .. import current_workspace as context
from ..collab import model
from ..spec import SpecError, dumps_spec, loads_spec, parse_spec, spec_json
from .audit import SAVE_EVERY, _who
from .auth import LOCAL_OWNER, ROLE_LABELS, Principal
from .db import COLLAB_CHANNEL, Database, collab_rooms, collab_updates
from .store import FlowNotFound

log = logging.getLogger("easychain.rooms")

# Catch up with other servers at least this often (seconds); a NOTIFY wakes it sooner.
POLL = 1.0
# Write the file this long after the last change, or at most this long after the first one.
QUIET = 0.6
MAX_WAIT = 4.0
# Changes another server took and hasn't written after this long: write them here.
STALE = 10.0
# Look at the flow file this often while someone is in the flow.
WATCH = 2.0
# Keep a room this long after the last person leaves (someone reloading comes straight back).
LINGER = 30.0
# Merge the changes already in the file into one row once there are this many.
COMPACT_AFTER = 200
# Someone who hasn't said where they are for this long has gone (a server that stopped).
GONE = 35.0
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
STEP_RE = re.compile(r"^[a-z][a-z0-9_]{0,99}$")
MAX_SELECTED = 50
# Postgres NOTIFY payloads must stay under 8000 bytes.
NOTE_LIMIT = 7000
# A browser this far behind is disconnected (it reconnects and catches up in one go).
QUEUE_LIMIT = 2000
# Postgres advisory lock (two-key form): one room's changes are written one at a time.
COLLAB_LOCK = 0x434F4C4C  # "COLL"
# Colours for people, each dark enough for white initials (WCAG AA).
COLOURS = (
    "#2563eb",
    "#be185d",
    "#047857",
    "#b45309",
    "#7c3aed",
    "#dc2626",
    "#0e7490",
    "#4d7c0f",
)
FILE_CHANGED = (
    "The flow file was changed outside Easy Chain (for example by a git pull). Its changes are "
    "in the editor now, merged with everyone's edits."
)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: Any) -> bytes:
    if not isinstance(text, str):
        raise ValueError("not base64 text")
    return base64.b64decode(text.encode("ascii"), validate=True)


def _changes(doc: Any, update: bytes) -> bool:
    """Apply an update; False if the document had all of it already."""
    found: list[bytes] = []
    subscription = doc.observe(lambda event: found.append(event.update))
    try:
        doc.apply_update(update)
    finally:
        doc.unobserve(subscription)
    return bool(found)


def _room_key(workspace: str, flow_id: str) -> int:
    """A 32-bit number for the room (the second key of its advisory lock)."""
    digest = hashlib.sha256(f"{workspace}/{flow_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big", signed=True)


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def initials(name: str) -> str:
    """ "Ann Lee" → "AL"; "rita@example.com" → "R"."""
    words = re.findall(r"[^\W_]+", name.split("@")[0]) or ["?"]
    return "".join(w[0] for w in words[:2]).upper()


def person_of(principal: Principal, session_id: str) -> dict[str, Any]:
    """How someone shows to the others in a flow (decided here, so nobody can pose as someone
    else)."""
    name = principal.name or principal.email or "Local user"
    key = principal.user_id or session_id
    colour = COLOURS[int(hashlib.sha256(key.encode()).hexdigest(), 16) % len(COLOURS)]
    return {
        "name": name,
        "initials": initials(name),
        "colour": colour,
        "role": ROLE_LABELS.get(principal.role, principal.role),
        "id": principal.user_id,
    }


def _clean_presence(message: dict[str, Any]) -> dict[str, Any]:
    selected = [s for s in (message.get("selected") or [])[:MAX_SELECTED] if isinstance(s, str)]
    pointer = message.get("pointer")
    point = None
    if isinstance(pointer, dict):
        x, y = pointer.get("x"), pointer.get("y")
        numbers = isinstance(x, int | float) and isinstance(y, int | float)
        if numbers and math.isfinite(x) and math.isfinite(y):
            point = {"x": round(float(x), 1), "y": round(float(y), 1)}
    return {"selected": [s for s in selected if STEP_RE.match(s)], "pointer": point}


# ── the database side ───────────────────────────────────────────────────────


class RoomStore:
    """The ``collab_rooms`` and ``collab_updates`` tables."""

    def __init__(self, db: Database):
        self.db = db

    @contextlib.asynccontextmanager
    async def locked(self, workspace: str, flow_id: str) -> Any:
        """A write transaction holding the room's lock (SQLite: its one writer)."""
        async with self.db._tx() as conn:
            if self.db.dialect == "postgresql":
                await conn.execute(
                    sa.text("SELECT pg_advisory_xact_lock(:a, :b)"),
                    {"a": COLLAB_LOCK, "b": _room_key(workspace, flow_id)},
                )
            yield conn

    @staticmethod
    def _room(workspace: str, flow_id: str) -> Any:
        return sa.and_(collab_rooms.c.workspace_id == workspace, collab_rooms.c.flow_id == flow_id)

    @staticmethod
    def _updates(workspace: str, flow_id: str) -> Any:
        return sa.and_(
            collab_updates.c.workspace_id == workspace, collab_updates.c.flow_id == flow_id
        )

    async def row(self, workspace: str, flow_id: str, conn: Any = None) -> dict[str, Any] | None:
        query = sa.select(collab_rooms).where(self._room(workspace, flow_id))
        if conn is not None:
            found = (await conn.execute(query)).first()
        else:
            async with self.db.reader.connect() as reader:
                found = (await reader.execute(query)).first()
        return dict(found._mapping) if found is not None else None

    async def updates(
        self, workspace: str, flow_id: str, after: int = 0, conn: Any = None
    ) -> list[dict[str, Any]]:
        query = (
            sa.select(collab_updates)
            .where(self._updates(workspace, flow_id), collab_updates.c.id > after)
            .order_by(collab_updates.c.id)
        )
        if conn is not None:
            return [dict(r._mapping) for r in await conn.execute(query)]
        async with self.db.reader.connect() as reader:
            return [dict(r._mapping) for r in await reader.execute(query)]

    async def last_id(self, workspace: str, flow_id: str, conn: Any) -> int:
        found = await conn.execute(
            sa.select(sa.func.max(collab_updates.c.id)).where(self._updates(workspace, flow_id))
        )
        return int(found.scalar() or 0)

    async def insert(
        self,
        conn: Any,
        workspace: str,
        flow_id: str,
        data: bytes,
        kind: str,
        *,
        session: str | None = None,
        who: dict[str, Any] | None = None,
    ) -> int:
        who = who or {}
        done = await conn.execute(
            collab_updates.insert().values(
                workspace_id=workspace,
                flow_id=flow_id,
                data=data,
                kind=kind,
                session=session,
                actor_id=who.get("actor_id"),
                actor=who.get("actor"),
                via=who.get("via"),
                created_at=time.time(),
            )
        )
        await self.db._wake(conn, COLLAB_CHANNEL, self.note_text("u", workspace, flow_id))
        return int(done.inserted_primary_key[0])

    # The process's id, so it ignores its own notes (set by Rooms).
    process = ""

    def note_text(self, kind: str, workspace: str, flow_id: str, **more: Any) -> str:
        return json.dumps(
            {"p": self.process, "k": kind, "w": workspace, "f": flow_id, **more},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    async def create(self, workspace: str, flow_id: str, seed: bytes, text: str) -> None:
        """Start a room from the flow file (nothing, if another server just did)."""
        async with self.locked(workspace, flow_id) as conn:
            if await self.row(workspace, flow_id, conn) is not None:
                return
            # Rows left from a flow of the same name that was deleted outside the app.
            await conn.execute(collab_updates.delete().where(self._updates(workspace, flow_id)))
            seed_id = await self.insert(conn, workspace, flow_id, seed, "seed")
            now = time.time()
            await conn.execute(
                collab_rooms.insert().values(
                    workspace_id=workspace,
                    flow_id=flow_id,
                    saved_upto=seed_id,
                    saved_hash=_hash(text),
                    saved_text=text,
                    audit_marks={},
                    created_at=now,
                    updated_at=now,
                )
            )

    async def mark(self, conn: Any, workspace: str, flow_id: str, **values: Any) -> None:
        await conn.execute(
            collab_rooms.update()
            .where(self._room(workspace, flow_id))
            .values(updated_at=time.time(), **values)
        )

    async def contributors(
        self, conn: Any, workspace: str, flow_id: str, after: int, upto: int
    ) -> list[dict[str, Any]]:
        """Who made the edits in ``(after, upto]``, in the order they first did."""
        rows = await conn.execute(
            sa.select(collab_updates.c.actor_id, collab_updates.c.actor, collab_updates.c.via)
            .where(
                self._updates(workspace, flow_id),
                collab_updates.c.kind == "edit",
                collab_updates.c.id > after,
                collab_updates.c.id <= upto,
            )
            .order_by(collab_updates.c.id)
        )
        seen: dict[str, dict[str, Any]] = {}
        for actor_id, actor, via in rows:
            key = actor_id or f"{via}:{actor}"
            seen.setdefault(key, {"key": key, "actor_id": actor_id, "actor": actor, "via": via})
        return list(seen.values())

    async def compact(self, workspace: str, flow_id: str) -> int:
        """Merge the rows already written to the file into one (the newest of them keeps its
        id, so a server reading after any of them still gets everything). How many went."""
        async with self.locked(workspace, flow_id) as conn:
            row = await self.row(workspace, flow_id, conn)
            if row is None:
                return 0
            upto = int(row["saved_upto"] or 0)
            rows = (
                await conn.execute(
                    sa.select(collab_updates.c.id, collab_updates.c.data)
                    .where(self._updates(workspace, flow_id), collab_updates.c.id <= upto)
                    .order_by(collab_updates.c.id)
                )
            ).all()
            if len(rows) < 2:
                return 0
            doc = model.new_doc()
            for _, data in rows:
                doc.apply_update(data)
            last = rows[-1][0]
            await conn.execute(
                collab_updates.update()
                .where(collab_updates.c.id == last)
                .values(data=doc.get_update(), kind="snapshot", session=None)
            )
            await conn.execute(
                collab_updates.delete().where(
                    self._updates(workspace, flow_id), collab_updates.c.id < last
                )
            )
            return len(rows) - 1

    async def count(self, workspace: str, flow_id: str, upto: int) -> int:
        async with self.db.reader.connect() as conn:
            found = await conn.execute(
                sa.select(sa.func.count())
                .select_from(collab_updates)
                .where(self._updates(workspace, flow_id), collab_updates.c.id <= upto)
            )
            return int(found.scalar() or 0)

    async def forget(self, workspace: str, flow_id: str) -> None:
        async with self.locked(workspace, flow_id) as conn:
            await conn.execute(collab_updates.delete().where(self._updates(workspace, flow_id)))
            await conn.execute(collab_rooms.delete().where(self._room(workspace, flow_id)))

    async def notify(self, payload: str) -> None:
        """Tell the other servers something nobody needs to keep (Postgres only)."""
        if self.db.dialect != "postgresql" or len(payload.encode("utf-8")) > NOTE_LIMIT:
            return
        try:
            async with self.db.engine.begin() as conn:
                await conn.execute(
                    sa.text("SELECT pg_notify(:c, :p)"), {"c": COLLAB_CHANNEL, "p": payload}
                )
        except Exception as exc:  # presence is best effort
            log.debug("Couldn't tell the other servers: %s", exc)


# ── one flow's room in this process ──────────────────────────────────────────


@dataclass
class Session:
    """One browser tab in a flow."""

    id: str
    principal: Principal
    person: dict[str, Any]
    can_edit: bool
    can_comment: bool
    queue: asyncio.Queue[str | None] = field(default_factory=asyncio.Queue)
    presence: dict[str, Any] = field(default_factory=lambda: {"selected": [], "pointer": None})
    gone: bool = False

    def put(self, text: str) -> None:
        if self.gone:
            return
        if self.queue.qsize() > QUEUE_LIMIT:
            self.gone = True
            self.queue.put_nowait(None)  # the writer closes the socket
            return
        self.queue.put_nowait(text)

    def presence_message(self) -> dict[str, Any]:
        return {"t": "presence", "s": self.id, "person": self.person, **self.presence}


class Room:
    def __init__(
        self,
        workspace: str,
        flow_id: str,
        space: Any,
        doc: Any,
        last_id: int,
        row: dict[str, Any],
    ):
        self.workspace, self.flow_id, self.space = workspace, flow_id, space
        self.doc = doc
        self.last_id = last_id
        self.saved_upto = int(row["saved_upto"] or 0)
        self.saved_hash = row["saved_hash"]
        self.lock = asyncio.Lock()
        self.sessions: dict[str, Session] = {}
        # people in this flow on other servers: session id → (their presence message, when)
        self.remote: dict[str, tuple[dict[str, Any], float]] = {}
        self.dirty = asyncio.Event()
        self.wake = asyncio.Event()
        self.tasks: list[asyncio.Task[Any]] = []
        self.closer: asyncio.TimerHandle | None = None
        self.closed = False
        self.problem: dict[str, Any] | None = None
        self.file_stat: tuple[int, int] | None = None
        self.unsaved_seen: float | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.workspace, self.flow_id)

    def send(self, message: dict[str, Any], exclude: str | None = None) -> None:
        text = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        for session in list(self.sessions.values()):
            if session.id != exclude:
                session.put(text)

    def people(self, but: str | None = None) -> list[dict[str, Any]]:
        here = [s.presence_message() for s in self.sessions.values() if s.id != but]
        there = [msg for msg, _ in self.remote.values()]
        return here + there


# ── all rooms of this process ────────────────────────────────────────────────


class Rooms:
    def __init__(self, hub: Any):
        self.hub = hub
        self.db: Database = hub.db
        self.store = RoomStore(hub.db)
        self.process = self.store.process = secrets.token_hex(6)
        self._rooms: dict[tuple[str, str], Room] = {}
        self._opening: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
        hub.bus.collab.append(self._heard)

    # ── opening and closing ──────────────────────────────────────────────

    def get(self, flow_id: str) -> Room | None:
        room = self._rooms.get((context.current(), flow_id))
        return room if room is not None and not room.closed else None

    async def open(self, flow_id: str) -> Room:
        """The flow's room, started from its file if nobody has it open (FlowNotFound, or
        SpecError for a file that can't be read when there's no room to start from)."""
        workspace = context.current()
        key = (workspace, flow_id)
        room = self._rooms.get(key)
        if room is not None and not room.closed:
            self._stay(room)
            return room
        async with self._opening[key]:
            room = self._rooms.get(key)
            if room is None or room.closed:
                room = await self._load(workspace, flow_id)
                self._rooms[key] = room
                room.tasks = [
                    asyncio.create_task(self._pump(room), name=f"room-pump-{flow_id}"),
                    asyncio.create_task(self._saver(room), name=f"room-save-{flow_id}"),
                ]
                fresh = True
            else:
                fresh = False
        self._stay(room)
        if fresh:
            disk = _read(room.space.flows.path(flow_id))
            if disk is not None and _hash(disk) != room.saved_hash:
                async with room.lock:
                    await self._absorb(room, disk)
            if room.last_id > room.saved_upto:
                room.dirty.set()
            if not room.sessions:
                self._close_later(room)
        return room

    async def _load(self, workspace: str, flow_id: str) -> Room:
        space = self.hub.spaces.get(workspace)
        path = space.flows.path(flow_id)
        disk = await asyncio.to_thread(_read, path)
        if disk is None:
            raise FlowNotFound(flow_id)
        if await self.store.row(workspace, flow_id) is None:
            seed = model.new_doc()
            model.seed(seed, spec_json(loads_spec(disk)))
            await self.store.create(workspace, flow_id, seed.get_update(), disk)
        rows = await self.store.updates(workspace, flow_id)
        doc = model.new_doc()
        for row in rows:
            doc.apply_update(row["data"])
        found = await self.store.row(workspace, flow_id)
        if found is None:  # forgotten while it opened
            raise FlowNotFound(flow_id)
        room = Room(workspace, flow_id, space, doc, rows[-1]["id"] if rows else 0, found)
        with contextlib.suppress(OSError):
            stat = path.stat()
            room.file_stat = (stat.st_mtime_ns, stat.st_size)
        return room

    def _stay(self, room: Room) -> None:
        if room.closer is not None:
            room.closer.cancel()
            room.closer = None

    def _close_later(self, room: Room) -> None:
        self._stay(room)
        loop = asyncio.get_running_loop()
        room.closer = loop.call_later(
            LINGER, lambda: asyncio.ensure_future(self._close_if_empty(room))
        )

    async def _close_if_empty(self, room: Room) -> None:
        if room.sessions or room.closed:
            return
        await self._close(room)

    async def _close(self, room: Room, save: bool = True) -> None:
        room.closed = True
        self._stay(room)
        if self._rooms.get(room.key) is room:
            del self._rooms[room.key]
        for task in room.tasks:
            task.cancel()
        for task in room.tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if save:
            try:
                with self.hub.spaces.enter(room.workspace):
                    async with room.lock:
                        if room.last_id > room.saved_upto or room.dirty.is_set():
                            await self._save(room)
                    await self._compact(room)
            except Exception:
                log.exception("Couldn't save flow %s on closing it", room.flow_id)
        for session in list(room.sessions.values()):
            session.gone = True
            session.queue.put_nowait(None)

    async def aclose(self) -> None:
        """The server is stopping: write what isn't in the files yet."""
        for room in list(self._rooms.values()):
            await self._close(room)

    async def forget(self, flow_id: str, message: str | None = None) -> None:
        """The flow was deleted (or made anew): drop its room and its kept changes."""
        workspace = context.current()
        room = self._rooms.get((workspace, flow_id))
        if room is not None:
            if message:
                room.send({"t": "deleted", "message": message})
            await self._close(room, save=False)
        await self.store.forget(workspace, flow_id)
        if message:
            await self.store.notify(self.store.note_text("d", workspace, flow_id, m=message))

    # ── keeping up with other servers ────────────────────────────────────

    def _heard(self, payload: str) -> None:
        try:
            note = json.loads(payload)
        except ValueError:
            return
        if not isinstance(note, dict) or note.get("p") == self.process:
            return
        room = self._rooms.get((note.get("w"), note.get("f")))  # type: ignore[arg-type]
        if room is None or room.closed:
            return
        kind = note.get("k")
        if kind == "u":
            room.wake.set()
        elif kind == "p":
            message = {
                "t": "presence",
                "s": note.get("s"),
                "person": note.get("person"),
                "selected": note.get("selected") or [],
                "pointer": note.get("pointer"),
            }
            room.remote[str(note.get("s"))] = (message, time.monotonic())
            room.send(message)
        elif kind == "l":
            if room.remote.pop(str(note.get("s")), None) is not None:
                room.send({"t": "leave", "s": note.get("s")})
        elif kind == "j":
            for session in room.sessions.values():
                if session.presence:
                    asyncio.ensure_future(self._announce(room, session))
        elif kind == "s":
            room.saved_upto = max(room.saved_upto, int(note.get("upto") or 0))
            room.saved_hash = note.get("h") or room.saved_hash
            room.problem = None
            room.send(
                {
                    "t": "saved",
                    "upto": note.get("upto"),
                    "version_id": note.get("v"),
                    "by": note.get("by") or [],
                }
            )
        elif kind == "c":
            room.send({"t": "comments"})
        elif kind == "n":
            room.send({"t": "notice", "message": note.get("m")})
        elif kind == "x":
            room.problem = note.get("x")
            room.send({"t": "problem", **(note.get("x") or {})})
        elif kind == "d":
            room.send({"t": "deleted", "message": note.get("m")})
            asyncio.ensure_future(self._close(room, save=False))

    async def _announce(self, room: Room, session: Session) -> None:
        await self.store.notify(
            self.store.note_text(
                "p",
                room.workspace,
                room.flow_id,
                s=session.id,
                person=session.person,
                **session.presence,
            )
        )

    def _apply_rows(self, room: Room, rows: list[dict[str, Any]]) -> None:
        """Bring the document up to date with rows in the database (other servers' changes),
        and pass on what is new to the browsers here. Rows already in the document change
        nothing (Yjs ignores what it has), so a merged snapshot is safe to read again."""
        for row in rows:
            if row["id"] <= room.last_id:
                continue
            room.last_id = row["id"]
            if _changes(room.doc, row["data"]):
                room.send(self._update_message(row["data"], row))

    @staticmethod
    def _update_message(data: bytes, row: dict[str, Any]) -> dict[str, Any]:
        message: dict[str, Any] = {"t": "update", "u": _b64(data), "id": row.get("id")}
        if row.get("kind") == "optimise" and row.get("session"):
            # It is that person's change to undo (they clicked Apply).
            message["for"] = row["session"]
        if row.get("actor"):
            message["by"] = row["actor"]
        return message

    async def _catch_up(self, room: Room) -> None:
        rows = await self.store.updates(room.workspace, room.flow_id, room.last_id)
        if rows:
            self._apply_rows(room, rows)

    async def _pump(self, room: Room) -> None:
        last_look = 0.0
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(room.wake.wait(), POLL)
            room.wake.clear()
            try:
                with self.hub.spaces.enter(room.workspace):
                    async with room.lock:
                        await self._catch_up(room)
                    now = time.monotonic()
                    for sid, (_, seen) in list(room.remote.items()):
                        if now - seen > GONE:
                            del room.remote[sid]
                            room.send({"t": "leave", "s": sid})
                    if room.last_id > room.saved_upto and not room.dirty.is_set():
                        room.unsaved_seen = room.unsaved_seen or now
                        if now - room.unsaved_seen > STALE:
                            room.dirty.set()  # the server that took them has gone quiet
                    else:
                        room.unsaved_seen = None
                    if room.sessions and now - last_look >= WATCH:
                        last_look = now
                        await self._look_at_file(room)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Couldn't catch up with flow %s", room.flow_id)

    async def _saver(self, room: Room) -> None:
        while True:
            await room.dirty.wait()
            first = time.monotonic()
            while time.monotonic() - first < MAX_WAIT:
                room.dirty.clear()
                try:
                    await asyncio.wait_for(room.dirty.wait(), QUIET)
                except TimeoutError:
                    break
            room.dirty.clear()
            try:
                with self.hub.spaces.enter(room.workspace):
                    async with room.lock:
                        await self._save(room)
                    await self._compact(room)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Couldn't save flow %s", room.flow_id)
                await asyncio.sleep(1.0)
                room.dirty.set()

    async def _look_at_file(self, room: Room) -> None:
        path = room.space.flows.path(room.flow_id)
        try:
            stat = path.stat()
        except FileNotFoundError:
            room.send(
                {
                    "t": "deleted",
                    "message": "The flow file is gone (deleted or moved outside Easy Chain).",
                }
            )
            await self._close(room, save=False)
            return
        found = (stat.st_mtime_ns, stat.st_size)
        if found == room.file_stat:
            return
        room.file_stat = found
        disk = await asyncio.to_thread(_read, path)
        if disk is not None and _hash(disk) != room.saved_hash:
            async with room.lock:
                await self._absorb(room, disk)

    # ── changes ──────────────────────────────────────────────────────────

    async def receive(self, room: Room, session: Session, data: bytes) -> int | None:
        """A change from someone in the flow: into the document, the database and the others'
        editors. The id it was kept as (None: nothing new in it)."""
        async with room.lock:
            if not _changes(room.doc, data):
                return None
            try:
                async with self.store.locked(room.workspace, room.flow_id) as conn:
                    row_id = await self.store.insert(
                        conn,
                        room.workspace,
                        room.flow_id,
                        data,
                        "edit",
                        session=session.id,
                        who=_who(session.principal),
                    )
            except Exception:
                # The document has a change the database doesn't: start the room afresh, and
                # the browsers (which keep their changes) send it again when they reconnect.
                log.exception("Couldn't keep a change to flow %s", room.flow_id)
                asyncio.ensure_future(self._close(room, save=False))
                raise
        room.send(
            self._update_message(data, {"id": row_id, "actor": session.person["name"]}),
            exclude=session.id,
        )
        room.dirty.set()
        return row_id

    async def _absorb(self, room: Room, disk: str) -> bool:
        """The flow file changed outside Easy Chain: bring that change into the document (call
        with ``room.lock`` held). False if the file can't be read."""
        try:
            new = spec_json(loads_spec(disk))
        except SpecError as exc:
            problem = {
                "message": "The flow file was changed outside Easy Chain and has problems, so "
                "the editor's changes aren't written to it until it's fixed. Fix the file (or "
                "undo that change to it); nothing typed here is lost meanwhile.",
                "problems": exc.problems,
            }
            if room.problem != problem:
                room.problem = problem
                room.send({"t": "problem", **problem})
            return False
        async with self.store.locked(room.workspace, room.flow_id) as conn:
            row = await self.store.row(room.workspace, room.flow_id, conn)
            if row is None:
                return False
            if row["saved_hash"] == _hash(disk):
                room.saved_hash = row["saved_hash"]
                return True  # another server brought it in already
            self._apply_rows(room, await self.store.updates(*room.key, room.last_id, conn))
            base: dict[str, Any] | None
            try:
                base = spec_json(loads_spec(row["saved_text"] or ""))
            except SpecError:
                base = model.to_spec(room.doc)
            update = model.change_update(room.doc.get_update(), base, new)
            row_id = await self.store.insert(
                conn,
                room.workspace,
                room.flow_id,
                update,
                "file",
                who={"actor": "the flow file", "via": "file"},
            )
            await self.store.mark(
                conn, room.workspace, room.flow_id, saved_hash=_hash(disk), saved_text=disk
            )
        room.doc.apply_update(update)
        room.saved_hash = _hash(disk)
        room.problem = None
        room.send(self._update_message(update, {"id": row_id, "actor": "the flow file"}))
        room.send({"t": "notice", "message": FILE_CHANGED})
        await self.store.notify(
            self.store.note_text("n", room.workspace, room.flow_id, m=FILE_CHANGED)
        )
        room.dirty.set()
        return True

    async def change(
        self,
        flow_id: str,
        new: dict[str, Any],
        *,
        base: dict[str, Any] | None = None,
        kind: str,
        principal: Principal | None,
        session: str | None = None,
        note: str = "saved",
    ) -> str | None:
        """A change made by the server (a save from outside the live editor, an applied
        suggestion): from ``base`` (None: the flow as it is now) to ``new``, merged with
        everyone's edits, passed on to the people in the flow and written to the file. The
        saved version's id."""
        room = await self.open(flow_id)
        async with room.lock:
            disk = await asyncio.to_thread(_read, room.space.flows.path(flow_id))
            if disk is not None and _hash(disk) != room.saved_hash:
                await self._absorb(room, disk)
            async with self.store.locked(room.workspace, room.flow_id) as conn:
                self._apply_rows(room, await self.store.updates(*room.key, room.last_id, conn))
                current = model.to_spec(room.doc)
                update = model.change_update(
                    room.doc.get_update(), base if base is not None else current, new
                )
                row_id = None
                if len(update) > 2:
                    row_id = await self.store.insert(
                        conn,
                        room.workspace,
                        room.flow_id,
                        update,
                        kind,
                        session=session if session and SESSION_RE.match(session) else None,
                        who=_who(principal) if principal is not None else {"actor": "Easy Chain"},
                    )
            if row_id is not None:
                room.doc.apply_update(update)
                row = {"id": row_id, "kind": kind, "session": session}
                if principal is not None:
                    row["actor"] = _who(principal)["actor"]
                room.send(self._update_message(update, row))
            version_id = await self._save(room, note)
        if version_id is None:
            spec = parse_spec(model.to_spec(room.doc))
            version_id = await self.db.save_version(flow_id, self.hub.bundle(spec), note=note)
        return version_id

    async def current(self, flow_id: str) -> Any:
        """The flow as the people editing it have it now (a FlowSpec; SpecError if it isn't
        valid at this moment)."""
        room = await self.open(flow_id)
        async with room.lock:
            await self._catch_up(room)
            return parse_spec(model.to_spec(room.doc))

    async def is_live(self, flow_id: str) -> bool:
        """Whether the flow has a room here or on another server (then a change must go
        through it, or the people editing it wouldn't see it)."""
        if self.get(flow_id) is not None:
            return True
        return await self.store.row(context.current(), flow_id) is not None

    async def flush(self, flow_id: str) -> None:
        """Write the flow's latest changes to its file now (from any server's room)."""
        room = self.get(flow_id)
        if room is None:
            row = await self.store.row(context.current(), flow_id)
            if row is None:
                return
            async with self.db.reader.connect() as conn:
                found = await conn.execute(
                    sa.select(sa.func.max(collab_updates.c.id)).where(
                        RoomStore._updates(context.current(), flow_id)
                    )
                )
                if int(found.scalar() or 0) <= int(row["saved_upto"] or 0):
                    return
            room = await self.open(flow_id)
        async with room.lock:
            await self._save(room)

    # ── writing the file ─────────────────────────────────────────────────

    async def _save(self, room: Room, note: str = "saved") -> str | None:
        """Write the document to the flow file, if it has changes the file hasn't (call with
        ``room.lock`` held). The new version's id, or None when there was nothing to write."""
        for _ in range(3):
            path = room.space.flows.path(room.flow_id)
            disk = await asyncio.to_thread(_read, path)
            if disk is None:
                return None
            async with self.store.locked(room.workspace, room.flow_id) as conn:
                row = await self.store.row(room.workspace, room.flow_id, conn)
                if row is None:
                    return None
                room.saved_hash = row["saved_hash"]
                if _hash(disk) != row["saved_hash"]:
                    absorb = True  # the file changed outside the app: read it in first
                else:
                    absorb = False
                    upto = await self.store.last_id(room.workspace, room.flow_id, conn)
                    self._apply_rows(room, await self.store.updates(*room.key, room.last_id, conn))
                    room.saved_upto = int(row["saved_upto"] or 0)
                    if upto <= room.saved_upto:
                        return None
                    written = self._write(room, disk)
                    if written is None:
                        return None
                    spec, text = written
                    people = await self.store.contributors(conn, *room.key, room.saved_upto, upto)
                    now = time.time()
                    marks = dict(row["audit_marks"] or {})
                    due = [p for p in people if now - float(marks.get(p["key"], 0)) >= SAVE_EVERY]
                    for person in due:
                        marks[person["key"]] = now
                    await self.store.mark(
                        conn,
                        *room.key,
                        saved_upto=upto,
                        saved_hash=_hash(text),
                        saved_text=text,
                        audit_marks=marks,
                    )
            if absorb:
                if not await self._absorb(room, disk):
                    return None
                continue
            room.saved_upto, room.saved_hash, room.problem = upto, _hash(text), None
            with contextlib.suppress(OSError):
                stat = path.stat()
                room.file_stat = (stat.st_mtime_ns, stat.st_size)
            version_id = await self.db.save_version(room.flow_id, self.hub.bundle(spec), note=note)
            names = [p["actor"] for p in people]
            if due:
                first = due[0]
                await self.db.add_audit(
                    workspace_id=room.workspace,
                    action="flow.save",
                    target=room.flow_id,
                    detail={"people": names, "version_id": version_id, "live": True},
                    address=None,
                    actor_id=first["actor_id"],
                    actor=first["actor"],
                    via=first["via"],
                )
            room.send({"t": "saved", "upto": upto, "version_id": version_id, "by": names})
            await self.store.notify(
                self.store.note_text(
                    "s",
                    *room.key,
                    upto=upto,
                    h=room.saved_hash,
                    v=version_id,
                    by=names[:20],
                )
            )
            return version_id
        return None

    def _write(self, room: Room, disk: str) -> tuple[Any, str] | None:
        """Check the document's flow and write it to the file, unless the file already says the
        same (then it is left as it is, comments and all). None: the flow isn't valid."""
        try:
            spec = parse_spec(model.to_spec(room.doc))
        except SpecError as exc:
            problem = {
                "message": "The flow can't be saved as it is: "
                + "; ".join(exc.problems[:3])
                + ". Fix it, or undo the last change.",
                "problems": exc.problems,
            }
            if room.problem != problem:
                room.problem = problem
                room.send({"t": "problem", **problem})
                asyncio.ensure_future(
                    self.store.notify(self.store.note_text("x", *room.key, x=problem))
                )
            return None
        try:
            same = spec_json(loads_spec(disk)) == spec_json(spec)
        except SpecError:
            same = False
        if same:
            return spec, disk
        text = dumps_spec(spec)
        room.space.flows.write(room.flow_id, text)
        return spec, text

    async def _compact(self, room: Room) -> None:
        if await self.store.count(*room.key, room.saved_upto) > COMPACT_AFTER:
            await self.store.compact(*room.key)

    # ── comments ─────────────────────────────────────────────────────────

    async def comments_changed(self, flow_id: str) -> None:
        room = self.get(flow_id)
        if room is not None:
            room.send({"t": "comments"})
        await self.store.notify(self.store.note_text("c", context.current(), flow_id))

    # ── a browser in the flow ────────────────────────────────────────────

    async def serve(self, socket: WebSocket, flow_id: str, principal: Principal | None) -> None:
        """One editor tab, from the WebSocket's accept to its close."""
        principal = principal or LOCAL_OWNER
        asked = socket.query_params.get("session") or ""
        session_id = asked if SESSION_RE.match(asked) else secrets.token_urlsafe(12)
        await socket.accept()
        try:
            room = await self.open(flow_id)
        except FlowNotFound:
            await socket.send_json({"t": "error", "message": "That flow doesn't exist (any more)."})
            await socket.close(code=4404)
            return
        except SpecError as exc:
            await socket.send_json(
                {
                    "t": "error",
                    "message": "The saved flow file has problems.",
                    "problems": exc.problems,
                }
            )
            await socket.close(code=4422)
            return
        session = Session(
            id=session_id,
            principal=principal,
            person=person_of(principal, session_id),
            can_edit=principal.at_least("editor"),
            can_comment=principal.at_least("runner"),
        )
        old = room.sessions.get(session_id)
        if old is not None:
            old.gone = True
            old.queue.put_nowait(None)
        room.sessions[session_id] = session
        self._stay(room)
        session.put(
            json.dumps(
                {
                    "t": "welcome",
                    "session": session_id,
                    "layout": model.LAYOUT,
                    "me": {
                        **session.person,
                        "can_edit": session.can_edit,
                        "can_comment": session.can_comment,
                    },
                    "people": room.people(but=session_id),
                    "saved": {"upto": room.saved_upto},
                    **({"problem": room.problem} if room.problem else {}),
                },
                ensure_ascii=False,
            )
        )
        await self.store.notify(self.store.note_text("j", *room.key))
        writer = asyncio.create_task(self._writer(socket, session))
        try:
            while not session.gone:
                text = await socket.receive_text()
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    await self._handle(room, session, message)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            session.gone = True
            writer.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await writer
            if room.sessions.get(session_id) is session:
                del room.sessions[session_id]
                room.send({"t": "leave", "s": session_id})
                await self.store.notify(self.store.note_text("l", *room.key, s=session_id))
            if not room.sessions and not room.closed:
                self._close_later(room)
            with contextlib.suppress(Exception):
                await socket.close()

    async def _writer(self, socket: WebSocket, session: Session) -> None:
        while True:
            text = await session.queue.get()
            if text is None:
                with contextlib.suppress(Exception):
                    await socket.close(code=1013)
                return
            await socket.send_text(text)

    async def _handle(self, room: Room, session: Session, message: dict[str, Any]) -> None:
        kind = message.get("t")
        if kind == "sync":
            try:
                state = _unb64(message.get("sv") or "")
                async with room.lock:
                    missing = room.doc.get_update(state or None)
                    mine = room.doc.get_state()
            except Exception:
                session.put(json.dumps({"t": "error", "message": "That sync couldn't be read."}))
                return
            session.put(
                json.dumps({"t": "sync", "u": _b64(missing), "sv": _b64(mine), "id": room.last_id})
            )
        elif kind == "update":
            seq = message.get("n")
            if not session.can_edit:
                session.put(
                    json.dumps(
                        {
                            "t": "refused",
                            "n": seq,
                            "message": f"Your role ({session.person['role']}) can't change "
                            "flows; that needs Editor or above. An Owner can change your role.",
                        }
                    )
                )
                return
            try:
                data = _unb64(message.get("u"))
            except ValueError:
                return
            try:
                row_id = await self.receive(room, session, data)
            except Exception:
                session.put(
                    json.dumps(
                        {
                            "t": "error",
                            "n": seq,
                            "message": "That change couldn't be kept. Easy Chain reconnects "
                            "and sends it again.",
                        }
                    )
                )
                return
            session.put(json.dumps({"t": "ack", "n": seq, "id": row_id}))
        elif kind == "presence":
            session.presence = _clean_presence(message)
            room.send(session.presence_message(), exclude=session.id)
            await self._announce(room, session)
        elif kind == "save":
            with self.hub.spaces.enter(room.workspace):
                async with room.lock:
                    await self._save(room)
            session.put(
                json.dumps({"t": "flushed", "n": message.get("n"), "upto": room.saved_upto})
            )
        elif kind == "ping":
            session.put(json.dumps({"t": "pong"}))
