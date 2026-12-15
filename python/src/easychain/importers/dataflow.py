"""What the Langflow and Flowise importers share.

Both tools wire a component's output into another component's input (data flow). Easy Chain
connects steps in the order they run and keeps values in Flow Data, so a wire becomes a
connection from the step that makes a value to the step that uses it. Components that don't
become steps are bridged over (and get a note), and connections already implied by a longer
path are dropped, so a flow reads as a chain rather than a tangle.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .base import Ids, ImportResult, Note, finish, ident, one_line
from .models import model_string

LATEST_MESSAGE_CODE = '''def run(data):
    """The text of the newest chat message."""
    messages = data.get("messages") or []
    if not messages:
        return {"message": ""}
    return {"message": str(getattr(messages[-1], "content", "") or "")}
'''

# Provider names as other builders write them -> Easy Chain providers.
PROVIDER_NAMES = {
    "openai": "openai",
    "azure openai": "azure_openai",
    "azureopenai": "azure_openai",
    "azure": "azure_openai",
    "anthropic": "anthropic",
    "ollama": "ollama",
    "google": "google_genai",
    "google generative ai": "google_genai",
    "googlegenerativeai": "google_genai",
    "gemini": "google_genai",
    "vertex ai": "google_vertexai",
    "vertexai": "google_vertexai",
    "groq": "groq",
    "mistral": "mistralai",
    "mistralai": "mistralai",
    "amazon bedrock": "bedrock_converse",
    "bedrock": "bedrock_converse",
    "deepseek": "deepseek",
    "xai": "xai",
    "openrouter": "openrouter",
    "fireworks": "fireworks",
    "together": "together",
}


def model_for(provider: str | None, name: str | None) -> str | None:
    """``provider:model`` from a provider label and a model name, or None."""
    if not name:
        return None
    if provider:
        key = provider.lower().strip()
        if key in PROVIDER_NAMES:
            return f"{PROVIDER_NAMES[key]}:{name}"
    return model_string(name)


@dataclass
class Flow:
    """A flow being built from a dataflow graph."""

    fmt: str
    ids: Ids = field(default_factory=Ids)
    steps: list[dict[str, Any]] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)
    # Component id -> the step it became (entry and exit can differ: Instructions + AI Model).
    entry: dict[str, str] = field(default_factory=dict)
    exit: dict[str, str] = field(default_factory=dict)
    positions: dict[str, dict[str, float]] = field(default_factory=dict)
    connections: list[dict[str, Any]] = field(default_factory=list)
    chat: bool = False
    input_fields: list[dict[str, Any]] = field(default_factory=list)
    output_fields: list[str] = field(default_factory=list)
    data: dict[str, dict[str, Any]] = field(default_factory=dict)
    latest: str | None = None

    def add(
        self,
        step: dict[str, Any],
        node: str | None = None,
        at: tuple[float, float] | None = None,
        entry: bool = True,
        exit: bool = True,
    ) -> dict[str, Any]:
        self.steps.append(step)
        if node is not None:
            if entry:
                self.entry[node] = step["id"]
            if exit:
                self.exit[node] = step["id"]
        if at is not None:
            self.positions[step["id"]] = {"x": at[0], "y": at[1]}
        return step

    def field(self, base: str) -> str:
        """A new Flow Data field name that no step uses as its id."""
        name = ident(base, "field")
        candidate, n = name, 2
        while candidate in self.ids.taken or candidate in self.data:
            candidate = f"{name}_{n}"
            n += 1
        self.ids.taken.add(candidate)
        return candidate

    def note(
        self, text: str, at: tuple[float, float] | None = None, step: str | None = None
    ) -> None:
        self.notes.append(Note(one_line(text, 400), step=step, at=at))

    def latest_message(self) -> str:
        """A Code step after a chat Input that saves the newest message's text as `message`
        (for prompts and rules that need the text, not the conversation)."""
        if self.latest is None:
            sid = self.ids.claim("latest_message")
            self.steps.append(
                {
                    "id": sid,
                    "type": "code",
                    "name": "Latest message",
                    "description": "Takes the text of the newest chat message.",
                    "settings": {"code": LATEST_MESSAGE_CODE},
                }
            )
            self.latest = sid
        return "message"

    def wire(self, edges: list[tuple[str, str]], start: str, end: str) -> None:
        """Connections from data-flow wires between components.

        ``start`` and ``end`` are the Input and Output step ids. A wire from a component that
        isn't a step is followed back to the steps before it."""
        preds: dict[str, set[str]] = {}
        for source, target in edges:
            preds.setdefault(target, set()).add(source)

        def step_sources(node: str, seen: set[str]) -> set[str]:
            if node in self.exit:
                return {self.exit[node]}
            found: set[str] = set()
            for p in preds.get(node, ()):
                if p not in seen:
                    seen.add(p)
                    found |= step_sources(p, seen)
            return found

        links: set[tuple[str, str]] = set()
        for target in {t for _, t in edges}:
            if target not in self.entry:
                continue
            for source in preds.get(target, ()):
                for step in step_sources(source, {target}):
                    if step != self.entry[target]:
                        links.add((step, self.entry[target]))
        # Steps made of two (Instructions, then the AI Model) are joined inside.
        for comp, first in self.entry.items():
            last = self.exit.get(comp)
            if last and last != first:
                links.add((first, last))
        if self.latest is not None:
            for a, b in list(links):
                if a == start:
                    links.discard((a, b))
                    links.add((self.latest, b))
            links.add((start, self.latest))
        ids = {s["id"] for s in self.steps} | {start, end}
        links = {(a, b) for a, b in links if a in ids and b in ids}
        made = [(c["from"], c["to"]) for c in self.connections]  # exits, made already
        tools = {
            used
            for s in self.steps
            for key in ("tools", "helpers")
            for used in (s.get("settings") or {}).get(key) or []
        }
        # Every step should start from Input: steps nothing leads to (but that lead on) do.
        incoming = {b for _, b in [*links, *made]}
        outgoing = {a for a, _ in [*links, *made]}
        for step in self.steps:
            sid = step["id"]
            if sid not in incoming and sid not in tools and sid in outgoing:
                links.add((start, sid))
        incoming = {b for _, b in [*links, *made]}
        # Steps that lead nowhere end at Output.
        for step in self.steps:
            sid = step["id"]
            if sid not in outgoing and sid in incoming and sid not in tools:
                links.add((sid, end))
        if not links and not made:
            links.add((start, end))
        self.connections += [{"from": a, "to": b} for a, b in sorted(_reduce(links, made))]

    def result(self, name: str, description: str = "") -> ImportResult:
        input_step: dict[str, Any] = {
            "id": "input",
            "type": "input",
            "name": "Chat message" if self.chat else "Input",
            "settings": {},
        }
        if self.chat:
            input_step["settings"]["mode"] = "chat"
        if self.input_fields:
            input_step["settings"]["fields"] = self.input_fields
        output_step: dict[str, Any] = {
            "id": "output",
            "type": "output",
            "name": "Output",
            "settings": {},
        }
        fields = [
            f for f in dict.fromkeys(self.output_fields) if not (self.chat and f == "messages")
        ]
        if fields:
            output_step["settings"]["fields"] = fields
        spec: dict[str, Any] = {
            "version": 1,
            "name": one_line(name, 120) or "Imported flow",
            "steps": [input_step, *self.steps, output_step],
            "connections": self.connections,
        }
        if description:
            spec["description"] = description
        if self.data:
            spec["data"] = list(self.data.values())
        return finish(spec, self.notes, self.fmt, self.positions)


def _reduce(
    links: set[tuple[str, str]], fixed: list[tuple[str, str]] | None = None
) -> set[tuple[str, str]]:
    """Drop a connection when its target is reached from its source another way too (the
    value is in Flow Data by then), unless that way is a loop back. ``fixed`` connections
    (a Decision's exits) count as ways but are never dropped."""
    out: dict[str, set[str]] = {}
    for a, b in [*links, *(fixed or [])]:
        out.setdefault(a, set()).add(b)

    def reachable(a: str, b: str, skip: tuple[str, str]) -> bool:
        queue, seen = deque([a]), {a}
        while queue:
            cur = queue.popleft()
            for nxt in out.get(cur, ()):
                if (cur, nxt) == skip or nxt in seen:
                    continue
                if nxt == b:
                    return True
                seen.add(nxt)
                queue.append(nxt)
        return False

    kept = set(links)
    for link in sorted(links):
        if reachable(link[0], link[1], link) and not reachable(link[1], link[0], ("", "")):
            kept.discard(link)
            out[link[0]].discard(link[1])
    return kept


def as_dict(value: Any) -> dict[str, Any]:
    """A value from someone else's JSON, as a dict (an empty one when it is something else)."""
    return value if isinstance(value, dict) else {}


def dicts(value: Any) -> list[dict[str, Any]]:
    """A list from someone else's JSON: only its items that are objects."""
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def scale(position: Any, factor: float = 1.0) -> tuple[float, float] | None:
    if isinstance(position, dict):
        try:
            return float(position.get("x", 0)) * factor, float(position.get("y", 0)) * factor
        except (TypeError, ValueError):
            return None
    return None
