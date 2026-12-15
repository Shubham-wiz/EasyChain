"""Editing a flow together (Phase 6.4, docs/collaboration.md): the live connection and comments.

``/api/flows/{flow_id}/live`` is each editor tab's WebSocket to the flow's room (rooms.py). It
is authenticated like the rest of the API (the session cookie, or a key) and is in the
workspace of the person connecting. Everyone who can see a flow may join and sees changes as
they happen; only Editors and above may change it.

Comments are threads on a step: a first comment and its replies, which can be resolved and
reopened. They are kept in the database (not the flow file), with who wrote them and when.
Everyone who can see the flow can read them; Runners and above can write and resolve them
(discussing a flow doesn't change it, so it doesn't need an Editor), Viewers only read.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import sqlalchemy as sa
from fastapi import FastAPI, HTTPException, Request, WebSocket
from pydantic import BaseModel, Field

from .. import current_workspace as context
from .audit import _who, note
from .auth import principal_of
from .db import Database, flow_comments
from .spaces import space_of
from .store import FlowNotFound

MAX_COMMENT = 4000
# A flow's comments, at most (older resolved threads still count).
MAX_COMMENTS = 2000


class CommentBody(BaseModel):
    step: str = Field(min_length=1, max_length=100, pattern=r"^[a-z][a-z0-9_]*$")
    body: str = Field(min_length=1, max_length=MAX_COMMENT)
    # The thread to reply to (its first comment's id); none starts a thread.
    thread: str | None = Field(default=None, max_length=40)


class ResolveBody(BaseModel):
    resolved: bool = True


class Comments:
    """The ``flow_comments`` table, for the workspace in hand."""

    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _flow(flow_id: str) -> Any:
        return sa.and_(
            flow_comments.c.workspace_id == context.current(),
            flow_comments.c.flow_id == flow_id,
        )

    async def list(self, flow_id: str) -> list[dict[str, Any]]:
        async with self.db.reader.connect() as conn:
            rows = await conn.execute(
                sa.select(flow_comments)
                .where(self._flow(flow_id))
                .order_by(flow_comments.c.created_at, flow_comments.c.id)
            )
            return [dict(r._mapping) for r in rows]

    async def get(self, flow_id: str, comment_id: str) -> dict[str, Any] | None:
        async with self.db.reader.connect() as conn:
            found = (
                await conn.execute(
                    sa.select(flow_comments).where(
                        self._flow(flow_id), flow_comments.c.id == comment_id
                    )
                )
            ).first()
            return dict(found._mapping) if found is not None else None

    async def count(self, flow_id: str) -> int:
        async with self.db.reader.connect() as conn:
            found = await conn.execute(
                sa.select(sa.func.count()).select_from(flow_comments).where(self._flow(flow_id))
            )
            return int(found.scalar() or 0)

    async def add(self, flow_id: str, step: str, body: str, thread: str | None, who: Any) -> str:
        comment_id = uuid.uuid4().hex[:16]
        async with self.db._tx() as conn:
            await conn.execute(
                flow_comments.insert().values(
                    id=comment_id,
                    workspace_id=context.current(),
                    flow_id=flow_id,
                    step_id=step,
                    thread_id=thread,
                    body=body,
                    author_id=who["actor_id"],
                    author=who["actor"],
                    created_at=time.time(),
                )
            )
        return comment_id

    async def resolve(self, flow_id: str, comment_id: str, resolved: bool, by: str) -> None:
        async with self.db._tx() as conn:
            await conn.execute(
                flow_comments.update()
                .where(self._flow(flow_id), flow_comments.c.id == comment_id)
                .values(
                    resolved_at=time.time() if resolved else None,
                    resolved_by=by if resolved else None,
                )
            )

    async def forget(self, flow_id: str) -> None:
        async with self.db._tx() as conn:
            await conn.execute(flow_comments.delete().where(self._flow(flow_id)))


def threads(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Comments as threads: each first comment with its replies, oldest first."""
    out: dict[str, dict[str, Any]] = {}
    replies: list[dict[str, Any]] = []
    for row in rows:
        comment = {
            "id": row["id"],
            "body": row["body"],
            "author": row["author"],
            "author_id": row["author_id"],
            "at": row["created_at"],
        }
        if row["thread_id"]:
            replies.append({**comment, "thread": row["thread_id"]})
        else:
            out[row["id"]] = {
                **comment,
                "step": row["step_id"],
                "resolved_at": row["resolved_at"],
                "resolved_by": row["resolved_by"],
                "replies": [],
            }
    for reply in replies:
        thread = out.get(reply.pop("thread"))
        if thread is not None:
            thread["replies"].append(reply)
    return list(out.values())


def add_collab_routes(app: FastAPI) -> None:
    def comments() -> Comments:
        return Comments(app.state.hub.db)

    def _flow_or_404(request: Request, flow_id: str) -> None:
        try:
            if not space_of(request).flows.path(flow_id).exists():
                raise FlowNotFound(flow_id)
        except FlowNotFound:
            raise HTTPException(
                404, detail={"message": "That flow doesn't exist (any more)."}
            ) from None

    @app.websocket("/api/flows/{flow_id}/live")
    async def live(socket: WebSocket, flow_id: str) -> None:
        await app.state.rooms.serve(socket, flow_id, principal_of(socket))

    @app.get("/api/flows/{flow_id}/comments")
    async def list_comments(flow_id: str, request: Request) -> dict[str, Any]:
        _flow_or_404(request, flow_id)
        return {"threads": threads(await comments().list(flow_id))}

    @app.post("/api/flows/{flow_id}/comments")
    async def add_comment(flow_id: str, body: CommentBody, request: Request) -> dict[str, Any]:
        _flow_or_404(request, flow_id)
        text = body.body.strip()
        if not text:
            raise HTTPException(422, detail={"message": "Write something to comment."})
        if body.thread is not None:
            first = await comments().get(flow_id, body.thread)
            if first is None or first["thread_id"]:
                raise HTTPException(
                    404, detail={"message": "That comment thread doesn't exist (any more)."}
                )
            step = first["step_id"]
        else:
            step = body.step
        if await comments().count(flow_id) >= MAX_COMMENTS:
            raise HTTPException(
                409,
                detail={"message": f"This flow has {MAX_COMMENTS} comments, the most it can have."},
            )
        comment_id = await comments().add(
            flow_id, step, text, body.thread, _who(principal_of(request))
        )
        note(request, flow_id, step=step, comment=comment_id)
        await app.state.rooms.comments_changed(flow_id)
        return {"id": comment_id, "threads": threads(await comments().list(flow_id))}

    @app.post("/api/flows/{flow_id}/comments/{comment_id}/resolve")
    async def resolve_comment(
        flow_id: str, comment_id: str, body: ResolveBody, request: Request
    ) -> dict[str, Any]:
        _flow_or_404(request, flow_id)
        found = await comments().get(flow_id, comment_id)
        if found is None or found["thread_id"]:
            raise HTTPException(
                404, detail={"message": "That comment thread doesn't exist (any more)."}
            )
        who = _who(principal_of(request))["actor"]
        await comments().resolve(flow_id, comment_id, body.resolved, who)
        note(request, flow_id, step=found["step_id"], comment=comment_id, resolved=body.resolved)
        await app.state.rooms.comments_changed(flow_id)
        return {"threads": threads(await comments().list(flow_id))}
