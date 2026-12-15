# Import fixtures

Files from other tools that `tests/test_import.py` and `tests/test_import_api.py` import, and
the Playwright journey `apps/web/e2e/import.spec.ts` uploads. None of them is run by the tests
as a program: the importer only reads them (the LangGraph files are never imported or
executed; `tests/fixtures` is also left out of ruff, since they are other people's code).

They were written for these tests by hand, from the export formats as those tools write them,
kept small but in the real shape: the same keys, nesting, ids, handles and positions. Long
values that don't matter to an import (a component's Python source in Langflow, credentials
lists in Flowise) are shortened or left out.

| File | Format and version | What it shows |
|---|---|---|
| `langgraph/tool_agent_loop.py` | LangGraph 1.x Python (`MessagesState`, `ToolNode`, `tools_condition`), in the shape of the LangGraph quickstart | The model-and-tools loop becomes one Agent; `@tool` functions become Code tools |
| `langgraph/prebuilt_agent.py` | `langgraph.prebuilt.create_react_agent` with a string model, as in its docs | A file with only a prebuilt agent; a community tool becomes a note |
| `langgraph/support_router.py` | A `TypedDict` state, `prompt \| llm \| StrOutputParser()`, `with_structured_output`, a router function and `interrupt` | Instructions + AI Model, a reply format, a Decision with a rule, Ask a Human, a Code step; it runs with the stand-in AI |
| `langgraph/map_reduce.py` | A Pydantic state, `Send` map-reduce and `interrupt_before`, after the LangGraph map-reduce how-to | What becomes notes; Code steps from a Pydantic state |
| `langflow/basic_prompting.json` | Langflow 1.1.1 (`last_tested_version`), the "Basic Prompting" starter: Chat Input, Prompt (into the model's system message), OpenAI, Chat Output, and a note | Langflow's edge handles (with `œ` for quotes) and template values |
| `langflow/rag_router_agent.json` | Langflow 1.2.0: If-Else (Conditional Router), Astra DB with File, Split Text and OpenAI Embeddings, Parse Data, Prompt, Anthropic, Agent with API Request and Calculator tools | Routing, a vector store as Knowledge Base search, ingestion as notes, tools, a typed key that is never imported |
| `flowise/conversational_rag.json` | Flowise 2.x chatflow ("Export Chatflow"): Conversational Retrieval QA Chain, ChatOpenAI, In-Memory Vector Store, Pdf File, Recursive Character Text Splitter, OpenAI Embeddings, Buffer Window Memory, a sticky note | `{{node.data.instance}}` references, retrieval and memory |
| `flowise/tool_agent.json` | Flowise 2.x chatflow: Tool Agent with ChatAnthropic, Buffer Memory, and Requests Get, Calculator and Custom Tool tools | An agent with a Web request tool; JavaScript tools as notes |
| `flowise/agentflow_v2.json` | Flowise 3.x Agentflow V2: Start, LLM, Condition, HTTP, Human Input, Direct Reply, Agent, Custom Function, Sticky Note | Control-flow nodes, `{{ variables }}` and HTML message text |
