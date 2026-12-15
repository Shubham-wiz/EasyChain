"""Reading Python source without running it: the syntax tree, comments, module-level names,
and the literal values that can be worked out safely.

Imported code is never executed or imported. Everything here works on ``ast`` and
``tokenize`` output only.
"""

from __future__ import annotations

import ast
import io
import sys
import tokenize
from typing import Any

from .base import ImportProblem

FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef

# Chat model classes and the Easy Chain provider each belongs to.
CHAT_CLASSES: dict[str, str] = {
    "ChatOpenAI": "openai",
    "AzureChatOpenAI": "azure_openai",
    "ChatAnthropic": "anthropic",
    "ChatOllama": "ollama",
    "ChatGoogleGenerativeAI": "google_genai",
    "ChatVertexAI": "google_vertexai",
    "ChatBedrockConverse": "bedrock_converse",
    "ChatBedrock": "bedrock_converse",
    "ChatMistralAI": "mistralai",
    "ChatGroq": "groq",
    "ChatTogether": "together",
    "ChatFireworks": "fireworks",
    "ChatOpenRouter": "openrouter",
    "ChatDeepSeek": "deepseek",
    "ChatXAI": "xai",
}

# Packages whose import name differs from what pip installs.
PIP_NAMES = {
    "yaml": "pyyaml",
    "bs4": "beautifulsoup4",
    "sklearn": "scikit-learn",
    "PIL": "pillow",
    "dotenv": "python-dotenv",
    "dateutil": "python-dateutil",
}


class PyModule:
    """A parsed module: its tree, comments and the names it defines at the top level."""

    def __init__(self, text: str):
        self.text = text
        try:
            self.tree = ast.parse(text)
        except SyntaxError as exc:
            raise ImportProblem(
                f"This isn't Python that can be read: {exc.msg} on line {exc.lineno}. "
                "Check the file is the whole .py file, saved as text."
            ) from None
        except (RecursionError, MemoryError, ValueError):
            raise ImportProblem(
                "This Python file is too deeply nested to read. Simplify it, or import a "
                "smaller part."
            ) from None
        self.lines = text.splitlines()
        self.comments: dict[int, str] = {}
        try:
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type == tokenize.COMMENT:
                    self.comments[tok.start[0]] = tok.string[1:].strip()
        except (tokenize.TokenError, IndentationError, SyntaxError):
            pass
        self.functions: dict[str, FunctionNode] = {}
        self.classes: dict[str, ast.ClassDef] = {}
        self.assigns: dict[str, ast.expr] = {}
        self.assign_nodes: dict[str, ast.stmt] = {}
        self.imports: dict[str, str] = {}
        self.import_nodes: dict[str, ast.stmt] = {}
        self.order: dict[str, int] = {}
        for n, node in enumerate(self.tree.body):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                self.functions[node.name] = node
                self.order[node.name] = n
            elif isinstance(node, ast.ClassDef):
                self.classes[node.name] = node
                self.order[node.name] = n
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.assigns[target.id] = node.value
                        self.assign_nodes[target.id] = node
                        self.order.setdefault(target.id, n)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.value is not None:
                    self.assigns[node.target.id] = node.value
                    self.assign_nodes[node.target.id] = node
                    self.order.setdefault(node.target.id, n)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".")[0]
                    self.imports[bound] = alias.name if alias.asname else bound
                    self.import_nodes[bound] = node
            elif isinstance(node, ast.ImportFrom) and node.module:
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    bound = alias.asname or alias.name
                    self.imports[bound] = f"{node.module}.{alias.name}"
                    self.import_nodes[bound] = node

    # ── text ─────────────────────────────────────────────────────────────────

    @property
    def docstring(self) -> str:
        return ast.get_docstring(self.tree) or ""

    def segment(self, node: ast.AST) -> str:
        return ast.get_source_segment(self.text, node, padded=True) or ast.unparse(node)

    def block(self, node: ast.stmt) -> str:
        """The lines of a top-level statement, with its decorators and the comments right
        above it."""
        start = node.lineno
        decorators = getattr(node, "decorator_list", None) or []
        if decorators:
            start = min(start, *(d.lineno for d in decorators))
        while start - 1 in self.comments and self.lines[start - 2].lstrip().startswith("#"):
            start -= 1
        end = node.end_lineno or node.lineno
        return "\n".join(self.lines[start - 1 : end])

    def comment_above(self, node: ast.stmt) -> str | None:
        """The comment on the line just above a statement (or its decorators)."""
        decorators = getattr(node, "decorator_list", None) or []
        line = min([node.lineno, *(d.lineno for d in decorators)]) - 1
        if line in self.comments and self.lines[line - 1].lstrip().startswith("#"):
            return self.comments[line]
        return None

    def line_comment(self, node: ast.AST) -> str | None:
        """The comment at the end of the line a node is on."""
        line = getattr(node, "end_lineno", None) or getattr(node, "lineno", None)
        if line in self.comments and not self.lines[line - 1].lstrip().startswith("#"):
            return self.comments[line]
        return None

    # ── names and values ─────────────────────────────────────────────────────

    def origin(self, name: str) -> str:
        """Where a name comes from: ``langgraph.graph.StateGraph`` for an imported name,
        the name itself otherwise."""
        return self.imports.get(name, name)

    def string(self, node: ast.AST | None, depth: int = 0) -> str | None:
        """The text of a string literal, a module-level string constant, or ``+`` of them."""
        if node is None or depth > 10:
            return None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name) and node.id in self.assigns:
            return self.string(self.assigns[node.id], depth + 1)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self.string(node.left, depth + 1), self.string(node.right, depth + 1)
            if left is not None and right is not None:
                return left + right
        if isinstance(node, ast.Call) and not node.args and not node.keywords:
            # "...".strip() and friends
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in ("strip", "rstrip", "lstrip"):
                base = self.string(func.value, depth + 1)
                if base is not None:
                    return getattr(base, func.attr)()
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "dedent"
            and len(node.args) == 1
        ):
            import textwrap

            base = self.string(node.args[0], depth + 1)
            return textwrap.dedent(base) if base is not None else None
        return None

    def literal(self, node: ast.AST | None, depth: int = 0) -> Any:
        """A literal value (numbers, text, lists, dicts…), following module-level constants.
        Raises ValueError for anything that would need running code."""
        if node is None:
            raise ValueError("nothing")
        if depth > 20:
            raise ValueError("too deep")
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in self.assigns:
                return self.literal(self.assigns[node.id], depth + 1)
            raise ValueError(node.id)
        if isinstance(node, ast.List | ast.Tuple | ast.Set):
            values = [self.literal(item, depth + 1) for item in node.elts]
            return tuple(values) if isinstance(node, ast.Tuple) else values
        if isinstance(node, ast.Dict):
            out: dict[Any, Any] = {}
            for key, value in zip(node.keys, node.values, strict=True):
                if key is None:
                    spread = self.literal(value, depth + 1)
                    if not isinstance(spread, dict):
                        raise ValueError("spread")
                    out.update(spread)
                else:
                    out[self.literal(key, depth + 1)] = self.literal(value, depth + 1)
            return out
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
            value = self.literal(node.operand, depth + 1)
            if isinstance(value, int | float) and not isinstance(value, bool):
                return -value if isinstance(node.op, ast.USub) else value
        text = self.string(node, depth + 1)
        if text is not None:
            return text
        raise ValueError(type(node).__name__)

    def maybe_literal(self, node: ast.AST | None, default: Any = None) -> Any:
        try:
            return self.literal(node)
        except (ValueError, TypeError, RecursionError):
            return default


# ── calls ────────────────────────────────────────────────────────────────────


def dotted(node: ast.AST) -> str:
    """``a.b.c`` for a Name/Attribute chain, "" for anything else."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


def call_name(node: ast.AST) -> str:
    """The last part of the called name: ``ChatOpenAI`` for ``langchain_openai.ChatOpenAI(...)``."""
    if not isinstance(node, ast.Call):
        return ""
    name = dotted(node.func)
    return name.rsplit(".", 1)[-1] if name else ""


def kwarg(call: ast.Call, *names: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg in names:
            return kw.value
    return None


def arg(call: ast.Call, index: int, *names: str) -> ast.expr | None:
    """A call's argument by position, or by keyword."""
    if len(call.args) > index and not isinstance(call.args[index], ast.Starred):
        return call.args[index]
    return kwarg(call, *names) if names else None


def own_nodes(func: ast.AST) -> list[ast.AST]:
    """Nodes inside a function, not counting nested functions, classes and lambdas."""
    out: list[ast.AST] = []
    stack: list[ast.AST] = list(getattr(func, "body", []))
    while stack:
        node = stack.pop()
        out.append(node)
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                stack.append(child)
    return out


def function_docstring(func: FunctionNode) -> str:
    return ast.get_docstring(func) or ""


def returns(func: ast.AST) -> list[ast.Return]:
    return [n for n in own_nodes(func) if isinstance(n, ast.Return)]


def returned_keys(func: ast.AST) -> list[str] | None:
    """The keys of the dicts a function returns, when every return is a dict literal with
    text keys (None when that can't be told)."""
    keys: dict[str, None] = {}
    found = returns(func)
    for ret in found:
        if ret.value is None or (isinstance(ret.value, ast.Constant) and ret.value.value is None):
            continue
        if not isinstance(ret.value, ast.Dict):
            return None
        for key in ret.value.keys:
            if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
                return None
            keys.setdefault(key.value, None)
    return list(keys)


def state_reads(func: ast.AST, param: str) -> list[str]:
    """Fields read as ``param["x"]``, ``param.get("x")`` or ``param.x``."""
    names: dict[str, None] = {}
    for node in own_nodes(func):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == param
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            names.setdefault(node.slice.value, None)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == param
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            names.setdefault(node.args[0].value, None)
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == param
            and node.attr != "get"
        ):
            names.setdefault(node.attr, None)
    return list(names)


def first_param(func: ast.AST) -> str | None:
    args = getattr(func, "args", None)
    if args is None:
        return None
    params = [*args.posonlyargs, *args.args]
    return params[0].arg if params else None


def used_names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def pip_requirement(module: str) -> str | None:
    """What to pip install for an import, or None for the standard library."""
    top = module.split(".")[0]
    if not top or top in sys.stdlib_module_names or top == "__future__":
        return None
    return PIP_NAMES.get(top, top.replace("_", "-"))
