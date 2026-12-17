"""Document search fuses meaning and keywords, so exact codes (invoice numbers, GST numbers) are found
even when embeddings can't tell passages apart; documents indexed before move over intact."""
import uuid

import pytest
from qdrant_client import QdrantClient, models

from app.services import document_index

pytestmark = pytest.mark.no_db

DIM = 1536
SAME = [1.0] + [0.0] * (DIM - 1)  # every passage looks alike to the embedding side


@pytest.fixture(autouse=True)
def client(monkeypatch):
    c = QdrantClient(":memory:")
    monkeypatch.setattr(document_index, "get_qdrant_client", lambda: c)
    monkeypatch.setattr(document_index.get_settings(), "embedding_vector_size", DIM, raising=False)
    document_index.reset_cache()
    yield c
    document_index.reset_cache()


def _payload(org, doc, text, i=0):
    return {"organization_id": org, "document_id": doc, "filename": f"{doc}.pdf", "chunk_index": i, "text": text}


def _register(org="org-a", doc="register"):
    points = []
    for i in range(40):
        text = f"INV-{2001 + i} | 12-05-2025 | Customer {i} | GST {1000 + i * 7}.50"
        points.append(document_index.point(str(uuid.uuid4()), text, SAME, _payload(org, doc, text, i)))
    document_index.upsert(points)


def _search(query, org="org-a", filename=None, k=3):
    return [p.payload["text"] for p in document_index.search(query, SAME, document_index.search_filter(org, filename), k)]


def test_exact_codes_are_found_by_keyword():
    _register()
    assert _search("What was the GST on invoice INV-2017?")[0].startswith("INV-2017 |")
    assert _search("GST amount for inv-2033")[0].startswith("INV-2033 |")


def test_search_stays_inside_the_organization_and_file():
    _register(org="org-a", doc="register")
    _register(org="org-b", doc="other")
    assert all(t for t in _search("INV-2005", org="org-b"))
    assert not document_index.search("INV-2005", SAME, document_index.search_filter("org-c"), 3)
    hits = document_index.search("INV-2005", SAME, document_index.search_filter("org-a", "register.pdf"), 3)
    assert {p.payload["organization_id"] for p in hits} == {"org-a"}


def test_deleting_a_document_removes_its_passages():
    _register(doc="register")
    _register(doc="keep")
    document_index.delete_document("register", "org-a")
    hits = document_index.search("INV-2005", SAME, document_index.search_filter("org-a"), 10)
    assert hits and {p.payload["document_id"] for p in hits} == {"keep"}


def test_old_documents_move_to_the_hybrid_collection(client):
    legacy = document_index.legacy_collection_name()
    client.create_collection(legacy, vectors_config=models.VectorParams(size=DIM, distance=models.Distance.COSINE))
    texts = [f"Policy {i}: GSTIN 24AAKCS{4800 + i}M1Z3 applies to the Surat plant" for i in range(300)]
    client.upsert(legacy, [
        models.PointStruct(id=str(uuid.uuid4()), vector=SAME, payload=_payload("org-a", "old", t, i))
        for i, t in enumerate(texts)
    ])

    assert document_index.migrate_legacy_collection() == 300
    assert not client.collection_exists(legacy)
    assert client.count(document_index.collection_name()).count == 300
    assert _search("Which policy has GSTIN 24AAKCS4821M1Z3?")[0].startswith("Policy 21:")
    # Running again (e.g. the next start) does nothing.
    assert document_index.migrate_legacy_collection() == 0
