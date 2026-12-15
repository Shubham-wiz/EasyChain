# Importing flows

Bring a flow you built somewhere else into Easy Chain: **LangGraph Python code** (including
the code Easy Chain exports), a **Langflow** export or a **Flowise** export. The file is only
read: nothing in it runs, not even its imports. What maps onto steps becomes steps; anything
that doesn't becomes a **note on the canvas**, next to where that part was, saying what it
was and why it wasn't imported.

## In the app

On the Home page, choose **Import a flow** (Editors and Owners):

1. **Choose a file** (`.py`, `.json` or `.flow.yaml`), or paste the code or the export.
2. Easy Chain reads it and shows what it becomes: where it came from, its steps, what
   didn't map, and anything to fix before it runs (for example "Pick the Knowledge Base to
   search").
3. Give it a name and choose **Import and open**. The flow is saved in the workspace you are
   in and opens in the editor, with the notes on the canvas.

Nothing is saved until you import, and the original file is never changed.

## On the command line

```bash
easychain import graph.py -o my-flow.flow.yaml      # write the flow file
easychain import langflow-export.json               # print the flow (YAML), notes on stderr
easychain import flowise.json --format flowise -o support.flow.yaml --force
```

It says what it imported, lists the notes, and lists any problems to fix (the same checks as
`easychain validate`). It won't overwrite a file unless you add `--force`.

## The API

| Endpoint | Least role | What it does |
|---|---|---|
| `POST /api/import/preview` | Editor | Reads a file and answers with what it becomes; saves nothing. |
| `POST /api/import` | Editor | Reads a file and saves it as a new flow in the request's workspace (`X-EasyChain-Workspace`). Answers 201 with the flow's `id`. Recorded in the audit log as `flow.import`. |
| `GET /api/import/formats` | Viewer | The formats it can read. |

Both `POST` routes take JSON, `{"text": "...", "filename": "graph.py", "name": "My flow"}`
(`filename` helps tell the format; `name` renames the flow; `format` forces one of `easychain`,
`langgraph`, `langflow`, `flowise`, `flow_spec`), or a multipart upload with a `file` field.
They answer:

```json
{
  "format": "langflow",
  "format_label": "Langflow export (JSON)",
  "name": "Basic Prompting",
  "spec": {"version": 1, "name": "Basic Prompting", "steps": ["…"]},
  "notes": ["“Calculator” (CalculatorComponent) has no Easy Chain step, so it was left out. …"],
  "steps": 4,
  "step_types": {"input": 1, "instructions": 1, "ai_model": 1, "output": 1},
  "problems": [{"level": "error", "message": "Pick the Knowledge Base to search.", "step": "astra_db"}]
}
```

A file that can't be imported gets a 422 with a `message` that says why and what to do
instead. Files over 2 MB are refused.

```bash
curl -X POST http://127.0.0.1:8000/api/import -F file=@graph.py
```

## LangGraph Python

Easy Chain reads the code's syntax tree (Python's `ast`), finds the `StateGraph(...)`
builder and its `add_node`, `add_edge`, `add_conditional_edges`, `add_sequence`,
`set_entry_point` and `set_finish_point` calls, wherever they are (at the top of the file or
inside a `build_graph()` function). A file with only a prebuilt agent
(`agent = create_react_agent(...)`) is imported as a chat with that agent.

| In the code | Becomes |
|---|---|
| The state class: a `TypedDict`, a Pydantic model, a dataclass, or `MessagesState` | Flow Data. Types come from the annotations; `Annotated[list, add_messages]` is a chat's messages, `operator.add` the *append* (or *add*) rule, and your own reducer function a *custom* rule. Field comments and `Field(description=...)` become descriptions. |
| The input and output schemas (`input_schema=`, `output_schema=`) | The Input step's fields and what the Output step returns. Without them, the Input asks for what the steps read before anything sets it, and a run returns all its data (as the graph did). A state with `messages` makes it a chat. |
| A node that fills a prompt template and calls a chat model (`prompt \| llm`, `prompt \| llm \| StrOutputParser()`, `ChatPromptTemplate.from_messages`, `from_template`) | **Instructions** (the template's messages, with its `{variables}` renamed to the Flow Data fields the code fills them from) and an **AI Model** step |
| A node that calls a model with messages it builds (`SystemMessage`, `("system", …)`, f-strings over the state) or with the state's messages | **Instructions** and an **AI Model** step, or just an AI Model step that reads the messages |
| `ChatOpenAI(model=...)`, `ChatAnthropic`, `ChatOllama`, `ChatGoogleGenerativeAI` and the other LangChain chat models, `init_chat_model(...)` | The step's model (`provider:model`) and its temperature, token limit, time limit, retries and endpoint. A key written into the code is never imported (a note says so); `os.environ["X"]` becomes the step's key setting. |
| `.with_structured_output(SomeModel)` | The AI Model's reply format, from the Pydantic class's fields (text, numbers, yes/no, choices from `Literal`, lists and nested objects) |
| `create_react_agent(...)`, `create_agent(...)` (as a node or run by one) | An **Agent** step with its model, prompt and reply format |
| The hand-written loop: a model with `bind_tools(tools)`, a `ToolNode`, and `tools_condition` (or your own router) | One **Agent** step (the agent calls its tools itself); a note says so |
| `@tool` functions an agent uses | **Code** steps the agent uses as tools: the function is kept as it is and called from `run(data)`; its docstring describes the tool and its `Args:` describe the arguments |
| A node that waits for a person with `interrupt("question")` | **Ask a Human** (a typed answer) |
| `add_conditional_edges(source, router, path_map)` | A **Decision** after the source step. Simple rules in the router (`if state["x"] == "y": return "a"`) become the Decision's rules; anything else, and the router runs as a **Code** step whose answer the Decision follows. |
| `add_edge(["a", "b"], "c")` | Connections from both, with *Wait for all branches* on `c` |
| `retry_policy=`, `cache_policy=`, `defer=True` on `add_node` | The step's retries, reuse of results, and *wait for all* |
| Any other node | A **Code** step with the function's source, renamed `run`, and everything it uses from the file (imports, constants, helper functions, classes). Packages it imports go in its packages; it is allowed the internet if it calls a model or a web address. |

What becomes a note:

- `Send(...)` fan-out (map-reduce): use a **For Each** step there.
- A node that returns `Command(goto=...)`: add a **Jump** or a **Decision** after it.
- A node that is another compiled graph: a **Sub-flow** step; import that graph on its own
  and pick it there. A file that builds several graphs imports the main one.
- `interrupt_before` / `interrupt_after`: add an **Ask a Human** step there, or set a
  breakpoint when you run it.
- A tool or prompt that isn't in the file (a community tool, `hub.pull(...)`), a jinja2
  template, a node that calls a model inside other code (it stays a Code step).
- Names the flow's own code uses (`END`, `init_chat_model`, a step's id…) are renamed in Code
  steps so nothing clashes; a Pydantic state's `state.x` becomes `state["x"]`, since Code
  steps get Flow Data as a dict.

### Easy Chain's own exports

Python that Easy Chain exported comes back as the flow it was made from. Each step's
function starts with a title like `AI Model · Summarise`, so the step's type and name are
known, and its settings are read from the code that step type writes. Easy Chain then
compiles what it read and compares it with the file:

- **Round trip.** Importing the export of every template gives the same steps, connections
  and settings, and compiling the imported flow gives exactly the same code (a test checks
  this for all of them). What the code doesn't carry can't come back: canvas positions and
  notes, Test Sets, descriptions of steps that aren't tools, the names of a Jump's exits (the
  code keeps where each goes; they are named "Go to …"), whether a step names "what the
  previous step saved" or leaves it empty, a description's line breaks, and a Code step's
  JavaScript version (the Python has none; the [LangGraph.js export](export-js.md) asks for
  it again, with a starter).
- **Changed by hand.** If you changed a step's code after exporting it, that step becomes a
  Code step running your code (with a note), and the rest are read as before. If the file no
  longer reads like an Easy Chain export at all, it is read as LangGraph code, with a note.
- **Another version.** A file exported by another Easy Chain version is read the same way; if
  some code reads back differently, a note lists those parts to check.

Sub-flows were part of the export: import each of those flows too, then pick it in its
Sub-flow step.

## Langflow

Exports from Langflow 1.x (the JSON from **Export**; a folder export imports its first flow).
Langflow wires each component's outputs into other components' inputs; Easy Chain connects
the steps in the order they run and keeps the values in Flow Data, so wires become
connections, and a connection already implied by a longer path is left out.

| Langflow component | Becomes |
|---|---|
| Chat Input | A chat Input step (when a prompt or a rule needs the message's text, a small **Latest message** Code step saves it as `message`) |
| Text Input | A form Input field |
| Chat Output, Text Output | The Output step |
| Prompt | **Instructions**; each `{variable}` is the field the wire into it brings, and a variable with a fixed value is written in |
| OpenAI, Anthropic, Ollama, Google, Groq, Mistral, Azure OpenAI, DeepSeek, xAI, Bedrock, Vertex AI and the generic Language Model | An **AI Model** step, with its model and temperature; a system message (or a Prompt wired into it) becomes the Instructions' role and rules |
| Agent | An **Agent** step with its model, instructions and the tools wired into it |
| API Request | A **Web request** step (or an agent's Web request tool) |
| If-Else (Conditional Router) | A **Decision** with the rule (equals, contains, starts with, ends with, regex, more or less than) and *True* / *False* exits |
| Message History (Memory) | The chat history in the Instructions |
| Vector stores (Astra DB, Chroma, Pinecone, Qdrant…) | A **Knowledge Base search** step (or tool), with a note: put the documents in a Knowledge Base and pick it |
| Parse Data and other converters | Passed over |
| Langflow's own notes | Notes on the canvas |

Becomes a note: the loaders, splitters and embeddings that filled a vector store (documents
go into a Knowledge Base in Easy Chain), tools Easy Chain has no step for (Calculator,
search APIs), and any other component. A key typed into a component is never imported.

## Flowise

**Chatflows** (Export Chatflow, Flowise 1.x to 3.x) are built from parts plugged into a chain
or an agent at the end. They import as chats:

| Flowise node | Becomes |
|---|---|
| Conversation Chain | **Instructions** (its system message, with the chat history) and an **AI Model** |
| LLM Chain | **Instructions** from its prompt template (`{question}` is the chat message) and an **AI Model** |
| Conversational Retrieval QA Chain, Retrieval QA Chain | A **Knowledge Base search** step (with a note to set up the Knowledge Base), **Instructions** with the passages, and an **AI Model** |
| Tool Agent, OpenAI Tool / Function Agent, Conversational Agent, ReAct agents | An **Agent** step with the chat model and system message |
| Requests Get / Requests Post tools | **Web request** tools |
| Retriever Tool | A **Knowledge Base search** tool |
| Chat models (ChatOpenAI, ChatAnthropic, ChatOllama, Google, Azure, Groq, Mistral, Bedrock…) | The step's model and temperature |
| Buffer Window Memory | A **Memory** step that keeps the latest messages (k back-and-forths) |
| Conversation Summary Memory | A **Memory** step that summarises older messages |
| Other memories | The chat history (Easy Chain keeps each conversation itself) |
| Sticky notes | Notes on the canvas |

**Agentflows (V2)** are steps already, joined in the order they run:

| Agentflow node | Becomes |
|---|---|
| Start | The Input step: a chat, or the form's fields; its flow state becomes Flow Data |
| LLM | **Instructions** and an **AI Model** step; `{{ question }}`, `{{ $form.x }}` and `{{ llmAgentflow_0 }}` become `{message}`, `{x}` and that step's output |
| Agent | An **Agent** step (Requests Get / Post tools become Web request tools) |
| Condition | A **Decision** with a rule per condition and an *Else* exit |
| HTTP | A **Web request** step |
| Human Input | **Ask a Human** (*Approved* / *Rejected*) |
| Direct Reply | A step that replies with the message |

Becomes a note: custom tools and Custom Function nodes (their code is JavaScript, which Easy
Chain can't run), document loaders, splitters and embeddings, and other nodes.

## After importing

- Look at the notes on the canvas and do what they say; delete each when it's done.
- Open the **Problems** list: imported flows often need a Knowledge Base picked or a key
  added in Settings.
- Run it with the stand-in AI first (no key needed) to see the steps light up in order.
- Code steps run in the sandbox: check the packages and *Let it use the internet* settings
  of any that call models or web addresses.
