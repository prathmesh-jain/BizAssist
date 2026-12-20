import asyncio
import hashlib
import logging
import uuid
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession

from langchain_openai import OpenAIEmbeddings

from app.config import get_settings
from app.repositories import DocumentRepository
from app.services import document_index
from app.services.user_settings_service import require_user_embedding_key

logger = logging.getLogger(__name__)
settings = get_settings()


def build_document_point_id(*, organization_id: str, document_id: str, chunk_index: int, chunk_text: str) -> str:
    digest = hashlib.sha256(
        f"{organization_id}\n{document_id}\n{chunk_index}\n{chunk_text}".encode("utf-8")
    ).hexdigest()
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"bizassist-doc:{digest}"))


def _get_embeddings_model(api_key: str) -> OpenAIEmbeddings:
    from app.services.embeddings import get_embeddings

    return get_embeddings(api_key)


def _extract_text(file_bytes: bytes, file_type: str, filename: str) -> str:
    """Extract plain text from PDF, DOCX, or TXT, keeping table rows together."""
    from app.services.document_chunking import extract_text

    return extract_text(file_bytes, file_type)


async def ingest_document(
    file_bytes: bytes,
    filename: str,
    file_type: str,
    user_id: str,
    organization_id: str,
    session: AsyncSession,
) -> dict:
    """
    Extract text -> chunk -> embed -> store in Qdrant.
    Also records the document in PostgreSQL.
    """
    from app.services.document_chunking import chunk_document

    text = _extract_text(file_bytes, file_type, filename)
    pieces = chunk_document(text, filename, size=settings.chunk_size, overlap=settings.chunk_overlap)
    if not pieces:
        raise ValueError("Could not extract any text from the uploaded file.")
    chunks = [piece.text for piece in pieces]

    api_key = await require_user_embedding_key(user_id, session)
    # A whole document can take longer than a search query, so ingestion gets its own client.
    embeddings_model = OpenAIEmbeddings(model=settings.embedding_model, api_key=api_key)
    embeddings = await embeddings_model.aembed_documents(chunks)

    # Create document record in PostgreSQL
    document = await DocumentRepository.create(
        session,
        organization_id=organization_id,
        uploaded_by_user_id=user_id,
        filename=filename,
        file_type=file_type,
        chunk_count=len(chunks),
        status="processing",
    )

    points = [
        document_index.point(
            build_document_point_id(
                organization_id=organization_id,
                document_id=document.id,
                chunk_index=i,
                chunk_text=chunks[i],
            ),
            chunks[i],
            embeddings[i],
            {
                "organization_id": organization_id,
                "document_id": document.id,
                "uploaded_by_user_id": user_id,
                "filename": filename,
                "chunk_index": i,
                "text": chunks[i],
                "section": pieces[i].section,
                "page_start": pieces[i].page_start,
                "page_end": pieces[i].page_end,
            },
        )
        for i in range(len(chunks))
    ]
    # Qdrant's client is synchronous: run it in a thread so a slow call doesn't stall every other request.
    await asyncio.to_thread(document_index.upsert, points)

    # Update document status to ready
    await DocumentRepository.update_status(
        session,
        document.id,
        organization_id,
        status="ready",
        chunk_count=len(chunks),
    )

    logger.info("Ingested '%s' -> %s chunks for org %s", filename, len(chunks), organization_id)
    return {"id": document.id, "chunk_count": len(chunks)}


async def list_organization_documents(organization_id: str, session: AsyncSession) -> list[dict]:
    """List all RAG-ingested documents for an organization."""
    documents = await DocumentRepository.list_by_organization(session, organization_id)
    return [
        {
            "id": doc.id,
            "filename": doc.filename,
            "file_type": doc.file_type,
            "chunk_count": doc.chunk_count,
            "created_at": doc.created_at,
        }
        for doc in documents
    ]


async def _search(query: str, organization_id: str, user_id: str, session: AsyncSession, k: int,
                  filename: Optional[str] = None) -> list:
    """Hybrid (meaning + keyword) search over the organization's documents."""
    api_key = await require_user_embedding_key(user_id, session)
    query_embedding = await _get_embeddings_model(api_key).aembed_query(query)
    return await asyncio.to_thread(
        document_index.search, query, query_embedding,
        document_index.search_filter(organization_id, filename), int(k or 5),
    )


def citation_id(point_id) -> str:
    """Short, stable tag for a passage, cited in answers as [#xxxxxx]."""
    return hashlib.sha256(str(point_id).encode()).hexdigest()[:6]


async def retrieve_passages(query: str, organization_id: str, user_id: str, session: AsyncSession, k: int = 5,
                            filename: Optional[str] = None) -> list[dict]:
    """Search the organization's documents. Returns citable passages: id, file, pages, section, text."""
    from app.services.document_chunking import page_label

    passages: list[dict] = []
    for point in await _search(query, organization_id, user_id, session, k, filename):
        payload = point.payload or {}
        text = str(payload.get("text") or "").strip()
        if not text:
            continue
        passages.append({
            "id": citation_id(point.id),
            "filename": str(payload.get("filename") or "unknown"),
            "pages": page_label(payload.get("page_start"), payload.get("page_end")),
            "section": str(payload.get("section") or ""),
            "text": text,
        })
    return passages


async def retrieve(query: str, organization_id: str, user_id: str, session: AsyncSession, k: int = 5, filename: Optional[str] = None) -> str:
    """Search the organization's documents. Returns concatenated passages."""
    passages: list[str] = []
    for point in await _search(query, organization_id, user_id, session, k, filename):
        payload = point.payload or {}
        text = str(payload.get("text") or "").strip()
        if not text:
            continue
        source = str(payload.get("filename") or "unknown")
        passages.append(f"[Source: {source}]\n{text}")

    return "\n\n---\n\n".join(passages)


async def retrieve_top_filenames(query: str, organization_id: str, user_id: str, session: AsyncSession, k: int = 5) -> list[str]:
    """Return the top-matching document filenames for a query (no passages)."""
    filenames: list[str] = []
    for point in await _search(query, organization_id, user_id, session, k):
        payload = point.payload or {}
        filename = str(payload.get("filename") or "").strip()
        if filename and filename not in filenames:
            filenames.append(filename)
    return filenames


async def delete_document_chunks(document_id: str, organization_id: str):
    """Remove all passages of a document from Qdrant."""
    await asyncio.to_thread(document_index.delete_document, document_id, organization_id)
    logger.info("Deleted vectors for document %s from Qdrant", document_id)
