"""API for importing flows from elsewhere (LangGraph Python, Langflow and Flowise exports).

``POST /api/import/preview`` reads a file and shows what it would become, saving nothing.
``POST /api/import`` reads it and saves the flow in the caller's workspace. Both take JSON
(``{"text": "...", "filename": "graph.py"}``) or a multipart upload (a ``file`` field), and
both need an Editor: they read arbitrary files, though nothing in them is ever run.
"""

from __future__ import annotations

from typing import Any

import anyio
from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from ..compiler import validate
from ..importers import FORMAT_LABELS, MAX_IMPORT_CHARS, ImportProblem, ImportResult, import_text
from ..spec import spec_json
from .audit import note
from .spaces import space_of


class ImportRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_IMPORT_CHARS)
    filename: str | None = Field(default=None, max_length=300)
    format: str | None = Field(default=None, description="Leave empty to work it out.")
    name: str | None = Field(default=None, max_length=120, description="Rename the flow.")


async def _request(request: Request) -> ImportRequest:
    """The import request, from JSON or from a multipart upload (a ``file`` field)."""
    kind = request.headers.get("content-type", "")
    try:
        if kind.startswith("multipart/form-data"):
            form = await request.form()
            upload = form.get("file")
            text = form.get("text")
            filename = form.get("filename")
            if upload is not None and not isinstance(upload, str):
                raw = await upload.read(MAX_IMPORT_CHARS * 4 + 1)
                if len(raw) > MAX_IMPORT_CHARS * 4:
                    raise ImportProblem("This file is too big to import.")
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError:
                    raise ImportProblem(
                        "This file isn't text (UTF-8). Import the .py, .json or .yaml file itself."
                    ) from None
                filename = filename or upload.filename
            return ImportRequest(
                text=text or "",
                filename=str(filename) if filename else None,
                format=str(form.get("format")) if form.get("format") else None,
                name=str(form.get("name")) if form.get("name") else None,
            )
        return ImportRequest.model_validate(await request.json())
    except ImportProblem as exc:
        raise HTTPException(422, detail={"message": str(exc)}) from None
    except ValidationError as exc:
        too_big = any(e["type"] == "string_too_long" for e in exc.errors())
        message = (
            f"This file is too big to import (the most is {MAX_IMPORT_CHARS // 1000} kB)."
            if too_big
            else "Send the file's text, or upload it as `file`."
        )
        raise HTTPException(422, detail={"message": message}) from None
    except ValueError:
        raise HTTPException(
            422, detail={"message": "Send the file's text as JSON, or upload it as `file`."}
        ) from None


async def _read(body: ImportRequest) -> ImportResult:
    try:
        result = await anyio.to_thread.run_sync(
            lambda: import_text(body.text, body.filename, body.format)
        )
    except ImportProblem as exc:
        raise HTTPException(422, detail={"message": str(exc)}) from None
    if body.name and body.name.strip():
        result.spec = result.spec.model_copy(update={"name": " ".join(body.name.split())[:120]})
    return result


def _summary(result: ImportResult) -> dict[str, Any]:
    problems = [
        {"level": i.level, "message": i.message, "step": i.step}
        for i in validate(result.spec)
        if i.level == "error"
    ]
    counts: dict[str, int] = {}
    for step in result.spec.steps:
        counts[step.type] = counts.get(step.type, 0) + 1
    return {
        "format": result.format,
        "format_label": result.format_label,
        "name": result.spec.name,
        "spec": spec_json(result.spec),
        "notes": result.note_texts(),
        "steps": len(result.spec.steps),
        "step_types": counts,
        "problems": problems,
    }


def add_import_routes(app: FastAPI) -> None:
    @app.get("/api/import/formats")
    def import_formats() -> list[dict[str, str]]:
        """What can be imported."""
        return [{"id": key, "label": label} for key, label in FORMAT_LABELS.items()]

    @app.post("/api/import/preview")
    async def import_preview(request: Request) -> dict[str, Any]:
        """What a file would become, without saving it."""
        return _summary(await _read(await _request(request)))

    @app.post("/api/import", status_code=201)
    async def import_flow(request: Request) -> dict[str, Any]:
        """Read a file and save it as a new flow in this workspace."""
        result = await _read(await _request(request))
        flow_id = space_of(request).flows.create(result.spec)
        rooms = getattr(request.app.state, "rooms", None)
        if rooms is not None:  # rows kept from a flow of that id deleted outside the app
            await rooms.forget(flow_id)
        note(request, flow_id, name=result.spec.name, source=result.format)
        return {"id": flow_id, **_summary(result)}
