"""Support triage

Sorts a customer message, drafts a reply with a prompt template, and asks a person to
check urgent ones. (Written for the import tests, in the common LangGraph shape: a
TypedDict state, prompt | model chains, a router function and interrupt.)
"""

from typing import Literal

from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel, Field
from typing_extensions import TypedDict


class SupportState(TypedDict):
    message: str  # What the customer wrote
    category: str
    urgency: str
    draft: str
    reviewer_note: str
    word_count: int


class Triage(BaseModel):
    """How a message is sorted."""

    category: Literal["billing", "orders", "other"] = Field(description="What it is about")
    urgency: Literal["urgent", "normal"] = Field(description="Urgent when money is at stake")


llm = ChatOpenAI(model="gpt-4o-mini", temperature=0)

draft_prompt = ChatPromptTemplate.from_messages(
    [
        ("system", "You write short, friendly replies for a web shop's support team."),
        ("human", "Write a reply to this {category} message:\n\n{text}"),
    ]
)
draft_chain = draft_prompt | llm | StrOutputParser()


def classify(state: SupportState):
    """Sort the message."""
    result = llm.with_structured_output(Triage).invoke(
        f"Sort this support message: {state['message']}"
    )
    return {"category": result.category, "urgency": result.urgency}


def write_draft(state: SupportState):
    """Draft a reply."""
    reply = draft_chain.invoke({"category": state["category"], "text": state["message"]})
    return {"draft": reply}


def count_words(state: SupportState):
    # Plain Python: becomes a Code step.
    words = len(state["draft"].split())
    return {"word_count": words}


def human_review(state: SupportState):
    """A person checks urgent replies."""
    note = interrupt(f"This message is urgent. Check the reply: {state['draft']}")
    return {"reviewer_note": note}


def route_by_urgency(state: SupportState) -> Literal["human_review", "__end__"]:
    if state["urgency"] == "urgent":
        return "human_review"
    return END


builder = StateGraph(SupportState)
builder.add_node("classify", classify)
builder.add_node("write_draft", write_draft)
builder.add_node("count_words", count_words)
builder.add_node("human_review", human_review)
builder.add_edge(START, "classify")
builder.add_edge("classify", "write_draft")
builder.add_edge("write_draft", "count_words")
builder.add_conditional_edges(
    "count_words", route_by_urgency, {"human_review": "human_review", END: END}
)
builder.add_edge("human_review", END)
graph = builder.compile()
