"""Running a flow's LangGraph.js export: Test Sets with ``--target js``.

``JsTarget`` builds the export (``project.py``), starts it in Node.js (``runner.py``) and,
with the stand-in AI, serves the stand-in's answers to it from Easy Chain's fake OpenAI server,
so a Test Set checks the TypeScript the same way it checks the Python.
"""

from __future__ import annotations

from typing import Any

from ..compiler import compile_flow
from ..compiler.analysis import Resolver
from ..spec import FlowSpec
from .project import JsProject, JsSetupError, build_project, check_node, node_version
from .runner import JsFlow, JsRunner

__all__ = [
    "JsFlow",
    "JsProject",
    "JsRunner",
    "JsSetupError",
    "JsTarget",
    "build_project",
    "check_node",
    "node_version",
]


class JsTarget:
    """A flow's LangGraph.js export, built and running, for one Test Set.

    ``async with JsTarget(spec, stand_in=True) as target: await target.run(spec, inputs,
    options)`` runs it like ``runtime.run_flow`` runs the Python.
    """

    def __init__(
        self,
        spec: FlowSpec,
        *,
        stand_in: bool,
        resolve: Resolver | None = None,
        flow_id: str | None = None,
    ):
        self.spec = spec
        self.stand_in = stand_in
        self.resolve = resolve
        self.flow_id = flow_id
        self._project: JsProject | None = None
        self._runner: JsRunner | None = None
        self._server: Any = None
        self._flow: JsFlow | None = None

    async def __aenter__(self) -> JsTarget:
        import asyncio

        compiled = compile_flow(self.spec, resolve=self.resolve, flow_id=self.flow_id)
        self._project = await asyncio.to_thread(
            build_project, self.spec, self.resolve, self.flow_id
        )
        url = None
        if self.stand_in:
            from ..testing.fake_openai import FakeOpenAI

            self._server = FakeOpenAI(reset=False)
            self._server.__enter__()
            url = self._server.base_url
        self._runner = JsRunner(self._project, stand_in_url=url)
        self._runner.start()
        self._flow = JsFlow(self._runner, compiled)
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._runner is not None:
            self._runner.close()
        if self._server is not None:
            self._server.__exit__(None, None, None)
            from ..testing import fake_openai

            fake_openai.script.turns = []
        if self._project is not None:
            self._project.remove()

    async def run(
        self, spec: FlowSpec, inputs: dict[str, Any] | None, options: Any
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Run (or resume) the flow; the same arguments and result as ``runtime.run_flow``."""
        assert self._flow is not None, "Use JsTarget in `async with`."
        if self.stand_in:
            from ..testing import fake_openai

            # The case's scripted turns, shared by every model call of the case (the fake
            # server takes them from the same list as the case uses them up).
            fake_openai.script.turns = options.script.turns if options.script else []
        return await self._flow.run(inputs, options)
