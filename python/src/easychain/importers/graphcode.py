"""Finding the graph in LangGraph code: the ``StateGraph(...)`` builder and its nodes, edges
and conditional edges, read from the syntax tree."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

from .pysource import PyModule, arg, call_name, dotted, kwarg, own_nodes

START = "__start__"
END = "__end__"


@dataclass
class NodeDef:
    name: str
    action: ast.expr | None
    kwargs: dict[str, ast.expr]
    line: int


@dataclass
class CondEdge:
    source: str
    path: ast.expr | None
    path_map: ast.expr | None
    line: int


@dataclass
class GraphCode:
    builder: str
    call: ast.Call
    scope: ast.AST
    nodes: list[NodeDef] = field(default_factory=list)
    edges: list[tuple[str, str]] = field(default_factory=list)
    joins: list[tuple[list[str], str]] = field(default_factory=list)
    conditional: list[CondEdge] = field(default_factory=list)
    compile_kwargs: dict[str, ast.expr] = field(default_factory=dict)
    other: list[str] = field(default_factory=list)
    compiled_names: set[str] = field(default_factory=set)

    @property
    def state(self) -> ast.expr | None:
        return arg(self.call, 0, "state_schema")

    @property
    def input_schema(self) -> ast.expr | None:
        return kwarg(self.call, "input_schema", "input")

    @property
    def output_schema(self) -> ast.expr | None:
        return kwarg(self.call, "output_schema", "output")

    def node(self, name: str) -> NodeDef | None:
        return next((n for n in self.nodes if n.name == name), None)


def endpoint(mod: PyModule, node: ast.AST | None) -> str | None:
    """A node name, START or END, from a string or the START/END constants."""
    if node is None:
        return None
    name = dotted(node)
    if name and name.rsplit(".", 1)[-1] in ("START", "END"):
        origin = mod.origin(name.split(".")[0])
        if name in ("START", "END") or "langgraph" in origin or "." in name:
            return START if name.endswith("START") else END
    text = mod.string(node)
    if text is not None:
        return text
    return None


def _node_name(mod: PyModule, action: ast.expr) -> str | None:
    if isinstance(action, ast.Name):
        return action.id
    if isinstance(action, ast.Attribute):
        return action.attr
    if isinstance(action, ast.Call):
        inner = action.args[0] if action.args else None
        return _node_name(mod, inner) if inner is not None else None
    return None


def read_builder(mod: PyModule, scope: ast.AST, var: str, call: ast.Call) -> GraphCode:
    graph = GraphCode(var, call, scope)
    calls = [
        n
        for n in own_nodes(scope)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == var
    ]
    calls.sort(key=lambda c: (c.lineno, c.col_offset))
    for c in calls:
        method = c.func.attr  # type: ignore[attr-defined]
        if method == "add_node":
            kwargs = {kw.arg: kw.value for kw in c.keywords if kw.arg}
            first = arg(c, 0, "node")
            action = arg(c, 1, "action")
            if action is None and first is not None and mod.string(first) is None:
                action, name = first, _node_name(mod, first)
            else:
                name = mod.string(first) if first is not None else None
                if name is None and action is not None:
                    name = _node_name(mod, action)
            kwargs.pop("node", None)
            kwargs.pop("action", None)
            if name:
                graph.nodes.append(NodeDef(name, action, kwargs, c.lineno))
        elif method == "add_edge":
            start, end = arg(c, 0, "start_key"), arg(c, 1, "end_key")
            target = endpoint(mod, end)
            if isinstance(start, ast.List | ast.Tuple):
                sources = [endpoint(mod, e) for e in start.elts]
                if target and all(sources):
                    graph.joins.append(([s for s in sources if s], target))
                continue
            source = endpoint(mod, start)
            if source and target:
                graph.edges.append((source, target))
        elif method in ("add_conditional_edges", "set_conditional_entry_point"):
            if method == "add_conditional_edges":
                source = endpoint(mod, arg(c, 0, "source"))
                path, path_map = arg(c, 1, "path"), arg(c, 2, "path_map", "then")
            else:
                source, path, path_map = START, arg(c, 0, "path"), arg(c, 1, "path_map")
            if source:
                graph.conditional.append(CondEdge(source, path, path_map, c.lineno))
        elif method == "set_entry_point":
            target = endpoint(mod, arg(c, 0, "key"))
            if target:
                graph.edges.append((START, target))
        elif method == "set_finish_point":
            source = endpoint(mod, arg(c, 0, "key"))
            if source:
                graph.edges.append((source, END))
        elif method == "add_sequence":
            seq = arg(c, 0, "nodes")
            names: list[str] = []
            if isinstance(seq, ast.List | ast.Tuple):
                for item in seq.elts:
                    if isinstance(item, ast.Tuple) and len(item.elts) == 2:
                        name = mod.string(item.elts[0])
                        action = item.elts[1]
                    else:
                        name, action = _node_name(mod, item), item
                    if name:
                        graph.nodes.append(NodeDef(name, action, {}, c.lineno))
                        names.append(name)
            graph.edges += list(zip(names, names[1:], strict=False))
        elif method == "compile":
            graph.compile_kwargs = {kw.arg: kw.value for kw in c.keywords if kw.arg}
        else:
            graph.other.append(method)
    # Names the compiled graph is known by: `graph = builder.compile()`, or the function that
    # returns it (called elsewhere as `graph = build_graph()`).
    for n in own_nodes(scope):
        value = None
        if isinstance(n, ast.Assign | ast.Return):
            value = n.value
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "compile"
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id == var
        ):
            if isinstance(n, ast.Assign):
                graph.compiled_names |= {t.id for t in n.targets if isinstance(t, ast.Name)}
            elif isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
                graph.compiled_names.add(scope.name)
    return graph


def find_graphs(mod: PyModule) -> list[GraphCode]:
    scopes: list[ast.AST] = [mod.tree]
    scopes += [
        n for n in ast.walk(mod.tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    graphs: list[GraphCode] = []
    for scope in scopes:
        for n in own_nodes(scope):
            if (
                isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
                and isinstance(n.value, ast.Call)
                and call_name(n.value) == "StateGraph"
            ):
                graphs.append(read_builder(mod, scope, n.targets[0].id, n.value))
    graphs.sort(key=lambda g: g.call.lineno)
    return graphs


def main_graph(mod: PyModule, graphs: list[GraphCode]) -> tuple[GraphCode, list[GraphCode]]:
    """The graph that isn't used as a node of another one (the last such in the file), and
    the others (subgraphs)."""
    used: set[int] = set()
    for g in graphs:
        for other in graphs:
            if other is g:
                continue
            for node in other.nodes:
                action = node.action
                if isinstance(action, ast.Call) and not action.args:
                    action = action.func
                if isinstance(action, ast.Name) and action.id in g.compiled_names:
                    used.add(id(g))
    top = [g for g in graphs if id(g) not in used] or graphs
    main = top[-1]
    return main, [g for g in graphs if g is not main]
