"""The import API: preview a file, import it into the caller's workspace (JSON or an upload),
plain-language errors, Editors only, and the audit log."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from easychain.compiler import compile_flow
from easychain.server.app import create_app
from easychain.spec import load_spec

from .conftest import TEMPLATES
from .test_auth import add_person, bearer, setup_owner, sign_in

FIXTURES = Path(__file__).parent / "fixtures" / "import"
B = {"X-EasyChain-Workspace": "team-b"}


def _app(tmp_path: Path):
    return create_app(
        home=tmp_path / "home",
        workspace=tmp_path / "flows",
        static_dir=tmp_path / "no-web",
        worker_options={"poll": 0.05, "schedules": False},
    )


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    """Sign-in off: the one person is the Owner of every workspace."""
    with TestClient(_app(tmp_path)) as test_client:
        made = test_client.post("/api/workspaces", json={"name": "Team B", "id": "team-b"})
        assert made.status_code == 201, made.text
        yield test_client


def text_of(*parts: str) -> str:
    return FIXTURES.joinpath(*parts).read_text(encoding="utf-8")


def test_preview_shows_what_a_file_becomes_and_saves_nothing(client: TestClient):
    response = client.post(
        "/api/import/preview",
        json={"text": text_of("langflow", "basic_prompting.json"), "filename": "basic.json"},
    )
    assert response.status_code == 200, response.text
    found = response.json()
    assert found["format"] == "langflow"
    assert found["format_label"] == "Langflow export (JSON)"
    assert found["name"] == "Basic Prompting"
    assert found["steps"] == 4
    assert found["step_types"] == {"input": 1, "instructions": 1, "ai_model": 1, "output": 1}
    assert found["spec"]["steps"][1]["type"] == "instructions"
    assert found["notes"][0].startswith("# Basic Prompting")
    assert found["problems"] == []
    assert client.get("/api/flows").json() == []


def test_import_saves_the_flow_in_the_callers_workspace(client: TestClient):
    exported = compile_flow(load_spec(TEMPLATES / "support-bot.flow.yaml")).source
    response = client.post(
        "/api/import", json={"text": exported, "filename": "support_bot.py"}, headers=B
    )
    assert response.status_code == 201, response.text
    made = response.json()
    assert made["format"] == "easychain" and made["notes"] == []
    assert made["id"] == "support-bot-over-docs"
    # Saved in Team B's workspace, not the default one.
    assert [f["id"] for f in client.get("/api/flows", headers=B).json()] == [made["id"]]
    assert client.get("/api/flows").json() == []
    saved = client.get(f"/api/flows/{made['id']}", headers=B).json()["spec"]
    assert saved == made["spec"]
    # The audit log says who imported what.
    entries = client.get("/api/audit", params={"action": "flow.import"}, headers=B).json()[
        "entries"
    ]
    assert entries[0]["target"] == made["id"]
    assert entries[0]["detail"]["source"] == "easychain"


def test_import_an_uploaded_file_and_rename_it(client: TestClient):
    raw = text_of("flowise", "tool_agent.json").encode("utf-8")
    response = client.post(
        "/api/import",
        files={"file": ("order-desk.json", b"\xef\xbb\xbf" + raw, "application/json")},
        data={"name": "Order desk"},
    )
    assert response.status_code == 201, response.text
    made = response.json()
    assert made["format"] == "flowise"
    assert made["name"] == "Order desk" and made["id"] == "order-desk"
    assert any("JavaScript" in note for note in made["notes"])
    # The notes are on the saved flow's canvas too.
    saved = client.get(f"/api/flows/{made['id']}").json()["spec"]
    assert [n["text"] for n in saved["canvas"]["notes"]] == made["notes"]


def test_import_errors_say_what_happened(client: TestClient):
    cases = [
        ({"text": '{"hello": "world"}'}, "isn't a Langflow or Flowise export"),
        ({"text": "def broken(:\n", "filename": "x.py"}, "isn't Python that can be read"),
        ({"text": "just words"}, "can't tell what this is"),
        ({"text": ""}, "Send the file's text"),
        ({"text": "x" * 2_000_001}, "too big"),
    ]
    for body, message in cases:
        response = client.post("/api/import/preview", json=body)
        assert response.status_code == 422, response.text
        assert message in response.json()["message"], response.text
    binary = client.post("/api/import", files={"file": ("x.py", b"\xff\xfe\x00bad", "text/plain")})
    assert binary.status_code == 422 and "isn't text" in binary.json()["message"]
    assert client.get("/api/flows").json() == []


def test_formats_are_listed(client: TestClient):
    formats = {f["id"] for f in client.get("/api/import/formats").json()}
    assert formats == {"easychain", "langgraph", "langflow", "flowise", "flow_spec"}


def test_only_editors_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("EASYCHAIN_AUTH", "on")
    with TestClient(_app(tmp_path)) as client:
        setup_owner(client)
        keys = {}
        for role in ("viewer", "runner", "editor"):
            add_person(client, f"{role}@example.com", role)
        for role in ("viewer", "runner", "editor"):
            assert sign_in(client, f"{role}@example.com") == 200
            keys[role] = client.post("/api/keys", json={"name": role}).json()["key"]
        client.cookies.clear()
        body = {"text": text_of("langgraph", "support_router.py"), "filename": "triage.py"}
        for role in ("viewer", "runner"):
            for path in ("/api/import/preview", "/api/import"):
                refused = client.post(path, json=body, headers=bearer(keys[role]))
                assert refused.status_code == 403, (role, path)
        assert (
            client.post(
                "/api/import/preview", json=body, headers=bearer(keys["editor"])
            ).status_code
            == 200
        )
        made = client.post("/api/import", json=body, headers=bearer(keys["editor"]))
        assert made.status_code == 201, made.text
        assert made.json()["name"] == "Support triage"
