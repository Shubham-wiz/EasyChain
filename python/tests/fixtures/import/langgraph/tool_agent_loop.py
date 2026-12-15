"""Weather helper

The model-and-tools loop from the LangGraph quickstart: a chat model with tools bound,
a ToolNode, and tools_condition to go round until the model answers.
(Written for the import tests, in the shape of the LangGraph tutorials.)
"""

from langchain_anthropic import ChatAnthropic
from langchain_core.messages import SystemMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

SYSTEM = "You are a helpful weather assistant. Use the tools to look things up."


@tool
def get_weather(city: str) -> str:
    """Get the current weather for a city.

    Args:
        city: The name of the city, e.g. Paris
    """
    if city.lower() in ("sf", "san francisco"):
        return "It's 60 degrees and foggy."
    return "It's 90 degrees and sunny."


@tool
def get_coolest_cities() -> str:
    """List the coolest cities to visit."""
    return "nyc, sf"


tools = [get_weather, get_coolest_cities]
llm = ChatAnthropic(model="claude-3-5-haiku-latest", temperature=0)
llm_with_tools = llm.bind_tools(tools)


def call_model(state: MessagesState):
    response = llm_with_tools.invoke([SystemMessage(content=SYSTEM)] + state["messages"])
    return {"messages": [response]}


builder = StateGraph(MessagesState)
builder.add_node("agent", call_model)
builder.add_node("tools", ToolNode(tools))
builder.add_edge(START, "agent")
builder.add_conditional_edges("agent", tools_condition)
builder.add_edge("tools", "agent")
graph = builder.compile()
