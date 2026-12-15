"""Import a LangGraph graph written in Python.

The file is read with ``ast`` only; nothing in it runs. Common shapes map onto steps:

- the state class (TypedDict, Pydantic model, dataclass or MessagesState) becomes Flow Data;
- a node that fills a prompt template and calls a chat model becomes Instructions and an
  AI Model step; one that only calls a model becomes an AI Model step;
- ``create_react_agent`` / ``create_agent`` (and the hand-written model-and-``ToolNode``
  loop) become an Agent step, and its ``@tool`` functions become Code steps it uses as tools;
- a node that waits for a person with ``interrupt("question")`` becomes Ask a Human;
- any other node becomes a Code step carrying its source (and what it uses from the file);
- ``add_conditional_edges`` becomes a Decision: its rules are read from the router when they
  are simple comparisons; otherwise the router runs as a Code step and the Decision follows
  its answer.

What doesn't map is said in a note on the canvas, next to the step it is about.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from typing import Any

from ..compiler.expressions import ExpressionError, parse_expression
from .base import Ids, ImportProblem, ImportResult, Note, finish, ident, one_line
from .codesteps import CodeMaker, CodePiece, function_as
from .graphcode import END, START, CondEdge, GraphCode, NodeDef, find_graphs, main_graph
from .models import (
    DEFAULT_MODEL,
    AgentRef,
    ModelRef,
    PromptRef,
    Resolver,
    unescape_template,
)
from .pysource import (
    FunctionNode,
    PyModule,
    arg,
    call_name,
    dotted,
    first_param,
    function_docstring,
    kwarg,
    own_nodes,
    returned_keys,
    returns,
    state_reads,
)

_SCALARS = {
    "str": "text",
    "int": "number",
    "float": "number",
    "bool": "yes_no",
    "bytes": "file",
    "Any": "any",
    "object": "any",
}
_LISTS = {"list", "List", "Sequence", "tuple", "Tuple", "set", "Set", "Iterable"}
_DICTS = {"dict", "Dict", "Mapping", "MutableMapping"}
_MESSAGES = {"AnyMessage", "BaseMessage", "AIMessage", "HumanMessage", "MessageLikeRepresentation"}
_INPUT_TYPES = {"text", "number", "yes_no", "list", "object", "file"}


@dataclass
class StateField:
    name: str
    key: str
    type: str = "any"
    update: str = "replace"
    description: str = ""
    combine: str = ""


@dataclass
class Part:
    """What a graph node became: where connections into it go, and where they leave from."""

    entry: str
    exit: str
    writes: list[str] | None = None
    reads: list[str] = field(default_factory=list)


def humanize(name: str) -> str:
    words = re.sub(r"[_\-]+", " ", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)).strip()
    return (words[:1].upper() + words[1:]) if words else name


class LangGraphReader:
    def __init__(self, mod: PyModule, name: str | None = None):
        self.mod = mod
        self.name_hint = name
        self.notes: list[Note] = []
        self.steps: list[dict[str, Any]] = []
        self.connections: list[dict[str, Any]] = []
        self.fields: dict[str, StateField] = {}
        self.keys: dict[str, str] = {}
        self.parts: dict[str, Part] = {}
        self.pieces: list[CodePiece] = []
        self.ids = Ids()
        self.schema_names: set[str] = set()
        self.state_kind = "typeddict"
        self.tool_steps: dict[str, str] = {}

    # ── entry point ──────────────────────────────────────────────────────────

    def read(self) -> ImportResult:
        mod = self.mod
        graphs = find_graphs(mod)
        if not graphs:
            agent = self._module_agent()
            if agent is not None:
                return self._agent_only(*agent)
            raise ImportProblem(
                "Easy Chain couldn't find a LangGraph graph in this file. It looks for "
                "StateGraph(...) with add_node and add_edge, or for create_react_agent / "
                "create_agent. Import the file that builds the graph."
            )
        graph, others = main_graph(mod, graphs)
        if others:
            self.notes.append(
                Note(
                    f"The file builds {len(others) + 1} graphs; this flow is the main one. Import "
                    "each other graph on its own and use it here as a Sub-flow step."
                )
            )
        self._read_state(graph)
        self.ids.taken |= set(self.fields)
        name = self._flow_name(graph)
        input_id = self.ids.claim("input")
        output_id = self.ids.claim("output")
        collapsed = self._agent_loops(graph)
        for node in graph.nodes:
            if node.name in collapsed:
                continue
            self.parts[node.name] = self._node(node, graph, collapsed)
        self._wire(graph, input_id, output_id, collapsed)
        self._compile_notes(graph)
        input_step, output_step = self._input_output(graph, input_id, output_id)
        spec = self._spec(name, input_step, output_step)
        return finish(spec, self.notes, "langgraph")

    # ── Flow Data ────────────────────────────────────────────────────────────

    def _class(self, node: ast.AST | None) -> ast.ClassDef | None:
        if isinstance(node, ast.Name):
            return self.mod.classes.get(node.id)
        return None

    def _read_state(self, graph: GraphCode) -> None:
        state = graph.state
        for schema in (state, graph.input_schema, graph.output_schema):
            if isinstance(schema, ast.Name):
                self.schema_names.add(schema.id)
        if state is None:
            self.notes.append(Note("The graph's state class wasn't found, so Flow Data is empty."))
            return
        if dotted(state).endswith("MessagesState"):
            self._add_field("messages", "messages", "append", "The conversation so far.")
            return
        cls = self._class(state)
        if cls is None:
            self.notes.append(
                Note(
                    f"The state class “{dotted(state) or 'state'}” isn't defined in this file, so "
                    "Flow Data is worked out from the steps."
                )
            )
            return
        for name, annotation, value, comment in self._class_fields(cls, set()):
            ftype, update, combine = self._annotation(annotation)
            description = comment or ""
            if isinstance(value, ast.Call) and call_name(value) == "Field":
                description = self.mod.string(kwarg(value, "description")) or description
            self._add_field(name, ftype, update, description, combine)

    def _class_fields(
        self, cls: ast.ClassDef, seen: set[str]
    ) -> list[tuple[str, ast.expr, ast.expr | None, str | None]]:
        seen.add(cls.name)
        out: list[tuple[str, ast.expr, ast.expr | None, str | None]] = []
        for base in cls.bases:
            base_name = dotted(base)
            if base_name.endswith("MessagesState"):
                out.append(
                    (
                        "messages",
                        ast.parse("Annotated[list[AnyMessage], add_messages]").body[0].value,
                        None,
                        None,
                    )  # type: ignore[attr-defined]
                )
            elif base_name.endswith("BaseModel"):
                self.state_kind = "pydantic"
            parent = self.mod.classes.get(base_name)
            if parent is not None and parent.name not in seen:
                out += self._class_fields(parent, seen)
        if any(dotted(d).endswith("dataclass") for d in cls.decorator_list) or any(
            isinstance(d, ast.Call) and dotted(d.func).endswith("dataclass")
            for d in cls.decorator_list
        ):
            self.state_kind = "dataclass"
        for stmt in cls.body:
            if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                out.append(
                    (stmt.target.id, stmt.annotation, stmt.value, self.mod.line_comment(stmt))
                )
        return out

    def _annotation(self, node: ast.AST | None) -> tuple[str, str, str]:
        """Flow Data type, update rule and custom combine code for an annotation."""
        if node is None:
            return "any", "replace", ""
        name = dotted(node.value) if isinstance(node, ast.Subscript) else dotted(node)
        short = name.rsplit(".", 1)[-1]
        if isinstance(node, ast.Subscript) and short == "Annotated":
            elts = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            ftype, _, _ = self._annotation(elts[0])
            reducer = elts[1] if len(elts) > 1 else None
            rname = dotted(reducer) if reducer is not None else ""
            rshort = rname.rsplit(".", 1)[-1]
            if rshort == "add_messages":
                return "messages", "append", ""
            if rname in ("operator.add", "add") or (rshort == "add" and "operator" in rname):
                return ftype, ("add" if ftype == "number" else "append"), ""
            if isinstance(reducer, ast.Name) and reducer.id in self.mod.functions:
                func = self.mod.functions[reducer.id]
                return ftype, "custom", function_as(self.mod, func, "combine")
            if isinstance(reducer, ast.Lambda) and len(reducer.args.args) == 2:
                a, b = (x.arg for x in reducer.args.args)
                body = ast.unparse(reducer.body)
                return ftype, "custom", f"def combine({a}, {b}):\n    return {body}\n"
            return ftype, "replace", ""
        if isinstance(node, ast.Subscript) and short in (
            "Optional",
            "NotRequired",
            "Required",
            "ReadOnly",
        ):
            return self._annotation(node.slice)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            left, right = node.left, node.right
            if isinstance(right, ast.Constant) and right.value is None:
                return self._annotation(left)
            if isinstance(left, ast.Constant) and left.value is None:
                return self._annotation(right)
            return "any", "replace", ""
        if isinstance(node, ast.Subscript) and short == "Union":
            elts = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            real = [e for e in elts if not (isinstance(e, ast.Constant) and e.value is None)]
            return self._annotation(real[0]) if len(real) == 1 else ("any", "replace", "")
        if isinstance(node, ast.Subscript) and short in _LISTS:
            inner = node.slice.elts[0] if isinstance(node.slice, ast.Tuple) else node.slice
            if dotted(inner).rsplit(".", 1)[-1] in _MESSAGES:
                return "messages", "replace", ""
            return "list", "replace", ""
        if isinstance(node, ast.Subscript) and short == "Literal":
            return "text", "replace", ""
        if isinstance(node, ast.Subscript) and short in _DICTS:
            return "object", "replace", ""
        if short in _LISTS:
            return "list", "replace", ""
        if short in _DICTS:
            return "object", "replace", ""
        if short in _SCALARS:
            return _SCALARS[short], "replace", ""
        if short in self.mod.classes:
            return "object", "replace", ""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                return self._annotation(ast.parse(node.value, mode="eval").body)
            except SyntaxError:
                return "any", "replace", ""
        return "any", "replace", ""

    def _add_field(
        self, key: str, ftype: str, update: str, description: str = "", combine: str = ""
    ) -> None:
        name = ident(key, "field")
        if name != key:
            self.notes.append(
                Note(
                    f"The state key “{key}” is called `{name}` here: Flow Data names use lowercase "
                    "letters, digits and underscores. Code that reads it by its old name needs "
                    "changing."
                )
            )
        self.keys[key] = name
        self.fields[name] = StateField(name, key, ftype, update, description, combine)

    def _field(self, key: str) -> str:
        return self.keys.get(key, ident(key, "field"))

    def _new_field(self, base: str) -> str:
        """A Flow Data field name no step or field uses yet (it is reserved as a step id too,
        since the two may not be equal)."""
        name, n = ident(base, "field"), 2
        while name in self.ids.taken or name in self.fields:
            name = f"{ident(base, 'field')}_{n}"
            n += 1
        self.ids.taken.add(name)
        return name

    # ── nodes ────────────────────────────────────────────────────────────────

    def _flow_name(self, graph: GraphCode) -> str:
        doc = self.mod.docstring.strip().splitlines()
        if doc and 0 < len(doc[0]) <= 80:
            return doc[0].strip().rstrip(".")
        state = dotted(graph.state) if graph.state is not None else ""
        if self.name_hint:
            return self.name_hint
        if graph.compiled_names:
            return humanize(sorted(graph.compiled_names)[0])
        return humanize(state.removesuffix("State")) if state else "Imported LangGraph flow"

    def _resolve_action(self, action: ast.expr | None) -> ast.AST | None:
        if action is None:
            return None
        if isinstance(action, ast.Call) and call_name(action) in ("RunnableLambda", "partial"):
            inner = arg(action, 0, "func")
            if inner is not None:
                return self._resolve_action(inner)
        if isinstance(action, ast.Name):
            if action.id in self.mod.functions:
                return self.mod.functions[action.id]
            if action.id in self.mod.assigns:
                return self.mod.assigns[action.id]
        return action

    def _node(self, node: NodeDef, graph: GraphCode, collapsed: dict[str, Any]) -> Part:
        before = len(self.steps)
        part = self._node_steps(node, graph, collapsed)
        tools = set(self.tool_steps.values())
        for step in self.steps[before:]:
            if step["id"] not in tools:
                part.reads = list(dict.fromkeys([*part.reads, *_step_reads(step)]))
        return part

    def _node_steps(self, node: NodeDef, graph: GraphCode, collapsed: dict[str, Any]) -> Part:
        target = self._resolve_action(node.action)
        sid = self.ids.claim(node.name)
        label = humanize(node.name)
        part: Part | None = None
        if node.name in collapsed.get("agents", {}):
            loop = collapsed["agents"][node.name]
            part = self._agent_step(sid, label, loop["agent"], target, node)
            self.notes.append(
                Note(
                    f"The model-and-tools loop (“{node.name}” and “{loop['tools_node']}”) is one "
                    "Agent step here: it calls its tools itself until it has an answer.",
                    step=sid,
                )
            )
        elif isinstance(target, ast.FunctionDef | ast.AsyncFunctionDef):
            part = self._function_node(sid, label, target, node)
        elif isinstance(target, ast.Lambda):
            part = self._lambda_node(sid, label, target, node)
        else:
            agent = Resolver(self.mod).agent(target)
            if agent is not None:
                part = self._agent_step(sid, label, agent, None, node)
            elif self._is_subgraph(target, graph):
                part = self._subgraph(sid, label, node)
            else:
                part = self._placeholder(
                    sid,
                    label,
                    f"The step “{node.name}” runs {one_line(self.mod.segment(node.action), 80) if node.action is not None else 'something'}, "
                    "which isn't defined in this file. Replace this Code step with what it does.",
                )
        self._run_policy(node, part)
        return part

    def _is_subgraph(self, target: ast.AST | None, graph: GraphCode) -> bool:
        if isinstance(target, ast.Call) and isinstance(target.func, ast.Attribute):
            return target.func.attr == "compile"
        return False

    def _run_policy(self, node: NodeDef, part: Part) -> None:
        step = self._step(part.entry)
        run: dict[str, Any] = {}
        retry = node.kwargs.get("retry_policy") or node.kwargs.get("retry")
        if isinstance(retry, ast.Call):
            attempts = self.mod.maybe_literal(kwarg(retry, "max_attempts"), 3)
            if isinstance(attempts, int) and attempts > 1:
                run["retries"] = min(attempts - 1, 10)
            wait = self.mod.maybe_literal(kwarg(retry, "initial_interval"))
            if isinstance(wait, int | float) and wait > 0:
                run["retry_wait"] = wait
        cache = node.kwargs.get("cache_policy")
        if isinstance(cache, ast.Call):
            run["cache"] = True
            ttl = self.mod.maybe_literal(kwarg(cache, "ttl"))
            if isinstance(ttl, int) and ttl > 0:
                run["cache_ttl"] = ttl
        if self.mod.maybe_literal(node.kwargs.get("defer")) is True:
            run["wait_for_all"] = True
        if run and step is not None:
            step["run"] = {**step.get("run", {}), **run}

    def _step(self, sid: str) -> dict[str, Any] | None:
        return next((s for s in self.steps if s["id"] == sid), None)

    def _add(self, step: dict[str, Any]) -> dict[str, Any]:
        self.steps.append(step)
        return step

    def _placeholder(self, sid: str, label: str, why: str) -> Part:
        code = f'def run(data):\n    """{why.replace(chr(34), chr(39))}"""\n    return {{}}\n'
        self._add({"id": sid, "type": "code", "name": label, "settings": {"code": code}})
        self.notes.append(Note(why, step=sid))
        return Part(sid, sid, [], [])

    def _subgraph(self, sid: str, label: str, node: NodeDef) -> Part:
        self._add({"id": sid, "type": "subflow", "name": label, "settings": {"share_data": True}})
        self.notes.append(
            Note(
                f"“{node.name}” runs another graph. Import that graph as its own flow, then pick "
                "it in this Sub-flow step.",
                step=sid,
            )
        )
        return Part(sid, sid, None, [])

    # ── a function node ──────────────────────────────────────────────────────

    def _function_node(self, sid: str, label: str, func: FunctionNode, node: NodeDef) -> Part:
        param = first_param(func) or "state"
        doc = function_docstring(func)
        resolver = Resolver.for_function(self.mod, func)
        # Agent: a function that runs a prebuilt agent.
        for call in (n for n in own_nodes(func) if isinstance(n, ast.Call)):
            if isinstance(call.func, ast.Attribute) and call.func.attr in ("invoke", "ainvoke"):
                agent = resolver.agent(call.func.value)
                if agent is not None and self._simple(func):
                    return self._agent_step(sid, label, agent, func, node, description=doc)
        ai = self._ai_node(sid, label, func, param, resolver, doc)
        if ai is not None:
            return ai
        human = self._ask_human(sid, label, func, param, doc)
        if human is not None:
            return human
        return self._code_node(sid, label, func, param, doc)

    def _simple(self, func: FunctionNode) -> bool:
        """Only assignments, the docstring and one return: the kind of node a step can
        replace without losing anything."""
        body = list(func.body)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            body = body[1:]
        if not body or not isinstance(body[-1], ast.Return):
            return False
        return all(isinstance(stmt, ast.Assign | ast.AnnAssign) for stmt in body[:-1])

    def _code_node(
        self, sid: str, label: str, func: FunctionNode, param: str, doc: str, why: str | None = None
    ) -> Part:
        maker = CodeMaker(self.mod, self.schema_names)
        notes: list[str] = []
        params = [*func.args.posonlyargs, *func.args.args]
        extra = [p.arg for p in params[1:]] + [a.arg for a in func.args.kwonlyargs]
        attributes = self.state_kind != "typeddict" and state_reads_attributes(func, param)
        wrapped = isinstance(func, ast.AsyncFunctionDef) or bool(extra) or attributes
        if wrapped:
            # Keep the function (without type hints, which may name the state class) and
            # call it from run(data).
            body_fn = function_as(self.mod, func, func.name, params=plain_params(func))
            if attributes:
                body_fn = _attribute_reads(body_fn, param)
                kind = {"pydantic": "a Pydantic model", "dataclass": "a dataclass"}[self.state_kind]
                notes.append(
                    f"The state was {kind}; Code steps get Flow Data as a dict, so "
                    f'`{param}.x` became `{param}["x"]`.'
                )
            call = f"{func.name}(data" + "".join(", None" for _ in params[1:]) + ")"
            if extra:
                notes.append(
                    f"It also took {', '.join(extra)}, which Code steps don't get (None is passed)."
                )
            if isinstance(func, ast.AsyncFunctionDef):
                call = f"asyncio.run({call})"
                body_fn = "import asyncio\n\n\n" + body_fn
            body = f"{body_fn}\n\n\ndef run(data):\n    return {call}\n"
            roots: list[ast.AST] = [func]
            exclude = {func.name}
        else:
            body = function_as(self.mod, func, "run", params=param) + "\n"
            roots = [func]
            exclude = {func.name}
        piece, reqs, network = maker.piece(sid, body, roots, exclude)
        piece.defined.add(func.name)
        settings: dict[str, Any] = {"code": ""}
        keys = returned_keys(func)
        if keys is not None and wrapped:
            # run(data) calls the function, so Easy Chain can't see what it returns: say it.
            settings["writes"] = [self._field(k) for k in keys]
        if keys is None and any(_is_command(r.value) for r in returns(func)):
            notes.append(
                "It picks the next step itself (Command(goto=…)); a Code step can't. Add a "
                "Jump or a Decision after it."
            )
        if reqs:
            settings["requirements"] = reqs
        if network:
            settings["network"] = True
        step = {"id": sid, "type": "code", "name": label, "settings": settings}
        if doc:
            step["description"] = doc.strip()
        self._add(step)
        self.pieces.append(piece)
        if why:
            notes.insert(0, why)
        for text in notes:
            self.notes.append(Note(f"“{label}”: {text}", step=sid))
        writes = [self._field(k) for k in keys] if keys is not None else None
        return Part(sid, sid, writes, [self._field(k) for k in state_reads(func, param)])

    def _lambda_node(self, sid: str, label: str, func: ast.Lambda, node: NodeDef) -> Part:
        params = [a.arg for a in func.args.args]
        param = params[0] if params else "state"
        body = f"def run({param}):\n    return {ast.unparse(func.body)}\n"
        maker = CodeMaker(self.mod, self.schema_names)
        piece, reqs, network = maker.piece(sid, body, [func.body])
        settings: dict[str, Any] = {"code": ""}
        if reqs:
            settings["requirements"] = reqs
        if network:
            settings["network"] = True
        self._add({"id": sid, "type": "code", "name": label, "settings": settings})
        self.pieces.append(piece)
        return Part(sid, sid, None, [])

    # ── AI model nodes ───────────────────────────────────────────────────────

    def _ai_node(
        self,
        sid: str,
        label: str,
        func: FunctionNode,
        param: str,
        resolver: Resolver,
        doc: str,
    ) -> Part | None:
        invokes: list[tuple[ast.Call, ModelRef]] = []
        for call in (n for n in own_nodes(func) if isinstance(n, ast.Call)):
            if isinstance(call.func, ast.Attribute) and call.func.attr in ("invoke", "ainvoke"):
                model = resolver.model(call.func.value)
                if model is not None:
                    invokes.append((call, model))
        if not invokes:
            return None
        if len(invokes) > 1 or not self._simple(func) or isinstance(func, ast.AsyncFunctionDef):
            return self._code_node(
                sid,
                label,
                func,
                param,
                doc,
                why="It calls an AI model inside other code, so it stays a Code step. To see "
                "it on the canvas, split it into Instructions and AI Model steps.",
            )
        call, model = invokes[0]
        if model.tools is not None:
            return self._code_node(
                sid,
                label,
                func,
                param,
                doc,
                why="It calls a model with tools but has no tools step after it; use an Agent "
                "step to let a model use tools.",
            )
        reply = self._reply(func, call, model)
        if reply is None:
            return self._code_node(
                sid,
                label,
                func,
                param,
                doc,
                why="What it does with the model's reply couldn't be read, so it stays a Code step.",
            )
        save_as, spread = reply
        prompt_arg = arg(call, 0, "input")
        prompt = self._prompt_for(model, prompt_arg, resolver, param)
        if prompt is None:
            return self._code_node(
                sid,
                label,
                func,
                param,
                doc,
                why="The prompt it sends is built by code, so it stays a Code step.",
            )
        prompt_field, instructions, problems = prompt
        entry = sid
        if instructions is not None:
            iid = self.ids.claim(f"{sid}_prompt")
            settings = {**instructions, "save_as": self._new_field(f"{sid}_messages")}
            self._add(
                {
                    "id": iid,
                    "type": "instructions",
                    "name": f"{label}: prompt",
                    "settings": settings,
                }
            )
            prompt_field = settings["save_as"]
            entry = iid
        ai_settings: dict[str, Any] = {"model": model.model or DEFAULT_MODEL}
        ai_settings.update(_ai_settings(model))
        ai_settings["prompt"] = prompt_field
        ai_settings["save_as"] = save_as
        if model.schema is not None:
            output = self._schema(model.schema)
            if output is None:
                problems.append("Its reply format (with_structured_output) couldn't be read.")
            else:
                if spread:
                    output["spread"] = True
                ai_settings["output"] = output
        step = {"id": sid, "type": "ai_model", "name": label, "settings": ai_settings}
        if doc:
            step["description"] = doc.strip()
        self._add(step)
        if entry != sid:
            self.connections.append({"from": entry, "to": sid})
        for text in [*model.problems, *problems]:
            self.notes.append(Note(f"“{label}”: {text}", step=sid))
        writes = [save_as] + (
            [f["name"] for f in ai_settings["output"]["fields"]]
            if spread and "output" in ai_settings
            else []
        )
        return Part(entry, sid, writes, [])

    def _reply(
        self, func: FunctionNode, call: ast.Call, model: ModelRef
    ) -> tuple[str, bool] | None:
        """The field the reply is saved as, and whether a structured reply's fields are
        spread into Flow Data; None when the return isn't one of the usual shapes."""
        rets = returns(func)
        if len(rets) != 1 or not isinstance(rets[0].value, ast.Dict):
            return None
        names = {
            t.id
            for n in own_nodes(func)
            if isinstance(n, ast.Assign) and n.value is call
            for t in n.targets
            if isinstance(t, ast.Name)
        }

        def is_reply(node: ast.AST) -> bool:
            if node is call or (isinstance(node, ast.Await) and node.value is call):
                return True
            return isinstance(node, ast.Name) and node.id in names

        def reply_text(node: ast.AST) -> bool:
            if is_reply(node):
                return True
            if (
                isinstance(node, ast.Attribute)
                and node.attr in ("content", "text")
                and is_reply(node.value)
            ):
                return True
            if isinstance(node, ast.Call):
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("text", "model_dump", "dict")
                    and is_reply(node.func.value)
                    and not node.args
                ):
                    return True
                if call_name(node) in ("str", "dict") and len(node.args) == 1:
                    return reply_text(node.args[0])
            return False

        ret = rets[0].value
        keys = [self.mod.string(k) if k is not None else None for k in ret.keys]
        if any(k is None for k in keys):
            return None
        pairs = list(zip(keys, ret.values, strict=True))
        if len(pairs) == 1:
            key, value = pairs[0]
            if isinstance(value, ast.List) and len(value.elts) == 1 and is_reply(value.elts[0]):
                return self._field(key), False  # type: ignore[arg-type]
            if reply_text(value):
                return self._field(key), False  # type: ignore[arg-type]
            return None
        if model.schema is not None and all(
            isinstance(v, ast.Attribute) and is_reply(v.value) and v.attr == k for k, v in pairs
        ):
            return self._new_field(f"{func.name}_reply"), True
        return None

    def _prompt_for(
        self, model: ModelRef, node: ast.AST | None, resolver: Resolver, param: str
    ) -> tuple[str | None, dict[str, Any] | None, list[str]] | None:
        """(the field an AI Model reads, Instructions settings to put before it, notes)."""
        problems: list[str] = []
        if model.prompt is not None:
            values = resolver.follow(node)
            mapping = self._template_values(values, param, resolver)
            if mapping is None:
                return None
            settings = _instructions(model.prompt, mapping, problems)
            return None, settings, [*model.prompt.problems, *problems]
        value = resolver.follow(node)
        field_name = _state_key(value, param)
        if field_name is not None:
            return self._field(field_name), None, problems
        messages = self._message_list(value, resolver, param)
        if messages is None:
            text = self._text(value, resolver, param)
            if text is None:
                return None
            messages = [("user", text)]
        settings = _instructions(PromptRef(messages), {}, problems)
        return None, settings, problems

    def _template_values(
        self, node: ast.AST | None, param: str, resolver: Resolver
    ) -> dict[str, str] | None:
        """Template variable -> Flow Data field, for ``chain.invoke({...})``."""
        if isinstance(node, ast.Name) and node.id == param:
            return {}
        if not isinstance(node, ast.Dict):
            return None
        out: dict[str, str] = {}
        for key, value in zip(node.keys, node.values, strict=True):
            name = self.mod.string(key) if key is not None else None
            source = _state_key(resolver.follow(value), param)
            if name is None or source is None:
                return None
            out[name] = self._field(source)
        return out

    def _message_list(
        self, node: ast.AST | None, resolver: Resolver, param: str
    ) -> list[tuple[str, str]] | None:
        items: list[ast.AST] = []

        def collect(n: ast.AST | None) -> bool:
            n = resolver.follow(n)
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add):
                return collect(n.left) and collect(n.right)
            if isinstance(n, ast.List | ast.Tuple):
                items.extend(n.elts)
                return True
            key = _state_key(n, param)
            if key is not None:
                items.append(ast.Starred(value=n, ctx=ast.Load()))
                return True
            return False

        if not collect(node):
            return None
        out: list[tuple[str, str]] = []
        roles = {
            "SystemMessage": "system",
            "HumanMessage": "user",
            "AIMessage": "assistant",
            "system": "system",
            "user": "user",
            "human": "user",
            "assistant": "assistant",
            "ai": "assistant",
        }
        for item in items:
            item = resolver.follow(item) or item
            if isinstance(item, ast.Starred):
                key = _state_key(resolver.follow(item.value), param)
                if key is None:
                    return None
                out.append(("history", self._field(key)))
                continue
            role = text_node = None
            if isinstance(item, ast.Call) and call_name(item) in roles:
                role, text_node = roles[call_name(item)], arg(item, 0, "content")
            elif isinstance(item, ast.Tuple) and len(item.elts) == 2:
                role = roles.get(self.mod.string(item.elts[0]) or "")
                text_node = item.elts[1]
            elif isinstance(item, ast.Dict):
                values = {
                    self.mod.string(k): v
                    for k, v in zip(item.keys, item.values, strict=True)
                    if k is not None
                }
                role = roles.get(self.mod.string(values.get("role")) or "")
                text_node = values.get("content")
            if role is None or text_node is None:
                return None
            text = self._text(text_node, resolver, param)
            if text is None:
                return None
            out.append((role, text))
        return out

    def _text(self, node: ast.AST | None, resolver: Resolver, param: str) -> str | None:
        """Text with {field} placeholders, from a string or an f-string over state fields."""
        node = resolver.follow(node)
        literal = self.mod.string(node)
        if literal is not None:
            return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", r"{ \1 }", literal)
        if isinstance(node, ast.JoinedStr):
            out: list[str] = []
            for value in node.values:
                if isinstance(value, ast.Constant):
                    out.append(str(value.value))
                elif isinstance(value, ast.FormattedValue):
                    if value.format_spec is not None or value.conversion not in (-1, 115):
                        return None
                    inner = resolver.follow(value.value)
                    key = _state_key(inner, param)
                    if key is None:
                        return None
                    out.append("{" + self._field(key) + "}")
                else:
                    return None
            return "".join(out)
        key = _state_key(node, param)
        if key is not None:
            return "{" + self._field(key) + "}"
        return None

    def _schema(self, node: ast.AST | None) -> dict[str, Any] | None:
        cls = self._class(node)
        if cls is None:
            return None
        doc = ast.get_docstring(cls) or ""
        fields = self._schema_fields(cls, 0)
        if not fields:
            return None
        out: dict[str, Any] = {"fields": fields}
        if doc:
            out["description"] = " ".join(doc.split())
        return out

    def _schema_fields(self, cls: ast.ClassDef, depth: int) -> list[dict[str, Any]]:
        fields: list[dict[str, Any]] = []
        for stmt in cls.body:
            if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                continue
            entry: dict[str, Any] = {"name": ident(stmt.target.id, "field")}
            ann = stmt.annotation
            required = True
            if isinstance(ann, ast.BinOp) and isinstance(ann.op, ast.BitOr):
                ann, required = ann.left, False
            if isinstance(ann, ast.Subscript) and dotted(ann.value).endswith("Optional"):
                ann, required = ann.slice, False
            short = (dotted(ann.value) if isinstance(ann, ast.Subscript) else dotted(ann)).rsplit(
                ".", 1
            )[-1]
            if short == "Literal" and isinstance(ann, ast.Subscript):
                elts = ann.slice.elts if isinstance(ann.slice, ast.Tuple) else [ann.slice]
                entry["type"] = "choice"
                entry["options"] = [str(self.mod.maybe_literal(e, "")) for e in elts]
            elif short in ("str",):
                entry["type"] = "text"
            elif short == "int":
                entry["type"] = "whole_number"
            elif short == "float":
                entry["type"] = "number"
            elif short == "bool":
                entry["type"] = "yes_no"
            elif short in _LISTS and isinstance(ann, ast.Subscript):
                entry["type"] = "list"
                inner = dotted(ann.slice).rsplit(".", 1)[-1]
                items = {"str": "text", "int": "whole_number", "float": "number", "bool": "yes_no"}
                if inner in items:
                    entry["items"] = items[inner]
                elif inner in self.mod.classes and depth < 3:
                    entry["items"] = "object"
                    entry["fields"] = self._schema_fields(self.mod.classes[inner], depth + 1)
            elif short in self.mod.classes and depth < 3:
                entry["type"] = "object"
                entry["fields"] = self._schema_fields(self.mod.classes[short], depth + 1)
            elif short in _DICTS:
                entry["type"] = "object"
            if isinstance(stmt.value, ast.Call) and call_name(stmt.value) == "Field":
                desc = self.mod.string(kwarg(stmt.value, "description"))
                if desc:
                    entry["description"] = " ".join(desc.split())
                if kwarg(stmt.value, "default") is not None or (
                    stmt.value.args
                    and not isinstance(stmt.value.args[0], ast.Constant)
                    or (stmt.value.args and stmt.value.args[0].value is not Ellipsis)
                ):
                    required = (
                        False
                        if stmt.value.args or kwarg(stmt.value, "default") is not None
                        else required
                    )
            elif stmt.value is not None:
                required = False
            if not required:
                entry["required"] = False
            fields.append(entry)
        return fields

    # ── agents ───────────────────────────────────────────────────────────────

    def _agent_step(
        self,
        sid: str,
        label: str,
        agent: AgentRef | ModelRef,
        func: FunctionNode | ast.AST | None,
        node: NodeDef,
        description: str = "",
    ) -> Part:
        settings: dict[str, Any] = {}
        problems: list[str] = []
        prompt: str | None = None
        if isinstance(agent, AgentRef):
            model = agent.model_text or (agent.model.model if agent.model else None)
            if agent.model is not None:
                problems += agent.model.problems
                if agent.model.settings.get("temperature") is not None:
                    settings["temperature"] = agent.model.settings["temperature"]
            tools_node = agent.tools
            prompt = agent.prompt
            problems += agent.problems
            if agent.kind == "create_deep_agent":
                problems.append(
                    "It was a deep agent (create_deep_agent); it is an Agent step here. Change "
                    "it to a Deep Agent step to give it a to-do list, files and Helpers."
                )
            if agent.response_format is not None:
                output = self._schema(agent.response_format)
                if output is not None:
                    settings["output"] = output
                else:
                    problems.append("Its answer format (response_format) couldn't be read.")
        else:
            model = agent.model
            problems += agent.problems
            tools_node = agent.tools
            if agent.settings.get("temperature") is not None:
                settings["temperature"] = agent.settings["temperature"]
            if isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                prompt = self._system_text(func)
        settings = {"model": model or DEFAULT_MODEL, **settings}
        if prompt is not None:
            settings["instructions"] = prompt
        messages = "messages" in self.fields and self.fields["messages"].type == "messages"
        if messages:
            settings["input"] = "messages"
            settings["save_as"] = "messages"
        tools = self._tools(tools_node, sid, problems)
        if tools:
            settings["tools"] = tools
        step = {"id": sid, "type": "agent", "name": label, "settings": settings}
        if description:
            step["description"] = description.strip()
        self._add(step)
        for text in problems:
            self.notes.append(Note(f"“{label}”: {text}", step=sid))
        return Part(sid, sid, ["messages"] if messages else [settings.get("save_as", "answer")], [])

    def _system_text(self, func: FunctionNode) -> str | None:
        """The system message a hand-written agent node puts before the conversation."""
        resolver = Resolver.for_function(self.mod, func)
        param = first_param(func) or "state"
        for call in (n for n in own_nodes(func) if isinstance(n, ast.Call)):
            if isinstance(call.func, ast.Attribute) and call.func.attr in ("invoke", "ainvoke"):
                messages = self._message_list(arg(call, 0, "input"), resolver, param)
                if messages:
                    texts = [t for role, t in messages if role == "system"]
                    if texts:
                        return "\n\n".join(texts)
        return None

    def _tools(self, node: ast.AST | None, owner: str, problems: list[str]) -> list[str]:
        resolver = Resolver(self.mod)
        node = resolver.follow(node)
        if node is None:
            return []
        if not isinstance(node, ast.List | ast.Tuple):
            problems.append("Its tools are made by code, so they weren't imported.")
            return []
        out: list[str] = []
        for item in node.elts:
            target = resolver.follow(item)
            name = target.id if isinstance(target, ast.Name) else None
            func = self.mod.functions.get(name) if name else None
            if func is not None and name in self.tool_steps:
                out.append(self.tool_steps[name])
            elif func is not None:
                out.append(self._tool_step(func))
            else:
                what = one_line(self.mod.segment(item), 60)
                problems.append(
                    f"The tool {what} isn't defined in this file. Add a step that does the same "
                    "(a Web request, an MCP tool or Code) and give it to the agent as a tool."
                )
        return out

    def _tool_step(self, func: FunctionNode) -> str:
        tool_name = func.name
        description = function_docstring(func)
        for deco in func.decorator_list:
            if isinstance(deco, ast.Call) and call_name(deco) == "tool":
                tool_name = self.mod.string(arg(deco, 0, "name_or_callable")) or tool_name
                description = self.mod.string(kwarg(deco, "description")) or description
        sid = self.ids.claim(tool_name)
        self.tool_steps[func.name] = sid
        params = [*func.args.posonlyargs, *func.args.args]
        defaults = dict(
            zip(
                [p.arg for p in params][len(params) - len(func.args.defaults) :],
                func.args.defaults,
                strict=True,
            )
        )
        arg_docs = _arg_docs(description)
        values: list[str] = []
        for p in params:
            if p.arg in ("self", "config", "runtime", "state", "store"):
                values.append("None")
                continue
            ftype, _, _ = self._annotation(p.annotation)
            fname = self._field(p.arg) if p.arg in self.keys else ident(p.arg, "field")
            if fname not in self.fields:
                self.fields[fname] = StateField(
                    fname,
                    p.arg,
                    ftype if ftype in _INPUT_TYPES else "text",
                    "replace",
                    arg_docs.get(p.arg, ""),
                )
                self.keys.setdefault(p.arg, fname)
            if p.arg in defaults:
                default = self.mod.maybe_literal(defaults[p.arg])
                values.append(f"data.get({fname!r}, {default!r})".replace("'", '"'))
            else:
                values.append(f'data["{fname}"]')
        helper = f"{func.name}_impl"
        body = (
            function_as(self.mod, func, helper)
            + "\n\n\ndef run(data):\n"
            + f'    return {{"{sid}_result": {helper}({", ".join(values)})}}\n'
        )
        # The @tool decorator is dropped: the step is turned into a tool by the Agent.
        maker = CodeMaker(self.mod, self.schema_names | {"tool"})
        piece, reqs, network = maker.piece(sid, body, [func], {func.name})
        piece.defined.add(helper)
        settings: dict[str, Any] = {"code": ""}
        if reqs:
            settings["requirements"] = reqs
        if network:
            settings["network"] = True
        step = {"id": sid, "type": "code", "name": humanize(tool_name), "settings": settings}
        summary = _summary(description)
        if summary:
            step["description"] = summary
        self._add(step)
        self.pieces.append(piece)
        return sid

    def _agent_loops(self, graph: GraphCode) -> dict[str, Any]:
        """The hand-written ReAct loop: a model node with tools bound, a ToolNode node, an
        edge back from the tools to the model, and a conditional edge out of the model."""
        resolver = Resolver(self.mod)
        tool_nodes = {
            n.name
            for n in graph.nodes
            if call_name(resolver.follow(n.action) or ast.Pass()) in ("ToolNode", "ToolExecutor")
        }
        agents: dict[str, Any] = {}
        drop: set[str] = set()
        for tname in tool_nodes:
            targets = [t for s, t in graph.edges if s == tname]
            if len(targets) != 1:
                continue
            model_node = graph.node(targets[0])
            if model_node is None:
                continue
            func = self._resolve_action(model_node.action)
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            local = Resolver.for_function(self.mod, func)
            found: ModelRef | None = None
            for call in (n for n in own_nodes(func) if isinstance(n, ast.Call)):
                if isinstance(call.func, ast.Attribute) and call.func.attr in ("invoke", "ainvoke"):
                    model = local.model(call.func.value)
                    if model is not None and model.tools is not None:
                        found = model
            if found is None:
                continue
            agents[model_node.name] = {"agent": found, "tools_node": tname}
            drop.add(tname)
        return {"agents": agents, **{name: True for name in drop}}

    # ── people ───────────────────────────────────────────────────────────────

    def _ask_human(
        self, sid: str, label: str, func: FunctionNode, param: str, doc: str
    ) -> Part | None:
        calls = [
            n for n in own_nodes(func) if isinstance(n, ast.Call) and call_name(n) == "interrupt"
        ]
        if not calls:
            return None
        if len(calls) > 1 or not self._simple(func):
            return self._code_node(
                sid,
                label,
                func,
                param,
                doc,
                why="It pauses for a person (interrupt) inside other code, so it stays a Code "
                "step and won't pause in Easy Chain. Use an Ask a Human step for the question.",
            )
        call = calls[0]
        value = arg(call, 0, "value")
        resolver = Resolver.for_function(self.mod, func)
        question = self._text(value, resolver, param)
        show: list[str] = []
        if question is None and isinstance(resolver.follow(value), ast.Dict):
            data = resolver.follow(value)
            items = {
                self.mod.string(k): v
                for k, v in zip(data.keys, data.values, strict=True)
                if k is not None
            }  # type: ignore[union-attr]
            q = items.get("question") or items.get("message") or items.get("text")
            question = self._text(q, resolver, param) if q is not None else None
            for key, v in items.items():
                k = _state_key(resolver.follow(v), param)
                if k is not None and key not in ("question", "message", "text"):
                    show.append(self._field(k))
        rets = returns(func)
        keys = returned_keys(func)
        if question is None or len(rets) != 1 or not keys or len(keys) != 1:
            return self._code_node(
                sid,
                label,
                func,
                param,
                doc,
                why="It pauses for a person (interrupt) in a way that couldn't be read, so it "
                "stays a Code step and won't pause in Easy Chain. Use an Ask a Human step.",
            )
        settings: dict[str, Any] = {
            "kind": "answer",
            "question": question,
            "save_as": self._field(keys[0]),
        }
        if show:
            settings["show"] = show
        step = {"id": sid, "type": "ask_human", "name": label, "settings": settings}
        if doc:
            step["description"] = doc.strip()
        self._add(step)
        return Part(sid, sid, [settings["save_as"]], [])

    # ── connections ──────────────────────────────────────────────────────────

    def _wire(
        self, graph: GraphCode, input_id: str, output_id: str, collapsed: dict[str, Any]
    ) -> None:
        dropped = {name for name, v in collapsed.items() if v is True}
        agents = collapsed.get("agents", {})

        def entry(name: str) -> str | None:
            if name == END:
                return output_id
            part = self.parts.get(name)
            return part.entry if part else None

        def leave(name: str) -> str | None:
            if name == START:
                return input_id
            part = self.parts.get(name)
            return part.exit if part else None

        def connect(source: str | None, target: str | None, exit: str | None = None) -> None:
            if source is None or target is None:
                return
            conn = {"from": source, "to": target}
            if exit is not None:
                conn["exit"] = exit
            if conn not in self.connections:
                self.connections.append(conn)

        for source, target in graph.edges:
            if source in dropped or target in dropped:
                continue
            connect(leave(source), entry(target))
        for sources, target in graph.joins:
            for source in sources:
                connect(leave(source), entry(target))
            step = self._step(entry(target) or "")
            if step is not None:
                step.setdefault("run", {})["wait_for_all"] = True
        for cond in graph.conditional:
            if cond.source in dropped:
                continue
            if cond.source in agents:
                # The agent loop's way out: whatever isn't the tools node.
                for target in self._cond_targets(cond, graph):
                    if target not in dropped:
                        connect(leave(cond.source), entry(target))
                continue
            self._decision(cond, graph, leave, entry, connect)

    def _cond_targets(self, cond: CondEdge, graph: GraphCode) -> list[str]:
        mapping = self._path_map(cond, graph)
        if mapping is not None:
            return list(dict.fromkeys(mapping.values()))
        if dotted(cond.path or ast.Pass()).endswith("tools_condition"):
            return [END]
        return []

    def _path_map(self, cond: CondEdge, graph: GraphCode) -> dict[str, str] | None:
        """Exit label -> node name (or END)."""
        from .graphcode import endpoint

        node = Resolver(self.mod).follow(cond.path_map)
        if node is None:
            return None
        if isinstance(node, ast.Dict):
            out: dict[str, str] = {}
            for key, value in zip(node.keys, node.values, strict=True):
                target = endpoint(self.mod, value)
                label = endpoint(self.mod, key) if key is not None else None
                if label is None and isinstance(key, ast.Constant):
                    label = str(key.value)
                if target is None or label is None:
                    return None
                out[label] = target
            return out
        if isinstance(node, ast.List | ast.Tuple):
            targets = [endpoint(self.mod, e) for e in node.elts]
            if not all(targets):
                return None
            return {t: t for t in targets if t}
        return None

    def _decision(
        self, cond: CondEdge, graph: GraphCode, leave: Any, entry: Any, connect: Any
    ) -> None:
        source = leave(cond.source)
        router = Resolver(self.mod).follow(cond.path)
        func = self.mod.functions.get(router.id) if isinstance(router, ast.Name) else None
        if isinstance(router, ast.FunctionDef | ast.AsyncFunctionDef):
            func = router
        router_name = (
            func.name if func else (dotted(cond.path) if cond.path is not None else "route")
        )
        mapping = self._path_map(cond, graph)
        returned = self._router_returns(func) if func else None
        if mapping is None:
            if returned is None:
                self.notes.append(
                    Note(
                        f"The way out of “{cond.source}” is picked by {router_name}, and where it can "
                        "lead couldn't be read. Connect the next steps by hand.",
                        step=source,
                    )
                )
                return
            mapping = {r: r for r in returned}
        if func is not None and any(call_name(n) == "Send" for n in ast.walk(func)):
            for target in dict.fromkeys(mapping.values()):
                connect(source, entry(target))
            self.notes.append(
                Note(
                    f"{router_name} sends work out in parallel (Send). In Easy Chain that is a For "
                    "Each step: put one after this step and connect “Each item” to the step to run "
                    "for every item.",
                    step=source,
                )
            )
            return
        labels: dict[str, str] = {}
        for key in mapping:
            label, n = _exit_label(key), 2
            while label.lower() in {lab.lower() for lab in labels.values()}:
                label = f"{_exit_label(key)[:56]} {n}"
                n += 1
            labels[key] = label
        rules = self._rules(func, labels) if func is not None else None
        did = self.ids.claim(router_name if router_name != cond.source else f"{router_name}_route")
        name = humanize(router_name.removeprefix("route_").removeprefix("_"))
        if rules is not None:
            exits, otherwise = rules
            settings = {"exits": exits, "otherwise": otherwise}
            self._add({"id": did, "type": "decision", "name": name, "settings": settings})
            connect(source, did)
        else:
            # The router runs as a Code step that saves its answer; the Decision follows it.
            choice = f"{did}_choice"
            cid = self.ids.claim(f"{did}_check")
            maker = CodeMaker(self.mod, self.schema_names)
            if func is not None:
                param = first_param(func) or "state"
                body = (
                    function_as(self.mod, func, f"{func.name}", params=param)
                    + f'\n\n\ndef run(data):\n    return {{"{choice}": {func.name}(data)}}\n'
                )
                roots: list[ast.AST] = [func]
            else:
                body = f'def run(data):\n    return {{"{choice}": None}}\n'
                roots = []
            piece, reqs, network = maker.piece(cid, body, roots, {func.name} if func else set())
            if func is not None:
                piece.defined.add(func.name)
            code_settings: dict[str, Any] = {"code": ""}
            if reqs:
                code_settings["requirements"] = reqs
            if network:
                code_settings["network"] = True
            self._add(
                {"id": cid, "type": "code", "name": f"Work out: {name}", "settings": code_settings}
            )
            self.pieces.append(piece)
            keys = list(mapping)
            exits = [
                {"label": labels[k], "when": {"field": choice, "op": "equals", "value": k}}
                for k in keys[:-1]
            ]
            settings = {"exits": exits, "otherwise": labels[keys[-1]]}
            self._add({"id": did, "type": "decision", "name": name, "settings": settings})
            connect(source, cid)
            connect(cid, did)
            self.notes.append(
                Note(
                    f"“{name}”: the rules of {router_name} couldn't be turned into Decision rules, "
                    "so it runs as a Code step and the Decision follows its answer.",
                    step=did,
                )
            )
        for key, target in mapping.items():
            connect(did, entry(target), labels[key])

    def _router_returns(self, func: FunctionNode) -> list[str] | None:
        from .graphcode import endpoint

        out: list[str] = []
        for ret in returns(func):
            value = endpoint(self.mod, ret.value) if ret.value is not None else None
            if value is None:
                return None
            out.append(value)
        return list(dict.fromkeys(out)) or None

    def _rules(
        self, func: FunctionNode, labels: dict[str, str]
    ) -> tuple[list[dict[str, Any]], str] | None:
        """Decision rules from a router made of ``if <test>: return "x"`` and a last return."""
        from .graphcode import endpoint

        param = first_param(func) or "state"
        body = list(func.body)
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            body = body[1:]
        aliases: dict[str, str] = {}
        while body and isinstance(body[0], ast.Assign):
            stmt = body.pop(0)
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                return None
            key = _state_key(stmt.value, param)
            if key is None:
                return None
            aliases[stmt.targets[0].id] = self._field(key)
        exits: list[dict[str, Any]] = []

        def label_of(node: ast.AST | None) -> str | None:
            value = endpoint(self.mod, node) if node is not None else None
            return labels.get(value) if value is not None else None

        def walk(stmts: list[ast.stmt]) -> str | None:
            for i, stmt in enumerate(stmts):
                if isinstance(stmt, ast.If):
                    if len(stmt.body) != 1 or not isinstance(stmt.body[0], ast.Return):
                        return None
                    label = label_of(stmt.body[0].value)
                    test = self._expression(stmt.test, param, aliases)
                    if label is None or test is None:
                        return None
                    exits.append({"label": label, "when": test})
                    if stmt.orelse:
                        return walk(stmt.orelse + stmts[i + 1 :])
                elif isinstance(stmt, ast.Return):
                    return label_of(stmt.value)
                else:
                    return None
            return None

        otherwise = walk(body)
        if otherwise is None:
            return None
        # Exits that lead to the same place as "otherwise" by more than one rule are merged by
        # label: Easy Chain exits have unique labels.
        merged: dict[str, dict[str, Any]] = {}
        for ex in exits:
            if ex["label"] == otherwise:
                continue
            if ex["label"] in merged:
                prev = merged[ex["label"]]["when"]
                merged[ex["label"]]["when"] = {
                    "expression": f"({_expr_text(prev)}) or ({_expr_text(ex['when'])})"
                }
            else:
                merged[ex["label"]] = ex
        return list(merged.values()), otherwise

    def _expression(
        self, test: ast.AST, param: str, aliases: dict[str, str]
    ) -> dict[str, Any] | None:
        """A Decision condition for a router's test: a simple one when it reads exactly like
        an Easy Chain rule, otherwise a (Pro) expression over Flow Data fields."""
        key = _state_key(test, param)
        if key is not None:
            return {"field": self._field(key), "op": "is_not_empty"}
        if isinstance(test, ast.Name) and test.id in aliases:
            return {"field": aliases[test.id], "op": "is_not_empty"}
        if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
            inner = _state_key(test.operand, param)
            if inner is None and isinstance(test.operand, ast.Name):
                inner = aliases.get(test.operand.id)
            if inner is not None:
                return {"field": self._field(inner), "op": "is_empty"}

        reader = self

        class ToNames(ast.NodeTransformer):
            ok = True

            def visit_Name(self, node: ast.Name) -> ast.AST:
                if node.id in aliases:
                    return ast.Name(id=aliases[node.id], ctx=ast.Load())
                if node.id == param:
                    self.ok = False
                return node

            def visit_Subscript(self, node: ast.Subscript) -> ast.AST:
                key = _state_key(node, param)
                if key is not None:
                    return ast.Name(id=reader._field(key), ctx=ast.Load())
                return self.generic_visit(node)

            def visit_Call(self, node: ast.Call) -> ast.AST:
                key = _state_key(node, param)
                if key is not None:
                    return ast.Name(id=reader._field(key), ctx=ast.Load())
                return self.generic_visit(node)

            def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
                key = _state_key(node, param)
                if key is not None:
                    return ast.Name(id=reader._field(key), ctx=ast.Load())
                return self.generic_visit(node)

        visitor = ToNames()
        tree = visitor.visit(ast.parse(ast.unparse(test), mode="eval"))
        if not visitor.ok:
            return None
        text = ast.unparse(ast.fix_missing_locations(tree))
        try:
            parse_expression(text)
        except ExpressionError:
            return None
        return {"expression": text}

    def _compile_notes(self, graph: GraphCode) -> None:
        for key in ("interrupt_before", "interrupt_after"):
            value = graph.compile_kwargs.get(key)
            if value is not None:
                names = self.mod.maybe_literal(value, [])
                where = (
                    ", ".join(str(n) for n in names) if isinstance(names, list) else "some steps"
                )
                self.notes.append(
                    Note(
                        f"The graph paused {key.split('_')[1]} {where} ({key}). Add an Ask a Human "
                        "step there, or set a breakpoint when you run it."
                    )
                )
        for method in dict.fromkeys(graph.other):
            self.notes.append(
                Note(
                    f"The graph's {method}(...) call has no Easy Chain equivalent and was left out."
                )
            )

    # ── Input, Output and the spec ───────────────────────────────────────────

    def _input_output(
        self, graph: GraphCode, input_id: str, output_id: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        chat = "messages" in self.fields and self.fields["messages"].type == "messages"
        written: set[str] = set()
        read: set[str] = set()
        known = True
        for part in self.parts.values():
            if part.writes is None:
                known = False
            else:
                written |= set(part.writes)
            read |= set(part.reads)
        for step in self.steps:
            s = step.get("settings", {})
            if step["type"] == "instructions":
                from ..compiler.templates import variables

                for text in [s.get("system", ""), s.get("user", "")]:
                    read |= set(variables(text))
                if s.get("history"):
                    read.add(s["history"])
            for key in ("prompt", "input"):
                if s.get(key):
                    read.add(s[key])
        input_cls = self._class(graph.input_schema)
        if input_cls is not None:
            names = [self._field(n) for n, *_ in self._class_fields(input_cls, set())]
        else:
            names = self._inputs(graph)
            if not names and not known:
                names = [f for f in self.fields if f not in written and f in read]
        names = [n for n in names if not (chat and n == "messages")]
        fields = []
        for name in names:
            info = self.fields.get(name)
            entry: dict[str, Any] = {"name": name}
            if info is not None:
                if info.type in _INPUT_TYPES and info.type != "text":
                    entry["type"] = info.type
                if info.description:
                    entry["description"] = info.description
            fields.append(entry)
        settings: dict[str, Any] = {}
        if chat:
            settings["mode"] = "chat"
        if fields:
            settings["fields"] = fields
        input_step = {
            "id": input_id,
            "type": "input",
            "name": "Chat message" if chat else "Input",
            "settings": settings,
        }
        self.input_fields = {f["name"] for f in fields}

        # Like the graph, a run returns all of its data unless an output schema says otherwise.
        output_cls = self._class(graph.output_schema)
        out: list[str] = []
        if output_cls is not None:
            out = [self._field(n) for n, *_ in self._class_fields(output_cls, set())]
        out = [n for n in dict.fromkeys(out) if not (chat and n == "messages")]
        output_step = {
            "id": output_id,
            "type": "output",
            "name": "Output",
            "settings": {"fields": out} if out else {},
        }
        return input_step, output_step

    def _inputs(self, graph: GraphCode) -> list[str]:
        """Fields a node reads before any node that runs before it could have set them."""
        succ: dict[str, set[str]] = {}

        def link(a: str, b: str) -> None:
            succ.setdefault(a, set()).add(b)

        for a, b in graph.edges:
            link(a, b)
        for sources, b in graph.joins:
            for a in sources:
                link(a, b)
        reads: dict[str, set[str]] = {n: set(p.reads) for n, p in self.parts.items()}
        for cond in graph.conditional:
            mapping = self._path_map(cond, graph)
            router = Resolver(self.mod).follow(cond.path)
            func = self.mod.functions.get(router.id) if isinstance(router, ast.Name) else None
            targets = (
                list(mapping.values())
                if mapping
                else (self._router_returns(func) or [] if func else [])
            )
            for b in targets:
                link(cond.source, b)
            if func is not None:
                # The router reads after its source node has run.
                key = f"{cond.source}->router"
                link(cond.source, key)
                param = first_param(func) or "state"
                reads[key] = {self._field(k) for k in state_reads(func, param)}
        pred: dict[str, set[str]] = {}
        for a, targets in succ.items():
            for b in targets:
                pred.setdefault(b, set()).add(a)

        def ancestors(node: str) -> set[str]:
            seen: set[str] = set()
            stack = list(pred.get(node, ()))
            while stack:
                cur = stack.pop()
                if cur not in seen:
                    seen.add(cur)
                    stack.extend(pred.get(cur, ()))
            return seen

        found: set[str] = set()
        for node, fields in reads.items():
            earlier = ancestors(node) - {node}
            written = {f for a in earlier if a in self.parts for f in (self.parts[a].writes or [])}
            found |= {f for f in fields if f not in written}
        return [f for f in self.fields if f in found]

    def _spec(
        self, name: str, input_step: dict[str, Any], output_step: dict[str, Any]
    ) -> dict[str, Any]:
        taken = {s["id"] for s in self.steps} | {input_step["id"], output_step["id"]}
        for piece in self.pieces:
            step = self._step(piece.step_id)
            if step is not None:
                step["settings"]["code"] = piece.text(taken)
        # Steps an agent uses as tools go after the steps that use them.
        tool_ids = set(self.tool_steps.values())
        steps = [s for s in self.steps if s["id"] not in tool_ids]
        steps += [s for s in self.steps if s["id"] in tool_ids]
        chat = input_step["settings"].get("mode") == "chat"
        inferred = self._inferred_fields(input_step, steps, output_step)
        data: list[dict[str, Any]] = []
        for f in self.fields.values():
            if f.name in self.input_fields or (chat and f.name == "messages"):
                continue
            known = inferred.get(f.name)
            # Declare only what the steps don't already give: a type, a rule, a description.
            if (
                known is not None
                and (f.type == "any" or known.type == f.type)
                and f.update == "replace"
                and not f.description
            ):
                continue
            entry: dict[str, Any] = {"name": f.name}
            if f.type != "text":
                entry["type"] = f.type
            if f.update != "replace":
                entry["update"] = f.update
                if f.update == "custom":
                    entry["combine"] = f.combine
            if f.description:
                entry["description"] = f.description
            data.append(entry)
        description = ""
        doc = self.mod.docstring.strip()
        if doc:
            lines = doc.splitlines()
            description = "\n".join(lines[1:]).strip() if len(lines[0]) <= 80 else doc
        spec: dict[str, Any] = {
            "version": 1,
            "name": one_line(name, 120) or "Imported flow",
            "steps": [input_step, *steps, output_step],
            "connections": self.connections,
        }
        if description:
            spec["description"] = description
        if data:
            spec["data"] = data
        return spec

    def _inferred_fields(
        self, input_step: dict[str, Any], steps: list[dict[str, Any]], output_step: dict[str, Any]
    ) -> dict[str, Any]:
        """The Flow Data Easy Chain works out from the steps alone."""
        from ..compiler.analysis import FlowAnalysis
        from ..spec.models import FlowSpec

        try:
            trial = FlowSpec.model_validate(
                {
                    "version": 1,
                    "name": "trial",
                    "steps": [input_step, *steps, output_step],
                    "connections": self.connections,
                }
            )
        except ValueError:
            return {}
        return FlowAnalysis(trial).fields

    # ── a file with only a prebuilt agent ────────────────────────────────────

    def _module_agent(self) -> tuple[str, AgentRef] | None:
        resolver = Resolver(self.mod)
        for name, value in self.mod.assigns.items():
            agent = resolver.agent(value)
            if agent is not None:
                return name, agent
        return None

    def _agent_only(self, name: str, agent: AgentRef) -> ImportResult:
        self.fields["messages"] = StateField("messages", "messages", "messages", "append")
        self.keys["messages"] = "messages"
        self.ids.taken |= set(self.fields)
        input_id, output_id = self.ids.claim("input"), self.ids.claim("output")
        node = NodeDef(name, None, {}, 0)
        sid = self.ids.claim(name)
        self.parts[name] = self._agent_step(sid, humanize(name), agent, None, node)
        self.connections += [{"from": input_id, "to": sid}, {"from": sid, "to": output_id}]
        self.input_fields: set[str] = set()
        input_step = {
            "id": input_id,
            "type": "input",
            "name": "Chat message",
            "settings": {"mode": "chat"},
        }
        output_step = {"id": output_id, "type": "output", "name": "Output", "settings": {}}
        flow_name = (
            self.mod.docstring.strip().splitlines()[0]
            if self.mod.docstring.strip()
            else self.name_hint or humanize(name)
        )
        spec = self._spec(flow_name, input_step, output_step)
        return finish(spec, self.notes, "langgraph")


# ── small helpers ────────────────────────────────────────────────────────────


def _state_key(node: ast.AST | None, param: str) -> str | None:
    """The state key read by ``state["x"]``, ``state.get("x")`` or ``state.x``."""
    if (
        (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == param
        )
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    ):
        return node.slice.value
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == param
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ):
        return node.args[0].value
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == param
        and node.attr not in ("get", "keys", "items", "values")
    ):
        return node.attr
    return None


def _step_reads(step: dict[str, Any]) -> list[str]:
    """The Flow Data a step made by the importer reads."""
    from ..compiler.templates import variables
    from ..steps.actions import analyse_code

    s = step.get("settings") or {}
    kind = step["type"]
    if kind == "instructions":
        texts = [s.get("system", ""), s.get("user", "")]
        texts += [e.get("content", "") for e in s.get("examples") or []]
        names = [v for text in texts for v in variables(text)]
        return names + ([s["history"]] if s.get("history") else [])
    if kind == "ask_human":
        return variables(s.get("question", "")) + list(s.get("show") or [])
    if kind == "code":
        return sorted(analyse_code(s.get("code", "")).reads)
    return [s[key] for key in ("prompt", "input") if s.get(key)]


def _is_command(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Call) and call_name(node) == "Command"


def _exit_label(key: str) -> str:
    if key == END:
        return "End"
    label = " ".join(humanize(str(key)).split())[:60]
    return label or "Exit"


def _expr_text(when: dict[str, Any]) -> str:
    if "expression" in when:
        return when["expression"]
    field_name = when["field"]
    return field_name if when.get("op") == "is_not_empty" else f"not {field_name}"


def _ai_settings(model: ModelRef) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in (
        "temperature",
        "max_tokens",
        "timeout",
        "max_retries",
        "base_url",
        "reasoning_effort",
    ):
        value = model.settings.get(key)
        if value is not None:
            out[key] = value
    stop = model.settings.get("stop")
    if isinstance(stop, list) and all(isinstance(s, str) for s in stop):
        out["stop"] = stop
    if model.secrets:
        out["api_key"] = model.secrets[0]
    return out


def _instructions(
    prompt: PromptRef, mapping: dict[str, str], problems: list[str]
) -> dict[str, Any]:
    """Instructions settings from prompt messages, with template variables renamed to the
    Flow Data fields that fill them."""

    def fill(text: str) -> str:
        text = unescape_template(text) if mapping is not None else text

        def swap(match: re.Match[str]) -> str:
            return "{" + mapping.get(match.group(1), match.group(1)) + "}"

        return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", swap, text)

    system: list[str] = []
    examples: list[dict[str, str]] = []
    history: str | None = None
    user: str | None = None
    for role, text in prompt.messages:
        if role == "system":
            if examples or user is not None:
                problems.append("A system message after the conversation was moved to the top.")
            system.append(fill(text))
        elif role == "history":
            if history is not None:
                problems.append("Only the first chat history placeholder was kept.")
            else:
                history = mapping.get(text, text)
        elif role == "user":
            if user is not None:
                examples.append({"role": "user", "content": user})
            user = fill(text)
        elif role == "assistant":
            if user is not None:
                examples.append({"role": "user", "content": user})
                user = None
            examples.append({"role": "assistant", "content": fill(text)})
    settings: dict[str, Any] = {"system": "\n\n".join(system)}
    if examples:
        settings["examples"] = examples
    if history:
        settings["history"] = ident(history, "field")
    if user:
        settings["user"] = user
    return settings


def plain_params(func: FunctionNode) -> str:
    """A function's parameters without type hints (defaults kept)."""
    args = func.args
    parts: list[str] = []
    positional = [*args.posonlyargs, *args.args]
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    for n, (param, default) in enumerate(zip(positional, defaults, strict=True)):
        parts.append(param.arg + (f"={ast.unparse(default)}" if default is not None else ""))
        if args.posonlyargs and n == len(args.posonlyargs) - 1:
            parts.append("/")
    if args.vararg is not None:
        parts.append(f"*{args.vararg.arg}")
    elif args.kwonlyargs:
        parts.append("*")
    for param, default in zip(args.kwonlyargs, args.kw_defaults, strict=True):
        parts.append(param.arg + (f"={ast.unparse(default)}" if default is not None else ""))
    if args.kwarg is not None:
        parts.append(f"**{args.kwarg.arg}")
    return ", ".join(parts)


def state_reads_attributes(func: ast.AST, param: str) -> bool:
    return any(
        isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == param
        for n in ast.walk(func)
    )


def _attribute_reads(source: str, param: str) -> str:
    """``state.x`` -> ``state["x"]`` for a Pydantic or dataclass state, by position."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    lines = source.split("\n")
    in_fstring = {
        id(sub)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for sub in ast.walk(node)
    }
    edits = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == param
            and node.lineno == node.end_lineno
        ):
            quote = "'" if id(node) in in_fstring else '"'
            edits.append(
                (
                    node.lineno,
                    node.col_offset,
                    node.end_col_offset,
                    f"{param}[{quote}{node.attr}{quote}]",
                )
            )
    for lineno, start, end, new in sorted(edits, reverse=True):
        line = lines[lineno - 1].encode("utf-8")
        lines[lineno - 1] = (line[:start] + new.encode("utf-8") + line[end:]).decode("utf-8")
    return "\n".join(lines)


def _arg_docs(doc: str) -> dict[str, str]:
    """Argument descriptions from a Google-style "Args:" section."""
    out: dict[str, str] = {}
    in_args = False
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped.lower() in ("args:", "arguments:", "parameters:"):
            in_args = True
            continue
        if in_args:
            match = re.match(r"(\w+)\s*(?:\([^)]*\))?\s*:\s*(.+)", stripped)
            if match:
                out[match.group(1)] = match.group(2).strip()
            elif not stripped or stripped.endswith(":"):
                in_args = False
    return out


def _summary(doc: str) -> str:
    """A docstring's first paragraph, on one line."""
    first = doc.strip().split("\n\n")[0]
    return " ".join(first.split())


def import_python(text: str, name: str | None = None) -> ImportResult:
    """Import LangGraph Python: Easy Chain's own exports exactly, other code by shape.
    ``name`` names the flow when the code doesn't (a file's name)."""
    mod = PyModule(text)
    from .easychain_code import is_easychain_export, read_easychain

    if is_easychain_export(mod):
        return read_easychain(mod)
    return LangGraphReader(mod, name).read()
