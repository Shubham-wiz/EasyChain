"""Research agent

A prebuilt ReAct agent with two tools, one of them from LangChain's community package.
(Written for the import tests, in the shape of the create_react_agent docs.)
"""

import httpx
from langchain_community.tools.tavily_search import TavilySearchResults
from langgraph.prebuilt import create_react_agent


def fetch_page(url: str) -> str:
    """Read a web page and return its first 2,000 characters.

    Args:
        url: The address of the page, starting with https://
    """
    response = httpx.get(url, timeout=20, follow_redirects=True)
    response.raise_for_status()
    return response.text[:2000]


search = TavilySearchResults(max_results=3)

agent = create_react_agent(
    "openai:gpt-4o-mini",
    tools=[fetch_page, search],
    prompt="You are a careful researcher. Read the pages you are given and cite them.",
)
