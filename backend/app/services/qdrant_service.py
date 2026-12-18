from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any, Sequence
from urllib.parse import urlparse

from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


@lru_cache(maxsize=1)
def get_qdrant_client() -> QdrantClient:
    if not settings.qdrant_url:
        raise RuntimeError("QDRANT_URL must be configured to use the vector store.")
    normalized_url = settings.qdrant_url.rstrip("/")
    # The API key is optional: a Qdrant reached only over the internal container network
    # usually runs without one (and sending one over plain http makes the client warn).
    return QdrantClient(
        url=normalized_url,
        api_key=settings.qdrant_api_key.strip() or None,
        prefer_grpc=False,
        timeout=30,
    )


# Collections (with their indexes) known to exist in this process: checking took a network
# round trip on every search.
_ready_collections: set[tuple[str, tuple[str, ...]]] = set()


def ensure_qdrant_collection(
    collection_name: str,
    *,
    keyword_indexes: Sequence[str] | None = None,
) -> None:
    key = (collection_name, tuple(keyword_indexes or ()))
    if key in _ready_collections:
        return
    _ensure_qdrant_collection(collection_name, keyword_indexes=keyword_indexes)
    _ready_collections.add(key)


def reset_ready_collections() -> None:
    """For tests and scripts that drop collections."""
    _ready_collections.clear()


def _ensure_qdrant_collection(
    collection_name: str,
    *,
    keyword_indexes: Sequence[str] | None = None,
) -> None:
    client = get_qdrant_client()
    try:
        client.get_collection(collection_name=collection_name)
        _ensure_keyword_indexes(client, collection_name, keyword_indexes or ())
        return
    except UnexpectedResponse as exc:
        if exc.status_code != 404:
            raise
        logger.info("Creating Qdrant collection %s", collection_name)
    except Exception:
        raise

    client.create_collection(
        collection_name=collection_name,
        vectors_config=models.VectorParams(
            size=int(settings.embedding_vector_size or 1536),
            distance=models.Distance.COSINE,
        ),
    )
    _ensure_keyword_indexes(client, collection_name, keyword_indexes or ())


def _ensure_keyword_indexes(
    client: QdrantClient,
    collection_name: str,
    keyword_indexes: Sequence[str],
) -> None:
    for field_name in keyword_indexes:
        normalized = str(field_name or "").strip()
        if not normalized:
            continue
        try:
            client.create_payload_index(
                collection_name=collection_name,
                field_name=normalized,
                field_schema=models.PayloadSchemaType.KEYWORD,
                wait=True,
            )
        except UnexpectedResponse as exc:
            response_text = str(exc)
            if "already exists" in response_text.lower():
                continue
            raise


def qdrant_match_filter(key: str, value: Any) -> models.FieldCondition:
    return models.FieldCondition(
        key=key,
        match=models.MatchValue(value=value),
    )


def qdrant_filter(*conditions: models.FieldCondition) -> models.Filter | None:
    filtered_conditions = [condition for condition in conditions if condition is not None]
    if not filtered_conditions:
        return None
    return models.Filter(must=filtered_conditions)
