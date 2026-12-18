"""Hybrid search index for uploaded documents: meaning (dense embeddings) and keywords (BM25).

Embeddings find passages that mean the same as the question but are weak at exact tokens: invoice
numbers, GST numbers, account codes, names. BM25 matches those exactly. A search runs both and fuses
the two with Distribution-Based Score Fusion (see FUSION).

The collection is "<QDRANT_DOCUMENTS_COLLECTION>_hybrid". Documents indexed before it existed sit in
the old dense-only collection; migrate_legacy_collection() copies them over (their stored vector and
text, so nothing is re-embedded) and then removes the old collection.
"""
from __future__ import annotations

import logging
from collections.abc import Sequence

from qdrant_client import models
from qdrant_client.http.exceptions import UnexpectedResponse

from app.config import get_settings
from app.services import bm25
from app.services.qdrant_service import get_qdrant_client, qdrant_filter, qdrant_match_filter

logger = logging.getLogger(__name__)

DENSE = "dense"
SPARSE = "bm25"
PREFETCH_LIMIT = 20  # candidates from each side before fusion
# Score-based fusion rather than rank-based (RRF): a strong exact match on a rare token such as an
# invoice number keeps its lead even when the embedding side ranks that passage low.
FUSION = models.Fusion.DBSF
KEYWORD_INDEXES = ("organization_id", "document_id", "filename")
MIGRATION_BATCH = 256

_ready = False


def legacy_collection_name() -> str:
    return get_settings().qdrant_documents_collection


def collection_name() -> str:
    return f"{legacy_collection_name()}_hybrid"


def _client():
    return get_qdrant_client()


def ensure_collection() -> None:
    """Create the hybrid collection and its payload indexes once per process."""
    global _ready
    if _ready:
        return
    client, name = _client(), collection_name()
    if not client.collection_exists(name):
        logger.info("Creating Qdrant collection %s", name)
        try:
            client.create_collection(
                collection_name=name,
                vectors_config={
                    DENSE: models.VectorParams(
                        size=int(get_settings().embedding_vector_size or 1536), distance=models.Distance.COSINE,
                    ),
                },
                sparse_vectors_config={SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)},
            )
        except UnexpectedResponse as exc:
            if exc.status_code != 409:  # another worker created it first
                raise
    for field in KEYWORD_INDEXES:
        try:
            client.create_payload_index(name, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD, wait=True)
        except UnexpectedResponse as exc:
            if "already exists" not in str(exc).lower():
                raise
    _ready = True


def reset_cache() -> None:
    """For tests that drop collections."""
    global _ready
    _ready = False


def point(point_id: str, text: str, dense: Sequence[float], payload: dict) -> models.PointStruct:
    return models.PointStruct(
        id=point_id,
        vector={DENSE: list(dense), SPARSE: bm25.document_vector(text)},
        payload=payload,
    )


def upsert(points: list[models.PointStruct]) -> None:
    ensure_collection()
    _client().upsert(collection_name=collection_name(), points=points, wait=True)


def search_filter(organization_id: str, filename: str | None = None) -> models.Filter:
    conditions = [qdrant_match_filter("organization_id", organization_id)]
    if filename:
        conditions.append(qdrant_match_filter("filename", filename))
    return qdrant_filter(*conditions)


def search(query: str, dense: Sequence[float], flt: models.Filter, limit: int) -> list[models.ScoredPoint]:
    """Top passages by fused rank of meaning and keyword matches. Blocking: run it in a thread."""
    ensure_collection()
    prefetch = [models.Prefetch(query=list(dense), using=DENSE, limit=PREFETCH_LIMIT, filter=flt)]
    sparse = bm25.query_vector(query)
    if sparse.indices:
        prefetch.append(models.Prefetch(query=sparse, using=SPARSE, limit=PREFETCH_LIMIT, filter=flt))
    return _client().query_points(
        collection_name=collection_name(),
        prefetch=prefetch,
        query=models.FusionQuery(fusion=FUSION),
        query_filter=flt,
        limit=limit,
        with_payload=True,
        with_vectors=False,
    ).points


def delete_document(document_id: str, organization_id: str) -> None:
    selector = qdrant_filter(
        qdrant_match_filter("organization_id", organization_id),
        qdrant_match_filter("document_id", document_id),
    )
    ensure_collection()
    client = _client()
    client.delete(collection_name=collection_name(), points_selector=selector, wait=True)
    # During the one-time migration a document can still be in the old collection.
    if client.collection_exists(legacy_collection_name()):
        client.delete(collection_name=legacy_collection_name(), points_selector=selector, wait=True)


def migrate_legacy_collection() -> int:
    """Copy every point of the old dense-only collection into the hybrid one, then drop the old one.

    Safe to run again after an interruption: copies are upserts under the same ids, and the old
    collection is only removed once every one of its points is in the new collection.
    Returns the number of points copied.
    """
    client, legacy = _client(), legacy_collection_name()
    if not client.collection_exists(legacy):
        return 0
    ensure_collection()
    copied, offset = 0, None
    while True:
        records, offset = client.scroll(
            collection_name=legacy, limit=MIGRATION_BATCH, offset=offset, with_payload=True, with_vectors=True,
        )
        batch = []
        for record in records:
            payload = record.payload or {}
            vector = record.vector
            if isinstance(vector, dict):  # unlikely, but don't assume the old collection's layout
                vector = vector.get(DENSE) or next(iter(vector.values()), None)
            if not vector:
                continue
            batch.append(point(str(record.id), str(payload.get("text") or ""), vector, payload))
        if batch:
            client.upsert(collection_name=collection_name(), points=batch, wait=True)
            copied += len(batch)
        if offset is None:
            break

    # Only drop the old collection when every point is accounted for in the new one.
    ids, offset = [], None
    while True:
        records, offset = client.scroll(collection_name=legacy, limit=1000, offset=offset,
                                        with_payload=False, with_vectors=False)
        ids.extend(r.id for r in records)
        if offset is None:
            break
    found = 0
    for start in range(0, len(ids), 1000):
        found += len(client.retrieve(collection_name=collection_name(), ids=ids[start:start + 1000],
                                     with_payload=False, with_vectors=False))
    if found != len(ids):
        logger.warning("documents.migration_incomplete copied=%s expected=%s; keeping %s", found, len(ids), legacy)
        return copied
    client.delete_collection(legacy)
    logger.info("documents.migrated %s passages from %s to %s; removed %s", copied, legacy, collection_name(), legacy)
    return copied
