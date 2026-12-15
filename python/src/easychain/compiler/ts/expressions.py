"""Decision and Jump expressions in TypeScript.

Pro expressions are written in a small, safe subset of Python (``compiler/expressions.py``
checks them). For the LangGraph.js export they are translated so they mean the same thing:
``len(page) > 5000 and "error" not in page`` becomes
``size(data.page) > 5000 && !has(data.page, "error")``. Where Python and JavaScript differ
(an empty list is "no" in Python, ``in`` works on text and lists, ``"ab" * 2`` repeats), a
small helper keeps Python's meaning.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable

from ..expressions import parse_expression

_CONSTANTS = {"True": "true", "False": "false", "None": "null"}
_COMPARE = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}
_BINARY = {ast.Add: "+", ast.Sub: "-", ast.Div: "/", ast.Mod: "%"}


class _Ts:
    """TypeScript source for one expression; ``boolean`` when it always gives true or false."""

    def __init__(self, source: str, boolean: bool = False, atom: bool = False, kind: str = ""):
        self.source = source
        self.boolean = boolean
        # Needs no brackets around it inside a bigger expression.
        self.atom = atom
        # "compare", "and" or "or": joined with && and || without brackets where that reads
        # the same.
        self.kind = kind


class _Translator:
    def __init__(self, helper: Callable[[str], str]):
        self.helper = helper

    def wrap(self, part: _Ts) -> str:
        return part.source if part.atom else f"({part.source})"

    def condition(self, part: _Ts) -> str:
        """The part as true or false, the way Python reads it in an ``if``."""
        if part.boolean:
            return part.source
        return f"{self.helper('truthy')}({part.source})"

    def visit(self, node: ast.AST) -> _Ts:
        method = getattr(self, f"visit_{type(node).__name__}", None)
        if method is None:  # parse_expression already refused anything else
            raise ValueError(f"Can't translate {type(node).__name__} to TypeScript.")
        return method(node)

    def visit_Expression(self, node: ast.Expression) -> _Ts:
        return self.visit(node.body)

    def visit_Constant(self, node: ast.Constant) -> _Ts:
        value = node.value
        if value is None:
            return _Ts("null", atom=True)
        if isinstance(value, bool):
            return _Ts("true" if value else "false", boolean=True, atom=True)
        if isinstance(value, str):
            return _Ts(json.dumps(value, ensure_ascii=False), atom=True)
        return _Ts(repr(value), atom=not repr(value).startswith("-"))

    def visit_Name(self, node: ast.Name) -> _Ts:
        if node.id in _CONSTANTS:
            return _Ts(_CONSTANTS[node.id], boolean=node.id != "None", atom=True)
        return _Ts(f"data.{node.id}", atom=True)

    def visit_List(self, node: ast.List | ast.Tuple) -> _Ts:
        return _Ts("[" + ", ".join(self.visit(e).source for e in node.elts) + "]", atom=True)

    visit_Tuple = visit_List

    def visit_BoolOp(self, node: ast.BoolOp) -> _Ts:
        parts = [self.visit(v) for v in node.values]
        if all(p.boolean for p in parts):
            kind = "and" if isinstance(node.op, ast.And) else "or"
            plain = ("compare", kind)
            joined = (" && " if kind == "and" else " || ").join(
                p.source if p.atom or p.kind in plain else f"({p.source})" for p in parts
            )
            return _Ts(joined, boolean=True, kind=kind)
        # Python gives back one of the values (`name or "friend"`), not true or false.
        result = parts[-1]
        for part in reversed(parts[:-1]):
            test = self.condition(part)
            if isinstance(node.op, ast.And):
                result = _Ts(f"{test} ? {self.wrap(result)} : {self.wrap(part)}")
            else:
                result = _Ts(f"{test} ? {self.wrap(part)} : {self.wrap(result)}")
        return result

    def visit_UnaryOp(self, node: ast.UnaryOp) -> _Ts:
        operand = self.visit(node.operand)
        if isinstance(node.op, ast.Not):
            if operand.boolean:
                return _Ts(f"!{self.wrap(operand)}", boolean=True, atom=True)
            return _Ts(f"!{self.condition(operand)}", boolean=True, atom=True)
        sign = "-" if isinstance(node.op, ast.USub) else "+"
        return _Ts(f"{sign}{self.wrap(operand)}", atom=True)

    def visit_BinOp(self, node: ast.BinOp) -> _Ts:
        left, right = self.visit(node.left), self.visit(node.right)
        if isinstance(node.op, ast.Mult):
            return _Ts(f"{self.helper('multiply')}({left.source}, {right.source})", atom=True)
        if isinstance(node.op, ast.FloorDiv):
            return _Ts(f"Math.floor({left.source} / {self.wrap(right)})", atom=True)
        op = _BINARY.get(type(node.op))
        if op is None:
            raise ValueError("Can't translate this operator to TypeScript.")
        return _Ts(f"{self.wrap(left)} {op} {self.wrap(right)}")

    def visit_Compare(self, node: ast.Compare) -> _Ts:
        parts: list[str] = []
        left_node, left = node.left, self.visit(node.left)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = self.visit(comparator)
            plain = any(
                isinstance(n, ast.Constant) and not isinstance(n.value, type(None))
                for n in (left_node, comparator)
            )
            parts.append(self._compare(op, left, right, plain))
            left_node, left = comparator, right
        if len(parts) == 1:
            atom = parts[0].startswith(("!", self.helper("same"), self.helper("has")))
            return _Ts(parts[0], boolean=True, atom=atom, kind="compare")
        return _Ts(" && ".join(parts), boolean=True, kind="and")

    def _compare(self, op: ast.cmpop, left: _Ts, right: _Ts, plain: bool) -> str:
        if isinstance(op, ast.Eq | ast.NotEq | ast.Is | ast.IsNot):
            negate = isinstance(op, ast.NotEq | ast.IsNot)
            if right.source == "null" or left.source == "null":
                # `x == None` is true when the field has no value at all.
                return f"{self.wrap(left)} {'!=' if negate else '=='} {self.wrap(right)}"
            if plain:
                return f"{self.wrap(left)} {'!==' if negate else '==='} {self.wrap(right)}"
            same = f"{self.helper('same')}({left.source}, {right.source})"
            return f"!{same}" if negate else same
        if isinstance(op, ast.In | ast.NotIn):
            found = f"{self.helper('has')}({right.source}, {left.source})"
            return f"!{found}" if isinstance(op, ast.NotIn) else found
        return f"{self.wrap(left)} {_COMPARE[type(op)]} {self.wrap(right)}"

    def visit_IfExp(self, node: ast.IfExp) -> _Ts:
        test = self.condition(self.visit(node.test))
        body, orelse = self.visit(node.body), self.visit(node.orelse)
        return _Ts(
            f"{test} ? {self.wrap(body)} : {self.wrap(orelse)}",
            boolean=body.boolean and orelse.boolean,
        )

    def visit_Subscript(self, node: ast.Subscript) -> _Ts:
        value = self.visit(node.value)
        target = self.wrap(value)
        if isinstance(node.slice, ast.Slice):
            lower = self.visit(node.slice.lower).source if node.slice.lower else "0"
            if node.slice.upper is None:
                return _Ts(f"{target}.slice({lower})", atom=True)
            return _Ts(f"{target}.slice({lower}, {self.visit(node.slice.upper).source})", atom=True)
        key = node.slice
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            return _Ts(f"{target}?.[{json.dumps(key.value, ensure_ascii=False)}]", atom=True)
        index = self.visit(key)
        if isinstance(key, ast.Constant | ast.UnaryOp):
            # Python counts negative positions from the end; .at() does too.
            return _Ts(f"{target}?.at({index.source})", atom=True)
        return _Ts(f"{target}?.[{index.source}]", atom=True)

    def visit_Attribute(self, node: ast.Attribute) -> _Ts:  # only reached as a call's function
        raise ValueError(f"Attribute .{node.attr} can't be used on its own.")

    def visit_Call(self, node: ast.Call) -> _Ts:
        args = [self.visit(a) for a in node.args]
        srcs = [a.source for a in args]
        func = node.func
        if isinstance(func, ast.Name):
            return self._function(func.id, args, srcs)
        assert isinstance(func, ast.Attribute)
        target = self.wrap(self.visit(func.value))
        return self._method(func.attr, target, srcs)

    def _function(self, name: str, args: list[_Ts], srcs: list[str]) -> _Ts:
        one = srcs[0] if srcs else ""
        if name == "len":
            return _Ts(f"{self.helper('size')}({one})", atom=True)
        if name == "str":
            return _Ts(f'String({one} ?? "")' if srcs else '""', atom=True)
        if name == "int":
            return _Ts(f"Math.trunc(Number({one}))" if srcs else "0", atom=True)
        if name == "float":
            return _Ts(f"Number({one})" if srcs else "0", atom=True)
        if name == "bool":
            return _Ts(self.condition(args[0]) if srcs else "false", boolean=True, atom=True)
        if name == "abs":
            return _Ts(f"Math.abs({one})", atom=True)
        if name in ("min", "max"):
            spread = f"...{one}" if len(srcs) == 1 else ", ".join(srcs)
            return _Ts(f"Math.{name}({spread})", atom=True)
        if name == "round":
            if len(srcs) == 2:
                scale = f"10 ** {self.wrap(args[1])}"
                return _Ts(f"Math.round({one} * {scale}) / {scale}")
            return _Ts(f"Math.round({one})", atom=True)
        if name in ("any", "all"):
            method = "some" if name == "any" else "every"
            return _Ts(f"({one} ?? []).{method}({self.helper('truthy')})", boolean=True, atom=True)
        raise ValueError(f"The function {name}() can't be translated to TypeScript.")

    def _method(self, name: str, target: str, srcs: list[str]) -> _Ts:
        args = ", ".join(srcs)
        simple = {
            "lower": "toLowerCase",
            "upper": "toUpperCase",
            "strip": "trim",
            "startswith": "startsWith",
            "endswith": "endsWith",
        }
        if name in simple:
            boolean = name in ("startswith", "endswith")
            return _Ts(f"{target}.{simple[name]}({args})", boolean=boolean, atom=True)
        if name == "get":
            fallback = f" ?? {srcs[1]}" if len(srcs) > 1 else ""
            return _Ts(f"{target}?.[{srcs[0]}]{fallback}", atom=not fallback)
        if name in ("keys", "values"):
            return _Ts(f"Object.{name}({target} ?? {{}})", atom=True)
        if name == "count":
            return _Ts(f"{target}.split({srcs[0]}).length - 1")
        if name == "split":
            if srcs:
                return _Ts(f"{target}.split({srcs[0]})", atom=True)
            return _Ts(f"{target}.trim().split(/\\s+/).filter(Boolean)", atom=True)
        if name == "isdigit":
            return _Ts(f"/^[0-9]+$/.test({target})", boolean=True, atom=True)
        raise ValueError(f"The method .{name}() can't be translated to TypeScript.")


def ts_expression(expression: str, helper: Callable[[str], str]) -> str:
    """TypeScript source for a Pro expression, reading fields from ``data``.

    ``helper`` registers a helper the source uses with the module being generated.
    """
    return _Translator(helper).visit(parse_expression(expression)).source


def ts_condition(expression: str, helper: Callable[[str], str]) -> str:
    """An expression used as a rule: true or false, the way Python's ``if`` reads it."""
    translator = _Translator(helper)
    return translator.condition(translator.visit(parse_expression(expression)))
