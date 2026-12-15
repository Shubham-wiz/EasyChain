"""Recognising chat models, prompt templates and prebuilt agents in LangChain code."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from typing import Any

from .pysource import CHAT_CLASSES, PyModule, arg, call_name, kwarg

DEFAULT_MODEL = "openai:gpt-4o-mini"

# init_chat_model guesses the provider from the model name the same way.
_PREFIXES = [
    (("gpt-", "o1", "o3", "o4", "chatgpt", "text-davinci"), "openai"),
    (("claude",), "anthropic"),
    (("gemini",), "google_genai"),
    (("mistral", "mixtral", "codestral"), "mistralai"),
    (("command",), "cohere"),
    (("deepseek",), "deepseek"),
    (("grok",), "xai"),
]


def model_string(name: str | None, provider: str | None = None) -> str | None:
    """``provider:model`` for a model name, guessing the provider from the name like
    ``init_chat_model`` does."""
    if not name:
        return None
    if provider:
        return f"{provider}:{name}"
    if ":" in name:
        return name
    for prefixes, guessed in _PREFIXES:
        if name.lower().startswith(prefixes):
            return f"{guessed}:{name}"
    return None


@dataclass
class ModelRef:
    """A chat model, possibly with tools bound, a structured reply, or a prompt in front."""

    model: str | None
    settings: dict[str, Any] = field(default_factory=dict)
    secrets: list[str] = field(default_factory=list)
    tools: ast.expr | None = None
    schema: ast.expr | None = None
    prompt: PromptRef | None = None
    parser: str | None = None
    problems: list[str] = field(default_factory=list)


@dataclass
class PromptRef:
    """A prompt template: (role, text) messages; role "history" holds the variable of a
    messages placeholder."""

    messages: list[tuple[str, str]]
    problems: list[str] = field(default_factory=list)


@dataclass
class AgentRef:
    """A prebuilt agent: create_react_agent / create_agent / create_deep_agent."""

    kind: str
    model: ModelRef | None
    model_text: str | None
    tools: ast.expr | None
    prompt: str | None
    response_format: ast.expr | None
    call: ast.Call
    problems: list[str] = field(default_factory=list)


_MODEL_SETTINGS = {
    "temperature": "temperature",
    "max_tokens": "max_tokens",
    "max_completion_tokens": "max_tokens",
    "max_output_tokens": "max_tokens",
    "num_predict": "max_tokens",
    "timeout": "timeout",
    "request_timeout": "timeout",
    "max_retries": "max_retries",
    "base_url": "base_url",
    "openai_api_base": "base_url",
    "stop": "stop",
    "reasoning_effort": "reasoning_effort",
}


class Resolver:
    """Follows names to what they were set to: in a function first, then in the module."""

    def __init__(self, mod: PyModule, local: dict[str, ast.expr] | None = None):
        self.mod = mod
        self.local = local or {}

    @classmethod
    def for_function(cls, mod: PyModule, func: ast.AST | None) -> Resolver:
        local: dict[str, ast.expr] = {}
        if func is not None:
            from .pysource import own_nodes

            assigns = [
                n
                for n in own_nodes(func)
                if isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
            ]
            for n in sorted(assigns, key=lambda a: a.lineno):
                local[n.targets[0].id] = n.value  # type: ignore[union-attr]
        return cls(mod, local)

    def follow(self, node: ast.AST | None, depth: int = 0) -> ast.AST | None:
        while isinstance(node, ast.Name) and depth < 12:
            depth += 1
            if node.id in self.local:
                nxt = self.local[node.id]
            elif node.id in self.mod.assigns:
                nxt = self.mod.assigns[node.id]
            else:
                return node
            if nxt is node:
                return node
            node = nxt
        return node

    # ── models ───────────────────────────────────────────────────────────────

    def model(self, node: ast.AST | None, depth: int = 0) -> ModelRef | None:
        node = self.follow(node)
        if node is None or depth > 12:
            return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return self._chain(node, depth)
        if not isinstance(node, ast.Call):
            return None
        name = call_name(node)
        if name in CHAT_CLASSES:
            return self._chat_class(node, CHAT_CLASSES[name])
        if name == "init_chat_model":
            text = self.mod.string(arg(node, 0, "model"))
            provider = self.mod.string(kwarg(node, "model_provider"))
            ref = ModelRef(model_string(text, provider))
            if text and ref.model is None:
                ref.problems.append(f"Easy Chain couldn't tell which provider “{text}” is from.")
            self._settings(node, ref)
            return ref
        if isinstance(node.func, ast.Attribute):
            base = self.model(node.func.value, depth + 1)
            if base is None:
                return None
            method = node.func.attr
            if method == "bind_tools":
                base.tools = arg(node, 0, "tools")
            elif method == "with_structured_output":
                base.schema = arg(node, 0, "schema")
            elif method == "bind":
                for kw in node.keywords:
                    if kw.arg in _MODEL_SETTINGS:
                        value = self.mod.maybe_literal(kw.value)
                        if value is not None:
                            base.settings[_MODEL_SETTINGS[kw.arg]] = value
            elif method not in ("with_retry", "with_config", "with_fallbacks"):
                return None
            return base
        return None

    def _chat_class(self, node: ast.Call, provider: str) -> ModelRef:
        name = self.mod.string(arg(node, 0, "model", "model_name", "model_id", "deployment_name"))
        ref = ModelRef(f"{provider}:{name}" if name else None)
        if not name:
            ref.problems.append("The model's name isn't set in the code, so the default is used.")
        self._settings(node, ref)
        return ref

    def _settings(self, node: ast.Call, ref: ModelRef) -> None:
        for kw in node.keywords:
            if kw.arg in _MODEL_SETTINGS:
                value = self.mod.maybe_literal(kw.value)
                if value is not None:
                    ref.settings[_MODEL_SETTINGS[kw.arg]] = value
            elif kw.arg in ("api_key", "openai_api_key", "anthropic_api_key"):
                secret = env_name(kw.value)
                if secret:
                    ref.secrets.append(secret)
                else:
                    ref.problems.append(
                        "A key was written into the code. It wasn't imported: put it in "
                        "Settings → API keys."
                    )

    def _chain(self, node: ast.BinOp, depth: int) -> ModelRef | None:
        parts: list[ast.AST] = []

        def flat(n: ast.AST) -> None:
            n = self.follow(n) or n
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr):
                flat(n.left)
                flat(n.right)
            else:
                parts.append(n)

        flat(node)
        prompt: PromptRef | None = None
        model: ModelRef | None = None
        parser: str | None = None
        for part in parts:
            if model is None:
                found = self.prompt(part)
                if found is not None and prompt is None:
                    prompt = found
                    continue
                model = self.model(part, depth + 1)
                if model is None:
                    return None
            else:
                name = call_name(part)
                if name.endswith("OutputParser"):
                    parser = name
                else:
                    return None
        if model is None:
            return None
        model.prompt = prompt
        model.parser = parser
        return model

    # ── prompts ──────────────────────────────────────────────────────────────

    def prompt(self, node: ast.AST | None) -> PromptRef | None:
        node = self.follow(node)
        if not isinstance(node, ast.Call):
            return None
        name = call_name(node)
        func = node.func
        owner = func.value if isinstance(func, ast.Attribute) else None
        owner_name = (
            owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", "") if owner else ""
        )
        if name == "from_messages" and owner_name == "ChatPromptTemplate":
            items = arg(node, 0, "messages")
            items = self.follow(items)
            if not isinstance(items, ast.List | ast.Tuple):
                return PromptRef([], ["The prompt's messages are built by code."])
            ref = PromptRef([])
            for item in items.elts:
                self._prompt_message(item, ref)
            self._check_format(node, ref)
            return ref
        if name == "from_template" and owner_name in ("ChatPromptTemplate", "PromptTemplate"):
            text = self.mod.string(arg(node, 0, "template"))
            ref = PromptRef([("user", text)] if text is not None else [])
            if text is None:
                ref.problems.append("The prompt's text is built by code.")
            self._check_format(node, ref)
            return ref
        if name == "PromptTemplate":
            text = self.mod.string(kwarg(node, "template") or arg(node, 0))
            ref = PromptRef([("user", text)] if text is not None else [])
            self._check_format(node, ref)
            return ref
        if name == "pull" and owner_name == "hub":
            ref = PromptRef([])
            hub_id = self.mod.string(arg(node, 0)) or "a prompt"
            ref.problems.append(
                f"The prompt comes from the LangChain Hub ({hub_id}), so its text isn't in the file."
            )
            return ref
        return None

    def _check_format(self, node: ast.Call, ref: PromptRef) -> None:
        fmt = self.mod.string(kwarg(node, "template_format"))
        if fmt and fmt != "f-string":
            ref.problems.append(
                f"The prompt uses {fmt} templates; Easy Chain fills in {{name}} placeholders only."
            )

    def _prompt_message(self, item: ast.AST, ref: PromptRef) -> None:
        item = self.follow(item) or item
        roles = {
            "system": "system",
            "human": "user",
            "user": "user",
            "ai": "assistant",
            "assistant": "assistant",
            "placeholder": "history",
        }
        if isinstance(item, ast.Tuple) and len(item.elts) == 2:
            role = self.mod.string(item.elts[0]) or ""
            text = self.mod.string(item.elts[1])
            if role in roles and text is not None:
                if roles[role] == "history":
                    ref.messages.append(("history", text.strip("{} ")))
                else:
                    ref.messages.append((roles[role], text))
                return
        if isinstance(item, ast.Call):
            name = call_name(item)
            if name == "MessagesPlaceholder":
                var = self.mod.string(arg(item, 0, "variable_name"))
                if var:
                    ref.messages.append(("history", var))
                    return
            kinds = {
                "SystemMessagePromptTemplate": "system",
                "HumanMessagePromptTemplate": "user",
                "AIMessagePromptTemplate": "assistant",
            }
            func = item.func
            owner = func.value if isinstance(func, ast.Attribute) else None
            owner_name = owner.id if isinstance(owner, ast.Name) else ""
            if name == "from_template" and owner_name in kinds:
                text = self.mod.string(arg(item, 0, "template"))
                if text is not None:
                    ref.messages.append((kinds[owner_name], text))
                    return
            literal = {"SystemMessage": "system", "HumanMessage": "user", "AIMessage": "assistant"}
            if name in literal:
                text = self.mod.string(arg(item, 0, "content"))
                if text is not None:
                    ref.messages.append((literal[name], escape_braces(text)))
                    return
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            ref.messages.append(("user", item.value))
            return
        ref.problems.append("A part of the prompt is built by code and wasn't imported.")

    # ── prebuilt agents ──────────────────────────────────────────────────────

    def agent(self, node: ast.AST | None) -> AgentRef | None:
        node = self.follow(node)
        if not isinstance(node, ast.Call):
            return None
        name = call_name(node)
        if name not in ("create_react_agent", "create_agent", "create_deep_agent"):
            return None
        model_node = arg(node, 0, "model")
        model_text = self.mod.string(model_node)
        model = None if model_text is not None else self.model(model_node)
        tools = arg(node, 1, "tools")
        prompt_node = kwarg(node, "prompt", "system_prompt", "state_modifier", "messages_modifier")
        if prompt_node is None and name == "create_deep_agent":
            prompt_node = arg(node, 2, "instructions")
        ref = AgentRef(
            name,
            model,
            model_string(model_text) if model_text else None,
            tools,
            None,
            kwarg(node, "response_format"),
            node,
        )
        if prompt_node is not None:
            text = self.mod.string(prompt_node)
            followed = self.follow(prompt_node)
            if (
                text is None
                and isinstance(followed, ast.Call)
                and call_name(followed) == "SystemMessage"
            ):
                text = self.mod.string(arg(followed, 0, "content"))
            if text is None:
                ref.problems.append(
                    "The agent's prompt is made by code; write its role and rules again."
                )
            ref.prompt = text
        for key in ("interrupt_before", "interrupt_after"):
            if kwarg(node, key) is not None:
                ref.problems.append(
                    f"It paused {key.split('_')[1]} tools ({key}); to ask a person before a "
                    "tool runs, turn on approval for that tool under the agent's Add-ons."
                )
        if model is None and ref.model_text is None:
            ref.problems.append("The agent's model couldn't be read, so the default is used.")
        return ref


def env_name(node: ast.AST | None) -> str | None:
    """``X`` for ``os.environ["X"]``, ``os.getenv("X")`` or ``os.environ.get("X")``."""
    if (
        isinstance(node, ast.Subscript)
        and dotted(node.value).endswith("environ")
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    ):
        return node.slice.value
    if isinstance(node, ast.Call):
        name = dotted(node.func)
        if name.endswith(("getenv", "environ.get")) and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                return first.value
    return None


def dotted(node: ast.AST) -> str:
    from .pysource import dotted as _dotted

    return _dotted(node)


def escape_braces(text: str) -> str:
    """Literal text (a SystemMessage) as template text: Easy Chain keeps braces that aren't a
    {field} as they are, so only {word} needs breaking up."""
    return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", r"{ \1 }", text)


def unescape_template(text: str) -> str:
    """A LangChain f-string template as Easy Chain text: {{ and }} become single braces."""
    return text.replace("{{", "{").replace("}}", "}")
