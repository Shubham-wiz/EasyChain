"""What every importer shares: the result, notes for the canvas, ids, and a simple layout.

An importer turns a file from somewhere else (LangGraph code, a Langflow or Flowise export)
into a flow spec plus a list of plain-language notes about what didn't map. The notes are
also put on the canvas, next to where the part they talk about was, so nothing is dropped
silently.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ..spec.models import FlowSpec

# The formats an import can come from, and how they read in the app.
FORMAT_LABELS: dict[str, str] = {
    "easychain": "Python exported from Easy Chain",
    "langgraph": "LangGraph Python code",
    "langflow": "Langflow export (JSON)",
    "flowise": "Flowise export (JSON)",
    "flow_spec": "Easy Chain flow file (YAML)",
}

# Most text an import reads (2 MB is far more than any flow).
MAX_IMPORT_CHARS = 2_000_000

IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")

# Canvas spacing (the web app's step cards are 220 x 92).
COLUMN = 300
ROW = 170
NOTE_WIDTH = 260
NOTE_HEIGHT = 130


class ImportProblem(ValueError):
    """The text can't be imported. The message says why and what to do instead."""


@dataclass
class Note:
    """Something that didn't map, written for people. ``step`` is the step it is about (the
    note goes next to it); ``at`` is a position from the original file, when there is one."""

    text: str
    step: str | None = None
    at: tuple[float, float] | None = None


@dataclass
class ImportResult:
    spec: FlowSpec
    format: str
    notes: list[Note] = field(default_factory=list)

    @property
    def format_label(self) -> str:
        return FORMAT_LABELS.get(self.format, self.format)

    def note_texts(self) -> list[str]:
        return [note.text for note in self.notes]


def ident(text: str, fallback: str = "step") -> str:
    """A step id or field name from any text: lowercase letters, digits and single
    underscores, starting with a letter."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(text or ""))
    text = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    text = re.sub(r"_+", "_", text)
    if not text or not text[0].isalpha():
        text = f"{fallback}_{text}" if text else fallback
    return text[:60].rstrip("_") or fallback


class Ids:
    """Hands out unique step ids that are also not Flow Data field names."""

    def __init__(self, taken: set[str] | None = None):
        self.taken: set[str] = set(taken or ())

    def claim(self, text: str, fallback: str = "step") -> str:
        base = ident(text, fallback)
        candidate, n = base, 2
        while candidate in self.taken or "__" in candidate:
            candidate = f"{base}_{n}".replace("__", "_")
            n += 1
        self.taken.add(candidate)
        return candidate


def one_line(text: str, limit: int = 300) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# ── layout ───────────────────────────────────────────────────────────────────


def layered_positions(spec: dict[str, Any]) -> dict[str, dict[str, float]]:
    """Left-to-right columns by distance from Input; steps with no connections (an agent's
    tools, Helpers) go in a row under the step that uses them."""
    steps = [s["id"] for s in spec["steps"]]
    outgoing: dict[str, list[str]] = {sid: [] for sid in steps}
    incoming: dict[str, int] = {sid: 0 for sid in steps}
    for conn in spec["connections"]:
        if conn["from"] in outgoing and conn["to"] in incoming:
            outgoing[conn["from"]].append(conn["to"])
            incoming[conn["to"]] += 1
    roots = [s["id"] for s in spec["steps"] if s["type"] == "input"] or [
        sid for sid in steps if incoming[sid] == 0 and outgoing[sid]
    ]
    depth: dict[str, int] = {}
    queue = deque(roots)
    for sid in roots:
        depth[sid] = 0
    while queue:
        sid = queue.popleft()
        for target in outgoing[sid]:
            if target not in depth:
                depth[target] = depth[sid] + 1
                queue.append(target)
    # Steps reached only by a loop back, or not at all, but connected: after the rest.
    last = max(depth.values(), default=0)
    for sid in steps:
        if sid not in depth and (outgoing[sid] or incoming[sid]):
            last += 1
            depth[sid] = last
    outputs = [s["id"] for s in spec["steps"] if s["type"] == "output"]
    if outputs:
        end = max((d for sid, d in depth.items() if sid not in outputs), default=0) + 1
        for sid in outputs:
            depth[sid] = max(depth.get(sid, 0), end)
    rows: dict[int, int] = {}
    positions: dict[str, dict[str, float]] = {}
    for sid in steps:
        if sid not in depth:
            continue
        col = depth[sid]
        row = rows.get(col, 0)
        rows[col] = row + 1
        positions[sid] = {"x": col * COLUMN, "y": 120 + row * ROW}
    # Unconnected steps: under whoever uses them, or in a row at the bottom.
    users: dict[str, str] = {}
    for step in spec["steps"]:
        settings = step.get("settings") or {}
        for key in ("tools", "helpers"):
            for used in settings.get(key) or []:
                users.setdefault(used, step["id"])
    bottom = 120 + (max(rows.values(), default=1)) * ROW + 120
    below: dict[str, int] = {}
    loose = 0  # unconnected steps placed so far
    pending = [sid for sid in steps if sid not in positions]
    for _ in range(3):  # tools of Helpers sit under the Helpers
        for sid in list(pending):
            owner = users.get(sid)
            if owner in positions:
                n = below.get(owner, 0)
                below[owner] = n + 1
                base = positions[owner]
                positions[sid] = {"x": base["x"] + n * (COLUMN - 40), "y": base["y"] + ROW + 80}
                pending.remove(sid)
    for n, sid in enumerate(pending, start=loose):
        positions[sid] = {"x": n * COLUMN, "y": bottom}
    return positions


def place_notes(
    spec: dict[str, Any], notes: list[Note], positions: dict[str, dict[str, float]]
) -> list[dict[str, Any]]:
    """Canvas notes for the import notes: next to the step they are about, at the place the
    original file had the part, or in a column to the left of the flow."""
    placed: list[dict[str, Any]] = []
    used: dict[tuple[int, int], int] = {}
    min_x = min((p["x"] for p in positions.values()), default=0)
    min_y = min((p["y"] for p in positions.values()), default=120)
    loose = 0  # unconnected steps placed so far
    for n, note in enumerate(notes, start=1):
        if note.at is not None:
            x, y = note.at
        elif note.step and note.step in positions:
            base = positions[note.step]
            x, y = base["x"], base["y"] - NOTE_HEIGHT - 30
        else:
            x, y = min_x - NOTE_WIDTH - 80, min_y + loose * (NOTE_HEIGHT + 30)
            loose += 1
        key = (round(x), round(y))
        shift = used.get(key, 0)
        used[key] = shift + 1
        placed.append(
            {
                "id": f"import_{n}",
                "text": note.text,
                "x": round(x + shift * 30),
                "y": round(y - shift * (NOTE_HEIGHT + 20)),
                "width": NOTE_WIDTH,
                "height": NOTE_HEIGHT,
            }
        )
    return placed


def finish(
    spec: dict[str, Any],
    notes: list[Note],
    fmt: str,
    positions: dict[str, dict[str, float]] | None = None,
) -> ImportResult:
    """Lay the flow out (unless the file had positions), put the notes on the canvas, and
    check it is a valid flow spec."""
    laid = layered_positions(spec)
    if positions:
        laid.update({sid: pos for sid, pos in positions.items() if sid in laid})
    canvas = spec.setdefault("canvas", {})
    canvas["steps"] = {sid: {"x": round(p["x"]), "y": round(p["y"])} for sid, p in laid.items()}
    canvas["notes"] = [*canvas.get("notes", []), *place_notes(spec, notes, laid)]
    try:
        parsed = FlowSpec.model_validate(spec)
    except ValueError as exc:  # a bug in an importer: say so plainly
        raise ImportProblem(
            f"Easy Chain read the file but couldn't make a valid flow from it ({one_line(exc, 400)}). "
            "Please report this, with the file if you can."
        ) from exc
    return ImportResult(parsed, fmt, notes)
