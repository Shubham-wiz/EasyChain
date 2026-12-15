"""The npm packages a LangGraph.js export depends on, pinned exactly.

Like ``python/pyproject.toml`` for the Python side: LangGraph.js, LangChain.js and the provider
packages are pinned to versions that were checked together (every template's Test Set passes
on them). Upgrade them deliberately: change a pin here, run ``easychain test --target js`` on
the templates, then ``pnpm golden``.
"""

from __future__ import annotations

# The core: every export has these.
CORE = {
    "@langchain/core": "1.5.5",
    "@langchain/langgraph": "1.8.1",
    "langchain": "1.6.12",
    "zod": "4.6.7",
}

# Only when a step needs them.
OPTIONAL = {
    "deepagents": "1.17.3",
    "pg": "8.23.1",
}

# For building and type-checking the project.
DEV = {
    "typescript": "5.9.3",
    "@types/node": "22.20.8",
}
DEV_OPTIONAL = {
    "@types/pg": "8.23.1",
}

# Easy Chain provider id -> (initChatModel's provider id, its npm package and version).
# Providers missing here have no LangGraph.js chat model, so a check stops the export.
JS_PROVIDERS: dict[str, tuple[str, str, str]] = {
    "openai": ("openai", "@langchain/openai", "1.8.8"),
    "azure_openai": ("azure_openai", "@langchain/openai", "1.8.8"),
    "anthropic": ("anthropic", "@langchain/anthropic", "1.6.9"),
    "ollama": ("ollama", "@langchain/ollama", "1.3.2"),
    "google_genai": ("google-genai", "@langchain/google-genai", "2.3.10"),
    "google_vertexai": ("google-vertexai", "@langchain/google-vertexai", "2.3.10"),
    "bedrock_converse": ("bedrock", "@langchain/aws", "1.5.5"),
    "mistralai": ("mistralai", "@langchain/mistralai", "1.2.2"),
    "groq": ("groq", "@langchain/groq", "1.3.4"),
    "fireworks": ("fireworks", "@langchain/fireworks", "0.2.29"),
    "together": ("together", "@langchain/together-ai", "0.2.29"),
    "deepseek": ("deepseek", "@langchain/deepseek", "1.1.30"),
    "xai": ("xai", "@langchain/xai", "1.5.11"),
}

# Embedding models a Knowledge Base can be built with, in LangGraph.js: Easy Chain provider id
# -> (the class, its npm package).
JS_EMBEDDINGS: dict[str, tuple[str, str]] = {
    "openai": ("OpenAIEmbeddings", "@langchain/openai"),
    "ollama": ("OllamaEmbeddings", "@langchain/ollama"),
}

# The stand-in AI in `easychain test --target js` talks to Easy Chain's fake OpenAI server.
STAND_IN_PACKAGE = ("@langchain/openai", "1.8.8")

NODE_ENGINE = ">=22"


def version_of(package: str) -> str:
    """The pinned version of any package an export may use."""
    for table in (CORE, OPTIONAL, DEV, DEV_OPTIONAL):
        if package in table:
            return table[package]
    for _, name, version in JS_PROVIDERS.values():
        if name == package:
            return version
    raise KeyError(package)
