"""One embeddings client per API key, reused across requests.

A new OpenAIEmbeddings per call opened a new HTTPS connection (DNS, TCP and TLS) for every
memory, document and tool search. Reusing the client keeps the connection warm. The timeout
bounds a stalled request: OpenAI's default is ten minutes, and searches would wait on it.
"""
from __future__ import annotations

from functools import lru_cache

from langchain_openai import OpenAIEmbeddings

from app.config import get_settings

EMBEDDING_TIMEOUT_SECONDS = 10
EMBEDDING_MAX_RETRIES = 1


@lru_cache(maxsize=128)
def _cached(model: str, api_key: str) -> OpenAIEmbeddings:
    return OpenAIEmbeddings(
        model=model, api_key=api_key, timeout=EMBEDDING_TIMEOUT_SECONDS, max_retries=EMBEDDING_MAX_RETRIES,
    )


def get_embeddings(api_key: str) -> OpenAIEmbeddings:
    return _cached(get_settings().embedding_model, api_key)
