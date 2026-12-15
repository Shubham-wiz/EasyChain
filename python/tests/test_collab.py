"""Editing a flow together (Phase 6.4, docs/collaboration.md).

The model (collab/model.py): every template and golden flow goes into a shared document and
comes out the same; concurrent edits merge. The server (server/rooms.py): real API servers and
real WebSocket clients that behave like the editor (a Yjs document each, changes sent as
updates). Two people edit different steps and one Instructions box at once and end with the
same flow, which is what the file says; read-only roles see changes but can't make them;
another workspace can't reach the flow; a file changed on disk, a suggestion applied, a save
from an editor that isn't live and edits made offline all merge; the audit log names who
contributed; two server processes on Postgres share a room.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import glob
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import uvicorn
import websockets
from pycrdt import Map, Text

from easychain.collab import model
from easychain.server import collab_api
from easychain.server import rooms as rooms_module
from easychain.server.app import create_app
from easychain.server.db import optimisations
from easychain.spec import dumps_spec, load_spec, loads_spec, parse_spec, spec_json
from easychain.steps import catalog
from easychain.templates import list_templates, load_template

from . import pg

ROOT = Path(__file__).parent
PASSWORD = "correct horse battery"


# ── the model ───────────────────────────────────────────────────────────────


def _all_flows() -> list[dict[str, Any]]:
    flows = [spec_json(load_template(t["id"])) for t in list_templates()]
    for path in sorted(glob.glob(str(ROOT / "golden" / "cases" / "*.flow.yaml"))):
        flows.append(spec_json(load_spec(path)))
    return flows


def _same_flow(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return dumps_spec(parse_spec(a)) == dumps_spec(parse_spec(b))


def _copy(doc: Any) -> Any:
    return model.doc_from(doc.get_update())


def _sync(*docs: Any) -> None:
    for a in docs:
        for b in docs:
            if a is not b:
                b.apply_update(a.get_update(b.get_state()))


def _edit(doc: Any, change: Callable[[dict[str, Any]], None]) -> None:
    base = model.to_spec(doc)
    new = copy.deepcopy(base)
    change(new)
    model.apply_spec(doc, base, new)


def _step(spec: dict[str, Any], step_id: str) -> dict[str, Any]:
    return next(s for s in spec["steps"] if s["id"] == step_id)


def test_every_template_and_golden_flow_round_trips_through_a_shared_document():
    flows = _all_flows()
    assert len(flows) > 20
    for flow in flows:
        doc = model.new_doc()
        model.seed(doc, flow)
        assert model.to_spec(doc) == flow, flow["name"]
        assert _same_flow(model.to_spec(doc), flow), flow["name"]
        # and through an update, as a browser gets it
        assert _same_flow(model.to_spec(_copy(doc)), flow), flow["name"]
        assert model.to_spec(doc)["steps"][0]["id"] == flow["steps"][0]["id"]


def test_long_text_settings_are_texts_two_people_can_type_in():
    """Every setting the inspector edits in a text, template, code or SQL box is kept as a Yjs
    text (the editor's copy, model.ts, has the same list)."""
    boxes: set[str] = set()

    def walk(x: Any) -> None:
        if isinstance(x, dict):
            if x.get("kind") in ("template", "textarea", "code", "code_js", "sql") and "key" in x:
                boxes.add(x["key"])
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(catalog())
    assert boxes == model.TEXT_KEYS
    web = (ROOT.parents[1] / "apps" / "web" / "src" / "lib" / "collab" / "model.ts").read_text(
        encoding="utf-8"
    )
    for key in model.TEXT_KEYS:
        assert f'"{key}"' in web, f"model.ts doesn't keep {key} as a text"


FIXTURE = ROOT.parents[1] / "apps" / "web" / "src" / "lib" / "collab" / "fixture.json"


def _write_fixture() -> None:
    spec = spec_json(load_template("approve-reply"))
    doc = model.new_doc()
    model.seed(doc, spec)
    seeded, before = doc.get_update(), doc.get_state()
    edited = copy.deepcopy(spec)
    write = _step(edited, "write_prompt")
    write["settings"]["user"] = "Café 😀 " + write["settings"]["user"]
    tidy = {"id": "tidy", "type": "code", "name": "Tidy", "settings": {"code": "def run(data):\n    return {}\n"}}  # fmt: skip
    edited["steps"].insert(1, tidy)
    edited["canvas"]["steps"]["tidy"] = {"x": 130, "y": 300}
    model.apply_spec(doc, spec, edited)
    data = {
        "note": "Written by the server's model (collab/model.py): "
        "EASYCHAIN_WRITE_FIXTURE=1 uv run pytest tests/test_collab.py -k editors_copy",
        "spec": spec,
        "seeded": base64.b64encode(seeded).decode(),
        "edited": edited,
        "change": base64.b64encode(doc.get_update(before)).decode(),
    }
    text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    FIXTURE.write_text(text, encoding="utf-8", newline="\n")


def test_the_editors_copy_of_the_model_reads_the_same_documents():
    """apps/web/src/lib/collab/fixture.json holds documents this model wrote; the editor's
    tests (model.test.ts) read them back. If the layout changes, write it again (its note)."""
    if os.environ.get("EASYCHAIN_WRITE_FIXTURE"):
        _write_fixture()
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    doc = model.doc_from(base64.b64decode(fixture["seeded"]))
    assert model.to_spec(doc) == fixture["spec"] == spec_json(load_template("approve-reply"))
    doc.apply_update(base64.b64decode(fixture["change"]))
    assert model.to_spec(doc) == fixture["edited"]
    fresh = model.new_doc()
    model.seed(fresh, fixture["spec"])
    assert model.to_spec(fresh) == fixture["spec"]


def test_concurrent_edits_merge_without_losing_or_duplicating_anything():
    flow = spec_json(load_template("approve-reply"))
    start = model.new_doc()
    model.seed(start, flow)
    ann, bob = _copy(start), _copy(start)

    def ann_edits(spec: dict[str, Any]) -> None:
        write = _step(spec, "write_prompt")
        write["settings"]["user"] = "Hello! " + write["settings"]["user"]
        _step(spec, "review")["name"] = "Ann's review"
        spec["steps"].insert(2, {"id": "tidy", "type": "code", "settings": {"code": "x"}})
        spec["canvas"]["steps"]["tidy"] = {"x": 1, "y": 2}
        spec["data"].append({"name": "mood", "type": "text"})

    def bob_edits(spec: dict[str, Any]) -> None:
        write = _step(spec, "write_prompt")
        write["settings"]["user"] = write["settings"]["user"] + "\nSign it 'The team'."
        write["settings"]["system"] = "Be brief."
        _step(spec, "send")["description"] = "Bob was here"
        spec["steps"].append({"id": "log", "type": "code", "settings": {"code": "y"}})
        spec["connections"].append({"from": "send", "to": "log"})
        spec["canvas"]["steps"]["input"] = {"x": 50, "y": 50}

    _edit(ann, ann_edits)
    _edit(bob, bob_edits)
    _sync(ann, bob)
    merged = model.to_spec(ann)
    assert merged == model.to_spec(bob), "both end with the same flow"
    write = _step(merged, "write_prompt")["settings"]
    assert write["user"].startswith("Hello! Write a reply")
    assert write["user"].endswith("{email}\nSign it 'The team'.")
    assert write["system"] == "Be brief."
    assert _step(merged, "review")["name"] == "Ann's review"
    assert _step(merged, "send")["description"] == "Bob was here"
    ids = [s["id"] for s in merged["steps"]]
    assert len(ids) == len(set(ids)) == len(flow["steps"]) + 2
    assert ids.index("tidy") == 2 and ids[-1] == "log"
    assert any(c["from"] == "send" and c["to"] == "log" for c in merged["connections"])
    assert merged["canvas"]["steps"]["input"] == {"x": 50, "y": 50}
    assert merged["canvas"]["steps"]["tidy"] == {"x": 1, "y": 2}
    assert [f["name"] for f in merged["data"]][-1] == "mood"
    parse_spec(merged)


def test_deleting_a_step_wins_over_editing_it_and_moves_keep_edits():
    flow = spec_json(load_template("approve-reply"))
    start = model.new_doc()
    model.seed(start, flow)
    ann, bob = _copy(start), _copy(start)
    _edit(ann, lambda s: s["steps"].remove(_step(s, "send")))
    _edit(bob, lambda s: _step(s, "send")["settings"].update(code="changed"))

    def move(spec: dict[str, Any]) -> None:
        review = _step(spec, "review")
        spec["steps"].remove(review)
        spec["steps"].insert(0, review)

    _edit(bob, move)
    _sync(ann, bob)
    merged = model.to_spec(ann)
    assert merged == model.to_spec(bob)
    ids = [s["id"] for s in merged["steps"]]
    assert "send" not in ids and ids[0] == "review"


def test_text_changes_count_characters_not_bytes():
    doc = model.new_doc()
    flow = {"name": "x", "steps": [{"id": "a", "type": "code", "settings": {"code": "a😀b—é"}}]}
    model.seed(doc, flow)
    other = _copy(doc)
    _edit(doc, lambda s: s["steps"][0]["settings"].update(code="a😀X b—é"))
    _edit(other, lambda s: s["steps"][0]["settings"].update(code="a😀b—é!"))
    _sync(doc, other)
    assert model.to_spec(doc)["steps"][0]["settings"]["code"] == "a😀X b—é!"
    assert model.to_spec(other) == model.to_spec(doc)


def test_a_change_from_an_older_copy_is_placed_by_the_text_around_it():
    """A save from an editor that wasn't live, or a file changed on disk: only what changed
    from its base is written, where the surrounding text is now."""
    text = Text("Line one.\nLine two.\nLine three.")
    doc = model.new_doc()
    doc.get("t", type=Map)["t"] = text
    base = str(text)
    model.patch_text(text, None, "Ann first. " + base)
    model.patch_text(text, base, base.replace("Line two.", "Line 2!"))
    assert str(text) == "Ann first. Line one.\nLine 2!\nLine three."
    # Text it can't place replaces the whole text (the newer change wins).
    model.patch_text(text, "nothing like it", "Replaced")
    assert str(text) == "Replaced"


def test_an_unchanged_field_in_an_old_copy_does_not_undo_someone_elses_edit():
    flow = spec_json(load_template("approve-reply"))
    doc = model.new_doc()
    model.seed(doc, flow)
    _edit(doc, lambda s: _step(s, "review").update(name="Newer name"))
    old = copy.deepcopy(flow)
    _step(old, "send")["name"] = "Saved offline"
    model.apply_spec(doc, flow, old)
    merged = model.to_spec(doc)
    assert _step(merged, "review")["name"] == "Newer name"
    assert _step(merged, "send")["name"] == "Saved offline"


# ── a real server and clients like the editor ───────────────────────────────


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ThreadServer:
    """The API app served by uvicorn on its own thread and event loop."""

    def __init__(self, app: Any):
        self.app, self.port = app, _free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.server.serve())

    def start(self) -> ThreadServer:
        self.thread.start()
        deadline = time.monotonic() + 60
        while not self.server.started:
            assert self.thread.is_alive() and time.monotonic() < deadline, "server didn't start"
            time.sleep(0.05)
        return self

    def call(self, coro: Any) -> Any:
        """Run a coroutine on the server's loop (its database lives there)."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(30)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(30)


@pytest.fixture
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rooms_module, "QUIET", 0.2)
    monkeypatch.setattr(rooms_module, "MAX_WAIT", 1.0)
    monkeypatch.setattr(rooms_module, "WATCH", 0.3)
    monkeypatch.setattr(rooms_module, "POLL", 0.3)


@pytest.fixture
def server(tmp_path: Path, fast: None) -> Iterator[ThreadServer]:
    app = create_app(
        home=tmp_path / "home",
        workspace=tmp_path / "flows",
        static_dir=tmp_path / "no-web",
        worker=False,
    )
    running = ThreadServer(app).start()
    yield running
    running.stop()


@pytest.fixture
def auth_server(tmp_path: Path, fast: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setenv("EASYCHAIN_AUTH", "on")
    app = create_app(
        home=tmp_path / "home",
        workspace=tmp_path / "flows",
        static_dir=tmp_path / "no-web",
        worker=False,
    )
    running = ThreadServer(app).start()
    yield running
    running.stop()


class Peer:
    """A browser tab in the flow: a shared document, kept in step with the room."""

    def __init__(
        self, base: str, flow_id: str, cookies: dict[str, str] | None = None, **query: str
    ):
        self.base, self.flow_id = base, flow_id
        self.cookies = cookies or {}
        self.query = query
        self.doc = model.new_doc()
        self.messages: list[dict[str, Any]] = []
        self.seen = asyncio.Condition()
        self.n = 0
        self.socket: Any = None
        self.task: asyncio.Task[Any] | None = None
        self.welcome: dict[str, Any] = {}
        self.closed: Any = None

    @property
    def spec(self) -> dict[str, Any]:
        return model.to_spec(self.doc)

    async def connect(self, sync: bool = True) -> Peer:
        query = "&".join(f"{k}={v}" for k, v in self.query.items())
        url = f"{self.base.replace('http', 'ws', 1)}/api/flows/{self.flow_id}/live?{query}"
        headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        self.socket = await websockets.connect(
            url, additional_headers=headers if self.cookies else None
        )
        self.task = asyncio.create_task(self._read())
        self.welcome = await self.wait("welcome")
        if sync:
            await self.sync()
        return self

    async def sync(self) -> None:
        mark = len(self.messages)
        await self.send({"t": "sync", "sv": _b64(self.doc.get_state())})
        reply = await self.wait("sync", after=mark)
        self.doc.apply_update(base64.b64decode(reply["u"]))
        mine = self.doc.get_update(base64.b64decode(reply["sv"]))
        if len(mine) > 2:
            await self.push(mine)

    async def _read(self) -> None:
        try:
            async for raw in self.socket:
                message = json.loads(raw)
                if message.get("t") == "update":
                    self.doc.apply_update(base64.b64decode(message["u"]))
                async with self.seen:
                    self.messages.append(message)
                    self.seen.notify_all()
        except websockets.ConnectionClosed as exc:
            self.closed = exc
        async with self.seen:
            self.closed = self.closed or True
            self.seen.notify_all()

    async def send(self, message: dict[str, Any]) -> None:
        await self.socket.send(json.dumps(message))

    async def wait(
        self,
        kind: str,
        *,
        after: int = 0,
        where: Callable[[dict], bool] = lambda m: True,
        timeout: float = 15,
    ) -> dict[str, Any]:
        async def found() -> dict[str, Any]:
            async with self.seen:
                while True:
                    for m in self.messages[after:]:
                        if m.get("t") == kind and where(m):
                            return m
                    if self.closed:
                        raise AssertionError(f"closed before {kind}: {self.closed!r}")
                    await self.seen.wait()

        return await asyncio.wait_for(found(), timeout)

    async def push(self, update: bytes) -> dict[str, Any]:
        self.n += 1
        mark = len(self.messages)
        await self.send({"t": "update", "u": _b64(update), "n": self.n})
        n = self.n
        return await self.wait_either(
            ("ack", "refused"), after=mark, where=lambda m: m.get("n") == n
        )

    async def wait_either(self, kinds: tuple[str, ...], **kw: Any) -> dict[str, Any]:
        where = kw.pop("where", lambda m: True)
        tasks = [asyncio.create_task(self.wait(k, where=where, **kw)) for k in kinds]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        return next(iter(done)).result()

    async def edit(self, change: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
        before = self.doc.get_state()
        _edit(self.doc, change)
        answer = await self.push(self.doc.get_update(before))
        if answer["t"] == "refused":
            # As the editor does: drop the copy and take the room's again.
            self.doc = model.new_doc()
            await self.sync()
        return answer

    async def saved(self, after: int = 0, timeout: float = 15) -> dict[str, Any]:
        return await self.wait("saved", after=after, timeout=timeout)

    async def close(self) -> None:
        if self.socket is not None:
            await self.socket.close()
        if self.task is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.task, 5)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


@contextlib.asynccontextmanager
async def peers(*made: Peer) -> AsyncIterator[tuple[Peer, ...]]:
    try:
        for p in made:
            await p.connect()
        yield made
    finally:
        for p in made:
            await p.close()


async def _until(check: Callable[[], Any], timeout: float = 15) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        await asyncio.sleep(0.05)
    raise AssertionError("timed out waiting")


def _file(server: Any, flow_id: str, workspace: Path | None = None) -> dict[str, Any]:
    folder = workspace or Path(server.app.state.flows.workspace)
    return spec_json(loads_spec((folder / f"{flow_id}.flow.yaml").read_text(encoding="utf-8")))


async def _new_flow(http: httpx.AsyncClient, template: str = "approve-reply") -> str:
    made = await http.post("/api/flows", json={"template": template})
    assert made.status_code == 201, made.text
    return made.json()["id"]


async def test_two_people_edit_one_flow_at_once_and_the_file_matches(server: ThreadServer):
    async with httpx.AsyncClient(base_url=server.url) as http:
        flow_id = await _new_flow(http)
        async with peers(Peer(server.url, flow_id), Peer(server.url, flow_id)) as (ann, bob):
            assert ann.spec == bob.spec and _step(ann.spec, "write_prompt")
            listed = next(p for p in bob.welcome["people"] if p["s"] == ann.welcome["session"])
            # someone who hasn't said where they are yet: nothing selected, no pointer
            assert listed["selected"] == [] and listed["pointer"] is None
            # who is where
            await ann.send({"t": "presence", "selected": ["review"], "pointer": {"x": 10, "y": 20}})
            seen = await bob.wait("presence", where=lambda m: m["s"] == ann.welcome["session"])
            assert seen["selected"] == ["review"] and seen["pointer"] == {"x": 10.0, "y": 20.0}
            assert seen["person"]["name"] and seen["person"]["initials"]

            # different steps, and the same Instructions box, at the same time
            def ann_change(s: dict[str, Any]) -> None:
                _step(s, "review")["name"] = "Ann checks it"
                w = _step(s, "write_prompt")["settings"]
                w["user"] = "Dear customer team: " + w["user"]

            def bob_change(s: dict[str, Any]) -> None:
                _step(s, "send")["name"] = "Bob sends it"
                w = _step(s, "write_prompt")["settings"]
                w["user"] = w["user"] + "\nThanks!"

            mark = len(ann.messages)
            acks = await asyncio.gather(ann.edit(ann_change), bob.edit(bob_change))
            assert all(a["t"] == "ack" and a["id"] for a in acks)
            await _until(
                lambda: ann.spec == bob.spec and _step(ann.spec, "send")["name"] == "Bob sends it"
            )
            await _until(lambda: _step(bob.spec, "review")["name"] == "Ann checks it")
            user = _step(ann.spec, "write_prompt")["settings"]["user"]
            assert user.startswith("Dear customer team: Write a reply") and user.endswith(
                "{email}\nThanks!"
            )
            saved = await ann.saved(after=mark)
            assert saved["version_id"]
            await _until(lambda: _same_flow(_file(server, flow_id), ann.spec))
            versions = (await http.get(f"/api/flows/{flow_id}/versions")).json()
            assert any(v.get("id") == saved["version_id"] for v in versions)
            # the API reads what the room wrote
            got = (await http.get(f"/api/flows/{flow_id}")).json()["spec"]
            assert _same_flow(got, ann.spec)


async def test_a_change_that_makes_the_flow_invalid_is_not_written(server: ThreadServer):
    async with httpx.AsyncClient(base_url=server.url) as http:
        flow_id = await _new_flow(http)
        before = _file(server, flow_id)
        async with peers(Peer(server.url, flow_id)) as (ann,):
            mark = len(ann.messages)
            await ann.edit(lambda s: _step(s, "send").update(type="no_such_step"))
            problem = await ann.wait("problem", after=mark)
            assert "can't be saved" in problem["message"]
            assert _file(server, flow_id) == before
            await ann.edit(lambda s: _step(s, "send").update(type="code"))
            await ann.saved(after=mark)


async def test_reconnecting_after_offline_edits_merges_them(server: ThreadServer):
    async with httpx.AsyncClient(base_url=server.url) as http:
        flow_id = await _new_flow(http)
        ann, bob = Peer(server.url, flow_id), Peer(server.url, flow_id)
        async with peers(bob):
            await ann.connect()
            await ann.close()  # offline
            _edit(ann.doc, lambda s: _step(s, "review").update(name="Edited offline"))
            await bob.edit(lambda s: _step(s, "send").update(name="Edited live"))
            ann.messages.clear()
            ann.closed = None
            await ann.connect()  # sync sends what the room lacks and gets what it missed
            try:
                await _until(lambda: _step(bob.spec, "review")["name"] == "Edited offline")
                assert ann.spec == bob.spec
                assert _step(ann.spec, "send")["name"] == "Edited live"
                await _until(
                    lambda: _step(_file(server, flow_id), "review")["name"] == "Edited offline"
                )
            finally:
                await ann.close()


async def test_a_flow_file_changed_on_disk_is_merged_into_the_open_flow(server: ThreadServer):
    async with httpx.AsyncClient(base_url=server.url) as http:
        flow_id = await _new_flow(http)
        path = Path(server.app.state.flows.workspace) / f"{flow_id}.flow.yaml"
        async with peers(Peer(server.url, flow_id)) as (ann,):
            await ann.edit(lambda s: _step(s, "review").update(name="Typed in the editor"))
            await ann.saved()
            # a git pull changes another step
            on_disk = spec_json(loads_spec(path.read_text(encoding="utf-8")))
            _step(on_disk, "send")["name"] = "Changed by git"
            path.write_text(dumps_spec(parse_spec(on_disk)), encoding="utf-8", newline="\n")
            notice = await ann.wait("notice")
            assert "changed outside Easy Chain" in notice["message"]
            await _until(lambda: _step(ann.spec, "send")["name"] == "Changed by git")
            assert _step(ann.spec, "review")["name"] == "Typed in the editor"
            # a broken file isn't overwritten; editing waits until it's fixed
            path.write_text("steps: [", encoding="utf-8")
            problem = await ann.wait("problem")
            assert "has problems" in problem["message"]
            mark = len(ann.messages)
            await ann.edit(lambda s: _step(s, "input").update(name="Waits"))
            await asyncio.sleep(1.0)
            assert path.read_text(encoding="utf-8") == "steps: ["
            path.write_text(dumps_spec(parse_spec(on_disk)), encoding="utf-8", newline="\n")
            await ann.saved(after=mark)
            written = _file(server, flow_id)
            assert _step(written, "input")["name"] == "Waits"
            assert _step(written, "review")["name"] == "Typed in the editor"
            assert _step(written, "send")["name"] == "Changed by git"


async def test_a_save_from_an_editor_that_isnt_live_merges_with_the_room(server: ThreadServer):
    async with httpx.AsyncClient(base_url=server.url) as http:
        flow_id = await _new_flow(http)
        loaded = (await http.get(f"/api/flows/{flow_id}")).json()["spec"]
        async with peers(Peer(server.url, flow_id)) as (ann,):
            await ann.edit(lambda s: _step(s, "review").update(name="Live edit"))
            mine = copy.deepcopy(loaded)
            _step(mine, "send")["name"] = "Saved the old way"
            saved = await http.put(f"/api/flows/{flow_id}", json={"spec": mine, "base": loaded})
            assert saved.status_code == 200, saved.text
            assert saved.json()["version_id"]
            await _until(lambda: _step(ann.spec, "send")["name"] == "Saved the old way")
            assert _step(ann.spec, "review")["name"] == "Live edit", "not overwritten"
            written = _file(server, flow_id)
            assert _step(written, "send")["name"] == "Saved the old way"
            assert _step(written, "review")["name"] == "Live edit"
            # A plain save (no base) is the whole flow, as before.
            plain = copy.deepcopy(loaded)
            assert (await http.put(f"/api/flows/{flow_id}", json=plain)).status_code == 200
            await _until(
                lambda: _step(ann.spec, "review")["name"] == _step(loaded, "review")["name"]
            )


async def test_applying_a_suggestion_goes_through_the_open_flow(server: ThreadServer):
    async with httpx.AsyncClient(base_url=server.url) as http:
        flow_id = await _new_flow(http)
        spec = (await http.get(f"/api/flows/{flow_id}")).json()["spec"]
        original = {
            "system": _step(spec, "write_prompt")["settings"]["system"],
            "user": _step(spec, "write_prompt")["settings"]["user"],
            "examples": [],
        }
        better = {**original, "system": "You write short, kind replies."}
        opt_id = "opt-live"

        async def add() -> None:
            async with server.app.state.hub.db._tx() as conn:
                await conn.execute(
                    optimisations.insert().values(
                        id=opt_id,
                        workspace_id="default",
                        flow_id=flow_id,
                        step_id="write_prompt",
                        version_id="v",
                        status="done",
                        settings={},
                        cases=[],
                        done=1,
                        total=1,
                        created_at=time.time(),
                        results={
                            "target": {"step": "write_prompt", "name": "Write the prompt"},
                            "original": {"fields": original},
                            "candidates": [{"number": 1, "status": "done", "fields": better}],
                        },
                    )
                )

        server.call(add())
        async with peers(Peer(server.url, flow_id), Peer(server.url, flow_id)) as (ann, bob):
            await bob.edit(lambda s: _step(s, "review").update(name="Bob's unsaved edit"))
            mark = len(ann.messages)
            applied = await http.post(
                f"/api/optimisations/{opt_id}/apply",
                json={"candidate": 1},
                headers={"X-EasyChain-Session": ann.welcome["session"]},
            )
            assert applied.status_code == 200, applied.text
            update = await ann.wait("update", after=mark, where=lambda m: m.get("for"))
            assert update["for"] == ann.welcome["session"], "Ann's to undo"
            await _until(
                lambda: _step(bob.spec, "write_prompt")["settings"]["system"] == better["system"]
            )
            assert _step(ann.spec, "review")["name"] == "Bob's unsaved edit"
            written = _file(server, flow_id)
            assert _step(written, "write_prompt")["settings"]["system"] == better["system"]
            assert _step(written, "review")["name"] == "Bob's unsaved edit"
            # Someone changes the text: the suggestion is for another text now.
            await bob.edit(lambda s: _step(s, "write_prompt")["settings"].update(system="Mine"))
            again = await http.post(f"/api/optimisations/{opt_id}/apply", json={"candidate": 1})
            assert again.status_code == 409


async def test_delete_closes_the_room_and_forgets_it(server: ThreadServer):
    async with httpx.AsyncClient(base_url=server.url) as http:
        flow_id = await _new_flow(http)
        async with peers(Peer(server.url, flow_id)) as (ann,):
            await ann.edit(lambda s: _step(s, "review").update(name="x"))
            assert (await http.delete(f"/api/flows/{flow_id}")).status_code == 200
            gone = await ann.wait("deleted")
            assert "deleted" in gone["message"]

        async def rows() -> int:
            async with server.app.state.hub.db.reader.connect() as conn:
                found = await conn.execute(sa.text("SELECT count(*) FROM collab_updates"))
                return int(found.scalar() or 0)

        assert server.call(rows()) == 0
        missing = Peer(server.url, flow_id)
        with pytest.raises(AssertionError):
            await missing.connect()
        assert getattr(missing.closed, "rcvd", None) is None or missing.closed.rcvd.code == 4404


# ── people, roles and workspaces ────────────────────────────────────────────


async def _people(server: ThreadServer, http: httpx.AsyncClient) -> dict[str, dict[str, str]]:
    """An Owner, an Editor, a Runner and a Viewer, signed in: each one's cookies."""
    code = server.call(server.app.state.hub.accounts.setup_code())
    done = await http.post(
        "/api/auth/setup",
        json={
            "code": code,
            "email": "olive@example.com",
            "name": "Olive Owner",
            "password": PASSWORD,
        },
    )
    assert done.status_code == 200, done.text
    cookies = {"owner": dict(http.cookies)}
    for role in ("editor", "runner", "viewer"):
        added = await http.post(
            "/api/people",
            json={
                "email": f"{role}@example.com",
                "name": f"{role.title()} Person",
                "role": role,
                "password": PASSWORD,
            },
        )
        assert added.status_code == 201, added.text
    for role in ("editor", "runner", "viewer"):
        async with httpx.AsyncClient(base_url=server.url) as other:
            signed = await other.post(
                "/api/auth/login", json={"email": f"{role}@example.com", "password": PASSWORD}
            )
            assert signed.status_code == 200, signed.text
            cookies[role] = dict(other.cookies)
    return cookies


async def test_read_only_roles_see_live_changes_but_cannot_make_them(auth_server: ThreadServer):
    async with httpx.AsyncClient(base_url=auth_server.url) as http:
        who = await _people(auth_server, http)
        flow_id = await _new_flow(http)
        url = auth_server.url
        async with peers(
            Peer(url, flow_id, who["editor"]),
            Peer(url, flow_id, who["runner"]),
            Peer(url, flow_id, who["viewer"]),
        ) as (editor, runner, viewer):
            assert (
                editor.welcome["me"]["can_edit"] and editor.welcome["me"]["name"] == "Editor Person"
            )
            assert editor.welcome["me"]["initials"] == "EP"
            assert not runner.welcome["me"]["can_edit"] and runner.welcome["me"]["can_comment"]
            assert not viewer.welcome["me"]["can_edit"] and not viewer.welcome["me"]["can_comment"]
            for reader in (runner, viewer):
                refused = await reader.edit(lambda s: _step(s, "review").update(name="Not allowed"))
                assert refused["t"] == "refused" and "can't change flows" in refused["message"]
            await editor.edit(lambda s: _step(s, "review").update(name="Editor's change"))
            for reader in (runner, viewer):
                await _until(lambda r=reader: _step(r.spec, "review")["name"] == "Editor's change")
            await editor.saved()
            assert _step(_file(auth_server, flow_id), "review")["name"] == "Editor's change"
            # readers can still say where they are
            await viewer.send({"t": "presence", "selected": ["send"], "pointer": None})
            seen = await editor.wait(
                "presence", where=lambda m: m["s"] == viewer.welcome["session"]
            )
            assert seen["person"]["role"] == "Viewer"

        # nobody signed in: refused
        anonymous = Peer(url, flow_id)
        with pytest.raises((AssertionError, websockets.InvalidStatus, websockets.ConnectionClosed)):
            await anonymous.connect()


async def test_audit_names_who_contributed_once_per_save(auth_server: ThreadServer):
    async with httpx.AsyncClient(base_url=auth_server.url) as http:
        who = await _people(auth_server, http)
        flow_id = await _new_flow(http)
        url = auth_server.url
        async with peers(Peer(url, flow_id, who["editor"]), Peer(url, flow_id, who["owner"])) as (
            ed,
            ol,
        ):
            mark = len(ed.messages)
            await ed.edit(lambda s: _step(s, "review").update(name="one"))
            await ol.edit(lambda s: _step(s, "send").update(name="two"))
            saved = await ed.saved(after=mark)
            await _until(lambda: _step(_file(auth_server, flow_id), "send")["name"] == "two")
            entries = (await http.get("/api/audit", params={"kind": "flow.save"})).json()["entries"]
            live = [
                e for e in entries if e["target"] == flow_id and (e.get("detail") or {}).get("live")
            ]
            people = sorted({p for e in live for p in e["detail"]["people"]})
            assert people == ["Editor Person", "Olive Owner"] and set(saved["by"]) <= set(people)
            assert {e["actor"] for e in live} <= {"Editor Person", "Olive Owner"}
            # throttled: more typing doesn't add entries for the same people
            count = len(live)
            mark = len(ed.messages)
            await ed.edit(lambda s: _step(s, "review").update(name="three"))
            await ed.saved(after=mark)
            entries = (await http.get("/api/audit", params={"kind": "flow.save"})).json()["entries"]
            live = [
                e for e in entries if e["target"] == flow_id and (e.get("detail") or {}).get("live")
            ]
            assert len(live) == count


async def test_comments_on_steps(auth_server: ThreadServer, monkeypatch: pytest.MonkeyPatch):
    async with httpx.AsyncClient(base_url=auth_server.url) as http:
        who = await _people(auth_server, http)
        flow_id = await _new_flow(http)
        clients = {
            r: httpx.AsyncClient(base_url=auth_server.url, cookies=c) for r, c in who.items()
        }
        try:
            async with peers(Peer(auth_server.url, flow_id, who["viewer"])) as (viewer,):
                mark = len(viewer.messages)
                made = await clients["runner"].post(
                    f"/api/flows/{flow_id}/comments",
                    json={"step": "review", "body": "Is 80 words right?"},
                )
                assert made.status_code == 200, made.text
                await viewer.wait("comments", after=mark)
                thread = made.json()["threads"][0]
                assert thread["author"] == "Runner Person" and thread["step"] == "review"
                reply = await clients["editor"].post(
                    f"/api/flows/{flow_id}/comments",
                    json={"step": "review", "body": "Yes", "thread": thread["id"]},
                )
                assert reply.status_code == 200
                resolved = await clients["editor"].post(
                    f"/api/flows/{flow_id}/comments/{thread['id']}/resolve", json={"resolved": True}
                )
                assert resolved.status_code == 200
                read = (await clients["viewer"].get(f"/api/flows/{flow_id}/comments")).json()[
                    "threads"
                ]
                assert (
                    read[0]["replies"][0]["body"] == "Yes"
                    and read[0]["replies"][0]["author"] == "Editor Person"
                )
                assert read[0]["resolved_by"] == "Editor Person" and read[0]["resolved_at"]
                # a Viewer reads, never writes
                no = await clients["viewer"].post(
                    f"/api/flows/{flow_id}/comments", json={"step": "review", "body": "Me too"}
                )
                assert no.status_code == 403
                no = await clients["viewer"].post(
                    f"/api/flows/{flow_id}/comments/{thread['id']}/resolve",
                    json={"resolved": False},
                )
                assert no.status_code == 403
                assert (
                    await clients["runner"].post(
                        f"/api/flows/{flow_id}/comments", json={"step": "review", "body": "  "}
                    )
                ).status_code == 422
                assert (
                    await clients["runner"].post(
                        "/api/flows/nope/comments", json={"step": "review", "body": "x"}
                    )
                ).status_code == 404
                # a Runner reopens it
                reopened = await clients["runner"].post(
                    f"/api/flows/{flow_id}/comments/{thread['id']}/resolve",
                    json={"resolved": False},
                )
                assert reopened.status_code == 200
                assert reopened.json()["threads"][0]["resolved_at"] is None
                too_long = await clients["runner"].post(
                    f"/api/flows/{flow_id}/comments", json={"step": "review", "body": "x" * 4001}
                )
                assert too_long.status_code == 422
                monkeypatch.setattr(collab_api, "MAX_COMMENTS", 2)
                full = await clients["runner"].post(
                    f"/api/flows/{flow_id}/comments", json={"step": "review", "body": "Third"}
                )
                assert full.status_code == 409 and "the most it can have" in full.text
                monkeypatch.undo()
                entries = (await http.get("/api/audit", params={"kind": "comment."})).json()[
                    "entries"
                ]
                assert {e["action"] for e in entries} == {"comment.add", "comment.resolve"}
                assert "Is 80 words right?" not in json.dumps(entries), "never the text"
            # deleting the flow deletes its comments
            assert (await http.delete(f"/api/flows/{flow_id}")).status_code == 200

            async def left() -> int:
                async with auth_server.app.state.hub.db.reader.connect() as conn:
                    found = await conn.execute(sa.text("SELECT count(*) FROM flow_comments"))
                    return int(found.scalar() or 0)

            assert auth_server.call(left()) == 0
        finally:
            for c in clients.values():
                await c.aclose()


async def test_another_workspace_cant_reach_the_flow(auth_server: ThreadServer):
    async with httpx.AsyncClient(base_url=auth_server.url) as http:
        who = await _people(auth_server, http)
        flow_id = await _new_flow(http)
        made = await http.post("/api/workspaces", json={"name": "Other team"})
        assert made.status_code in (200, 201), made.text
        other = made.json()["id"]
        # The Owner is in both: in the other workspace there's no such flow.
        there = Peer(auth_server.url, flow_id, who["owner"], workspace=other)
        with pytest.raises(AssertionError):
            await there.connect()
        assert getattr(there.closed, "rcvd", None) is not None and there.closed.rcvd.code == 4404
        # The Editor isn't a member of the other workspace at all.
        outsider = Peer(auth_server.url, flow_id, who["editor"], workspace=other)
        with pytest.raises((AssertionError, websockets.InvalidStatus, websockets.ConnectionClosed)):
            await outsider.connect()
        # and comments too
        listed = await http.get(
            f"/api/flows/{flow_id}/comments", headers={"X-EasyChain-Workspace": other}
        )
        assert listed.status_code == 404
        # A page on another site can't open the flow with someone's cookie (hostguard.py).
        cookie = "; ".join(f"{k}={v}" for k, v in who["editor"].items())
        url = f"{auth_server.url.replace('http', 'ws', 1)}/api/flows/{flow_id}/live"
        with pytest.raises((websockets.InvalidStatus, websockets.ConnectionClosed)):
            async with websockets.connect(
                url, additional_headers={"Cookie": cookie}, origin="https://evil.example"
            ) as socket:
                await socket.recv()


# ── two server processes on Postgres ────────────────────────────────────────


@pytest.fixture(scope="module")
def pg_base() -> Iterator[str | None]:
    if not pg.available():
        yield None
        return
    with pg.server() as url:
        yield url


def _start(port: int, url: str, home: Path, workspace: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            sys.executable, "-m", "easychain.cli", "dev", "--port", str(port),
            "--database-url", url, "--home", str(home), "--workspace", str(workspace), "--no-worker",
        ],
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )  # fmt: skip


async def _healthy(base: str, proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 90
    async with httpx.AsyncClient(base_url=base) as http:
        while time.monotonic() < deadline:
            assert proc.poll() is None, (
                proc.stdout.read().decode(errors="replace") if proc.stdout else ""
            )
            with contextlib.suppress(httpx.HTTPError):
                if (await http.get("/api/health")).status_code == 200:
                    return
            await asyncio.sleep(0.25)
    raise AssertionError("the server didn't start")


async def test_two_server_processes_on_postgres_share_a_room(pg_base: str | None, tmp_path: Path):
    if pg_base is None:
        pytest.skip("Postgres isn't available here")
    url = pg.new_database(pg_base)
    home, workspace = tmp_path / "home", tmp_path / "flows"
    workspace.mkdir()
    ports = [_free_port(), _free_port()]
    first = _start(ports[0], url, home, workspace)
    try:
        await _healthy(f"http://127.0.0.1:{ports[0]}", first)  # migrates the database
        second = _start(ports[1], url, home, workspace)
        try:
            await _healthy(f"http://127.0.0.1:{ports[1]}", second)
            one, two = (f"http://127.0.0.1:{p}" for p in ports)
            async with httpx.AsyncClient(base_url=one) as http:
                flow_id = await _new_flow(http)
            async with peers(Peer(one, flow_id), Peer(two, flow_id)) as (ann, bob):
                ann_s = ann.welcome["session"]
                # Bob, on the other server, learns Ann is here before she does anything
                await bob.wait("presence", where=lambda m: m["s"] == ann_s)
                await ann.send({"t": "presence", "selected": ["send"], "pointer": {"x": 1, "y": 2}})
                seen = await bob.wait(
                    "presence", where=lambda m: m["s"] == ann_s and m["selected"] == ["send"]
                )
                assert seen["pointer"] == {"x": 1.0, "y": 2.0}, "who is where crosses servers"

                def ann_change(s: dict[str, Any]) -> None:
                    _step(s, "review")["name"] = "From server one"
                    w = _step(s, "write_prompt")["settings"]
                    w["user"] = "A " + w["user"]

                def bob_change(s: dict[str, Any]) -> None:
                    _step(s, "send")["name"] = "From server two"
                    w = _step(s, "write_prompt")["settings"]
                    w["user"] = w["user"] + " B"

                await asyncio.gather(ann.edit(ann_change), bob.edit(bob_change))
                await _until(lambda: ann.spec == bob.spec and _step(ann.spec, "send")["name"] == "From server two" and _step(bob.spec, "review")["name"] == "From server one", timeout=20)  # fmt: skip
                user = _step(ann.spec, "write_prompt")["settings"]["user"]
                assert user.startswith("A Write") and user.endswith(" B")
                await _until(
                    lambda: _same_flow(_file(None, flow_id, workspace), ann.spec), timeout=30
                )
                async with httpx.AsyncClient(base_url=two) as http:
                    versions = (await http.get(f"/api/flows/{flow_id}/versions")).json()
                    assert versions
        finally:
            second.kill()
            second.wait(15)
    finally:
        first.kill()
        first.wait(15)
