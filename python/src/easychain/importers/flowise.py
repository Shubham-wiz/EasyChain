"""Import a Flowise export: a chatflow (Export Chatflow, Flowise 1.x-3.x) or an Agentflow V2.

Chatflows are wired from parts: a chain or an agent at the end, with its chat model, prompt,
memory, retriever and tools plugged into it. What maps:

- Conversation Chain -> Instructions (its system message, with the chat history) and an
  AI Model; LLM Chain -> Instructions from its prompt template, then an AI Model;
- Conversational Retrieval QA / Retrieval QA chains -> a Knowledge Base search step (with a
  note to set up the Knowledge Base), Instructions with the passages, and an AI Model;
- the agents (Tool Agent, OpenAI Tool/Function Agent, Conversational, ReAct) -> an Agent step;
  Requests Get / Post tools -> Web request tools, Retriever Tool -> a Knowledge Base search
  tool; other tools become notes;
- chat models give the step its model; Buffer Window Memory adds a Memory step that keeps the
  latest messages, Conversation Summary Memory one that summarises; other memories are the
  chat history;
- sticky notes stay notes.

Agentflows V2 are steps already: Start, LLM, Agent, Condition, HTTP, Human Input and Direct
Reply map onto Input, Instructions + AI Model, Agent, Decision, Web request, Ask a Human and
a reply. Custom functions (JavaScript) and the rest become notes.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

from .base import ImportProblem, ImportResult, Note, ident, one_line
from .dataflow import Flow, as_dict, dicts, model_for, scale

CHAT_MODELS = {
    "chatOpenAI": "openai",
    "chatOpenAICustom": "openai",
    "azureChatOpenAI": "azure_openai",
    "chatAnthropic": "anthropic",
    "chatOllama": "ollama",
    "chatGoogleGenerativeAI": "google_genai",
    "chatGoogleVertexAI": "google_vertexai",
    "groqChat": "groq",
    "chatGroq": "groq",
    "chatMistralAI": "mistralai",
    "awsChatBedrock": "bedrock_converse",
    "chatDeepseek": "deepseek",
    "chatXAI": "xai",
    "chatOpenRouter": "openrouter",
    "chatFireworks": "fireworks",
    "chatTogetherAI": "together",
}
AGENTS = {
    "toolAgent",
    "openAIToolAgent",
    "openAIFunctionAgent",
    "conversationalAgent",
    "reactAgentChat",
    "mrklAgentChat",
    "toolCallingAgent",
}
RETRIEVAL_CHAINS = {
    "conversationalRetrievalQAChain",
    "retrievalQAChain",
    "conversationalRetrievalToolAgent",
}
DEFAULT_RESPONSE_PROMPT = (
    "Use the following pieces of context to answer the question. If you don't know the answer, "
    "say that you don't know; don't make one up.\n\n{context}"
)
CONDITIONS = {
    "equal": "equals",
    "notEqual": "not_equals",
    "contains": "contains",
    "notContains": "not_contains",
    "startsWith": "starts_with",
    "endsWith": "ends_with",
    "regex": "matches",
    "isEmpty": "is_empty",
    "notEmpty": "is_not_empty",
    "larger": "greater_than",
    "smaller": "less_than",
}


def looks_like_flowise(data: Any) -> bool:
    nodes = data.get("nodes") if isinstance(data, dict) else None
    return isinstance(nodes, list) and any(
        isinstance(n, dict)
        and isinstance(n.get("data"), dict)
        and "name" in n["data"]
        and ("inputs" in n["data"] or "category" in n["data"])
        for n in nodes
    )


def _ref(value: Any) -> list[str]:
    """Node ids referenced as {{nodeId.data.instance}} in an input value."""
    found: list[str] = []
    values = value if isinstance(value, list) else [value]
    for item in values:
        if isinstance(item, str):
            found += re.findall(r"\{\{\s*([A-Za-z0-9_]+)\.data\.instance\s*\}\}", item)
    return found


def _text(value: Any) -> str:
    """Rich text (Agentflow V2 messages are HTML) as plain text."""
    if not isinstance(value, str):
        return "" if value is None else str(value)
    text = re.sub(r"<br\s*/?>", "\n", value)
    text = re.sub(r"</p>\s*<p[^>]*>", "\n\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


class Node:
    def __init__(self, raw: dict[str, Any]):
        data = as_dict(raw.get("data"))
        self.id = str(raw.get("id") or data.get("id") or "")
        self.name = str(data.get("name") or "")
        self.label = str(data.get("label") or self.name or "Node")
        self.category = str(data.get("category") or "")
        self.inputs: dict[str, Any] = as_dict(data.get("inputs"))
        self.at = scale(raw.get("position"))

    def get(self, key: str, default: Any = None) -> Any:
        value = self.inputs.get(key)
        return default if value in (None, "") else value


class FlowiseReader:
    def __init__(self, data: dict[str, Any], name: str | None = None):
        self.name_hint = name
        self.nodes = {n.id: n for n in (Node(raw) for raw in dicts(data.get("nodes"))) if n.id}
        self.edges: list[dict[str, Any]] = [
            e
            for e in dicts(data.get("edges"))
            if str(e.get("source")) in self.nodes and str(e.get("target")) in self.nodes
        ]
        for edge in self.edges:
            edge["source"], edge["target"] = str(edge["source"]), str(edge["target"])
        self.flow = Flow("flowise")
        self.flow.ids.claim("input")
        self.flow.ids.claim("output")
        self.used: set[str] = set()
        self.data = data

    # ── shared ───────────────────────────────────────────────────────────────

    def _model(self, node_id: str | None) -> tuple[dict[str, Any], Node | None]:
        node = self.nodes.get(node_id or "")
        if node is None:
            return {}, None
        self.used.add(node.id)
        config = node.inputs
        settings: dict[str, Any] = {}
        provider = CHAT_MODELS.get(node.name)
        name = (
            config.get("modelName")
            or config.get("model")
            or config.get("azureOpenAIApiDeploymentName")
        )
        model = model_for(provider, str(name)) if provider and name else None
        if model:
            settings["model"] = model
        else:
            self.flow.note(
                f"“{node.label}”: Easy Chain couldn't tell which model this is, so the default is used.",
                at=node.at,
            )
        for key, target in (("temperature", "temperature"), ("maxTokens", "max_tokens")):
            value = config.get(key)
            try:
                number = float(value) if value not in (None, "") else None
            except (TypeError, ValueError):
                number = None
            if number is not None and (
                target == "temperature"
                and 0 <= number <= 2
                or target == "max_tokens"
                and number > 0
            ):
                settings[target] = int(number) if target == "max_tokens" else number
        return settings, node

    def _sticky(self, node: Node) -> bool:
        if node.name in ("stickyNote", "stickyNoteAgentflow"):
            text = _text(node.get("note", ""))
            if text:
                self.flow.notes.append(Note(text[:2000], at=node.at))
            self.used.add(node.id)
            return True
        return False

    def _leftovers(self) -> None:
        for node in self.nodes.values():
            if node.id in self.used or self._sticky(node):
                continue
            if node.category in ("Document Loaders", "Text Splitters", "Embeddings"):
                why = (
                    "it filled a document store; in Easy Chain, documents go into a Knowledge Base"
                )
            else:
                why = "Easy Chain has no step for it"
            self.flow.note(f"“{node.label}” ({node.name}) wasn't imported: {why}.", at=node.at)

    # ── chatflows ────────────────────────────────────────────────────────────

    def read(self) -> ImportResult:
        if not self.nodes:
            raise ImportProblem("This Flowise export has no nodes to import.")
        if any(n.name.endswith("Agentflow") for n in self.nodes.values()):
            return self.read_agentflow()
        flow = self.flow
        flow.chat = True
        targets = {e["target"] for e in self.edges}
        sources = {e["source"] for e in self.edges}
        ends = [
            n
            for n in self.nodes.values()
            if n.id in targets and n.id not in sources and n.category in ("Chains", "Agents")
        ] or [n for n in self.nodes.values() if n.category in ("Chains", "Agents")]
        if not ends:
            raise ImportProblem(
                "This Flowise chatflow has no chain or agent to run, so there's nothing to import."
            )
        end = ends[0]
        if len(ends) > 1:
            for other in ends[1:]:
                flow.note(
                    f"Only the first chain was imported; “{other.label}” wasn't.", at=other.at
                )
        self.used.add(end.id)
        before = self._memory(end)
        if end.name in AGENTS:
            last = self._agent(end)
        elif end.name in RETRIEVAL_CHAINS:
            last = self._retrieval(end)
        elif end.name in ("conversationChain", "llmChain"):
            last = self._chain(end)
        else:
            raise ImportProblem(
                f"The chatflow ends with “{end.label}” ({end.name}), which Easy Chain can't import yet. "
                "Chatflows ending with a conversation, LLM, retrieval QA chain or an agent can be."
            )
        chain = [s for s in [*before, *last] if s]
        previous = "input"
        for sid in chain:
            flow.connections.append({"from": previous, "to": sid})
            previous = sid
        flow.connections.append({"from": previous, "to": "output"})
        self._leftovers()
        return flow.result(self._name(), self._description())

    def _name(self) -> str:
        return str(self.data.get("name") or self.name_hint or "Imported Flowise flow")

    def _description(self) -> str:
        return "Imported from Flowise."

    def _memory(self, end: Node) -> list[str]:
        """Steps that look after the chat history before the chain runs."""
        refs = _ref(end.inputs.get("memory"))
        node = self.nodes.get(refs[0]) if refs else None
        if node is None:
            return []
        self.used.add(node.id)
        flow = self.flow
        if node.name == "bufferWindowMemory":
            k = int(float(node.get("k", 4) or 4))
            sid = flow.ids.claim("keep_recent_messages")
            flow.add(
                {
                    "id": sid,
                    "type": "memory",
                    "name": "Keep recent messages",
                    "settings": {"action": "trim", "keep": max(1, min(1000, 2 * k))},
                },
                node.id,
                node.at,
            )
            return [sid]
        if node.name in ("conversationSummaryMemory", "conversationSummaryBufferMemory"):
            settings, _ = self._model(
                _ref(node.inputs.get("model"))[0] if _ref(node.inputs.get("model")) else None
            )
            sid = flow.ids.claim("summarise_chat")
            msettings: dict[str, Any] = {
                "action": "summarise",
                "save_as": flow.field("chat_summary"),
            }
            if settings.get("model"):
                msettings["model"] = settings["model"]
            flow.add(
                {"id": sid, "type": "memory", "name": "Summarise the chat", "settings": msettings},
                node.id,
                node.at,
            )
            return [sid]
        if node.name != "bufferMemory":
            flow.note(
                f"“{node.label}” kept the chat elsewhere; Easy Chain keeps each conversation itself "
                "(its Save Points), so it isn't needed.",
                at=node.at,
            )
        return []

    def _instructions(self, end: Node, system: str, user: str = "", history: bool = True) -> str:
        flow = self.flow
        sid = flow.ids.claim("instructions")
        settings: dict[str, Any] = {"system": system, "save_as": flow.field("prompt")}
        if history:
            settings["history"] = "messages"
        if user:
            settings["user"] = user
        flow.add(
            {"id": sid, "type": "instructions", "name": "Instructions", "settings": settings},
            None,
            end.at,
        )
        return sid

    def _ai(self, end: Node, prompt: str) -> str:
        flow = self.flow
        settings, model = self._model(
            _ref(end.inputs.get("model"))[0] if _ref(end.inputs.get("model")) else None
        )
        if model is None:
            flow.note(
                f"“{end.label}” had no chat model plugged in; the default is used.", at=end.at
            )
        settings["prompt"] = prompt
        settings["save_as"] = "messages"
        sid = flow.ids.claim(model.label if model else "ai_model")
        flow.add(
            {
                "id": sid,
                "type": "ai_model",
                "name": model.label if model else "AI Model",
                "settings": settings,
            },
            None,
            model.at if model else end.at,
        )
        return sid

    def _chain(self, end: Node) -> list[str]:
        flow = self.flow
        if end.name == "conversationChain":
            system = str(end.get("systemMessagePrompt", "") or "")
            prompt_refs = _ref(end.inputs.get("chatPromptTemplate"))
            if prompt_refs:
                template = self.nodes[prompt_refs[0]]
                self.used.add(template.id)
                system = str(template.get("systemMessagePrompt", system) or system)
            if not system:
                system = (
                    "The following is a friendly conversation between a human and an AI. The AI is "
                    "talkative and provides lots of specific details from its context. If the AI "
                    "does not know the answer to a question, it truthfully says it does not know."
                )
            iid = self._instructions(end, _from_flowise_template(system, {}, flow))
            return [*self._latest(), iid, self._ai(end, flow.steps[-1]["settings"]["save_as"])]
        # LLM Chain: its prompt template is the message.
        refs = _ref(end.inputs.get("prompt"))
        template = self.nodes.get(refs[0]) if refs else None
        system, user = "", "{message}"
        if template is not None:
            self.used.add(template.id)
            values = _json(template.get("promptValues", "{}"))
            if template.name == "chatPromptTemplate":
                system = str(template.get("systemMessagePrompt", "") or "")
                user = str(template.get("humanMessagePrompt", "{input}") or "")
            else:
                user = str(template.get("template", "{input}") or "")
            system = _from_flowise_template(system, values, flow)
            user = _from_flowise_template(user, values, flow)
        else:
            flow.note(
                f"“{end.label}” had no prompt template; the chat message is sent as it is.",
                at=end.at,
            )
            flow.latest_message()
        iid = self._instructions(end, system, user, history=False)
        save = flow.steps[-1]["settings"]["save_as"]
        return [*self._latest(), iid, self._ai(end, save)]

    def _latest(self) -> list[str]:
        """The Latest message step, when something needs the chat message as text."""
        flow = self.flow
        if flow.latest is not None and all(c["to"] != flow.latest for c in flow.connections):
            return [flow.latest]
        return []

    def _retriever(
        self, ref: str | None, as_tool: bool = False, description: str = ""
    ) -> str | None:
        node = self.nodes.get(ref or "")
        if node is None:
            return None
        self.used.add(node.id)
        flow = self.flow
        sid = flow.ids.claim(node.label)
        settings: dict[str, Any] = {
            "query": "messages",
            "save_as": flow.field("context"),
            "sources_as": flow.field("sources"),
        }
        top_k = node.get("topK")
        try:
            if top_k not in (None, "") and 1 <= int(float(top_k)) <= 50:
                settings["top_k"] = int(float(top_k))
        except (TypeError, ValueError):
            pass
        step: dict[str, Any] = {
            "id": sid,
            "type": "knowledge_search",
            "name": node.label,
            "settings": settings,
        }
        if as_tool:
            del settings["query"]
            step["description"] = (
                description or "Searches the documents and returns passages to cite."
            )
        flow.add(step, None, node.at)
        flow.note(
            f"“{node.label}” searched a {node.name} store. Put those documents in a Knowledge Base "
            "(Knowledge in the top bar) and pick it in this step.",
            step=sid,
        )
        for edge in self.edges:
            if edge["target"] == node.id:
                self.used.discard(edge["source"])  # the loaders and embeddings get a note
        return sid

    def _retrieval(self, end: Node) -> list[str]:
        flow = self.flow
        refs = _ref(end.inputs.get("vectorStoreRetriever"))
        search = self._retriever(refs[0] if refs else None)
        if search is None:
            flow.note(
                f"“{end.label}” had no retriever plugged in; add a Knowledge Base search.",
                at=end.at,
            )
        context = next(
            (s["settings"]["save_as"] for s in flow.steps if s["id"] == search), "context"
        )
        response = str(end.get("responsePrompt", "") or DEFAULT_RESPONSE_PROMPT)
        system = _from_flowise_template(response, {}, flow).replace(
            "{context}", "{" + context + "}"
        )
        iid = self._instructions(end, system)
        return [
            *([search] if search else []),
            *self._latest(),
            iid,
            self._ai(end, flow.steps[-1]["settings"]["save_as"]),
        ]

    def _agent(self, end: Node) -> list[str]:
        flow = self.flow
        settings, model = self._model(
            _ref(end.inputs.get("model"))[0] if _ref(end.inputs.get("model")) else None
        )
        settings = {k: v for k, v in settings.items() if k in ("model", "temperature")}
        system = str(end.get("systemMessage", "") or end.get("systemMessagePrompt", "") or "")
        if system:
            settings["instructions"] = system
        settings["input"] = "messages"
        settings["save_as"] = "messages"
        tools: list[str] = []
        for ref in _ref(end.inputs.get("tools")):
            tool = self.nodes.get(ref)
            if tool is None:
                continue
            made = self._tool(tool)
            if made:
                tools.append(made)
        if tools:
            settings["tools"] = tools
        sid = flow.ids.claim(end.label)
        flow.add(
            {"id": sid, "type": "agent", "name": end.label, "settings": settings}, end.id, end.at
        )
        # Tools go after the agent in the list of steps.
        flow.steps.sort(key=lambda s: s["id"] in tools)
        return [sid]

    def _tool(self, tool: Node) -> str | None:
        flow = self.flow
        self.used.add(tool.id)
        if tool.name in ("requestsGet", "requestsPost"):
            method = "GET" if tool.name == "requestsGet" else "POST"
            settings: dict[str, Any] = {"method": method, "url": str(tool.get("url", "") or "")}
            headers = _json(tool.get("headers", ""))
            if isinstance(headers, dict) and headers:
                settings["headers"] = {str(k): str(v) for k, v in headers.items()}
            body = tool.get("body")
            if body and method == "POST":
                settings["body"] = body if isinstance(body, str) else json.dumps(body)
            sid = flow.ids.claim(tool.label)
            settings["save_as"] = flow.field(f"{sid}_response")
            description = str(tool.get("description", "") or "")
            flow.add(
                {
                    "id": sid,
                    "type": "http_request",
                    "name": tool.label,
                    "description": one_line(
                        description or f"Sends a {method} request and returns the answer.", 500
                    ),
                    "settings": settings,
                },
                None,
                tool.at,
            )
            return sid
        if tool.name == "retrieverTool":
            refs = _ref(tool.inputs.get("retriever"))
            return self._retriever(
                refs[0] if refs else None,
                as_tool=True,
                description=str(tool.get("description", "") or ""),
            )
        flow.note(
            f"The agent's tool “{tool.label}” ({tool.name}) has no Easy Chain step. Give the agent "
            "a Web request, Code or MCP tool step that does the same."
            + (
                " Its code was JavaScript, which Easy Chain can't run."
                if tool.name == "customTool"
                else ""
            ),
            at=tool.at,
        )
        return None

    # ── Agentflow V2 ─────────────────────────────────────────────────────────

    def read_agentflow(self) -> ImportResult:
        flow = self.flow
        self.outputs: dict[str, str] = {}
        self._exits: dict[str, list[str]] = {}
        mapped = {"start", "llm", "agent", "condition", "http", "humanInput", "directReply"}
        self.leads_on = {
            e["source"]
            for e in self.edges
            if self.nodes[e["target"]].name.removesuffix("Agentflow") in mapped
        }
        for node in self._af_order():
            handler = getattr(self, f"_af_{node.name.removesuffix('Agentflow')}", None)
            if handler is not None:
                self.used.add(node.id)
                handler(node)
        for edge in self.edges:
            source, target = self.nodes[edge["source"]], self.nodes[edge["target"]]
            src = flow.exit.get(source.id)
            dst = flow.entry.get(target.id)
            if not src or not dst:
                continue
            conn: dict[str, Any] = {"from": src, "to": dst}
            exits = self._exits.get(source.id)
            if exits:
                match = re.search(r"-output-(\d+)$", str(edge.get("sourceHandle") or ""))
                index = int(match.group(1)) if match else len(exits) - 1
                conn["exit"] = exits[min(index, len(exits) - 1)]
            flow.connections.append(conn)
        # Steps made of two (Instructions, then the AI Model) are joined inside.
        for comp, first in flow.entry.items():
            last = flow.exit.get(comp)
            if last and last != first:
                flow.connections.append({"from": first, "to": last})
        if flow.latest is not None:
            for conn in flow.connections:
                if conn["from"] == "input":
                    conn["from"] = flow.latest
            flow.connections.insert(0, {"from": "input", "to": flow.latest})
        tools = {t for s in flow.steps for t in (s.get("settings") or {}).get("tools", [])}
        for step in flow.steps:
            sid = step["id"]
            if sid not in tools and not any(c["from"] == sid for c in flow.connections):
                flow.connections.append({"from": sid, "to": "output"})
        self._leftovers()
        return flow.result(self._name(), "Imported from a Flowise Agentflow.")

    def _af_order(self) -> list[Node]:
        """Nodes in the order they run (so a step's output field is known before it is used)."""
        indegree = {nid: 0 for nid in self.nodes}
        for edge in self.edges:
            indegree[edge["target"]] += 1
        ready = [nid for nid, n in indegree.items() if n == 0]
        ready.sort(key=lambda nid: not self.nodes[nid].name.startswith("start"))
        order: list[str] = []
        while ready:
            cur = ready.pop(0)
            order.append(cur)
            for edge in self.edges:
                if edge["source"] == cur:
                    indegree[edge["target"]] -= 1
                    if indegree[edge["target"]] == 0:
                        ready.append(edge["target"])
        order += [nid for nid in self.nodes if nid not in order]
        return [self.nodes[nid] for nid in order]

    def _reply_field(self, node: Node, sid: str) -> str:
        """A step at the end of a chat replies in the chat; others keep their output."""
        if self.flow.chat and node.id not in self.leads_on:
            return "messages"
        return self.flow.field(f"{sid}_output")

    def _var(self, text: str) -> str:
        """Agentflow {{ variables }} as Flow Data placeholders."""
        flow = self.flow

        def swap(match: re.Match[str]) -> str:
            name = match.group(1).strip()
            if name in ("question", "$question"):
                return "{" + (flow.latest_message() if flow.chat else "question") + "}"
            if name.startswith("$form."):
                return "{" + ident(name[6:], "field") + "}"
            if name.startswith("$flow.state."):
                return "{" + ident(name[12:], "field") + "}"
            if name in self.outputs:
                return "{" + self.outputs[name] + "}"
            return "{" + ident(name, "field") + "}"

        return re.sub(r"\{\{\s*([^}]+?)\s*\}\}", swap, text)

    def _af_start(self, node: Node) -> None:
        flow = self.flow
        flow.entry[node.id] = flow.exit[node.id] = "input"
        if node.at:
            flow.positions["input"] = {"x": node.at[0], "y": node.at[1]}
        if node.get("startInputType", "chatInput") == "formInput":
            for item in node.get("formInputTypes", []) or []:
                if not isinstance(item, dict):
                    continue
                entry: dict[str, Any] = {
                    "name": ident(item.get("name") or item.get("label") or "field", "field")
                }
                kind = {"number": "number", "boolean": "yes_no"}.get(str(item.get("type")))
                if kind:
                    entry["type"] = kind
                if item.get("label"):
                    entry["description"] = str(item["label"])
                flow.input_fields.append(entry)
        else:
            flow.chat = True
            if flow.latest is not None:
                flow.entry[node.id] = "input"
        for item in node.get("startState", []) or []:
            if isinstance(item, dict) and item.get("key"):
                name = ident(item["key"], "field")
                flow.data[name] = {"name": name, "description": "Flow state (from Flowise)."}

    def _messages(self, node: Node, key: str) -> tuple[str, str]:
        system: list[str] = []
        user: list[str] = []
        for msg in node.get(key, []) or []:
            if not isinstance(msg, dict):
                continue
            text = self._var(_text(msg.get("content")))
            (system if msg.get("role") in ("system", "developer") else user).append(text)
        return "\n\n".join(system), "\n\n".join(user)

    def _af_model(self, node: Node, prefix: str) -> dict[str, Any]:
        provider = CHAT_MODELS.get(str(node.get(f"{prefix}Model", "") or ""))
        config = node.get(f"{prefix}ModelConfig", {}) or {}
        settings: dict[str, Any] = {}
        name = config.get("modelName") or config.get("model")
        model = model_for(provider, str(name)) if provider and name else None
        if model:
            settings["model"] = model
        else:
            self.flow.note(
                f"“{node.label}”: its model couldn't be read, so the default is used.", at=node.at
            )
        temperature = config.get("temperature")
        try:
            if temperature not in (None, "") and 0 <= float(temperature) <= 2:
                settings["temperature"] = float(temperature)
        except (TypeError, ValueError):
            pass
        return settings

    def _af_llm(self, node: Node) -> None:
        flow = self.flow
        system, user = self._messages(node, "llmMessages")
        memory = node.get("llmEnableMemory", True) not in (False, "false")
        iid = flow.ids.claim(f"{node.label} instructions")
        isettings: dict[str, Any] = {"system": system, "save_as": flow.field(f"{iid}_prompt")}
        if flow.chat and memory:
            isettings["history"] = "messages"
        if user:
            isettings["user"] = user
        elif flow.chat and not memory:
            isettings["user"] = "{" + flow.latest_message() + "}"
        elif not flow.chat:
            isettings["user"] = " ".join("{" + f["name"] + "}" for f in flow.input_fields)
        flow.add(
            {
                "id": iid,
                "type": "instructions",
                "name": f"{node.label}: instructions",
                "settings": isettings,
            },
            node.id,
            None,
            exit=False,
        )
        settings = self._af_model(node, "llm")
        settings["prompt"] = isettings["save_as"]
        sid = flow.ids.claim(node.label)
        settings["save_as"] = self._reply_field(node, sid)
        flow.add(
            {"id": sid, "type": "ai_model", "name": node.label, "settings": settings},
            node.id,
            node.at,
            entry=False,
        )
        self.outputs[node.id] = settings["save_as"]

    def _af_agent(self, node: Node) -> None:
        flow = self.flow
        settings = self._af_model(node, "agent")
        system, _ = self._messages(node, "agentMessages")
        if system:
            settings["instructions"] = system
        if flow.chat:
            settings["input"] = "messages"
        sid = flow.ids.claim(node.label)
        settings["save_as"] = self._reply_field(node, sid)
        tools: list[str] = []
        for item in node.get("agentTools", []) or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("agentSelectedTool") or "")
            config = item.get("agentSelectedToolConfig") or {}
            label = {"requestsGet": "Requests Get", "requestsPost": "Requests Post"}.get(name, name)
            fake = Node(
                {
                    "id": f"{node.id}_{name}",
                    "position": None,
                    "data": {"name": name, "label": label, "inputs": config},
                }
            )
            made = self._tool(fake) if name in ("requestsGet", "requestsPost") else None
            if made:
                tools.append(made)
            else:
                flow.note(
                    f"“{node.label}”'s tool {name} has no Easy Chain step; add one and give it to the agent.",
                    at=node.at,
                )
        if tools:
            settings["tools"] = tools
        flow.add(
            {"id": sid, "type": "agent", "name": node.label, "settings": settings}, node.id, node.at
        )
        self.outputs[node.id] = settings["save_as"]

    def _af_condition(self, node: Node) -> None:
        flow = self.flow
        exits: list[dict[str, Any]] = []
        for n, cond in enumerate(node.get("conditions", []) or [], start=1):
            if not isinstance(cond, dict):
                continue
            label = f"Condition {n}"
            field = self._var(_text(cond.get("value1"))).strip().strip("{}")
            op = CONDITIONS.get(str(cond.get("operation") or ""))
            if cond.get("type") == "number" and cond.get("operation") in (
                "largerEqual",
                "smallerEqual",
            ):
                sign = ">=" if cond["operation"] == "largerEqual" else "<="
                exits.append(
                    {
                        "label": label,
                        "when": {
                            "expression": f"float({ident(field, 'field')} or 0) {sign} {float(cond.get('value2') or 0)}"
                        },
                    }
                )
                continue
            if op and field and re.fullmatch(r"[a-z][a-z0-9_]*", field):
                when: dict[str, Any] = {"field": field, "op": op}
                if op not in ("is_empty", "is_not_empty"):
                    when["value"] = cond.get("value2")
                exits.append({"label": label, "when": when})
            else:
                exits.append({"label": label})
                flow.note(
                    f"“{node.label}”: condition {n} couldn't be read; set its rule.", at=node.at
                )
        sid = flow.ids.claim(node.label)
        flow.add(
            {
                "id": sid,
                "type": "decision",
                "name": node.label,
                "settings": {"exits": exits, "otherwise": "Else"},
            },
            node.id,
            node.at,
        )
        self._exits[node.id] = [e["label"] for e in exits] + ["Else"]

    def _af_http(self, node: Node) -> None:
        flow = self.flow
        settings: dict[str, Any] = {"url": self._var(str(node.get("url", "") or ""))}
        method = str(node.get("method", "GET") or "GET").upper()
        if method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            settings["method"] = method
        headers = node.get("headers", []) or []
        if isinstance(headers, list):
            pairs = {
                str(h.get("key")): self._var(str(h.get("value", "")))
                for h in headers
                if isinstance(h, dict) and h.get("key")
            }
            if pairs:
                settings["headers"] = pairs
        body = node.get("body")
        if body:
            settings["body"] = self._var(body if isinstance(body, str) else json.dumps(body))
        if str(node.get("responseType", "") or "").lower() == "json":
            settings["response"] = "json"
        sid = flow.ids.claim(node.label)
        settings["save_as"] = flow.field(f"{sid}_response")
        flow.add(
            {"id": sid, "type": "http_request", "name": node.label, "settings": settings},
            node.id,
            node.at,
        )
        self.outputs[node.id] = settings["save_as"]

    def _af_humanInput(self, node: Node) -> None:
        flow = self.flow
        question = (
            self._var(_text(node.get("humanInputDescription", "") or ""))
            or "Please review and approve."
        )
        sid = flow.ids.claim(node.label)
        flow.add(
            {
                "id": sid,
                "type": "ask_human",
                "name": node.label,
                "settings": {"kind": "approve", "question": question},
            },
            node.id,
            node.at,
        )
        self._exits[node.id] = ["Approved", "Rejected"]

    def _af_directReply(self, node: Node) -> None:
        flow = self.flow
        text = self._var(_text(node.get("directReplyMessage", "") or ""))
        sid = flow.ids.claim(node.label)
        if flow.chat:
            code = (
                "def run(data):\n"
                '    """Reply with a fixed message (placeholders are filled from Flow Data)."""\n'
                f"    text = {json.dumps(text, ensure_ascii=False)}.format_map({{k: v for k, v in data.items() if isinstance(v, (str, int, float))}})\n"
                '    return {"messages": [{"role": "assistant", "content": text}]}\n'
            )
            step = {"id": sid, "type": "code", "name": node.label, "settings": {"code": code}}
        else:
            step = {
                "id": sid,
                "type": "jump",
                "name": node.label,
                "settings": {"updates": [{"field": flow.field("reply"), "value": text}]},
            }
            flow.output_fields.append(step["settings"]["updates"][0]["field"])
        flow.add(step, node.id, node.at)

    def _af_customFunction(self, node: Node) -> None:
        self.flow.note(
            f"“{node.label}” ran a JavaScript function, which Easy Chain can't run. Write it again "
            "as a Code step (Python) where it was.",
            at=node.at,
        )


def _json(value: Any) -> Any:
    if isinstance(value, dict | list):
        return value
    try:
        return json.loads(value) if isinstance(value, str) and value.strip() else {}
    except ValueError:
        return {}


def _from_flowise_template(text: str, values: dict[str, Any], flow: Flow) -> str:
    """A Flowise prompt template as Easy Chain text: a variable filled with the chat message
    ({{question}}) becomes {message}; one with a fixed value is written in."""

    def swap(match: re.Match[str]) -> str:
        var = match.group(1)
        value = values.get(var) if isinstance(values, dict) else None
        if value is None and var in ("question", "input", "query"):
            return "{" + flow.latest_message() + "}"
        if isinstance(value, str) and re.fullmatch(
            r"\{\{\s*(question|input)\s*\}\}", value.strip()
        ):
            return "{" + flow.latest_message() + "}"
        if isinstance(value, str | int | float) and not str(value).startswith("{{"):
            return str(value)
        return "{" + ident(var, "field") + "}"

    return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", swap, text)


def import_flowise(data: Any, name: str | None = None) -> ImportResult:
    if not isinstance(data, dict):
        raise ImportProblem("This isn't a Flowise export.")
    return FlowiseReader(data, name).read()
