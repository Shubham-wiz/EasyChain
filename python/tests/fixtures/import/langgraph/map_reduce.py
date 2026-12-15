"""Joke generator

Map-reduce with Send and a Pydantic state: the parts Easy Chain can't draw become notes.
(Written for the import tests, after the LangGraph map-reduce how-to.)
"""

import operator
from typing import Annotated

from langchain.chat_models import init_chat_model
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from pydantic import BaseModel

model = init_chat_model("gpt-4o-mini", temperature=0.7)


class OverallState(BaseModel):
    topic: str = ""
    subjects: list[str] = []
    jokes: Annotated[list[str], operator.add] = []
    best_selected_joke: str = ""


def generate_topics(state: OverallState):
    response = model.invoke(f"Give three subjects related to {state.topic}, one per line.")
    return {"subjects": response.content.splitlines()[:3]}


def generate_joke(state: dict):
    response = model.invoke(f"Write a joke about {state['subject']}")
    return {"jokes": [response.content]}


def continue_to_jokes(state: OverallState):
    return [Send("generate_joke", {"subject": s}) for s in state.subjects]


def best_joke(state: OverallState):
    best = max(state.jokes, key=len) if state.jokes else ""
    return {"best_selected_joke": best}


graph = StateGraph(OverallState)
graph.add_node("generate_topics", generate_topics)
graph.add_node("generate_joke", generate_joke)
graph.add_node("best_joke", best_joke)
graph.add_edge(START, "generate_topics")
graph.add_conditional_edges("generate_topics", continue_to_jokes, ["generate_joke"])
graph.add_edge("generate_joke", "best_joke")
graph.add_edge("best_joke", END)
app = graph.compile(checkpointer=InMemorySaver(), interrupt_before=["best_joke"])
