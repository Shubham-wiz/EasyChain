"""The Easy Chain API server (FastAPI).

REST for flows, the step catalog, checks, code and exports; Server-Sent Events
for runs. It also serves the built web app, so one process is the whole app.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import re
import secrets as secrets_module
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
from fastapi import Body, Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .. import __version__
from .. import current_workspace as context
from ..compiler import CompileError, FlowAnalysis, compile_flow, validate
from ..compiler.issues import Fix, error, warning
from ..compiler.templates import secrets as template_secrets
from ..copilot import copilot_model, propose
from ..export import export_zip
from ..knowledge.store import KnowledgeStore
from ..providers import EMBEDDING_MODELS, PROVIDERS, flow_models, get_provider
from ..runtime import key_status
from ..runtime.gateway import MissingAPIKey, MissingPackage
from ..runtime.resources import open_resources
from ..runtime.sandbox import SandboxSettings, docker_status, effective_mode
from ..runtime.sandbox import prepare as prepare_sandbox
from ..skills import SkillError, SkillLibrary, library, use_library
from ..spec import FlowSpec, SpecError, loads_spec, parse_spec, spec_json
from ..spec.models import SPEC_VERSION
from ..spec.schema import flow_json_schema
from ..steps import catalog as step_catalog
from ..templates import list_templates, load_template
from ..templates.samples import ensure_sample_knowledge, ensure_samples
from ..testsets import add_cases
from . import notify
from .audit import WEBHOOK, AuditMiddleware, add_audit_routes, note
from .auth import auth_mode, authorize, principal_of, require
from .auth_api import add_auth_routes
from .collab_api import Comments, add_collab_routes
from .cron import CronError, next_fire
from .cron import describe as describe_cron
from .db import Database, checkpoint_url
from .environments_api import add_environment_routes
from .gateway import policy_for
from .gateway_api import add_gateway_routes
from .hostguard import HostGuard, allowed_hosts
from .hub import Busy, Hub, Invalid, NotFound
from .import_api import add_import_routes
from .integrations_api import add_integration_routes
from .knowledge_api import CUT_OFF, add_knowledge_routes, use_database
from .listen import listen
from .network import add_network_routes
from .observe_api import add_observe_routes
from .optimise_api import add_optimise_routes
from .publish_api import add_publish_routes
from .rooms import Rooms
from .secrets import SecretStore, VaultLocked, masked, unmasked
from .spaces import Space, Spaces, in_workspace
from .sso import add_sso_routes
from .steps_api import add_custom_step_routes
from .store import FlowNotFound, FlowStore
from .testruns_api import add_testrun_routes
from .testsets_api import add_testset_routes
from .worker import Worker, sandbox_settings
from .worker import fire as fire_trigger

log = logging.getLogger("easychain.server")

STATIC_DIR = Path(__file__).parent / "static"


# Longest texts the run database keeps (column sizes in db.py), so SQLite and Postgres
# accept the same requests.
MAX_FLOW_ID = 100
MAX_THREAD_ID = 100
MAX_TRIGGER = 40
MAX_NAME = 200


class RunRequest(BaseModel):
    flow_id: str | None = Field(default=None, max_length=MAX_FLOW_ID)
    spec: dict[str, Any] | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    thread_id: str | None = Field(default=None, max_length=MAX_THREAD_ID)
    stand_in: bool = False
    pause_before: list[str] = Field(default_factory=list)
    pause_after: list[str] = Field(default_factory=list)
    # Return {run_id} straight away instead of streaming the run's events.
    background: bool = False
    trigger: str | None = Field(default=None, max_length=MAX_TRIGGER)


class ResumeRequest(BaseModel):
    # {interrupt_id: answer}; or one answer when only one step is waiting.
    answers: dict[str, Any] | None = None
    answer: Any = None
    by: str | None = Field(default=None, max_length=MAX_NAME)
    background: bool = False


class ForkRequest(BaseModel):
    checkpoint_id: str
    update: dict[str, Any] | None = None
    pause_before: list[str] = Field(default_factory=list)
    pause_after: list[str] = Field(default_factory=list)
    background: bool = False


class AnswerRequest(BaseModel):
    action: str = "approve"
    value: Any = None
    comment: str = ""
    by: str | None = Field(default=None, max_length=MAX_NAME)


class TriggerRequest(BaseModel):
    flow_id: str = Field(max_length=MAX_FLOW_ID)
    kind: str = Field(pattern="^(webhook|schedule|upload|after_flow|email)$")
    name: str | None = Field(default=None, max_length=MAX_NAME)
    config: dict[str, Any] = Field(default_factory=dict)


class TriggerUpdate(BaseModel):
    enabled: bool | None = None
    name: str | None = Field(default=None, max_length=MAX_NAME)
    config: dict[str, Any] | None = None


class CreateFlowRequest(BaseModel):
    template: str | None = None
    name: str | None = None
    spec: dict[str, Any] | None = None
    yaml: str | None = None


class SecretValue(BaseModel):
    value: str


def _spec_or_422(data: dict[str, Any] | None) -> FlowSpec:
    if data is None:
        raise HTTPException(422, detail={"message": "Send a flow spec.", "problems": []})
    try:
        return parse_spec(data)
    except SpecError as exc:
        raise HTTPException(
            422, detail={"message": "The flow isn't valid.", "problems": exc.problems}
        ) from exc


def blank_flow(name: str = "My flow") -> FlowSpec:
    return parse_spec(
        {
            "name": name,
            "steps": [
                {
                    "id": "input",
                    "type": "input",
                    "name": "Input",
                    "settings": {"fields": [{"name": "question", "description": "What to ask"}]},
                },
                {"id": "output", "type": "output", "name": "Output"},
            ],
            "canvas": {"steps": {"input": {"x": 0, "y": 120}, "output": {"x": 720, "y": 120}}},
        }
    )


def _web_dir(static_dir: str | Path | None) -> Path:
    """Where the built web app is: the given folder, the package's copy, or a source checkout's."""
    chosen = static_dir or os.environ.get("EASYCHAIN_WEB_DIST")
    if chosen:
        return Path(chosen)
    if (STATIC_DIR / "index.html").exists():
        return STATIC_DIR
    # Running from a git checkout: serve what `pnpm build` produced, without copying it.
    checkout = Path(__file__).resolve().parents[4] / "apps" / "web" / "dist"
    return checkout if (checkout / "index.html").exists() else STATIC_DIR


def default_database_url(home: Path) -> str:
    return os.environ.get("EASYCHAIN_DATABASE_URL") or f"sqlite:///{home / 'easychain.db'}"


def create_app(
    workspace: str | Path | None = None,
    home: str | Path | None = None,
    static_dir: str | Path | None = None,
    database_url: str | None = None,
    worker: bool | None = None,
    worker_options: dict[str, Any] | None = None,
) -> FastAPI:
    """The API app. ``worker`` runs jobs inside this process too (the default for one-person use;
    set EASYCHAIN_WORKER=off when separate ``easychain worker`` processes do the work)."""
    home_path = Path(home or os.environ.get("EASYCHAIN_HOME") or Path.home() / ".easychain")
    workspace_path = Path(workspace or os.environ.get("EASYCHAIN_WORKSPACE") or home_path / "flows")
    flows = FlowStore(workspace_path)
    use_library(SkillLibrary(workspace_path / "skills"))
    vault = SecretStore(home_path)
    if vault.problem:
        log.warning(vault.problem)
    # Each workspace's flows, vault and skills (spaces.py); "default" has the ones above.
    spaces = Spaces(home_path, flows, vault)
    web_dir = _web_dir(static_dir)
    db_url = database_url or default_database_url(home_path)
    inline_worker = (
        worker if worker is not None else os.environ.get("EASYCHAIN_WORKER", "inline") != "off"
    )

    def prepare_samples() -> None:
        """The sample shop database and help-centre Knowledge Base the templates use."""
        try:
            ensure_samples(home_path)
            ensure_sample_knowledge()
        except Exception as exc:  # samples are a convenience; never block startup
            log.warning("Couldn't prepare the template samples: %s", exc)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        use_database(db_url)
        await asyncio.to_thread(prepare_samples)
        db = await Database.connect(db_url)
        try:
            # Documents with a reading job are a worker's to finish. Any others still marked
            # busy were being read by an older Easy Chain inside its API server: say so.
            keep = await db.ingesting()
            await asyncio.to_thread(lambda: KnowledgeStore().setup().fail_unfinished(CUT_OFF, keep))
        except Exception as exc:
            log.warning("Couldn't check the Knowledge Base documents: %s", exc)
        resources = await open_resources(checkpoint_url(db_url))
        app.state.hub = Hub(db, resources, flows, vault, spaces=spaces)
        # Flows people edit together (rooms.py, docs/collaboration.md).
        app.state.rooms = app.state.hub.rooms = Rooms(app.state.hub)
        listener = app.state.listener = listen(db_url, app.state.hub.bus)
        if auth_mode() == "on":
            code = await app.state.hub.accounts.setup_code()
            if code:
                # Only someone who can see the server's log can make the first account.
                public = os.environ.get("EASYCHAIN_PUBLIC_URL", "").rstrip("/")
                print(
                    f"Sign-in is on and there are no accounts yet. To make the first one (an "
                    f"Owner), open {public or 'Easy Chain'} and enter the code {code}.",
                    flush=True,
                )
        stop = asyncio.Event()
        task = None
        if inline_worker:
            runner = Worker(app.state.hub, **(worker_options or {}))
            app.state.worker = runner
            task = asyncio.create_task(runner.run(stop))
        try:
            yield
        finally:
            stop.set()
            if task is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(task, 15)
            try:
                await app.state.rooms.aclose()
            except Exception:
                log.exception("Couldn't write the flows being edited together")
            if listener is not None:
                await listener.aclose()
            await resources.aclose()
            await db.close()

    app = FastAPI(
        title="Easy Chain",
        version=__version__,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
        # Who is asking, and whether their role may use the route (server/auth.py); then the
        # rest of the request is in their workspace (spaces.py).
        dependencies=[Depends(authorize), Depends(in_workspace)],
    )
    app.state.flows, app.state.vault, app.state.spaces = flows, vault, spaces

    def space() -> Space:
        """The request's workspace: its flows, secrets vault and skills."""
        return spaces.get(context.current())

    add_auth_routes(app)
    add_audit_routes(app)
    add_network_routes(app)
    add_sso_routes(app)
    add_testset_routes(app)
    add_testrun_routes(app)
    add_optimise_routes(app)
    add_collab_routes(app)
    add_custom_step_routes(app)
    add_environment_routes(app)
    add_publish_routes(app)
    add_gateway_routes(app)
    add_observe_routes(app)
    app.add_middleware(AuditMiddleware)
    add_knowledge_routes(app, home_path)
    origins = os.environ.get(
        "EASYCHAIN_CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o for o in origins.split(",") if o],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Added last, so it runs first: other sites' pages never reach the API (see hostguard.py).
    app.add_middleware(HostGuard, hosts=allowed_hosts())

    # ── meta ────────────────────────────────────────────────────────────────

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        hub_ = getattr(app.state, "hub", None)
        return {
            "ok": True,
            "version": __version__,
            "spec_version": SPEC_VERSION,
            "workspace": str(workspace_path),
            "database": hub_.db.dialect if hub_ else None,
            "worker": "inline" if inline_worker else "external",
        }

    def providers_payload() -> list[dict[str, Any]]:
        status = key_status()
        return [
            {
                "id": p.id,
                "label": p.label,
                "key_env": p.key_env,
                "key_label": p.key_label,
                "key_url": p.key_url,
                "key_set": status[p.id],
                "key_source": space().vault.source(p.key_env) if p.key_env else None,
                "installed": p.installed(),
                "install": (f"pip install 'easychain[{p.extra}]'" if p.extra else None),
                "credentials": p.credentials,
                "settings": [
                    {"env": env, "label": label, "set": bool(os.environ.get(env))}
                    for env, label in p.settings_env
                ],
                "models": [
                    {
                        "id": f"{p.id}:{m.id}",
                        "label": m.label,
                        "input_per_m": m.input_per_m,
                        "output_per_m": m.output_per_m,
                    }
                    for m in p.models
                ],
            }
            for p in PROVIDERS.values()
        ]

    @app.get("/api/catalog")
    def catalog() -> dict[str, Any]:
        return {
            **step_catalog(),
            "providers": providers_payload(),
            "embedding_models": [
                {"id": m.id, "label": m.label, "dims": m.dims, "provider": m.provider}
                for m in EMBEDDING_MODELS.values()
            ],
            "spec_version": SPEC_VERSION,
            "field_types": [
                "text",
                "number",
                "yes_no",
                "list",
                "object",
                "file",
                "messages",
                "any",
            ],
            "update_rules": ["replace", "append", "merge", "add", "custom"],
        }

    @app.get("/api/schema")
    def schema() -> dict[str, Any]:
        return flow_json_schema()

    @app.get("/api/providers")
    def providers() -> list[dict[str, Any]]:
        return providers_payload()

    @app.get("/api/templates")
    def templates() -> list[dict[str, Any]]:
        status = key_status()
        return [
            {**t, "keys": [{**k, "set": status.get(k["provider"], False)} for k in t["keys"]]}
            for t in list_templates()
        ]

    @app.get("/api/templates/{template_id}")
    def template_spec(template_id: str) -> dict[str, Any]:
        """A template's flow (the canvas inserts a multi-agent pattern's steps from it)."""
        try:
            return spec_json(load_template(template_id))
        except KeyError:
            raise HTTPException(404, detail={"message": "That template doesn't exist."}) from None

    # ── flows ───────────────────────────────────────────────────────────────

    @app.get("/api/flows")
    def list_flows() -> list[dict[str, Any]]:
        return space().flows.list()

    @app.post("/api/flows", status_code=201)
    async def create_flow(req: CreateFlowRequest, request: Request) -> dict[str, Any]:
        if req.template:
            try:
                spec = load_template(req.template)
            except KeyError:
                raise HTTPException(
                    404, detail={"message": f"No template called '{req.template}'."}
                ) from None
            if req.name:
                spec = spec.model_copy(update={"name": req.name})
        elif req.yaml:
            try:
                spec = loads_spec(req.yaml)
            except SpecError as exc:
                raise HTTPException(
                    422,
                    detail={"message": "That file isn't a valid flow.", "problems": exc.problems},
                ) from exc
        elif req.spec:
            spec = _spec_or_422(req.spec)
        else:
            spec = blank_flow(req.name or "My flow")
        flow_id = space().flows.create(spec)
        await forget_live(flow_id)
        note(request, flow_id, name=spec.name)
        return {"id": flow_id, "spec": spec_json(spec)}

    async def forget_live(flow_id: str, message: str | None = None) -> None:
        """A flow was deleted, or made with the id of one deleted outside the app: what was
        kept of editing it together (and its comments) goes too."""
        rooms = getattr(app.state, "rooms", None)
        if rooms is not None:
            await rooms.forget(flow_id, message)
            await Comments(app.state.hub.db).forget(flow_id)

    def resolve_flow(flow_id: str) -> FlowSpec | None:
        """Flows used as Sub-flows come from the workspace."""
        try:
            return space().flows.get(flow_id)
        except (FlowNotFound, SpecError):
            return None

    def _get(flow_id: str) -> FlowSpec:
        try:
            return space().flows.get(flow_id)
        except FlowNotFound:
            raise HTTPException(
                404, detail={"message": "That flow doesn't exist (any more)."}
            ) from None
        except SpecError as exc:
            raise HTTPException(
                422,
                detail={"message": "The saved flow file has problems.", "problems": exc.problems},
            ) from exc

    @app.get("/api/flows/{flow_id}")
    def get_flow(flow_id: str) -> dict[str, Any]:
        return {"id": flow_id, "spec": spec_json(_get(flow_id))}

    @app.put("/api/flows/{flow_id}")
    async def save_flow(
        flow_id: str, request: Request, spec: dict[str, Any] = Body(...)
    ) -> dict[str, Any]:
        # The flow, or {"spec": the flow, "base": the flow as the editor loaded it}: then only
        # what changed from the base is saved, merged with what others changed meanwhile.
        base = None
        if isinstance(spec.get("spec"), dict) and "steps" not in spec:
            base = spec.get("base") if isinstance(spec.get("base"), dict) else None
            spec = spec["spec"]
        parsed = _spec_or_422(spec)
        if base is not None:
            base = spec_json(_spec_or_422(base))
        rooms = getattr(app.state, "rooms", None)
        try:
            if rooms is not None and await rooms.is_live(flow_id):
                # Someone has it open (or had): through its room, so they see it at once.
                version_id = await rooms.change(
                    flow_id,
                    spec_json(parsed),
                    base=base,
                    kind="save",
                    principal=principal_of(request),
                )
                return {"id": flow_id, "saved": True, "version_id": version_id}
            space().flows.save(flow_id, parsed)
        except FlowNotFound:
            raise HTTPException(404, detail={"message": "Bad flow id."}) from None
        except SpecError as exc:
            raise HTTPException(
                422,
                detail={"message": "The saved flow file has problems.", "problems": exc.problems},
            ) from exc
        version_id = None
        hub_ = getattr(app.state, "hub", None)
        if hub_ is not None:
            version_id = await hub_.db.save_version(flow_id, hub_.bundle(parsed), note="saved")
        return {"id": flow_id, "saved": True, "version_id": version_id}

    @app.delete("/api/flows/{flow_id}")
    async def delete_flow(flow_id: str) -> dict[str, Any]:
        try:
            space().flows.delete(flow_id)
        except FlowNotFound:
            raise HTTPException(404, detail={"message": "That flow doesn't exist."}) from None
        await forget_live(flow_id, "This flow was deleted.")
        return {"deleted": True}

    @app.get("/api/flows/{flow_id}/yaml", response_class=PlainTextResponse)
    def flow_yaml(flow_id: str) -> str:
        try:
            return space().flows.yaml(flow_id)
        except FlowNotFound:
            raise HTTPException(404, detail={"message": "That flow doesn't exist."}) from None

    @app.get("/api/flows/{flow_id}/export")
    def export_saved(flow_id: str, target: str = "python") -> Response:
        return _export(_get(flow_id), flow_id, target)

    # ── checks, code, export ───────────────────────────────────────────────

    def knowledge_issues(spec: FlowSpec) -> list[Any]:
        """Knowledge Base search steps: the base exists here and was built with the same model."""
        steps = [
            s for s in spec.steps if s.type == "knowledge_search" and s.settings.knowledge_base
        ]
        if not steps:
            return []

        try:
            store = KnowledgeStore().setup()
        except Exception:  # the knowledge database isn't reachable: the run will say so
            return []
        issues = []
        for step in steps:
            base = store.get_base(step.settings.knowledge_base, context.current())
            if base is None:
                issues.append(
                    warning(
                        "knowledge_base_missing",
                        f"There's no Knowledge Base “{step.settings.knowledge_base}” here yet.",
                        step=step.id,
                        setting="knowledge_base",
                        hint="Make it on the Knowledge page, or pick another one.",
                    )
                )
            elif base["embedding_model"] != step.settings.embedding_model:
                issues.append(
                    warning(
                        "knowledge_model_mismatch",
                        f"This step searches with {step.settings.embedding_model}, but the "
                        f"Knowledge Base was built with {base['embedding_model']}.",
                        step=step.id,
                        setting="knowledge_base",
                        fix=Fix(
                            "set_setting",
                            f"Use {base['embedding_model']}",
                            {"key": "embedding_model", "value": base["embedding_model"]},
                        ),
                    )
                )
        return issues

    def _secret_names(value: Any) -> list[str]:
        """``{secret:NAME}`` references anywhere in a setting (text, lists, mappings)."""
        if isinstance(value, str):
            return template_secrets(value)
        if isinstance(value, dict):
            return [n for v in value.values() for n in _secret_names(v)]
        if isinstance(value, list):
            return [n for v in value for n in _secret_names(v)]
        return []

    def _saved_setting(name: str) -> Any:
        """A saved setting (this workspace's, for those kept per workspace), read from this
        worker thread on the server's event loop."""
        try:
            return anyio.from_thread.run(hub().db.get_setting, space().setting(name), {}) or {}
        except Exception:  # no server loop (a script) or no settings yet
            return {}

    def sandbox_issues(spec: FlowSpec) -> list[Any]:
        """A Code step (or a custom step, which runs like one) will run without the sandbox,
        or can't run because it is required."""
        code_steps = [s for s in spec.steps if s.type in ("code", "custom")]
        if not code_steps:
            return []
        settings = sandbox_settings(_saved_setting("sandbox"))
        mode = effective_mode(settings)
        if settings.mode == "off" or mode == "docker":
            return []
        reason = docker_status()["reason"] or "Docker can't be used here."
        fix = Fix("open_settings", "Sandbox settings", {"tab": "sandbox"})
        if mode == "unavailable":
            return [
                error(
                    "sandbox_unavailable",
                    f"Code steps must run in the sandbox, but Docker can't be used: {reason}",
                    step=code_steps[0].id,
                    setting="code" if code_steps[0].type == "code" else None,
                    hint="Start Docker (Docker Desktop on Windows and macOS), or change the "
                    "sandbox in Settings.",
                    fix=fix,
                )
            ]
        return [
            warning(
                "sandbox_off",
                f"Code steps will run in Easy Chain's own process, not in a sandbox: {reason}",
                step=code_steps[0].id,
                setting="code" if code_steps[0].type == "code" else None,
                hint="Install and start Docker (Docker Desktop on Windows and macOS) to run "
                "them in a sandbox. Only run code you trust without one.",
                fix=fix,
            )
        ]

    def _mcp_servers() -> dict[str, dict[str, Any]]:
        """The MCP servers in Settings."""
        saved = _saved_setting("mcp")
        return {s.get("id"): s for s in saved.get("servers") or [] if isinstance(s, dict)}

    def runtime_issues(spec: FlowSpec, found: list[Any] = ()) -> list[Any]:
        """Checks that depend on this machine: missing API keys and secrets."""
        issues = []
        status = key_status()
        warned: set[tuple[str, str]] = set()
        for step_id, setting, model in flow_models(spec):
            provider = get_provider(model)
            if (
                provider
                and not status.get(provider.id, True)
                and (step_id, provider.id) not in warned
            ):
                warned.add((step_id, provider.id))
                issues.append(
                    warning(
                        "missing_key",
                        f"Add your {provider.key_label} to run this step (or use the stand-in AI).",
                        step=step_id,
                        setting=setting,
                        fix=Fix(
                            "add_key",
                            "Add your API key",
                            {"provider": provider.id, "env": provider.key_env},
                        ),
                    )
                )
        issues += knowledge_issues(spec)
        # Settings where a secret is already refused (a prompt, a question) need no second word.
        refused = {(i.step, i.setting) for i in found if "secret" in i.code}
        servers: dict[str, dict[str, Any]] | None = None
        for step in spec.steps:
            needed: dict[str, str] = {}  # secret name -> the setting that uses it
            settings = step.settings.model_dump() if hasattr(step.settings, "model_dump") else {}
            for key, value in settings.items():
                if (step.id, key) in refused:
                    continue
                for name in _secret_names(value):
                    needed.setdefault(name, key)
            if step.type == "ai_model" and settings.get("api_key"):
                needed.setdefault(settings["api_key"], "api_key")
            used = (
                [settings.get("server")]
                if step.type == "mcp_tool"
                else [m.get("server") for m in settings.get("mcp") or []]
                if step.type in ("agent", "deep_agent", "helper")
                else []
            )
            for server_id in filter(None, used):
                if servers is None:
                    servers = _mcp_servers()
                server = servers.get(server_id) or {}
                parts = [server.get("url"), server.get("headers"), server.get("env")]
                for name in _secret_names(parts):
                    needed.setdefault(name, "server" if step.type == "mcp_tool" else "mcp")
            for name, setting in sorted(needed.items()):
                if not space().vault.has(name):
                    issues.append(
                        warning(
                            "missing_secret",
                            f"The secret {name} isn't set yet.",
                            step=step.id,
                            setting=setting,
                            fix=Fix("add_secret", f"Add {name}", {"name": name}),
                        )
                    )
        return issues

    @app.post("/api/check")
    def check(spec: dict[str, Any] = Body(...), flow_id: str | None = None) -> dict[str, Any]:
        parsed = _spec_or_422(spec)
        an = FlowAnalysis(parsed, resolve=resolve_flow, flow_id=flow_id)
        issues = validate(parsed, analysis=an)
        issues += runtime_issues(parsed, issues) + sandbox_issues(parsed)
        return {"issues": [i.to_dict() for i in issues], "analysis": an.summary()}

    @app.post("/api/compile")
    def compile_endpoint(
        spec: dict[str, Any] = Body(...), flow_id: str | None = None, target: str = "python"
    ) -> dict[str, Any]:
        parsed = _spec_or_422(spec)
        if target == "js":
            return _compile_js(parsed, flow_id)
        try:
            compiled = compile_flow(
                parsed, allow_errors=True, resolve=resolve_flow, flow_id=flow_id
            )
        except Exception as exc:  # code can't be shown until the errors are fixed
            an = FlowAnalysis(parsed, resolve=resolve_flow, flow_id=flow_id)
            issues = [i.to_dict() for i in validate(parsed, analysis=an)]
            return {
                "source": None,
                "snippets": {},
                "requirements": [],
                "issues": issues,
                "error": str(exc),
            }
        return {
            "source": compiled.source,
            "module_name": compiled.module_name,
            "snippets": compiled.snippets,
            "requirements": compiled.requirements,
            "issues": [i.to_dict() for i in compiled.issues],
        }

    def _compile_js(spec: FlowSpec, flow_id: str | None) -> dict[str, Any]:
        """The LangGraph.js export: its TypeScript, its files and npm packages, and the checks
        (the usual ones and what only the JavaScript export can't do)."""
        from ..compiler.ts import compile_flow_ts

        try:
            compiled = compile_flow_ts(
                spec, allow_errors=True, resolve=resolve_flow, flow_id=flow_id
            )
        except Exception as exc:  # code can't be shown until the errors are fixed
            from ..compiler.ts import js_issues

            an = FlowAnalysis(spec, resolve=resolve_flow, flow_id=flow_id)
            issues = validate(spec, analysis=an) + js_issues(spec, an)
            return {
                "source": None,
                "files": {},
                "requirements": [],
                "issues": [i.to_dict() for i in issues],
                "error": str(exc),
                "target": "js",
            }
        return {
            "source": compiled.source,
            "module_name": compiled.module_name,
            "files": compiled.files,
            "requirements": [
                f"{name}@{version}" for name, version in compiled.dependencies.items()
            ],
            "issues": [i.to_dict() for i in compiled.issues],
            "target": "js",
        }

    def _export(spec: FlowSpec, flow_id: str | None = None, target: str = "python") -> Response:
        if target not in ("python", "js"):
            raise HTTPException(
                422, detail={"message": f"Unknown export target “{target}”: use python or js."}
            )
        try:
            data = export_zip(spec, resolve_flow, flow_id, target=target)
        except CompileError as exc:
            raise HTTPException(
                422,
                detail={
                    "message": "Fix the flow's errors before exporting.",
                    "issues": [i.to_dict() for i in exc.issues],
                },
            ) from exc
        from ..compiler import module_name

        filename = f"{module_name(spec.name)}.zip"
        return Response(
            data,
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/export")
    def export(
        spec: dict[str, Any] = Body(...), flow_id: str | None = None, target: str = "python"
    ) -> Response:
        return _export(_spec_or_422(spec), flow_id, target)

    # ── runs ────────────────────────────────────────────────────────────────

    def hub() -> Hub:
        found = getattr(app.state, "hub", None)
        if found is None:
            raise HTTPException(503, detail={"message": "The server is still starting."})
        return found

    add_integration_routes(app, hub)
    add_import_routes(app)

    def sse(event: dict[str, Any]) -> str:
        data = json.dumps(event, ensure_ascii=False, default=str)
        return f"id: {event.get('event_id', '')}\nevent: {event.get('type', 'message')}\ndata: {data}\n\n"

    def stream(
        run_id: str, after: int = 0, headers: dict[str, str] | None = None
    ) -> StreamingResponse:
        async def events():
            async for event in hub().tail(run_id, after):
                yield sse(event)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Run-Id": run_id,
                **(headers or {}),
            },
        )

    async def last_event_id(run_id: str) -> int:
        events = await hub().db.events_after(run_id, 0, limit=100000)
        return events[-1]["event_id"] if events else 0

    def hub_errors(exc: Exception) -> HTTPException:
        if isinstance(exc, Busy):
            return HTTPException(409, detail={"message": str(exc), "kind": "busy"})
        if isinstance(exc, NotFound):
            return HTTPException(404, detail={"message": str(exc)})
        return HTTPException(409, detail={"message": str(exc)})

    def run_summary(run: dict[str, Any]) -> dict[str, Any]:
        return {
            "run_id": run["id"],
            "flow_id": run["flow_id"],
            "flow": run["flow_name"],
            "version_id": run["version_id"],
            "thread_id": run["thread_id"],
            "status": run["status"],
            "trigger": run["trigger"],
            "environment": run.get("environment"),
            "started_by": run.get("started_by_name"),
            "parent_run_id": run["parent_run_id"],
            "inputs": run["inputs"],
            "options": run["options"],
            "output": run["output"],
            "error": run["error"],
            "usage": run["usage"],
            "cost": run["cost"],
            "pending": run["pending"],
            "checkpoint_id": run["checkpoint_id"],
            "started": run["started_at"] or run["created_at"],
            "created": run["created_at"],
            "finished": run["finished_at"],
            "duration_ms": run["duration_ms"],
        }

    @app.post("/api/runs")
    async def start_run(req: RunRequest, request: Request) -> Response:
        if req.spec is not None:
            # Running a flow given in full (not a saved one) can run any code: an Editor's call.
            require(request, "editor")
        spec = _spec_or_422(req.spec) if req.spec is not None else _get(req.flow_id or "")
        try:
            run_id = await hub().start_run(
                spec,
                flow_id=req.flow_id,
                inputs=req.inputs,
                thread_id=req.thread_id,
                stand_in=req.stand_in,
                pause_before=req.pause_before,
                pause_after=req.pause_after,
                trigger=req.trigger or "manual",
            )
        except (Busy, NotFound, Invalid) as exc:
            raise hub_errors(exc) from exc
        note(request, req.flow_id or f"a flow given in full ({spec.name})", run=run_id)
        if req.background:
            run = await hub().db.get_run(run_id)
            return JSONResponse({"run_id": run_id, "thread_id": run["thread_id"]}, status_code=202)
        return stream(run_id)

    @app.get("/api/runs")
    async def list_runs(
        flow_id: str | None = None,
        thread_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        rows = await hub().db.list_runs(
            flow_id=flow_id, thread_id=thread_id, status=status, limit=limit
        )
        return [run_summary(r) for r in rows]

    def _here(row: dict[str, Any] | None) -> dict[str, Any] | None:
        """The row, if it is the request's workspace's (another's looks like it isn't there)."""
        if row is None or (row.get("workspace_id") or "default") != context.current():
            return None
        return row

    async def _run_or_404(run_id: str) -> dict[str, Any]:
        run = _here(await hub().db.get_run(run_id))
        if run is None:
            raise HTTPException(404, detail={"message": "That run doesn't exist."})
        return run

    @app.get("/api/runs/{run_id}")
    async def get_run(run_id: str) -> dict[str, Any]:
        run = await _run_or_404(run_id)
        events = await hub().db.events_after(run_id, 0, limit=100000, include_tokens=False)
        return {**run_summary(run), "events": events}

    @app.get("/api/runs/{run_id}/events")
    async def run_events(run_id: str, request: Request, after: int = 0) -> StreamingResponse:
        await _run_or_404(run_id)
        last = request.headers.get("last-event-id")
        if last and last.isdigit():
            after = max(after, int(last))
        return stream(run_id, after)

    @app.websocket("/api/runs/{run_id}/ws")
    async def run_socket(socket: WebSocket, run_id: str, after: int = 0) -> None:
        await socket.accept()
        if _here(await hub().db.get_run(run_id)) is None:
            await socket.send_json({"type": "error", "message": "That run doesn't exist."})
            await socket.close(code=4404)
            return

        gone = asyncio.Event()

        async def listen() -> None:
            try:
                while True:
                    message = await socket.receive_json()
                    if message.get("type") == "cancel":
                        await hub().cancel(run_id)
            except (WebSocketDisconnect, RuntimeError, ValueError):
                gone.set()

        listener = asyncio.create_task(listen())
        try:
            async for event in hub().tail(run_id, after, until="end", stop=gone):
                await socket.send_text(json.dumps(event, ensure_ascii=False, default=str))
        except WebSocketDisconnect:
            pass
        finally:
            listener.cancel()
            with contextlib.suppress(Exception):
                await socket.close()

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel_run(run_id: str) -> dict[str, Any]:
        await _run_or_404(run_id)
        return {"run_id": run_id, "status": await hub().cancel(run_id)}

    @app.post("/api/runs/{run_id}/resume")
    async def resume_run(run_id: str, req: ResumeRequest, request: Request) -> Response:
        run = await _run_or_404(run_id)
        answers = dict(req.answers or {})
        if req.answer is not None or not answers:
            waiting = (run.get("pending") or {}).get("interrupts") or []
            if len(waiting) != 1:
                raise HTTPException(
                    409, detail={"message": "Say which waiting step each answer is for (answers)."}
                )
            answers = {waiting[0]["id"]: req.answer}
        after = await last_event_id(run_id)
        try:
            # Check first, so a refused answer doesn't close its Inbox item.
            await hub().check_resumable(run_id)
            for interrupt_id in answers:
                for item in await hub().db.list_inbox(status="open"):
                    if item["run_id"] == run_id and item["interrupt_id"] == interrupt_id:
                        await hub().db.answer_inbox(
                            item["id"], answers[interrupt_id], _answered_by(request, req.by)
                        )
            await hub().resume(run_id, answers)
        except (Busy, NotFound, Invalid) as exc:
            raise hub_errors(exc) from exc
        if req.background:
            return JSONResponse({"run_id": run_id, "status": "queued"}, status_code=202)
        return stream(run_id, after)

    @app.post("/api/runs/{run_id}/continue")
    async def continue_run(run_id: str, background: bool = False, step: bool = False) -> Response:
        """Carry on; ``step=true`` runs only the next step, then pauses again (step over)."""
        await _run_or_404(run_id)
        after = await last_event_id(run_id)
        try:
            await hub().continue_run(run_id, step=step)
        except (Busy, NotFound, Invalid) as exc:
            raise hub_errors(exc) from exc
        if background:
            return JSONResponse({"run_id": run_id, "status": "queued"}, status_code=202)
        return stream(run_id, after)

    @app.post("/api/runs/{run_id}/fork")
    async def fork_run(run_id: str, req: ForkRequest) -> Response:
        await _run_or_404(run_id)
        try:
            new_id = await hub().fork(
                run_id, req.checkpoint_id, req.update, req.pause_before, req.pause_after
            )
        except (Busy, NotFound, Invalid) as exc:
            raise hub_errors(exc) from exc
        if req.background:
            return JSONResponse({"run_id": new_id}, status_code=202)
        return stream(new_id)

    @app.get("/api/runs/{run_id}/savepoints")
    async def save_points(run_id: str) -> list[dict[str, Any]]:
        await _run_or_404(run_id)
        try:
            return await hub().save_points(run_id)
        except NotFound as exc:
            raise hub_errors(exc) from exc

    @app.get("/api/threads")
    async def list_threads(flow_id: str | None = None) -> list[dict[str, Any]]:
        return await hub().db.list_threads(flow_id)

    # ── the Inbox ───────────────────────────────────────────────────────────

    @app.get("/api/inbox")
    async def list_inbox(status: str | None = "open") -> list[dict[str, Any]]:
        return await hub().db.list_inbox(status or None)

    @app.get("/api/inbox/{item_id}")
    async def get_inbox(item_id: str) -> dict[str, Any]:
        item = _here(await hub().db.get_inbox(item_id))
        if item is None:
            raise HTTPException(404, detail={"message": "That Inbox item doesn't exist."})
        return item

    def _answered_by(request: Request, given: str | None) -> str | None:
        """Who answered: the signed-in person (sign-in on), or what the client said (off)."""
        principal = principal_of(request)
        if principal is not None and principal.user_id is not None:
            return principal.label
        return given

    @app.post("/api/inbox/{item_id}/answer")
    async def answer_inbox(item_id: str, req: AnswerRequest, request: Request) -> dict[str, Any]:
        answer: dict[str, Any] = {"action": req.action}
        if req.value is not None:
            answer["value"] = req.value
        if req.comment:
            answer["comment"] = req.comment
        if _here(await hub().db.get_inbox(item_id)) is None:
            raise HTTPException(404, detail={"message": "That Inbox item doesn't exist."})
        try:
            item = await hub().answer(item_id, answer, _answered_by(request, req.by))
        except (Busy, NotFound, Invalid) as exc:
            raise hub_errors(exc) from exc
        note(request, run=item["run_id"], answer=req.action)
        return {"answered": True, "run_id": item["run_id"]}

    # ── triggers ────────────────────────────────────────────────────────────

    def trigger_view(trig: dict[str, Any]) -> dict[str, Any]:
        out = dict(trig)
        cfg = out.get("config") or {}
        if trig["kind"] in ("webhook", "upload"):
            suffix = "/upload" if trig["kind"] == "upload" else ""
            out["url"] = f"/api/hooks/{trig['id']}{suffix}"
        if trig["kind"] == "schedule":
            out["describe"] = describe_cron(cfg.get("cron", ""))
        if trig["kind"] == "email":
            out["config"] = {**cfg, "password": masked(cfg.get("password"))}
            out["describe"] = f"New mail for {cfg.get('username')} on {cfg.get('host')}"
        return out

    async def _validated_trigger(
        req: TriggerRequest, flow_id: str
    ) -> tuple[dict[str, Any], float | None]:
        _get(flow_id)
        cfg = dict(req.config or {})
        next_at = None
        if req.kind == "schedule":
            try:
                next_at = next_fire(cfg.get("cron", ""), cfg.get("timezone"), time.time())
            except CronError as exc:
                raise HTTPException(422, detail={"message": str(exc)}) from exc
        elif req.kind == "after_flow":
            source = cfg.get("source_flow_id")
            if not source:
                raise HTTPException(422, detail={"message": "Pick the flow that comes first."})
            _get(source)
            if source == flow_id:
                raise HTTPException(
                    422, detail={"message": "A flow can't start itself when it finishes."}
                )
        elif req.kind == "upload" and not cfg.get("field"):
            raise HTTPException(422, detail={"message": "Pick the input field that gets the file."})
        elif req.kind == "email":
            if not cfg.get("host") or not cfg.get("username"):
                raise HTTPException(
                    422, detail={"message": "Give the mail server and the user name."}
                )
            next_at = time.time()
        return cfg, next_at

    @app.get("/api/triggers")
    async def list_triggers(flow_id: str | None = None) -> list[dict[str, Any]]:
        return [trigger_view(t) for t in await hub().db.list_triggers(flow_id)]

    @app.post("/api/triggers", status_code=201)
    async def create_trigger(req: TriggerRequest, request: Request) -> dict[str, Any]:
        cfg, next_at = await _validated_trigger(req, req.flow_id)
        trig = await hub().db.create_trigger(req.flow_id, req.kind, cfg, req.name or "", next_at)
        note(request, req.flow_id, trigger=trig["id"], kind=req.kind)
        return trigger_view(trig)

    @app.patch("/api/triggers/{trigger_id}")
    async def update_trigger(trigger_id: str, req: TriggerUpdate) -> dict[str, Any]:
        trig = _here(await hub().db.get_trigger(trigger_id))
        if trig is None:
            raise HTTPException(404, detail={"message": "That trigger doesn't exist."})
        values: dict[str, Any] = {}
        if req.enabled is not None:
            values["enabled"] = req.enabled
        if req.name is not None:
            values["name"] = req.name
        if req.config is not None:
            config = dict(req.config)
            if trig["kind"] == "email" and "password" in config:
                # The password is shown hidden; sent back unchanged, it stays as it was.
                saved = (trig.get("config") or {}).get("password")
                config["password"] = unmasked(config["password"], saved)
            cfg, next_at = await _validated_trigger(
                TriggerRequest(flow_id=trig["flow_id"], kind=trig["kind"], config=config),
                trig["flow_id"],
            )
            values.update(config=cfg, next_fire_at=next_at)
        if values:
            await hub().db.update_trigger(trigger_id, **values)
        return trigger_view(await hub().db.get_trigger(trigger_id))  # type: ignore[arg-type]

    @app.delete("/api/triggers/{trigger_id}")
    async def delete_trigger(trigger_id: str) -> dict[str, Any]:
        if _here(await hub().db.get_trigger(trigger_id)) is None or not (
            await hub().db.delete_trigger(trigger_id)
        ):
            raise HTTPException(404, detail={"message": "That trigger doesn't exist."})
        return {"deleted": True}

    def _webhook(trig: dict[str, Any]) -> Any:
        """Who the audit log says started the run: a webhook, in the trigger's workspace."""
        return dataclasses.replace(WEBHOOK, workspace=trig.get("workspace_id") or "default")

    async def _hook(trigger_id: str, kind: str, request: Request) -> dict[str, Any]:
        trig = await hub().db.get_trigger(trigger_id)
        token = request.headers.get("x-easychain-token") or request.query_params.get("token")
        if (
            trig is None
            or trig["kind"] != kind
            or not secrets_module.compare_digest(str(token or ""), trig["token"])
        ):
            raise HTTPException(404, detail={"message": "No trigger here, or the token is wrong."})
        if not trig["enabled"]:
            raise HTTPException(409, detail={"message": "This trigger is switched off."})
        # Anyone with the token may call it, and the run is the trigger's workspace's.
        spaces.enter_now(trig.get("workspace_id"))
        return trig

    @app.post("/api/hooks/{trigger_id}", status_code=202)
    async def webhook(trigger_id: str, request: Request) -> dict[str, Any]:
        trig = await _hook(trigger_id, "webhook", request)
        raw = await request.body()
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            data = {"body": raw.decode("utf-8", "replace")}
        if not isinstance(data, dict):
            data = {"body": data}
        try:
            run_id = await fire_trigger(hub(), trig, data)
        except (Busy, NotFound, Invalid) as exc:
            raise hub_errors(exc) from exc
        note(request, actor=_webhook(trig), flow=trig["flow_id"], run=run_id)
        return {"run_id": run_id}

    @app.post("/api/hooks/{trigger_id}/upload", status_code=202)
    async def upload(
        trigger_id: str, request: Request, filename: str = "upload.bin"
    ) -> dict[str, Any]:
        trig = await _hook(trigger_id, "upload", request)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name)[:120] or "upload.bin"
        folder = home_path / "uploads" / uuid.uuid4().hex
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / safe
        target.write_bytes(await request.body())
        cfg = trig.get("config") or {}
        data = {cfg["field"]: str(target), "filename": safe}
        run_id = await fire_trigger(
            hub(), {**trig, "config": {**cfg, "inputs": cfg.get("inputs")}}, data
        )
        note(request, actor=_webhook(trig), flow=trig["flow_id"], run=run_id, file=safe)
        return {"run_id": run_id, "file": str(target)}

    # ── the describe-it copilot ─────────────────────────────────────────────

    async def _copilot_choice() -> str | None:
        return (await hub().db.get_setting(space().setting("copilot"), {})).get("model") or None

    @app.get("/api/settings/copilot")
    async def get_copilot() -> dict[str, Any]:
        chosen = await _copilot_choice()
        return {"model": chosen, "using": copilot_model(chosen)}

    @app.put("/api/settings/copilot")
    async def set_copilot(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        model = body.get("model") or None
        if model is not None and (not isinstance(model, str) or ":" not in model):
            raise HTTPException(
                422, detail={"message": "Pick a model as provider:model, like openai:gpt-4.1."}
            )
        await hub().db.set_setting(space().setting("copilot"), {"model": model})
        return {"model": model, "using": copilot_model(model)}

    @app.post("/api/copilot")
    async def copilot(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """A proposal for what the person describes (or a fix for one problem)."""
        request = str(body.get("request") or "").strip()
        issue = body.get("issue") if isinstance(body.get("issue"), dict) else None
        if not request and not issue:
            raise HTTPException(422, detail={"message": "Say what the flow should do."})
        current = _spec_or_422(body["spec"]) if body.get("spec") else None
        model = body.get("model") or await _copilot_choice()
        stand_in = bool(body.get("stand_in")) or copilot_model(model) is None
        # Its model calls count toward the workspace's and drafts' budgets (Phase 5.5).
        gateway = await policy_for(hub(), kind="copilot", by=context.person.get())
        try:
            proposal = await asyncio.to_thread(
                propose,
                request,
                current,
                model=model,
                stand_in=stand_in,
                resolve=resolve_flow,
                issue=issue,
                gateway=gateway,
            )
        except (MissingAPIKey, MissingPackage) as exc:
            raise HTTPException(422, detail={"message": str(exc)}) from None
        return proposal.to_dict()

    @app.post("/api/flows/{flow_id}/tests")
    def add_test_cases(flow_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        """Add cases (from the copilot) to the flow's Test Set, ``<flow id>.tests.yaml``."""
        _get(flow_id)
        cases = [c for c in body.get("cases") or [] if isinstance(c, dict)]
        folder = space().flows.workspace
        return add_cases(folder / f"{flow_id}.tests.yaml", f"{flow_id}.flow.yaml", cases)

    # ── the Skills library ──────────────────────────────────────────────────

    @app.get("/api/skills")
    async def list_skills() -> dict[str, Any]:
        return {"skills": [skill.summary() for skill in library().list()]}

    @app.get("/api/skills/{name}")
    async def get_skill(name: str) -> dict[str, Any]:
        skill = library().get(name)
        if skill is None:
            raise HTTPException(404, detail={"message": f"There's no skill “{name}”."})
        return skill.to_dict()

    @app.put("/api/skills/{name}")
    async def save_skill(name: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        files = body.get("files")
        if not isinstance(files, dict):
            raise HTTPException(422, detail={"message": "Send the skill's files: {path: text}."})
        try:
            return library().save(name, files).summary()
        except SkillError as exc:
            raise HTTPException(422, detail={"message": str(exc)}) from None

    @app.delete("/api/skills/{name}")
    async def delete_skill(name: str) -> dict[str, Any]:
        lib = library()
        if not lib.delete(name):
            skill = lib.get(name)
            message = (
                "Built-in skills can't be deleted. Save a changed copy to replace it."
                if skill is not None and skill.built_in
                else f"There's no skill “{name}”."
            )
            raise HTTPException(404, detail={"message": message})
        # A workspace copy of a built-in skill leaves the built-in one in its place.
        left = lib.get(name)
        return {"ok": True, "built_in": left.summary() if left is not None else None}

    # ── settings: notifications ─────────────────────────────────────────────

    @app.get("/api/settings/sandbox")
    async def get_sandbox() -> dict[str, Any]:
        return sandbox_settings(await hub().db.get_setting("sandbox", {})).to_dict()

    @app.put("/api/settings/sandbox")
    async def set_sandbox(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            settings = SandboxSettings.from_dict(body)
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, detail={"message": str(exc)}) from None
        await hub().db.set_setting("sandbox", settings.to_dict())
        return settings.to_dict()

    @app.get("/api/sandbox/status")
    async def sandbox_status(refresh: bool = False) -> dict[str, Any]:
        settings = sandbox_settings(await hub().db.get_setting("sandbox", {}))
        status = await asyncio.to_thread(docker_status, refresh)
        return {**status, "mode": settings.mode, "effective": effective_mode(settings)}

    @app.post("/api/sandbox/prepare")
    async def sandbox_prepare() -> dict[str, Any]:
        settings = sandbox_settings(await hub().db.get_setting("sandbox", {}))
        return await asyncio.to_thread(prepare_sandbox, settings)

    @app.get("/api/settings/notifications")
    async def get_notifications() -> dict[str, Any]:
        return notify.shown(await hub().db.get_setting(space().setting("notifications"), {}))

    @app.put("/api/settings/notifications")
    async def set_notifications(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        try:
            key = space().setting("notifications")
            value = notify.to_save(body, await hub().db.get_setting(key, {}))
        except ValueError as exc:
            raise HTTPException(422, detail={"message": str(exc)}) from None
        await hub().db.set_setting(key, value)
        return notify.shown(value)

    @app.post("/api/settings/notifications/test")
    async def test_notifications() -> dict[str, Any]:
        config = await hub().db.get_setting(space().setting("notifications"), {})
        sample = {
            "id": "test",
            "run_id": "test",
            "flow_id": None,
            "flow_name": "Easy Chain",
            "step": "test",
            "request": {"question": "This is a test notification."},
        }
        return {"results": await notify.send_all(config, sample)}

    # ── flow versions ───────────────────────────────────────────────────────

    @app.get("/api/flows/{flow_id}/versions")
    async def list_versions(flow_id: str) -> list[dict[str, Any]]:
        return await hub().db.list_versions(flow_id)

    @app.get("/api/versions/{version_id}")
    async def get_version(version_id: str) -> dict[str, Any]:
        version = _here(await hub().db.get_version(version_id))
        if version is None:
            raise HTTPException(404, detail={"message": "That version doesn't exist."})
        return version

    # ── secrets ─────────────────────────────────────────────────────────────

    @app.get("/api/secrets")
    def list_secrets() -> list[dict[str, Any]]:
        """This workspace's secrets (names only), and provider keys the server was given."""
        vault = space().vault
        names = {s["name"]: s for s in vault.names()}
        for p in PROVIDERS.values():
            if p.key_env and p.key_env not in names and os.environ.get(p.key_env):
                names[p.key_env] = {"name": p.key_env, "source": "environment"}
        return sorted(names.values(), key=lambda s: s["name"])

    @app.put("/api/secrets/{name}")
    def set_secret(name: str, body: SecretValue) -> dict[str, Any]:
        try:
            space().vault.set(name, body.value.strip())
        except VaultLocked as exc:
            raise HTTPException(409, detail={"message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(422, detail={"message": str(exc)}) from exc
        return {"name": name, "saved": True}

    @app.delete("/api/secrets/{name}")
    def delete_secret(name: str) -> dict[str, Any]:
        try:
            deleted = space().vault.delete(name)
        except VaultLocked as exc:
            raise HTTPException(409, detail={"message": str(exc)}) from exc
        if not deleted:
            raise HTTPException(404, detail={"message": "No secret with that name is saved here."})
        return {"name": name, "deleted": True}

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
        return JSONResponse(detail, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's own list stays under "detail"; "message" says it in words.
        problems = []
        for err in exc.errors():
            where = ".".join(str(p) for p in err.get("loc", ()) if p not in ("body", "query"))
            problems.append(f"{where}: {err.get('msg')}" if where else str(err.get("msg")))
        message = "The request isn't valid. " + "; ".join(problems) + "."
        return JSONResponse(
            {"message": message, "detail": jsonable_encoder(exc.errors())}, status_code=422
        )

    # ── the web app ─────────────────────────────────────────────────────────

    index = web_dir / "index.html"
    if index.exists():
        if (web_dir / "assets").exists():
            app.mount("/assets", StaticFiles(directory=web_dir / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str) -> Response:
            if path.startswith("api/"):
                raise HTTPException(404, detail={"message": "Unknown API route."})
            candidate = (web_dir / path).resolve()
            if path and candidate.is_file() and web_dir.resolve() in candidate.parents:
                return FileResponse(candidate)
            return FileResponse(index)
    else:

        @app.get("/", include_in_schema=False)
        def no_web() -> PlainTextResponse:
            return PlainTextResponse(
                "Easy Chain API is running. The web app isn't built yet: run `pnpm build` "
                "in the repo root, or use `pnpm dev` for the dev server.\n"
            )

    return app
