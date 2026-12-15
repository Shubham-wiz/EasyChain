"""Run a flow's LangGraph.js export and report what happened as Easy Chain run events.

``JsRunner`` keeps one Node.js process per exported flow (assets/run.mjs), so the flow's
Save Points (a MemorySaver) last across the parts of a Test Set case: a run that pauses for
Ask a Human is resumed in the same process. ``JsFlow.run`` turns what LangGraph.js streams
(tasks, tool calls, the exit each Decision took, the state at the end) into the events a
Python run has (``runtime/runner.py``), so a Test Set's checks apply to both unchanged.

With the stand-in AI, every chat model the flow makes talks to Easy Chain's fake OpenAI
server as the model "stand-in", which answers exactly as the stand-in AI does in a Python run
(scripted turns included). The exported code isn't changed for this: a Node module hook swaps
LangChain.js's ``initChatModel`` for the run (assets/hooks.mjs).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from typing import Any

from ..compiler.analysis import EACH_ITEM, WHEN_DONE
from ..compiler.codegen import CompiledFlow
from ..runtime.inputs import InputError, prepare_inputs
from ..runtime.model_policy import price
from ..runtime.runner import _jump_targets, describe_request
from .project import JsProject, JsSetupError

_END = "__end__"
_ROLES_DONE = ("end", "error")


def _now() -> float:
    return time.time() * 1000


class JsRunner:
    """A Node.js process running one built export (assets/run.mjs), one request at a time."""

    def __init__(
        self,
        project: JsProject,
        *,
        stand_in_url: str | None = None,
        env: dict[str, str] | None = None,
    ):
        self.project = project
        self.stand_in_url = stand_in_url
        self.env = env
        self._proc: subprocess.Popen[str] | None = None
        self._stderr: deque[str] = deque(maxlen=60)

    def start(self) -> None:
        helper = self.project.folder / ".easychain"
        env = {**os.environ, **(self.env or {}), "NODE_NO_WARNINGS": "1"}
        command = [shutil.which("node") or "node"]
        if self.stand_in_url:
            env["EASYCHAIN_STAND_IN_URL"] = self.stand_in_url
            env["EASYCHAIN_FLOW_FILES"] = str(self.project.dist)
            command += ["--import", (helper / "register.mjs").as_uri()]
        command += [str(helper / "run.mjs"), str(self.project.module)]
        self._proc = subprocess.Popen(
            command,
            cwd=self.project.folder,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        for line in self._proc.stderr:
            self._stderr.append(line.rstrip())

    def _exchange(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            raise JsSetupError(self._died("isn't running"))
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
        proc.stdin.flush()
        records: list[dict[str, Any]] = []
        while True:
            line = proc.stdout.readline()
            if not line:
                raise JsSetupError(self._died("stopped"))
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # something the flow printed
            if record.get("t") == "ready":
                return records
            records.append(record)

    def _died(self, what: str) -> str:
        tail = "\n".join(self._stderr)[-3000:]
        return f"The LangGraph.js run {what}." + (f" Node.js said:\n{tail}" if tail else "")

    async def request(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        # A thread, not asyncio's subprocess support: Easy Chain's event loop on Windows (a
        # selector loop, for psycopg) can't start processes.
        return await asyncio.to_thread(self._exchange, request)

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait(timeout=10)
        self._proc = None


def js_request(value: Any) -> Any:
    """An interrupt's request as Easy Chain shows it. LangChain.js's tool approvals use
    camelCase (``actionRequests``); they get the Python shape, then the Inbox's."""
    if isinstance(value, dict) and "actionRequests" in value:
        value = {
            "action_requests": [
                {"name": a.get("name"), "args": a.get("args") or {}}
                for a in value.get("actionRequests") or []
            ],
            "review_configs": [
                {"allowed_decisions": c.get("allowedDecisions") or ["approve", "reject"]}
                for c in value.get("reviewConfigs") or []
            ],
        }
    return value


class JsFlow:
    """One flow's LangGraph.js export, running in a JsRunner: start and resume it like
    ``run_flow`` runs the Python, and get the same events."""

    def __init__(self, runner: JsRunner, compiled: CompiledFlow):
        self.runner = runner
        self.compiled = compiled  # the Python compile: inputs, analysis and output fields
        self.ts = runner.project.compiled
        self.an = self.ts.analysis
        self.jumps = _jump_targets(self.an)
        # Interrupts still waiting, by thread: id -> (step, request as LangGraph.js gave it).
        self._waiting: dict[str, dict[str, tuple[str, Any]]] = {}

    async def run(
        self, inputs: dict[str, Any] | None, options: Any
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Like ``runtime.run_flow``: (the run_finished event, every event). ``options`` is a
        RunOptions: its thread, action ("start" or "resume") and resume value are used."""
        run_id = uuid.uuid4().hex
        thread_id = options.thread_id or uuid.uuid4().hex
        started = time.perf_counter()
        an = self.an
        action = options.action
        events: list[dict[str, Any]] = []

        def event(kind: str, **data: Any) -> dict[str, Any]:
            found = {"type": kind, "run_id": run_id, "ts": _now(), **data}
            events.append(found)
            return found

        def finished(status: str, **data: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            duration = round((time.perf_counter() - started) * 1000, 1)
            event("run_finished", status=status, duration_ms=duration, thread_id=thread_id, **data)
            return events[-1], events

        event(
            "run_started",
            thread_id=thread_id,
            flow=an.spec.name,
            stand_in=bool(self.runner.stand_in_url),
            action=action,
            target="js",
        )
        request: dict[str, Any] = {
            "thread_id": thread_id,
            "routers": self.ts.routers,
            "recursion_limit": self.ts.run_config.get("recursionLimit", 25),
        }
        if self.ts.run_config.get("maxConcurrency"):
            request["max_concurrency"] = self.ts.run_config["maxConcurrency"]
        if action == "start":
            try:
                prepared = prepare_inputs(self.compiled, inputs)
            except InputError as exc:
                return finished(
                    "error",
                    error={
                        "kind": "bad_input",
                        "message": str(exc),
                        "problems": exc.problems,
                        "fixes": [],
                    },
                )
            for name, value in self.compiled.round_counters.items():
                prepared.setdefault(name, value)
            request["input"] = prepared
            if an.input_step is not None:
                event("step_started", step=an.input_step.id, input={})
                event("step_finished", step=an.input_step.id, output=prepared, duration_ms=0)
        elif action == "resume":
            waiting = self._waiting.get(thread_id) or {}
            if not waiting:
                return finished(
                    "error",
                    error={
                        "kind": "not_waiting",
                        "message": "This run isn't waiting for an answer.",
                        "fixes": [],
                    },
                )
            request["resume"] = self._resume_value(waiting, options.resume)
        else:
            raise ValueError(f"The LangGraph.js runner can't {action} a run.")

        records = await self.runner.request(request)
        return self._translate(records, event, finished, action, thread_id)

    def _resume_value(self, waiting: dict[str, tuple[str, Any]], answer: Any) -> Any:
        from ..runtime.runner import _tool_decisions

        if isinstance(answer, dict) and answer and all(k in waiting for k in answer):
            return {k: _tool_decisions(js_request(waiting[k][1]), v) for k, v in answer.items()}
        if len(waiting) == 1:
            _, value = next(iter(waiting.values()))
            return _tool_decisions(js_request(value), answer)
        return answer

    def _translate(
        self, records: list[dict[str, Any]], event: Any, finished: Any, action: str, thread_id: str
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        an = self.an
        node_steps = self.ts.node_steps
        executed: set[str] = set()
        running: dict[str, float] = {}
        pending_jump: str | None = None
        paused_steps: dict[str, str] = {}
        failure: dict[str, Any] | None = None
        failed_step: str | None = None
        end: dict[str, Any] | None = None

        def jump_route(next_node: str) -> None:
            nonlocal pending_jump
            if pending_jump is None:
                return
            label = self.jumps.get(pending_jump, {}).get(next_node)
            if label:
                event("route", step=pending_jump, exit=label)
            pending_jump = None

        for record in records:
            kind = record.get("t")
            ns = record.get("ns") or []
            if kind == "tool_start":
                args = record.get("args") if isinstance(record.get("args"), dict) else {}
                extra: dict[str, Any] = {}
                owner = ns[0].split(":", 1)[0] if ns else None
                if record.get("name") == "task" and isinstance(args, dict):
                    # A Deep Agent hands a task to a Helper.
                    extra["to_helper"] = args.get("subagent_type")
                event(
                    "tool_started",
                    step=owner,
                    tool=record.get("name"),
                    args=args,
                    call_id=record.get("call_id"),
                    **extra,
                )
                continue
            if kind == "tool_end":
                owner = ns[0].split(":", 1)[0] if ns else None
                error = record.get("error")
                event(
                    "tool_finished",
                    step=owner,
                    tool=record.get("name"),
                    call_id=record.get("call_id"),
                    result=(error or {}).get("message") if error else record.get("result"),
                    status="error" if error else "success",
                )
                continue
            if kind == "route":
                event("route", step=record["step"], exit=record["exit"])
                continue
            if kind in _ROLES_DONE:
                end = record
                continue
            if kind not in ("task_start", "task_end"):
                continue
            name = record.get("name")
            if ns:
                if kind == "task_end" and record.get("error") and failed_step is None:
                    failed_step = ns[0].split(":", 1)[0]
                continue
            step_id = node_steps.get(name, name)
            if step_id not in an.steps:
                continue
            is_done_node = step_id != name
            if is_done_node and not name.endswith("__done"):
                continue  # a For Each's "send the next items" node: bookkeeping, not a step
            if kind == "task_start":
                jump_route(name)
                if is_done_node:
                    continue
                running[record["id"]] = time.perf_counter()
                event("step_started", step=step_id, input=record.get("input") or {})
                continue
            began = running.pop(record.get("id"), time.perf_counter())
            if record.get("error"):
                failed_step = failed_step or step_id
                failure = record["error"]
                continue
            interrupts = record.get("interrupts") or []
            if interrupts:
                for intr in interrupts:
                    paused_steps[intr["id"]] = step_id
                first = interrupts[0]
                event(
                    "step_paused",
                    step=step_id,
                    interrupt_id=first["id"],
                    request=describe_request(js_request(first["value"])),
                )
                continue
            executed.add(step_id)
            step = an.steps[step_id]
            if step.type == "for_each" and not is_done_node:
                event("route", step=step_id, exit=EACH_ITEM)
                continue
            event(
                "step_finished",
                step=step_id,
                output=record.get("result") or {},
                duration_ms=round((time.perf_counter() - began) * 1000, 1),
            )
            if is_done_node:
                event("route", step=step_id, exit=WHEN_DONE)
            if step.type == "jump":
                pending_jump = step_id

        usage, cost = self._usage((end or {}).get("usage") or [])
        if end is None or end.get("t") == "error":
            error = (
                end
                or failure
                or {
                    "name": "Error",
                    "message": "The LangGraph.js run ended without a result.",
                }
            )
            failed = failed_step
            info = self._error(error, failed)
            if failed:
                event("step_failed", step=failed, error=info)
            return finished("error", error=info, step=failed, usage=usage, cost=cost)
        if failure is not None:  # a task failed but the run went on (it shouldn't)
            info = self._error(failure, failed_step)
            return finished("error", error=info, step=failed_step, usage=usage, cost=cost)

        values = end.get("values") or {}
        output = self._outputs(values)
        interrupts = end.get("interrupts") or []
        if interrupts or end.get("next"):
            self._waiting[thread_id] = {
                i["id"]: (paused_steps.get(i["id"]) or i.get("step") or "", i["value"])
                for i in interrupts
            }
            waiting = [
                {
                    "id": i["id"],
                    "step": paused_steps.get(i["id"]) or i.get("step"),
                    "path": [],
                    "request": describe_request(js_request(i["value"])),
                }
                for i in interrupts
            ]
            reason = "ask_human" if waiting else "breakpoint"
            event("paused", reason=reason, interrupts=waiting, next=list(end.get("next") or []))
            return finished(
                "paused",
                reason=reason,
                interrupts=waiting,
                next=list(end.get("next") or []),
                output=output,
                usage=usage,
                cost=cost,
            )
        self._waiting.pop(thread_id, None)
        jump_route(_END)
        reply = None
        if an.chat and values.get("messages"):
            last = values["messages"][-1]
            reply = last.get("content") if isinstance(last, dict) else str(last)
        for out_step in an.output_steps:
            if any(c.source in executed for c in an.incoming[out_step.id]) or (
                action != "start" and an.incoming[out_step.id]
            ):
                event("step_started", step=out_step.id, input={})
                event("step_finished", step=out_step.id, output=output, duration_ms=0)
        return finished("ok", output=output, reply=reply, usage=usage, cost=cost)

    def _outputs(self, values: dict[str, Any]) -> dict[str, Any]:
        names = self.compiled.output_fields
        return {k: v for k, v in values.items() if k in names} if names else dict(values)

    def _usage(self, calls: list[dict[str, Any]]) -> tuple[dict[str, int], float | None]:
        inp = sum(int(c.get("input_tokens") or 0) for c in calls)
        out = sum(int(c.get("output_tokens") or 0) for c in calls)
        cost: float | None = 0.0
        if not self.runner.stand_in_url:
            for c in calls:
                one = price(
                    None,
                    f"openai:{c.get('model')}",
                    int(c.get("input_tokens") or 0),
                    int(c.get("output_tokens") or 0),
                )
                cost = None if cost is None or one is None else cost + one
        return {"input_tokens": inp, "output_tokens": out}, cost

    def _error(self, error: dict[str, Any], step_id: str | None) -> dict[str, Any]:
        step = self.an.steps.get(step_id) if step_id else None
        message = str(error.get("message") or error.get("name") or "The run failed.")
        if error.get("name") == "GraphRecursionError":
            if step is not None and step.type in ("agent", "deep_agent"):
                return {
                    "kind": "too_many_steps",
                    "message": f"The agent “{step.name or step.id}” took more than "
                    f"{step.settings.max_steps} rounds without finishing.",
                    "fixes": [],
                }
            return {
                "kind": "too_many_steps",
                "message": "The run stopped after too many rounds of steps; a loop may never end.",
                "fixes": [],
            }
        found = {"kind": _kind(error), "message": message, "fixes": []}
        found["detail"] = f"{error.get('name')}: {message}"[:2000]
        return found


def _kind(error: dict[str, Any]) -> str:
    """The kind of a LangGraph.js error, named like the Python run's (runtime/errors.py)."""
    name = str(error.get("name") or "")
    message = str(error.get("message") or "")
    status = error.get("status")
    if message.startswith("The web request got “"):
        return "http_status"
    if name in ("TimeoutError", "AbortError"):
        return "timeout"
    if name == "AuthenticationError" or status == 401:
        return "bad_key"
    if name == "RateLimitError" or status == 429:
        return "rate_limit"
    if message == "fetch failed" or error.get("code") in ("ECONNREFUSED", "ENOTFOUND"):
        return "connect"
    if "Invalid URL" in message or error.get("code") == "ERR_INVALID_URL":
        return "bad_url"
    if name == "SyntaxError" and "JSON" in message:
        return "not_json"
    return "error"
