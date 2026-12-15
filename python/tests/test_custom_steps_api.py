"""The custom step registry through the API (Phase 6.2, docs/custom-steps.md).

Phase 6 "Done when" #2: a custom step made and tested in one workspace, published and shared,
installs into another workspace and runs there, on SQLite and on Postgres. Then roles, the audit
log, .easystep files, and flows pinned to a version.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from easychain.custom_steps import StepPackage, starter
from easychain.server.app import create_app

from . import pg
from .conftest import input_step, output_step
from .test_auth import add_person, setup_owner, sign_in

B = {"X-EasyChain-Workspace": "team-b"}
CODE_V2 = (
    "def run(data, settings):\n"
    "    words = str(data.get(settings['source']) or '').split()\n"
    "    return {settings['save_as']: len(words) * settings['times']}\n"
)


def _app(tmp_path: Path, database_url: str | None = None):
    return create_app(
        home=tmp_path / "home",
        workspace=tmp_path / "flows",
        static_dir=tmp_path / "no-web",
        database_url=database_url,
        worker_options={"poll": 0.05, "schedules": False},
    )


@pytest.fixture(scope="module")
def pg_base() -> Iterator[str | None]:
    if not pg.available():
        yield None
        return
    with pg.server() as url:
        yield url


@pytest.fixture(params=["sqlite", "postgres"])
def database_url(request: pytest.FixtureRequest, tmp_path: Path) -> str:
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path / 'easychain.db'}"
    base = request.getfixturevalue("pg_base")
    if base is None:
        pytest.skip("Postgres isn't available here")
    return pg.new_database(base)


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    """Sign-in off: the one person is the Owner of both workspaces."""
    with TestClient(_app(tmp_path)) as test_client:
        made = test_client.post("/api/workspaces", json={"name": "Team B", "id": "team-b"})
        assert made.status_code == 201, made.text
        yield test_client


def counting_flow(version: str = "0.1.0", **values: Any) -> dict:
    return {
        "name": "Count the words",
        "steps": [
            input_step("answer"),
            {
                "id": "count",
                "type": "custom",
                "settings": {"package": "word-count", "version": version, "values": values},
            },
            output_step("word_count"),
        ],
        "connections": [{"from": "input", "to": "count"}, {"from": "count", "to": "output"}],
    }


def run(client: TestClient, flow_id: str, inputs: dict, headers: dict | None = None) -> dict:
    response = client.post(
        "/api/runs",
        json={"flow_id": flow_id, "inputs": inputs, "background": True},
        headers=headers or {},
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["run_id"]
    for _ in range(400):
        found = client.get(f"/api/runs/{run_id}", headers=headers or {}).json()
        if found["status"] not in ("queued", "running"):
            return found
        time.sleep(0.05)
    raise AssertionError("the run didn't finish")


def publish(client: TestClient, package: StepPackage | None = None, headers: dict | None = None):
    """Make the package (if it isn't yet) and publish it."""
    package = package or starter("word-count")
    client.post(
        "/api/custom-steps", json={"id": package.id, "package": package.to_dict()}, headers=headers
    )
    return client.post(
        f"/api/custom-steps/{package.id}/publish",
        json={"package": package.to_dict()},
        headers=headers or {},
    )


def entries(client: TestClient, headers: dict | None = None) -> list[tuple[str, str, dict]]:
    log = client.get("/api/audit", params={"limit": 200}, headers=headers or {}).json()["entries"]
    return [(e["action"], e["target"], e.get("detail") or {}) for e in reversed(log)]


# ── Done when #2 ─────────────────────────────────────────────────────────────


def test_a_step_made_in_one_workspace_installs_and_runs_in_another(
    tmp_path: Path, database_url: str
):
    with TestClient(_app(tmp_path, database_url)) as client:
        assert client.post("/api/workspaces", json={"name": "Team B", "id": "team-b"}).is_success
        # Workspace A makes the step (a working example) and changes it.
        made = client.post("/api/custom-steps", json={"id": "word-count", "name": "Word count"})
        assert made.status_code == 201, made.text
        draft = made.json()["package"]
        assert made.json()["files"]["step.py"].startswith("def run(data, settings):")
        draft["manifest"]["description"] = "Counts words, for every team."
        saved = client.put("/api/custom-steps/word-count", json={"package": draft})
        assert saved.status_code == 200 and saved.json()["problems"] == []
        # ...tests it...
        tested = client.post("/api/custom-steps/word-count/test", json={})
        assert tested.status_code == 200, tested.text
        assert (tested.json()["passed"], tested.json()["total"]) == (2, 2)
        # ...publishes it (its tests run again; it is installed in A)...
        published = client.post("/api/custom-steps/word-count/publish", json={})
        assert published.status_code == 201, published.text
        assert published.json()["tests"]["passed"] == 2
        assert published.json()["next_version"] == "0.1.1"
        # ...and shares it with the server.
        shared = client.post("/api/custom-steps/word-count/versions/0.1.0/share")
        assert shared.status_code == 200, shared.text

        # Workspace B finds it in the registry, not installed yet.
        registry = client.get("/api/custom-steps/registry", headers=B).json()["packages"]
        (found,) = registry
        assert found["id"] == "word-count" and found["mine"] is False
        assert found["description"] == "Counts words, for every team."
        assert [(v["version"], v["installed"]) for v in found["versions"]] == [("0.1.0", False)]
        # It reviews the code and what the step reads and writes before installing.
        review = client.get("/api/custom-steps/word-count/versions/0.1.0", headers=B).json()
        assert "def run(data, settings):" in review["files"]["step.py"]
        assert (review["reads"], review["writes"]) == (["{source}"], ["{save_as}"])
        assert review["registry"]["shared"] and review["registry"]["tests"]["passed"] == 2
        assert review["installed"] is False
        installed = client.post("/api/custom-steps/word-count/versions/0.1.0/install", headers=B)
        assert installed.status_code == 200, installed.text
        # It is in B's Step library now, with its form.
        steps = client.get("/api/catalog", headers=B).json()["steps"]
        entry = next(s for s in steps if s.get("key") == "custom:word-count@0.1.0")
        assert entry["in_palette"] and entry["label"] == "Word count"
        assert [f["key"] for f in entry["form"]] == ["values.source", "values.save_as"]
        # B uses it in a flow, which runs.
        flow_id = client.post(
            "/api/flows", json={"spec": counting_flow(source="answer")}, headers=B
        ).json()["id"]
        checked = client.post("/api/check", json=counting_flow(source="answer"), headers=B)
        assert [i for i in checked.json()["issues"] if i["level"] == "error"] == []
        done = run(client, flow_id, {"answer": "one two three"}, B)
        assert done["status"] == "ok", done
        assert done["output"] == {"word_count": 3}

        # Every change is in the audit log of the workspace it happened in.
        actions_a = [(a, t) for a, t, _ in entries(client) if a.startswith("custom_step.")]
        assert actions_a == [
            ("custom_step.create", "word-count"),
            ("custom_step.save", "word-count"),
            ("custom_step.test", "word-count"),
            ("custom_step.publish", "word-count"),
            ("custom_step.share", "word-count"),
        ]
        actions_b = [
            (a, t, d.get("version"))
            for a, t, d in entries(client, B)
            if a.startswith("custom_step.")
        ]
        assert actions_b == [("custom_step.install", "word-count", "0.1.0")]


def test_installed_steps_belong_to_their_workspace(client: TestClient):
    assert publish(client).status_code == 201
    assert client.get("/api/catalog").json()["steps"][-1]["key"] == "custom:word-count@0.1.0"
    keys = [s.get("key") for s in client.get("/api/catalog", headers=B).json()["steps"]]
    assert "custom:word-count@0.1.0" not in keys
    # A flow in B that uses it says it isn't installed there, and how to get it.
    issues = client.post("/api/check", json=counting_flow(), headers=B).json()["issues"]
    (issue,) = [i for i in issues if i["code"] == "custom_package_missing"]
    assert issue["fix"]["kind"] == "open_custom_steps"
    # B can't see A's package (only its shared versions) or install an unshared version.
    assert client.get("/api/custom-steps/word-count", headers=B).status_code == 404
    refused = client.post("/api/custom-steps/word-count/versions/0.1.0/install", headers=B)
    assert refused.status_code == 404 and "may not have shared it" in refused.json()["message"]
    assert client.get("/api/custom-steps/word-count/versions/0.1.0", headers=B).status_code == 404
    assert client.get("/api/custom-steps/registry", headers=B).json()["packages"] == []
    # Unsharing takes it out of the registry; B's installed copy stays.
    client.post("/api/custom-steps/word-count/versions/0.1.0/share")
    client.post("/api/custom-steps/word-count/versions/0.1.0/install", headers=B)
    assert client.delete("/api/custom-steps/word-count/versions/0.1.0/share").json() == {
        "shared": False
    }
    assert client.get("/api/custom-steps/registry", headers=B).json()["packages"] == []
    installed = client.get("/api/custom-steps", headers=B).json()["installed"]
    assert [(i["id"], i["version"]) for i in installed] == [("word-count", "0.1.0")]


# ── publishing ───────────────────────────────────────────────────────────────


def test_publishing_needs_passing_tests_and_a_new_version(client: TestClient):
    client.post("/api/custom-steps", json={"id": "word-count"})
    failing = starter("word-count").to_dict()
    failing["tests"] = [
        {"name": "Wrong", "inputs": {"answer": "a b"}, "expect": {"output.word_count": 7}}
    ]
    refused = client.post("/api/custom-steps/word-count/publish", json={"package": failing})
    assert refused.status_code == 422
    detail = refused.json()
    assert "1 of 1 test case(s) failed" in detail["message"]
    assert detail["results"][0]["passed"] is False
    no_tests = {**failing, "tests": []}
    refused = client.post("/api/custom-steps/word-count/publish", json={"package": no_tests})
    assert "Add at least one test case" in refused.json()["message"]
    broken = {**starter("word-count").to_dict(), "code": "def run(data):\n    return {}\n"}
    refused = client.post("/api/custom-steps/word-count/publish", json={"package": broken})
    assert refused.status_code == 422
    assert any("exactly two arguments" in p for p in refused.json()["problems"])
    assert (
        client.post("/api/custom-steps/word-count/test", json={"package": broken}).status_code
        == 422
    )
    assert (
        client.post("/api/custom-steps/word-count/test", json={"package": no_tests}).status_code
        == 422
    )
    assert publish(client).status_code == 201
    again = publish(client)
    assert again.status_code == 409
    assert again.json()["suggestion"] == "0.1.1"
    assert "a version never changes" in again.json()["message"]
    other_id = {**starter("other").to_dict()}
    assert (
        client.post("/api/custom-steps/word-count/publish", json={"package": other_id}).status_code
        == 422
    )
    assert (
        client.post("/api/custom-steps/word-count/test", json={"package": other_id}).status_code
        == 422
    )
    listed = client.get("/api/custom-steps").json()
    (pkg,) = listed["packages"]
    assert [(v["version"], v["source"], v["shared"]) for v in pkg["versions"]] == [
        ("0.1.0", "published", False)
    ]
    assert listed["installed"][0]["flows"] == []


def test_package_ids_are_unique_on_the_server(client: TestClient):
    assert client.post("/api/custom-steps", json={"id": "word-count"}).status_code == 201
    again = client.post("/api/custom-steps", json={"id": "word-count"})
    assert again.status_code == 409 and "this workspace" in again.json()["message"]
    theirs = client.post("/api/custom-steps", json={"id": "word-count"}, headers=B)
    assert theirs.status_code == 409 and "another workspace" in theirs.json()["message"]
    assert client.post("/api/custom-steps", json={"id": "Word Count"}).status_code == 422
    assert client.post("/api/custom-steps", json={"id": "registry"}).status_code == 422
    given = starter("page-tools").to_dict()
    made = client.post("/api/custom-steps", json={"id": "page-tools", "package": given})
    assert made.status_code == 201 and made.json()["package"]["manifest"]["name"] == "Page tools"
    mismatch = client.post("/api/custom-steps", json={"id": "other", "package": given})
    assert mismatch.status_code == 422
    renamed = {**given, "manifest": {**given["manifest"], "id": "renamed"}}
    assert client.put("/api/custom-steps/page-tools", json={"package": renamed}).status_code == 422
    bad = client.put("/api/custom-steps/page-tools", json={"package": {"manifest": {}}})
    assert bad.status_code == 422 and bad.json()["problems"]
    shown = client.get("/api/custom-steps/page-tools").json()
    assert shown["problems"] == [] and set(shown["files"]) >= {"step.yaml", "step.py"}
    assert client.get("/api/custom-steps/Bad%20Id").status_code == 404


def test_deleting_a_package_keeps_installed_copies(client: TestClient):
    publish(client)
    client.post("/api/custom-steps/word-count/versions/0.1.0/share")
    client.post("/api/custom-steps/word-count/versions/0.1.0/install", headers=B)
    assert client.delete("/api/custom-steps/word-count").json() == {"deleted": True}
    assert client.get("/api/custom-steps/registry", headers=B).json()["packages"] == []
    installed = client.get("/api/custom-steps", headers=B).json()["installed"]
    assert [i["id"] for i in installed] == ["word-count"]
    # The installed copy can still be reviewed and downloaded where it is installed.
    assert (
        client.get("/api/custom-steps/word-count/versions/0.1.0", headers=B).json()["registry"]
        is None
    )
    assert client.get("/api/custom-steps/word-count/versions/0.1.0/file", headers=B).is_success


# ── versions ─────────────────────────────────────────────────────────────────


def _v2() -> StepPackage:
    data = starter("word-count").to_dict()
    data["manifest"]["version"] = "0.2.0"
    data["manifest"]["form"].append(
        {"key": "times", "label": "Times", "kind": "number", "default": 2, "min": 1}
    )
    data["code"] = CODE_V2
    data["code_js"] = ""
    data["tests"] = [
        {"name": "Doubles", "inputs": {"answer": "a b"}, "expect": {"output.word_count": 4}}
    ]
    return StepPackage.from_dict(data)


def test_a_new_version_never_changes_a_flow_pinned_to_the_old_one(client: TestClient):
    publish(client)
    flow_id = client.post("/api/flows", json={"spec": counting_flow(source="answer")}).json()["id"]
    assert run(client, flow_id, {"answer": "a b c"})["output"] == {"word_count": 3}
    assert publish(client, _v2()).status_code == 201
    # Both are installed; the flow still runs 0.1.0.
    assert client.get("/api/custom-steps/word-count").json()["installed"] == ["0.1.0", "0.2.0"]
    assert run(client, flow_id, {"answer": "a b c"})["output"] == {"word_count": 3}
    steps = client.get("/api/catalog").json()["steps"]
    palette = {s["key"]: s["in_palette"] for s in steps if s.get("package") == "word-count"}
    assert palette == {"custom:word-count@0.1.0": False, "custom:word-count@0.2.0": True}
    # The editor shows what updating changes before it does.
    diff = client.get(
        "/api/custom-steps/word-count/diff", params={"before": "0.1.0", "after": "0.2.0"}
    ).json()
    assert [f["key"] for f in diff["added"]] == ["times"]
    assert diff["code_changed"] and diff["code_js_changed"]
    # A version in use can't be removed; one not in use can.
    refused = client.delete("/api/custom-steps/word-count/versions/0.1.0/install")
    assert refused.status_code == 409
    assert refused.json()["flows"][0]["id"] == flow_id
    using = client.get("/api/custom-steps").json()["installed"]
    assert {i["version"]: [f["id"] for f in i["flows"]] for i in using} == {
        "0.1.0": [flow_id],
        "0.2.0": [],
    }
    # Updated (the version is in the spec), the flow runs the new code.
    client.put(f"/api/flows/{flow_id}", json=counting_flow("0.2.0", source="answer"))
    assert run(client, flow_id, {"answer": "a b c"})["output"] == {"word_count": 6}
    assert client.delete("/api/custom-steps/word-count/versions/0.1.0/install").json() == {
        "removed": True
    }
    assert client.delete("/api/custom-steps/word-count/versions/0.1.0/install").status_code == 404
    # A flow pinned to a version that isn't installed says so, and offers the one that is.
    issues = client.post("/api/check", json=counting_flow("0.1.0")).json()["issues"]
    (issue,) = [i for i in issues if i["code"] == "custom_version_missing"]
    assert issue["fix"] == {
        "kind": "set_setting",
        "label": "Use version 0.2.0",
        "params": {"key": "version", "value": "0.2.0"},
    }


def test_the_javascript_check_follows_the_package(client: TestClient):
    publish(client)
    publish(client, _v2())
    flow_id = client.post("/api/flows", json={"spec": counting_flow("0.2.0")}).json()["id"]
    refused = client.get(f"/api/flows/{flow_id}/export", params={"target": "js"})
    assert refused.status_code == 422
    codes = [i["code"] for i in refused.json()["issues"]]
    assert codes == ["js_custom_step_no_js"]
    client.put(f"/api/flows/{flow_id}", json=counting_flow("0.1.0"))
    exported = client.get(f"/api/flows/{flow_id}/export", params={"target": "js"})
    assert exported.status_code == 200, exported.text


# ── .easystep files ──────────────────────────────────────────────────────────


def test_a_version_travels_as_a_file(tmp_path: Path, client: TestClient):
    publish(client)
    got = client.get("/api/custom-steps/word-count/versions/0.1.0/file")
    assert got.headers["content-disposition"] == 'attachment; filename="word-count-0.1.0.easystep"'
    package = StepPackage.from_zip(got.content)
    assert package.checksum() == starter("word-count").checksum()
    # On another server, the file is reviewed (nothing runs), then imported and installed.
    with TestClient(_app(tmp_path / "other")) as other:
        preview = other.post(
            "/api/custom-steps/import/preview",
            files={"file": ("word-count-0.1.0.easystep", got.content, "application/zip")},
        )
        assert preview.status_code == 200, preview.text
        shown = preview.json()
        assert shown["outcome"] == "new_package" and shown["can_import"]
        assert "def run(data, settings):" in shown["files"]["step.py"]
        done = other.post(
            "/api/custom-steps/import",
            json={"data": base64.b64encode(got.content).decode("ascii")},
        )
        assert done.status_code == 201, done.text
        assert done.json()["outcome"] == "new_package" and done.json()["installed"]
        (pkg,) = other.get("/api/custom-steps").json()["packages"]
        assert [(v["version"], v["source"], v["tests"]) for v in pkg["versions"]] == [
            ("0.1.0", "imported", None)
        ]
        # The same file again: nothing new. Other code under the same number: refused.
        again = other.post("/api/custom-steps/import/preview", json={"data": _b64(package)})
        assert again.json()["outcome"] == "same"
        changed = StepPackage.from_dict(
            {**package.to_dict(), "code": "def run(data, settings):\n    return {}\n"}
        )
        clash = other.post("/api/custom-steps/import/preview", json={"data": _b64(changed)})
        assert clash.json()["outcome"] == "conflict" and not clash.json()["can_import"]
        refused = other.post("/api/custom-steps/import", json={"data": _b64(changed)})
        assert refused.status_code == 409
        newer = StepPackage.from_dict(
            {**package.to_dict(), "manifest": {**package.to_dict()["manifest"], "version": "0.3.0"}}
        )
        done = other.post("/api/custom-steps/import", json={"data": _b64(newer), "install": False})
        assert done.json()["outcome"] == "new_version" and not done.json()["installed"]
        # Owned by another workspace on that server: ask its Owner to share it.
        other.post("/api/workspaces", json={"name": "Team B", "id": "team-b"})
        theirs = StepPackage.from_dict(
            {**package.to_dict(), "manifest": {**package.to_dict()["manifest"], "version": "0.4.0"}}
        )
        elsewhere = other.post("/api/custom-steps/import", json={"data": _b64(theirs)}, headers=B)
        assert elsewhere.status_code == 409 and "Ask its Owner" in elsewhere.json()["message"]


def _b64(package: StepPackage) -> str:
    return base64.b64encode(package.to_zip()).decode("ascii")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"data": "not base64!"}, "base64"),
        ({"data": base64.b64encode(b"not a zip").decode()}, "isn't a .easystep file"),
    ],
)
def test_files_that_cant_be_imported_say_why(client: TestClient, body: dict, message: str):
    refused = client.post("/api/custom-steps/import", json=body)
    assert refused.status_code == 422 and message in refused.json()["message"]


def test_an_upload_without_a_file_is_refused(client: TestClient):
    refused = client.post("/api/custom-steps/import", files={"other": ("x", b"x")})
    assert refused.status_code == 422 and "`file`" in refused.json()["message"]
    problems = StepPackage.from_dict(
        {**starter("bad").to_dict(), "code": "def run(data):\n    return {}\n"}
    )
    refused = client.post("/api/custom-steps/import", json={"data": _b64(problems)})
    assert refused.status_code == 422 and refused.json()["problems"]


# ── roles ────────────────────────────────────────────────────────────────────


@pytest.fixture
def signed_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("EASYCHAIN_AUTH", "on")
    with TestClient(_app(tmp_path)) as test_client:
        setup_owner(test_client)
        assert test_client.post(
            "/api/workspaces", json={"name": "Team B", "id": "team-b"}
        ).is_success
        add_person(test_client, "ed@example.com", "editor")
        add_person(test_client, "vi@example.com", "viewer")
        test_client.post(
            "/api/people",
            json={
                "email": "bee@example.com",
                "name": "Bee",
                "role": "editor",
                "password": "correct horse battery",
            },
            headers=B,
        )
        test_client.post(
            "/api/people",
            json={
                "email": "bev@example.com",
                "name": "Bev",
                "role": "viewer",
                "password": "correct horse battery",
            },
            headers=B,
        )
        yield test_client


def test_who_may_make_publish_share_and_install(signed_in: TestClient):
    client = signed_in
    assert sign_in(client, "vi@example.com") == 200
    assert client.get("/api/custom-steps").status_code == 200
    assert client.get("/api/custom-steps/registry").status_code == 200
    assert client.post("/api/custom-steps", json={"id": "word-count"}).status_code == 403
    # Editors make, test and publish...
    assert sign_in(client, "ed@example.com") == 200
    assert client.post("/api/custom-steps", json={"id": "word-count"}).status_code == 201
    assert client.post("/api/custom-steps/word-count/test", json={}).status_code == 200
    assert client.post("/api/custom-steps/word-count/publish", json={}).status_code == 201
    # ...but sharing with every workspace is the Owner's call.
    refused = client.post("/api/custom-steps/word-count/versions/0.1.0/share")
    assert refused.status_code == 403
    assert sign_in(client, "owner@example.com") == 200
    assert client.post("/api/custom-steps/word-count/versions/0.1.0/share").status_code == 200
    # With a shared version, deleting the package needs an Owner too.
    assert sign_in(client, "ed@example.com") == 200
    assert client.delete("/api/custom-steps/word-count").status_code == 403
    # Installing needs an Editor of the workspace it goes into.
    assert sign_in(client, "bev@example.com") == 200
    assert client.get("/api/custom-steps/registry", headers=B).json()["packages"][0]["id"] == (
        "word-count"
    )
    url = "/api/custom-steps/word-count/versions/0.1.0/install"
    assert client.post(url, headers=B).status_code == 403
    assert sign_in(client, "bee@example.com") == 200
    assert client.post(url, headers=B).status_code == 200
    # An Editor of B can't change A's package.
    assert (
        client.put(
            "/api/custom-steps/word-count",
            json={"package": starter("word-count").to_dict()},
            headers=B,
        ).status_code
        == 404
    )
    entries_b = entries_signed_in(client, B)
    assert ("custom_step.install", "word-count", "Bee") in entries_b


def entries_signed_in(client: TestClient, headers: dict) -> list[tuple[str, str, str]]:
    assert sign_in(client, "owner@example.com") == 200
    log = client.get("/api/audit", params={"limit": 100}, headers=headers).json()["entries"]
    return [(e["action"], e["target"], e["actor"]) for e in log]


# ── the CLI against a server ─────────────────────────────────────────────────


class _Server:
    """``easychain steps`` talking to the test app (as httpx would to a real server)."""

    def __init__(self, client: TestClient, workspace: str | None):
        self.client = client
        self.headers = {"X-EasyChain-Workspace": workspace} if workspace else {}

    def __enter__(self) -> _Server:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def get(self, url: str, **kwargs: Any) -> Any:
        return self.client.get(url, headers=self.headers, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Any:
        return self.client.post(url, headers=self.headers, **kwargs)


def test_the_cli_publishes_shares_installs_and_lists(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
):
    from easychain.cli import main
    from easychain.custom_steps import cli

    monkeypatch.setattr(cli, "_client", lambda args: _Server(client, args.workspace))
    server = ["--server", "http://easychain.test"]
    starter("word-count").write_folder(tmp_path / "word-count")
    assert main(["steps", "publish", str(tmp_path / "word-count"), "--share", *server]) == 0
    out = capsys.readouterr().out
    assert "Published word-count 0.1.0 (2/2 test cases passed)" in out
    assert "Shared it with every workspace" in out
    # The same version again is refused, with the next number to use.
    assert main(["steps", "publish", str(tmp_path / "word-count"), *server]) == 1
    assert "for example 0.1.1" in capsys.readouterr().err
    team_b = [*server, "--workspace", "team-b"]
    assert main(["steps", "install", "word-count@0.1.0", *team_b]) == 0
    assert main(["steps", "install", "word-count@9.9.9", *team_b]) == 1
    assert "isn't in the registry" in capsys.readouterr().err
    assert main(["steps", "list", *team_b]) == 0
    listed = capsys.readouterr().out
    assert "word-count 0.1.0  Word count" in listed
    assert "word-count  Word count  (0.1.0; from" in listed
    # A file goes in as an import (owned by the workspace, installed there).
    other = starter("page-tools")
    (tmp_path / "page-tools.easystep").write_bytes(other.to_zip())
    assert main(["steps", "install", str(tmp_path / "page-tools.easystep"), *team_b]) == 0
    assert "Imported and installed page-tools 0.1.0" in capsys.readouterr().out
    # The very same file installs in another workspace too (that version is already here)...
    assert main(["steps", "install", str(tmp_path / "page-tools.easystep"), *server]) == 0
    capsys.readouterr()
    # ...but a new version of team B's package can only come from team B.
    data = other.to_dict()
    data["manifest"]["version"] = "0.2.0"
    (tmp_path / "page-tools-2.easystep").write_bytes(StepPackage.from_dict(data).to_zip())
    assert main(["steps", "install", str(tmp_path / "page-tools-2.easystep"), *server]) == 1
    assert "belongs to another workspace" in capsys.readouterr().err
    # Failing tests: not published, and each failure is shown.
    failing = tmp_path / "failing"
    starter("failing").write_folder(failing)
    (failing / "tests.yaml").write_text(
        "cases:\n- name: Wrong\n  inputs: {answer: a}\n  expect: {output.word_count: 9}\n",
        encoding="utf-8",
    )
    assert main(["steps", "publish", str(failing), *server]) == 1
    err = capsys.readouterr().err
    assert "1 of 1 test case(s) failed" in err and "✗ Wrong" in err


def test_the_web_editor_saves_tests_and_publishes_files(client: TestClient):
    """The web page edits the package's files as text (step.yaml, step.py, …)."""
    made = client.post("/api/custom-steps", json={"id": "word-count"}).json()
    files = made["files"]
    files["step.yaml"] = files["step.yaml"].replace("name: Word count", "name: Count words")
    saved = client.put("/api/custom-steps/word-count", json={"files": files})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["package"]["manifest"]["name"] == "Count words"
    assert [f["key"] for f in body["form"]] == ["values.source", "values.save_as"]
    assert body["defaults"] == {"values": {"source": "answer", "save_as": "word_count"}}
    assert client.get("/api/custom-steps/word-count").json()["form"] == body["form"]
    broken = client.put("/api/custom-steps/word-count", json={"files": {"step.py": ""}})
    assert broken.status_code == 422 and "no step.yaml" in broken.json()["message"]
    assert client.put("/api/custom-steps/word-count", json={}).status_code == 422
    tested = client.post("/api/custom-steps/word-count/test", json={"files": files})
    assert tested.json()["passed"] == 2
    published = client.post("/api/custom-steps/word-count/publish", json={"files": files})
    assert published.status_code == 201, published.text
    steps = client.get("/api/catalog").json()["steps"]
    assert next(s for s in steps if s.get("package") == "word-count")["label"] == "Count words"
