"""Small helpers for writing readable TypeScript source (the LangGraph.js export).

The style follows Prettier's defaults: two-space indents, double quotes, semicolons and
trailing commas in multi-line lists.
"""

from __future__ import annotations

import json
import re
import textwrap
from typing import Any

# Words TypeScript keeps for itself, and names every generated module may use.
TS_RESERVED = {
    # JavaScript and TypeScript keywords
    "break",
    "case",
    "catch",
    "class",
    "const",
    "continue",
    "debugger",
    "default",
    "delete",
    "do",
    "else",
    "enum",
    "export",
    "extends",
    "false",
    "finally",
    "for",
    "function",
    "if",
    "import",
    "in",
    "instanceof",
    "new",
    "null",
    "return",
    "super",
    "switch",
    "this",
    "throw",
    "true",
    "try",
    "typeof",
    "var",
    "void",
    "while",
    "with",
    "as",
    "implements",
    "interface",
    "let",
    "package",
    "private",
    "protected",
    "public",
    "static",
    "yield",
    "await",
    "async",
    "of",
    "type",
    "any",
    "boolean",
    "number",
    "string",
    "symbol",
    "unknown",
    "never",
    "object",
    "undefined",
    "arguments",
    "eval",
    "NaN",
    "Infinity",
    # Globals the code reads
    "process",
    "console",
    "JSON",
    "Math",
    "Number",
    "String",
    "Boolean",
    "Object",
    "Array",
    "Date",
    "Error",
    "Promise",
    "RegExp",
    "Map",
    "Set",
    "Buffer",
    "fetch",
    "URL",
    "require",
    "module",
    "globalThis",
}


def camel(name: str) -> str:
    """``write_prompt`` → ``writePrompt`` (a step id as a function name)."""
    parts = [p for p in name.split("_") if p]
    if not parts:
        return name
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def pascal(name: str) -> str:
    """``write_prompt`` → ``WritePrompt`` (a class or type name)."""
    return "".join(p[:1].upper() + p[1:] for p in name.split("_") if p)


def ts_str(value: str, multiline: bool = False) -> str:
    """A string literal: double-quoted (single-quoted when that needs fewer escapes), with
    line breaks as ``\\n``. ``multiline``: a template literal that keeps the lines as they are,
    for a module-level constant (anywhere else, indenting the code would change the text)."""
    if "\n" not in value or not multiline:
        quoted = json.dumps(value, ensure_ascii=False)
        if value.count('"') > value.count("'"):
            # Like Prettier: single quotes when that needs fewer escapes.
            return "'" + quoted[1:-1].replace('\\"', '"').replace("'", "\\'") + "'"
        return quoted
    body = (
        value.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${").replace("\r", "\\r")
    )
    return "`" + body + "`"


def ts_regex(pattern: str, flags: str = "") -> str:
    """A regular expression literal (``/…/i``); ``new RegExp(…)`` when it can't be one."""
    if pattern and "\n" not in pattern and not pattern.startswith("*"):
        body = re.sub(r"(?<!\\)/", r"\\/", pattern)
        # A literal can't end in a lone backslash or hold an unescaped slash.
        if not body.endswith("\\") or body.endswith("\\\\"):
            return f"/{body}/{flags}"
    return f"new RegExp({ts_str(pattern)}{', ' + ts_str(flags) if flags else ''})"


_IDENT = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")


def ts_key(key: str) -> str:
    """An object key: bare when it can be, quoted otherwise."""
    return key if _IDENT.match(key) else json.dumps(key, ensure_ascii=False)


class RawTs(str):
    """Source code to place as it is, where ts_literal would otherwise quote a string."""


def ts_literal(value: Any, indent: int = 0, width: int = 100) -> str:
    """JSON-like data as a TypeScript literal (Prettier style)."""
    if isinstance(value, RawTs):
        return str(value)
    pad = " " * indent
    inner = " " * (indent + 2)
    if isinstance(value, str):
        return ts_str(value)
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
            return str(int(value))
        return repr(value)
    if isinstance(value, dict):
        if not value:
            return "{}"
        items = [f"{ts_key(str(k))}: {ts_literal(v, indent + 2, width)}" for k, v in value.items()]
        flat = "{ " + ", ".join(items) + " }"
        if len(flat) + indent <= width - 20 and "\n" not in flat:
            return flat
        return "{\n" + "".join(f"{inner}{item},\n" for item in items) + pad + "}"
    if isinstance(value, list | tuple):
        if not value:
            return "[]"
        items = [ts_literal(v, indent + 2, width) for v in value]
        flat = "[" + ", ".join(items) + "]"
        if len(flat) + indent <= width - 20 and "\n" not in flat:
            return flat
        return "[\n" + "".join(f"{inner}{item},\n" for item in items) + pad + "]"
    raise TypeError(f"Can't render {type(value).__name__} as a TypeScript literal")


def doc_comment(text: str, indent: int = 0, width: int = 100) -> str:
    """A ``/** … */`` comment block at the given indentation."""
    text = text.strip().replace("*/", "*\\/")
    pad = " " * indent
    room = width - indent - 3
    lines: list[str] = []
    for line in text.split("\n"):
        if len(line) > room:
            lines += textwrap.wrap(line, room, break_long_words=False, break_on_hyphens=False)
        else:
            lines.append(line)
    if len(lines) == 1 and len(lines[0]) + indent + 7 <= width:
        return f"{pad}/** {lines[0]} */"
    body = "".join(f"{pad} *{' ' + line if line else ''}\n" for line in lines)
    return f"{pad}/**\n{body}{pad} */"


def line_comment(text: str, indent: int = 0) -> str:
    """A ``//`` comment on one line (names and labels in it can't start a line of code)."""
    return " " * indent + "// " + " ".join(text.split())


def indent(text: str, by: int) -> str:
    """Indent every line but the first by ``by`` spaces (an expression placed deeper)."""
    lines = text.split("\n")
    return "\n".join([lines[0], *((" " * by + line) if line else "" for line in lines[1:])])


def call(
    fn: str, args: list[str], indent_by: int = 0, width: int = 100, start: int | None = None
) -> str:
    """``fn(a, b)`` on one line, or one argument per line when it gets long. The text is laid
    out from column 0 (whatever holds it indents it); ``start``, or else ``indent_by``, is the
    column it begins at, to tell whether it fits on the line."""
    flat = f"{fn}({', '.join(args)})"
    if len(flat) + (indent_by if start is None else start) < width and "\n" not in flat:
        return flat
    body = "".join(f"  {indent(a, 2)},\n" for a in args)
    return f"{fn}(\n{body})"


def obj(items: list[str], indent_by: int = 0, width: int = 100, start: int | None = None) -> str:
    """``{ a: 1, b }`` on one line, or one entry per line when it gets long (laid out like
    ``call``)."""
    if not items:
        return "{}"
    flat = "{ " + ", ".join(items) + " }"
    if len(flat) + (indent_by if start is None else start) < width and "\n" not in flat:
        return flat
    body = "".join(f"  {indent(i, 2)},\n" for i in items)
    return "{\n" + body + "}"


def array(items: list[str], indent_by: int = 0, width: int = 100, start: int | None = None) -> str:
    """``[a, b]`` on one line, or one item per line when it gets long (laid out like ``call``)."""
    if not items:
        return "[]"
    flat = "[" + ", ".join(items) + "]"
    if len(flat) + (indent_by if start is None else start) < width and "\n" not in flat:
        return flat
    body = "".join(f"  {indent(i, 2)},\n" for i in items)
    return "[\n" + body + "]"


class TsImports:
    """Collects imports and renders them grouped: node: built-ins, packages, then local files."""

    def __init__(self) -> None:
        self._names: dict[str, set[str]] = {}
        self._types: dict[str, set[str]] = {}

    def add(self, module: str, *names: str) -> None:
        self._names.setdefault(module, set()).update(names)

    def add_type(self, module: str, *names: str) -> None:
        self._types.setdefault(module, set()).update(names)

    def modules(self) -> set[str]:
        return set(self._names) | set(self._types)

    def render(self) -> str:
        groups: dict[int, list[str]] = {0: [], 1: [], 2: []}
        for module in sorted(self.modules()):
            names = sorted(self._names.get(module, set()), key=lambda n: n.lower())
            types = sorted(self._types.get(module, set()) - set(names), key=lambda n: n.lower())
            items = names + [f"type {t}" for t in types]
            if not names and types:
                items = types
                head = "import type"
            else:
                head = "import"
            line = f'{head} {{ {", ".join(items)} }} from "{module}";'
            if len(line) > 100:
                line = f"{head} {{\n" + "".join(f"  {n},\n" for n in items) + f'}} from "{module}";'
            group = 0 if module.startswith("node:") else 2 if module.startswith(".") else 1
            groups[group].append(line)
        return "\n".join(line for lines in groups.values() for line in lines)


class TsNames:
    """Hands out unique module-level names."""

    def __init__(self, reserved: set[str] | frozenset[str] = frozenset()) -> None:
        self._used: set[str] = set(TS_RESERVED) | set(reserved)

    def claim(self, base: str) -> str:
        candidate, n = base, 2
        while candidate in self._used:
            candidate = f"{base}{n}"
            n += 1
        self._used.add(candidate)
        return candidate

    def reserve(self, name: str) -> None:
        self._used.add(name)

    def used(self, name: str) -> bool:
        return name in self._used


def section(title: str) -> str:
    line = f"// ── {' '.join(title.split())} "  # one line: it is a comment
    return line + "─" * max(4, 99 - len(line))
