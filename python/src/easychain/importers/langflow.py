"""Import a Langflow flow export (the JSON Langflow's Export button writes, 1.x).

What maps:

- Chat Input / Text Input -> the Input step (a chat, or a form field);
- Chat Output / Text Output -> the Output step;
- Prompt -> Instructions (its {variables} are filled from the Flow Data the wires bring);
- model components (OpenAI, Anthropic, Ollama, Google, Groq, Mistral, Azure OpenAI and the
  generic Language Model) -> an AI Model step, with Instructions when it has a system message;
- Agent -> an Agent step; the components wired into its tools become its tools;
- API Request -> a Web request step (also as an agent's tool);
- If-Else (Conditional Router) -> a Decision with a rule and True / False exits;
- Message History (Memory) -> the chat history in the Instructions;
- vector stores -> a Knowledge Base search step, with a note to set up the Knowledge Base
  (the loaders, splitters and embeddings that filled the store become notes too);
- Parse Data and similar converters are passed over.

Anything else becomes a note on the canvas where the component was.
"""

from __future__ import annotations

import json
import re
from collections import deque
from typing import Any

from .base import ImportProblem, ImportResult, Note, ident, one_line
from .dataflow import Flow, as_dict, dicts, model_for, scale

MODEL_TYPES = {
    "OpenAIModel": "openai",
    "AnthropicModel": "anthropic",
    "OllamaModel": "ollama",
    "GoogleGenerativeAIModel": "google_genai",
    "GroqModel": "groq",
    "MistralModel": "mistralai",
    "AzureOpenAIModel": "azure_openai",
    "DeepSeekModelComponent": "deepseek",
    "XAIModel": "xai",
    "AmazonBedrockModel": "bedrock_converse",
    "VertexAiModel": "google_vertexai",
    "LanguageModelComponent": "",
}
PASS_THROUGH = {
    "ParseData",
    "ParserComponent",
    "ParseDataFrame",
    "ParseJSONData",
    "MessagetoData",
    "TypeConverterComponent",
    "CombineText",
}
INGESTION = {
    "File",
    "SplitText",
    "Directory",
    "URL",
    "URLComponent",
    "RecursiveCharacterTextSplitter",
}
OPERATORS = {
    "equals": "equals",
    "not equals": "not_equals",
    "contains": "contains",
    "starts with": "starts_with",
    "ends with": "ends_with",
    "regex": "matches",
    "matches regex": "matches",
    "less than": "less_than",
    "greater than": "greater_than",
}


def looks_like_langflow(data: Any) -> bool:
    if isinstance(data, dict) and isinstance(data.get("flows"), list) and data["flows"]:
        data = data["flows"][0]
    graph = data.get("data") if isinstance(data, dict) else None
    nodes = graph.get("nodes") if isinstance(graph, dict) else None
    return isinstance(nodes, list) and any(
        isinstance(n, dict)
        and isinstance(n.get("data"), dict)
        and isinstance(n["data"].get("node"), dict)
        and "template" in n["data"]["node"]
        for n in nodes
    )


def _value(template: dict[str, Any], *names: str) -> Any:
    for name in names:
        entry = template.get(name)
        if isinstance(entry, dict) and entry.get("value") not in (None, ""):
            return entry["value"]
    return None


def _handle(edge: dict[str, Any], key: str) -> dict[str, Any]:
    """An edge's source or target handle, from its data or from the handle string
    (Langflow writes quotes in it as œ)."""
    data = as_dict(edge.get("data"))
    if isinstance(data.get(key), dict):
        return data[key]
    raw = edge.get(key)
    if isinstance(raw, str):
        try:
            found = json.loads(raw.replace("œ", '"'))
            return found if isinstance(found, dict) else {}
        except ValueError:
            return {}
    return {}


class Component:
    def __init__(self, node: dict[str, Any]):
        data = as_dict(node.get("data"))
        info = as_dict(data.get("node"))
        self.id: str = str(node.get("id") or data.get("id") or "")
        self.type: str = str(data.get("type") or info.get("display_name") or "Component")
        self.name: str = str(info.get("display_name") or self.type)
        self.description: str = str(info.get("description") or "")
        self.template: dict[str, Any] = as_dict(info.get("template"))
        self.at = scale(node.get("position"))

    def value(self, *names: str) -> Any:
        return _value(self.template, *names)

    @property
    def is_model(self) -> bool:
        return self.type in MODEL_TYPES

    @property
    def is_vector_store(self) -> bool:
        return "search_query" in self.template and (
            "ingest_data" in self.template or "embedding" in self.template
        )


class LangflowReader:
    def __init__(self, data: dict[str, Any]):
        if dicts(data.get("flows")):
            data = dicts(data["flows"])[0]
        self.data = data
        graph = as_dict(data.get("data"))
        self.comps = {c.id: c for c in (Component(n) for n in dicts(graph.get("nodes"))) if c.id}
        self.flow = Flow("langflow")
        self.flow.ids.claim("input")
        self.flow.ids.claim("output")
        # target -> field -> [(source, output name)]
        self.inputs: dict[str, dict[str, list[tuple[str, str]]]] = {}
        self.edges: list[tuple[str, str, str, str]] = []
        for edge in dicts(graph.get("edges")):
            source, target = str(edge.get("source")), str(edge.get("target"))
            if source not in self.comps or target not in self.comps:
                continue
            out_name = str(_handle(edge, "sourceHandle").get("name") or "")
            field = str(_handle(edge, "targetHandle").get("fieldName") or "")
            self.edges.append((source, target, out_name, field))
            self.inputs.setdefault(target, {}).setdefault(field, []).append((source, out_name))
        self.values: dict[str, str] = {}  # component -> the Flow Data field its output is in
        self.history: set[str] = set()  # Message History components
        self.tools: set[str] = set()
        self.routers: dict[str, str] = {}

    def read(self) -> ImportResult:
        flow = self.flow
        if not self.comps:
            raise ImportProblem("This Langflow export has no components to import.")
        flow.chat = any(c.type == "ChatInput" for c in self.comps.values())
        self.tools = {source for source, _, _, field in self.edges if field == "tools"}
        for comp_id in self._order():
            if comp_id not in self.tools:  # an agent's tools are made with the agent
                self._component(self.comps[comp_id])
        wires = [
            (s, t)
            for s, t, out, field in self.edges
            if field not in ("tools", "ingest_data", "embedding")
            and s not in self.routers
            and s not in self.history
        ]
        for router, step_id in self.routers.items():
            for source, target, out, _ in self.edges:
                if source != router:
                    continue
                label = "True" if out in ("true_result", "true") else "False"
                dest = self._entry_after(target)
                if dest:
                    flow.connections.append({"from": step_id, "to": dest, "exit": label})
        flow.wire(wires, "input", "output")
        version = self.data.get("last_tested_version")
        name = str(self.data.get("name") or "Imported Langflow flow")
        description = str(self.data.get("description") or "")
        if version:
            description = (description + "\n\n" if description else "") + (
                f"Imported from Langflow (exported by version {version})."
            )
        return flow.result(name, description)

    def _entry_after(self, comp_id: str) -> str | None:
        """The step a wire into this component reaches (passing over converters)."""
        seen = {comp_id}
        queue = deque([comp_id])
        while queue:
            cur = queue.popleft()
            if cur in self.flow.entry:
                return self.flow.entry[cur]
            for s, t, _, _ in self.edges:
                if s == cur and t not in seen:
                    seen.add(t)
                    queue.append(t)
        return None

    def _order(self) -> list[str]:
        indegree = {cid: 0 for cid in self.comps}
        for _, target, _, _ in self.edges:
            indegree[target] += 1
        ready = sorted(
            (c for c, n in indegree.items() if n == 0), key=lambda c: self.comps[c].at or (0, 0)
        )
        order: list[str] = []
        while ready:
            cur = ready.pop(0)
            order.append(cur)
            for source, target, _, _ in self.edges:
                if source == cur:
                    indegree[target] -= 1
                    if indegree[target] == 0:
                        ready.append(target)
        order += [c for c in self.comps if c not in order]
        return order

    # ── components ───────────────────────────────────────────────────────────

    def _source(self, comp: Component, *fields: str) -> str | None:
        for name in fields:
            for source, _ in self.inputs.get(comp.id, {}).get(name, []):
                return source
        return None

    def _field_of(self, comp_id: str | None) -> str | None:
        """The Flow Data field holding a component's output: "messages" for the chat."""
        if comp_id is None:
            return None
        if comp_id in self.values:
            return self.values[comp_id]
        comp = self.comps[comp_id]
        if comp.type in PASS_THROUGH:
            src = next(
                (s for fields in self.inputs.get(comp_id, {}).values() for s, _ in fields), None
            )
            return self._field_of(src)
        return None

    def _text_of(self, comp_id: str | None) -> str | None:
        """A field with the text of a component's output (the newest message for the chat)."""
        field = self._field_of(comp_id)
        if field == "messages":
            return self.flow.latest_message()
        return field

    def _component(self, comp: Component) -> None:
        flow = self.flow
        kind = comp.type
        if kind == "ChatInput":
            flow.entry[comp.id] = flow.exit[comp.id] = "input"
            self.values[comp.id] = "messages"
            if comp.at:
                flow.positions["input"] = {"x": comp.at[0], "y": comp.at[1]}
        elif kind == "TextInput":
            name = flow.field(comp.name if comp.name != "Text Input" else "text")
            entry: dict[str, Any] = {"name": name}
            if comp.value("input_value"):
                entry["example"] = str(comp.value("input_value"))
            if comp.description and comp.description != "Get text inputs from the Playground.":
                entry["description"] = one_line(comp.description)
            flow.input_fields.append(entry)
            flow.entry[comp.id] = flow.exit[comp.id] = "input"
            self.values[comp.id] = name
            if comp.at and "input" not in flow.positions:
                flow.positions["input"] = {"x": comp.at[0], "y": comp.at[1]}
        elif kind in ("ChatOutput", "TextOutput"):
            flow.entry[comp.id] = "output"
            field = self._field_of(self._source(comp, "input_value"))
            if field:
                flow.output_fields.append(field)
            if comp.at:
                flow.positions["output"] = {"x": comp.at[0], "y": comp.at[1]}
        elif kind == "Prompt":
            self._prompt(comp)
        elif comp.is_model:
            self._model(comp)
        elif kind == "Agent":
            self._agent(comp)
        elif kind == "APIRequest":
            self._api_request(comp)
        elif kind == "ConditionalRouter":
            self._router(comp)
        elif kind in ("Memory", "MessageHistory", "AstraDBChatMemory"):
            self.history.add(comp.id)
            self.values[comp.id] = "messages"
        elif comp.is_vector_store:
            self._vector_store(comp)
        elif kind in PASS_THROUGH:
            pass
        elif kind in ("note", "noteNode"):
            text = comp.description.strip()
            if text:
                flow.notes.append(Note(text[:2000], at=comp.at))
        elif kind in INGESTION or "Embeddings" in kind:
            flow.note(
                f"“{comp.name}” filled the documents store. In Easy Chain, documents go into a "
                "Knowledge Base (Knowledge in the top bar); it wasn't imported as a step.",
                at=comp.at,
            )
        else:
            flow.note(
                f"“{comp.name}” ({kind}) has no Easy Chain step, so it was left out. Add a step "
                "that does the same, or a Code step.",
                at=comp.at,
            )

    def _prompt(self, comp: Component) -> None:
        flow = self.flow
        text = str(comp.value("template") or "")
        history = None
        problems: list[str] = []

        def swap(match: re.Match[str]) -> str:
            nonlocal history
            var = match.group(1)
            source = self._source(comp, var)
            if source is not None and source in self.history:
                history = "messages"
                return ""
            field = self._text_of(source) if source else None
            if field:
                return "{" + field + "}"
            fixed = _value(comp.template, var)
            if fixed is not None:
                return str(fixed)
            problems.append(f"{{{var}}} isn't filled by anything; it is a Flow Data field here.")
            return "{" + ident(var, "field") + "}"

        user = re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", swap, text)
        sid = flow.ids.claim(comp.name if comp.name != "Prompt" else "prompt")
        save_as = flow.field(f"{sid}_text")
        settings: dict[str, Any] = {"system": "", "user": user.strip(), "save_as": save_as}
        if history:
            settings["history"] = history
            flow.note(
                f"“{comp.name}”: the chat history it was given (Message History) is put before "
                "the message, as the conversation.",
                step=sid,
            )
        flow.add(
            {"id": sid, "type": "instructions", "name": comp.name, "settings": settings},
            comp.id,
            comp.at,
        )
        self.values[comp.id] = save_as
        for problem in problems:
            flow.note(f"“{comp.name}”: {problem}", step=sid)

    def _model(self, comp: Component) -> None:
        flow = self.flow
        provider = MODEL_TYPES.get(comp.type) or str(comp.value("provider") or "")
        name = comp.value("model_name", "model", "azure_deployment", "model_id")
        model = model_for(provider, str(name)) if name else None
        settings: dict[str, Any] = {}
        if model:
            settings["model"] = model
        else:
            flow.note(
                f"“{comp.name}”: the model couldn't be read, so the default is used.", at=comp.at
            )
        for key, target in (("temperature", "temperature"), ("max_tokens", "max_tokens")):
            value = comp.value(key)
            if (
                isinstance(value, int | float)
                and not isinstance(value, bool)
                and value > 0
                or (key == "temperature" and value == 0)
            ):
                settings[target] = value
        self._key_note(comp)
        source = self._source(comp, "input_value")
        system = comp.value("system_message")
        system_source = self._source(comp, "system_message")
        prompt_field = self._field_of(source)
        source_comp = self.comps.get(source or "")
        sid = flow.ids.claim(comp.name)
        chat_reply = flow.chat and self._feeds_chat_output(comp.id)
        settings["save_as"] = "messages" if chat_reply else flow.field("answer")
        system_prompt = self.comps.get(system_source or "")
        if system_prompt is not None and system_prompt.type == "Prompt":
            # A Prompt wired into the system message: its Instructions become the role and
            # rules, with the message (or the chat) after them.
            step = next(s for s in flow.steps if s["id"] == flow.entry[system_prompt.id])
            isettings = step["settings"]
            isettings["system"] = isettings.pop("user", "")
            if prompt_field == "messages":
                isettings["history"] = "messages"
            elif prompt_field:
                isettings["user"] = "{" + prompt_field + "}"
            flow.entry[comp.id] = step["id"]
            prompt_field = isettings["save_as"]
            system = None
        elif system_source is not None:
            system = None
            flow.note(
                f"“{comp.name}”: its system message came from “{self.comps[system_source].name}”; "
                "write it in the Instructions' role and rules.",
                at=comp.at,
            )
        if source_comp is not None and source_comp.type == "Prompt" and system:
            # The system message joins the prompt's Instructions.
            for step in flow.steps:
                if step["id"] == flow.entry.get(source_comp.id):
                    step["settings"]["system"] = str(system)
        elif system:
            iid = flow.ids.claim(f"{sid}_instructions")
            isettings: dict[str, Any] = {
                "system": str(system or ""),
                "save_as": flow.field(f"{sid}_prompt"),
            }
            if prompt_field == "messages":
                isettings["history"] = "messages"
            elif prompt_field:
                isettings["user"] = "{" + prompt_field + "}"
            flow.add(
                {
                    "id": iid,
                    "type": "instructions",
                    "name": f"{comp.name}: instructions",
                    "settings": isettings,
                },
                comp.id,
                entry=True,
                exit=False,
            )
            prompt_field = isettings["save_as"]
        if prompt_field:
            settings["prompt"] = prompt_field
        flow.add(
            {"id": sid, "type": "ai_model", "name": comp.name, "settings": settings},
            comp.id,
            comp.at,
            entry=comp.id not in flow.entry,
        )
        self.values[comp.id] = settings["save_as"]

    def _feeds_chat_output(self, comp_id: str) -> bool:
        return any(s == comp_id and self.comps[t].type == "ChatOutput" for s, t, _, _ in self.edges)

    def _key_note(self, comp: Component) -> None:
        key = comp.template.get("api_key")
        if isinstance(key, dict) and key.get("value") and not key.get("load_from_db"):
            self.flow.note(
                f"“{comp.name}” had a key typed into it. It wasn't imported: put it in "
                "Settings → API keys.",
                at=comp.at,
            )

    def _agent(self, comp: Component) -> None:
        flow = self.flow
        provider = str(comp.value("agent_llm") or "OpenAI")
        name = comp.value("model_name")
        settings: dict[str, Any] = {}
        model = model_for(provider, str(name)) if name else None
        if model:
            settings["model"] = model
        else:
            flow.note(
                f"“{comp.name}”: its model couldn't be read, so the default is used.", at=comp.at
            )
        instructions = comp.value("system_prompt", "instructions")
        if instructions:
            settings["instructions"] = str(instructions)
        temperature = comp.value("temperature")
        if isinstance(temperature, int | float) and not isinstance(temperature, bool):
            settings["temperature"] = temperature
        source = self._field_of(self._source(comp, "input_value"))
        if source:
            settings["input"] = source
        sid = flow.ids.claim(comp.name)
        chat_reply = flow.chat and self._feeds_chat_output(comp.id)
        settings["save_as"] = "messages" if chat_reply else flow.field("answer")
        tools: list[str] = []
        for tool_id, _ in self.inputs.get(comp.id, {}).get("tools", []):
            tool = self.comps[tool_id]
            if tool.type == "APIRequest":
                tools.append(self._api_request(tool, as_tool=True))
            elif tool.is_vector_store:
                tools.append(self._vector_store(tool, as_tool=True))
            else:
                flow.note(
                    f"The agent's tool “{tool.name}” ({tool.type}) has no Easy Chain step. Give "
                    "the agent a Web request, Code or MCP tool step that does the same.",
                    at=tool.at,
                )
        if tools:
            settings["tools"] = tools
        self._key_note(comp)
        flow.add(
            {"id": sid, "type": "agent", "name": comp.name, "settings": settings}, comp.id, comp.at
        )
        self.values[comp.id] = settings["save_as"]

    def _api_request(self, comp: Component, as_tool: bool = False) -> str:
        flow = self.flow
        urls = comp.value("urls", "url_input", "url")
        url = urls[0] if isinstance(urls, list) and urls else urls
        settings: dict[str, Any] = {"url": str(url or "")}
        if isinstance(urls, list) and len(urls) > 1:
            flow.note(
                f"“{comp.name}” called {len(urls)} addresses; the step calls the first.", at=comp.at
            )
        method = str(comp.value("method") or "GET").upper()
        if method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            settings["method"] = method
        headers = comp.value("headers")
        if isinstance(headers, list):
            headers = {
                str(h.get("key")): str(h.get("value"))
                for h in headers
                if isinstance(h, dict) and h.get("key")
            }
        if isinstance(headers, dict) and headers:
            settings["headers"] = {str(k): str(v) for k, v in headers.items()}
        body = comp.value("body")
        if body:
            settings["body"] = body if isinstance(body, str) else json.dumps(body)
        timeout = comp.value("timeout")
        if isinstance(timeout, int | float) and timeout > 0:
            settings["timeout"] = timeout
        sid = flow.ids.claim(comp.name)
        save = flow.field(f"{sid}_response")
        settings["save_as"] = save
        url_source = self._source(comp, "urls", "url_input")
        if url_source is not None:
            field = self._text_of(url_source)
            if field:
                settings["url"] = "{" + field + "}"
        step: dict[str, Any] = {
            "id": sid,
            "type": "http_request",
            "name": comp.name,
            "settings": settings,
        }
        if as_tool:
            step["description"] = comp.description or "Calls a web address and returns the answer."
            flow.add(step, None, comp.at)
        else:
            flow.add(step, comp.id, comp.at)
            self.values[comp.id] = save
        return sid

    def _router(self, comp: Component) -> None:
        flow = self.flow
        field = self._text_of(self._source(comp, "input_text"))
        operator = str(comp.value("operator") or "equals").lower()
        op = OPERATORS.get(operator)
        sid = flow.ids.claim(comp.name if comp.name != "If-Else" else "if_else")
        exits: list[dict[str, Any]] = [{"label": "True"}]
        if field and op:
            exits[0]["when"] = {
                "field": field,
                "op": op,
                "value": str(comp.value("match_text") or ""),
            }
        else:
            flow.note(
                f"“{comp.name}”: its rule ({operator}) couldn't be read; set the True exit's rule.",
                at=comp.at,
            )
        if comp.value("case_sensitive") is True:
            flow.note(
                f"“{comp.name}” compared with matching capitals; Easy Chain rules ignore capitals.",
                at=comp.at,
            )
        settings = {"exits": exits, "otherwise": "False"}
        flow.add(
            {"id": sid, "type": "decision", "name": comp.name, "settings": settings},
            comp.id,
            comp.at,
        )
        self.routers[comp.id] = sid
        # Both routes pass on the message it was given.
        passed = self._field_of(self._source(comp, "message", "input_text"))
        if passed:
            self.values[comp.id] = passed

    def _vector_store(self, comp: Component, as_tool: bool = False) -> str:
        flow = self.flow
        sid = flow.ids.claim(comp.name)
        settings: dict[str, Any] = {}
        top_k = comp.value("number_of_results", "k", "top_k")
        if isinstance(top_k, int) and 1 <= top_k <= 50:
            settings["top_k"] = top_k
        query = self._field_of(self._source(comp, "search_query", "search_input"))
        if query:
            settings["query"] = query
        settings["save_as"] = flow.field("context")
        settings["sources_as"] = flow.field("sources")
        step: dict[str, Any] = {
            "id": sid,
            "type": "knowledge_search",
            "name": comp.name,
            "settings": settings,
        }
        if as_tool:
            step["description"] = (
                comp.description or "Searches the documents and returns passages to cite."
            )
        flow.add(step, None if as_tool else comp.id, comp.at)
        if not as_tool:
            self.values[comp.id] = settings["save_as"]
        flow.note(
            f"“{comp.name}” searched a {comp.type} store. Put those documents in a Knowledge Base "
            "(Knowledge in the top bar) and pick it in this step.",
            step=sid,
        )
        return sid


def import_langflow(data: Any, name: str | None = None) -> ImportResult:
    if not isinstance(data, dict):
        raise ImportProblem("This isn't a Langflow export.")
    reader = LangflowReader(data)
    if name and not reader.data.get("name"):
        reader.data = {**reader.data, "name": name}
    return reader.read()
