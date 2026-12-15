"""Improving instructions from a Test Set (Phase 6.5, optimise.py, docs/optimise.md).

An Editor starts an optimisation for one step of a saved flow. A worker runs it (an
``optimise`` job): the Test Set against the saved version (kept as a Test Run), a model's
rewrites, and each rewrite's Test Run on a copy of the flow. Everyone who can see the flow can
see the results, also later: they are kept. Nothing changes the flow until an Editor applies
one suggestion; that saves the flow as an ordinary edit and is in the audit log.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from .. import current_workspace
from ..optimise import (
    DEFAULT_HOLD_OUT,
    MAX_CANDIDATES,
    MAX_HOLD_OUT,
    MAX_REPEAT,
    OptimiseError,
    Settings,
    case_runs,
    find_target,
    suggestion_model,
    text_fields,
    too_big,
    with_fields,
)
from ..spec import FlowSpec, SpecError, spec_json
from ..testsets import _substitute, read_test_set
from .audit import note
from .auth import principal_of
from .spaces import space_of
from .store import FlowNotFound
from .testsets_api import _variables


class OptimiseStart(BaseModel):
    # The step whose instructions to improve (an AI Model step's are its Instructions step's).
    step: str = Field(min_length=1, max_length=100)
    # How many rewrites to ask for.
    candidates: int = Field(default=3, ge=1, le=MAX_CANDIDATES)
    # Run each case this many times (real models answer differently each time).
    repeat: int = Field(default=1, ge=1, le=MAX_REPEAT)
    # The share of cases kept from the model, to score its rewrites fairly (0: show them all).
    hold_out: float = Field(default=DEFAULT_HOLD_OUT, ge=0, le=MAX_HOLD_OUT)
    # Who writes the rewrites ("stand-in" for its examples); else the copilot's rule.
    model: str | None = Field(default=None, max_length=200)
    # Run the cases with the stand-in AI (True), real models (False), or as the Test Set says.
    stand_in: bool | None = None
    # ${name} values in the cases.
    variables: dict[str, str] = Field(default_factory=dict)


class ApplyBody(BaseModel):
    # The suggestion's number (as the results show it).
    candidate: int = Field(ge=1)


def _headline(results: dict[str, Any] | None) -> dict[str, Any] | None:
    """The current text's score and the best suggestion's, for a list."""
    if not results or not (results.get("baseline") or {}).get("score"):
        return None
    candidates = results.get("candidates") or []
    top = next((c for c in candidates if c.get("rank") == 1), None)
    return {
        "baseline": results["baseline"]["score"],
        "best": results.get("best"),
        "top": {"number": top["number"], "score": top["score"], "verdict": top["verdict"]}
        if top
        else None,
        "candidates": len(candidates),
    }


def public(row: dict[str, Any]) -> dict[str, Any]:
    """An optimisation as a list shows it (without its full results)."""
    results = row.get("results") or {}
    return {
        "id": row["id"],
        "flow_id": row["flow_id"],
        "step": row["step_id"],
        "target": results.get("target"),
        "version_id": row["version_id"],
        "status": row["status"],
        "phase": row.get("phase"),
        "settings": row.get("settings") or {},
        "progress": {"done": row.get("done") or 0, "total": row.get("total") or 0},
        "by": row.get("created_by"),
        "created_at": row["created_at"],
        "finished_at": row.get("finished_at"),
        "error": row.get("error"),
        "applied": row.get("applied"),
        "headline": _headline(results),
    }


def add_optimise_routes(app: FastAPI) -> None:
    def hub() -> Any:
        return app.state.hub

    def _flow(request: Request, flow_id: str) -> FlowSpec:
        try:
            return space_of(request).flows.get(flow_id)
        except FlowNotFound:
            raise HTTPException(
                404, detail={"message": "That flow doesn't exist (any more)."}
            ) from None
        except SpecError as exc:
            raise HTTPException(
                422,
                detail={"message": "The saved flow file has problems.", "problems": exc.problems},
            ) from exc

    async def _mine(opt_id: str) -> dict[str, Any]:
        row = await hub().db.get_optimisation(opt_id)
        if row is None or row["workspace_id"] != current_workspace.current():
            raise HTTPException(404, detail={"message": "That optimisation doesn't exist."})
        return row

    @app.post("/api/flows/{flow_id}/optimisations", status_code=202)
    async def start_optimisation(
        flow_id: str, body: OptimiseStart, request: Request
    ) -> dict[str, Any]:
        """Score the saved flow's Test Set, ask for rewrites of one step's instructions, and
        score each: on a worker, kept for later."""
        space = space_of(request)
        rooms = getattr(app.state, "rooms", None)
        if rooms is not None:
            # People editing it together: what they typed a moment ago is what gets improved.
            await rooms.flush(flow_id)
        spec = _flow(request, flow_id)
        try:
            target = find_target(spec, body.step)
        except OptimiseError as exc:
            raise HTTPException(422, detail={"message": str(exc)}) from None
        try:
            data = read_test_set(
                space.flows.workspace / f"{flow_id}.tests.yaml", f"{flow_id}.flow.yaml"
            )
        except (ValueError, OSError) as exc:
            raise HTTPException(422, detail={"message": str(exc)}) from exc
        cases = _substitute(data["cases"], body.variables)
        if not cases:
            raise HTTPException(
                422,
                detail={
                    "message": "The flow's Test Set has no cases. Add some first: the "
                    "suggestions are scored on them (the more cases, the fairer the score)."
                },
            )
        if left := _variables(cases):
            raise HTTPException(
                422,
                detail={
                    "message": f"Give a value for {', '.join(left)} (used in the cases) to run "
                    "them.",
                    "variables": left,
                },
            )
        if problem := too_big(len(cases), body.candidates, body.repeat):
            raise HTTPException(422, detail={"message": problem, "action": "cap"})
        stand_in = bool(data.get("stand_in")) if body.stand_in is None else body.stand_in
        chosen = (await hub().db.get_setting(space.setting("copilot"), {})).get("model")
        settings = Settings(
            step=body.step,
            candidates=body.candidates,
            repeat=body.repeat,
            hold_out=body.hold_out,
            model=suggestion_model(body.model, stand_in, chosen),
            stand_in=stand_in,
            judge_model=data.get("judge_model"),
        )
        version_id = await hub().db.save_version(flow_id, hub().bundle(spec), note="optimisation")
        principal = principal_of(request)
        by = principal.label if principal is not None and principal.user_id else None
        opt_id = await hub().db.create_optimisation(
            flow_id,
            body.step,
            version_id,
            cases,
            settings.to_dict(),
            total=case_runs(len(cases), body.candidates, body.repeat),
            created_by=by,
        )
        hub().bus.job_added()
        note(request, flow_id, optimisation=opt_id, step=target.step)
        return {"id": opt_id, "status": "queued", "version_id": version_id}

    @app.get("/api/flows/{flow_id}/optimisations")
    async def list_optimisations(flow_id: str, limit: int = 20) -> dict[str, Any]:
        rows = await hub().db.list_optimisations(flow_id, limit=max(1, min(limit, 100)))
        return {"optimisations": [public(r) for r in rows]}

    @app.get("/api/optimisations/{optimisation_id}")
    async def get_optimisation(optimisation_id: str) -> dict[str, Any]:
        """An optimisation with what it found so far: the current text's score, the cases
        shown to the model and held out, and the suggestions, best first."""
        row = await _mine(optimisation_id)
        return {**public(row), "results": row.get("results") or {}}

    @app.post("/api/optimisations/{optimisation_id}/cancel")
    async def cancel_optimisation(optimisation_id: str, request: Request) -> dict[str, Any]:
        """Stop it; what it found so far is kept."""
        row = await _mine(optimisation_id)
        status = await hub().db.cancel_optimisation(optimisation_id)
        hub().bus.stop(optimisation_id)
        note(request, row["flow_id"], optimisation=optimisation_id)
        return {"status": status}

    @app.post("/api/optimisations/{optimisation_id}/apply")
    async def apply_suggestion(
        optimisation_id: str, body: ApplyBody, request: Request
    ) -> dict[str, Any]:
        """Use one suggestion: the step's text becomes the suggestion's, and the flow is saved
        (a new version, like any save). Only when the step's text is still what was improved."""
        row = await _mine(optimisation_id)
        results = row.get("results") or {}
        candidate = next(
            (c for c in results.get("candidates") or [] if c.get("number") == body.candidate),
            None,
        )
        if candidate is None:
            raise HTTPException(404, detail={"message": "There's no such suggestion."})
        if candidate.get("status") != "done":
            raise HTTPException(
                409,
                detail={
                    "message": "That suggestion wasn't scored, so there's nothing to judge it "
                    "by. Run the optimisation again to score it."
                },
            )
        flow_id = row["flow_id"]
        rooms = getattr(app.state, "rooms", None)
        live = rooms is not None and await rooms.is_live(flow_id)
        if live:
            # Being edited together: the text as everyone has it now, not as last saved.
            try:
                spec = await rooms.current(flow_id)
            except FlowNotFound:
                raise HTTPException(
                    404, detail={"message": "That flow doesn't exist (any more)."}
                ) from None
            except SpecError as exc:
                raise HTTPException(
                    409,
                    detail={
                        "message": "The flow has problems as it is being edited now; fix them, "
                        "then apply the suggestion.",
                        "problems": exc.problems,
                    },
                ) from exc
        else:
            spec = _flow(request, flow_id)
        target = results["target"]
        try:
            now = text_fields(spec, target["step"])
        except OptimiseError as exc:
            raise HTTPException(409, detail={"message": str(exc)}) from None
        if now == candidate["fields"]:
            return {"applied": body.candidate, "already": True, "step": target["step"]}
        if now != results["original"]["fields"]:
            raise HTTPException(
                409,
                detail={
                    "message": f"The instructions of “{target['name']}” changed since this "
                    "optimisation started, so its suggestions are for another text. Start it "
                    "again to improve the text as it is now.",
                    "action": "changed",
                },
            )
        changed = with_fields(spec, target["step"], candidate["fields"])
        principal = principal_of(request)
        if live:
            # Through the flow's room: everyone in it sees the new text at once, and it is the
            # change of the person who applied it, for their Undo (rooms.py).
            version_id = await rooms.change(
                flow_id,
                spec_json(changed),
                base=spec_json(spec),
                kind="optimise",
                principal=principal,
                session=request.headers.get("x-easychain-session"),
                note=f"suggestion {body.candidate} applied",
            )
        else:
            space_of(request).flows.save(flow_id, changed)
            version_id = await hub().db.save_version(
                flow_id, hub().bundle(changed), note=f"suggestion {body.candidate} applied"
            )
        await hub().db.update_optimisation(
            optimisation_id,
            applied={
                "candidate": body.candidate,
                "by": principal.label if principal is not None and principal.user_id else None,
                "at": time.time(),
                "version_id": version_id,
            },
        )
        note(
            request,
            flow_id,
            optimisation=optimisation_id,
            suggestion=body.candidate,
            step=target["step"],
        )
        return {
            "applied": body.candidate,
            "step": target["step"],
            "fields": candidate["fields"],
            "version_id": version_id,
            "spec": spec_json(changed),
        }
