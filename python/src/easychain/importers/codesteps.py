"""Turning a piece of imported Python into a Code step's code.

A node function becomes ``run(data)``; the module-level things it uses (imports, constants,
helper functions, classes) are copied in front of it, so the step's code stands on its own.
Names that would clash with the generated flow (its step functions and its own helpers)
are renamed, by position in the syntax tree, so comments and layout are kept.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

from .pysource import FunctionNode, PyModule, pip_requirement, used_names

# Imports a Code step may repeat (they bind the same object the generated code does).
_SAFE = {
    "json": ("json", None),
    "sys": ("sys", None),
    "os": ("os", None),
    "re": ("re", None),
    "operator": ("operator", None),
    "httpx": ("httpx", None),
    "Any": ("typing", "Any"),
    "Annotated": ("typing", "Annotated"),
    "AnyMessage": ("langchain_core.messages", "AnyMessage"),
    "AIMessage": ("langchain_core.messages", "AIMessage"),
    "HumanMessage": ("langchain_core.messages", "HumanMessage"),
    "BaseModel": ("pydantic", "BaseModel"),
    "Field": ("pydantic", "Field"),
    "ValidationError": ("pydantic", "ValidationError"),
    "Literal": ("typing", "Literal"),
    "tool": ("langchain_core.tools", "tool"),
    "BaseTool": ("langchain_core.tools", "BaseTool"),
    "create_agent": ("langchain.agents", "create_agent"),
    "init_embeddings": ("langchain.embeddings", "init_embeddings"),
}

# Imports that reach the network (a Code step needs "Let it use the internet" for them).
_NETWORK = (
    "httpx",
    "requests",
    "urllib",
    "aiohttp",
    "langchain_openai",
    "langchain_anthropic",
    "langchain_ollama",
    "langchain_google",
    "langchain_mistralai",
    "langchain_groq",
    "langchain_community",
    "langchain.chat_models",
    "openai",
    "anthropic",
    "tavily",
)
# What the sandbox needs installed for imports from these packages.
_PROVIDED = ("langchain", "langchain_core", "langgraph", "pydantic", "typing_extensions")


def reserved_names() -> frozenset[str]:
    from ..compiler.pycode import Names

    return Names.reserved()


@dataclass
class CodePiece:
    """A Code step's code before the final renaming (done once every step id is known)."""

    step_id: str
    parts: list[str]
    run: str
    defined: set[str] = field(default_factory=set)
    imports: dict[str, tuple[str, str | None]] = field(default_factory=dict)

    def text(self, taken: set[str]) -> str:
        """The code, with top-level names that clash with ``taken`` (step ids) or with the
        generated module's own names renamed."""
        reserved = reserved_names()
        mapping: dict[str, str] = {}
        for name in sorted(self.defined | set(self.imports)):
            if name in ("run", "data"):
                continue
            origin = self.imports.get(name)
            if origin is not None and _SAFE.get(name) == origin:
                continue
            if name in reserved or name in taken:
                new, n = f"{name}_", 2
                while new in reserved or new in taken or new in self.defined:
                    new = f"{name}_{n}"
                    n += 1
                mapping[name] = new
        source = "\n\n\n".join(p.strip("\n") for p in self.parts if p.strip()) + "\n"
        return rename(source, mapping) if mapping else source


def _byte_col(line: str, col: int) -> int:
    """ast gives columns in UTF-8 bytes; this turns one into a character index."""
    return len(line.encode("utf-8")[:col].decode("utf-8", errors="ignore"))


def rename(source: str, mapping: dict[str, str]) -> str:
    """Rename names (and the functions, classes and imports that define them) by position."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    lines = source.split("\n")
    edits: list[tuple[int, int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in mapping:
            line = lines[node.lineno - 1]
            start = _byte_col(line, node.col_offset)
            edits.append((node.lineno, start, start + len(node.id), mapping[node.id]))
        elif (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
            and node.name in mapping
        ):
            line = lines[node.lineno - 1]
            found = re.search(rf"\b(?:def|class)\s+({re.escape(node.name)})\b", line)
            if found:
                edits.append((node.lineno, found.start(1), found.end(1), mapping[node.name]))
        elif isinstance(node, ast.alias) and getattr(node, "lineno", None):
            bound = node.asname or node.name.split(".")[0]
            if bound not in mapping:
                continue
            line = lines[node.lineno - 1]
            start = _byte_col(line, node.col_offset)
            end = _byte_col(line, node.end_col_offset or node.col_offset)
            module_part = node.name
            edits.append((node.lineno, start, end, f"{module_part} as {mapping[bound]}"))
    for lineno, start, end, new in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        line = lines[lineno - 1]
        lines[lineno - 1] = line[:start] + new + line[end:]
    return "\n".join(lines)


def _import_line(bound: str, origin: str, node: ast.stmt) -> tuple[str, tuple[str, str | None]]:
    if isinstance(node, ast.ImportFrom):
        module, _, name = origin.rpartition(".")
        text = f"from {module} import {name}" + (f" as {bound}" if bound != name else "")
        return text, (module, name)
    if bound == origin:
        return f"import {origin}", (origin, None)
    return f"import {origin} as {bound}", (origin, None)


class CodeMaker:
    """Makes Code step code from module-level functions and the things they use."""

    def __init__(self, mod: PyModule, skip: set[str]):
        self.mod = mod
        # Names never copied in (the state classes: Code steps get Flow Data as a dict).
        self.skip = skip

    def dependencies(self, roots: list[ast.AST]) -> tuple[list[str], dict[str, str]]:
        """Module-level definitions (in file order) and imports the roots use, and what
        they use in turn."""
        mod = self.mod
        defs: set[str] = set()
        imports: dict[str, str] = {}
        stack = [n for root in roots for n in used_names(root)]
        seen: set[str] = set()
        while stack:
            name = stack.pop()
            if name in seen or name in self.skip:
                continue
            seen.add(name)
            if name in mod.imports:
                imports[name] = mod.imports[name]
                continue
            node: ast.AST | None = mod.functions.get(name) or mod.classes.get(name)
            if node is None and name in mod.assign_nodes:
                node = mod.assign_nodes[name]
            if node is None:
                continue
            defs.add(name)
            stack.extend(used_names(node))
            for deco in getattr(node, "decorator_list", []) or []:
                stack.extend(used_names(deco))
        ordered = sorted(defs, key=lambda n: mod.order.get(n, 0))
        return ordered, imports

    def piece(
        self,
        step_id: str,
        body: str,
        roots: list[ast.AST],
        exclude: set[str] | None = None,
    ) -> tuple[CodePiece, list[str], bool]:
        """A Code step's code: imports, the definitions it needs, then ``body`` (which
        defines ``run``). Returns it with the packages to install and whether it reaches
        the network."""
        mod = self.mod
        names, imports = self.dependencies(roots)
        names = [n for n in names if n not in (exclude or set())]
        import_lines: list[str] = []
        import_origins: dict[str, tuple[str, str | None]] = {}
        requirements: list[str] = []
        network = False
        for bound in sorted(imports, key=lambda b: mod.import_nodes[b].lineno):
            text, origin = _import_line(bound, imports[bound], mod.import_nodes[bound])
            import_lines.append(text)
            import_origins[bound] = origin
            module = origin[0]
            if module.startswith(_NETWORK):
                network = True
            req = pip_requirement(module)
            if req and not module.startswith(_PROVIDED) and req not in requirements:
                requirements.append(req)
            elif module.startswith(("langchain_", "langchain.")) and req:
                pkg = module.split(".")[0].replace("_", "-")
                if pkg not in ("langchain-core",) and pkg not in requirements:
                    requirements.append(pkg)
        blocks: list[str] = []
        seen_nodes: set[int] = set()
        for name in names:
            node = mod.functions.get(name) or mod.classes.get(name) or mod.assign_nodes.get(name)
            if node is None or id(node) in seen_nodes:
                continue
            seen_nodes.add(id(node))
            blocks.append(mod.block(node))
        parts = ["\n".join(import_lines)] if import_lines else []
        parts += blocks
        parts.append(body)
        defined = set(names) | {"run"}
        return CodePiece(step_id, parts, "run", defined, import_origins), requirements, network


def signature_end(mod: PyModule, func: FunctionNode) -> int:
    """The last line of a function's ``def`` line(s): the one ending with its colon."""
    ends = [func.lineno]
    every = [*func.args.posonlyargs, *func.args.args, *func.args.kwonlyargs]
    every += [a for a in (func.args.vararg, func.args.kwarg) if a is not None]
    ends += [a.end_lineno or a.lineno for a in every]
    ends += [d.end_lineno or d.lineno for d in [*func.args.defaults, *func.args.kw_defaults] if d]
    if func.returns is not None:
        ends.append(func.returns.end_lineno or func.returns.lineno)
    line = max(ends)
    first_body = func.body[0]
    first_line = min(
        [first_body.lineno, *(d.lineno for d in getattr(first_body, "decorator_list", []) or [])]
    )
    while line < first_line - 1:
        code = mod.lines[line - 1].split("#", 1)[0].rstrip()
        if code.endswith(":"):
            break
        line += 1
    return line


def function_as(mod: PyModule, func: FunctionNode, name: str, params: str | None = None) -> str:
    """A function's source with a new name (and, given ``params``, a new parameter list
    without annotations), keeping its body, comments and docstring."""
    head_last = signature_end(mod, func)
    if func.body[0].lineno <= head_last:  # a one-line function: def f(x): return x
        clone = ast.parse(ast.unparse(func)).body[0]
        assert isinstance(clone, ast.FunctionDef | ast.AsyncFunctionDef)
        clone.name = name
        if params is not None:
            clone.args = ast.parse(f"def _({params}): pass").body[0].args  # type: ignore[attr-defined]
            clone.returns = None
        return ast.unparse(clone)
    body = mod.lines[head_last : func.end_lineno]
    head = "\n".join(mod.lines[func.lineno - 1 : head_last])
    indent = re.match(r"\s*", mod.lines[func.lineno - 1]).group(0)  # type: ignore[union-attr]
    if params is not None:
        prefix = "async def" if isinstance(func, ast.AsyncFunctionDef) else "def"
        new_head = f"{indent}{prefix} {name}({params}):"
    else:
        new_head = re.sub(rf"\bdef\s+{re.escape(func.name)}\s*\(", f"def {name}(", head, count=1)
    text = "\n".join([new_head, *body])
    # Dedent a function that was nested in a class or another function.
    if indent:
        text = "\n".join(
            line[len(indent) :] if line.startswith(indent) else line for line in text.split("\n")
        )
    return text
