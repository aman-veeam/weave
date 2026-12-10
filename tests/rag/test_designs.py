"""Approved design docs in the knowledge service (repo design-docs, source design): the same visibility rule as
weave/knowledge/index.py, cited passages, and an index that follows approvals, quarantine and new versions.
Real Postgres, WEAVE's real design-doc store (in the test WEAVE_HOME), and the fake embedder."""
import uuid

import pytest

from weave.knowledge import store
from weave.rag import designs
from weave.rag.retriever import AccessContext
from weave.rag.service import KnowledgeService
from weave.rag.settings import VectorTableSettings

from .fakes import DIM, fake_embedder

CTX = AccessContext(caller="test")


@pytest.fixture
def svc(migrated_db):
    s = KnowledgeService(migrated_db.settings, table=VectorTableSettings(table_name=f"designs_{uuid.uuid4().hex[:6]}",
                                                                         embed_dim=DIM),
                         embedder=fake_embedder(), use_reranker=False, count_tokens=lambda t: len(t.split()))
    yield s
    s.close()


def publish(title: str, blocks: list[dict], approved: bool = True) -> tuple[str, str]:
    """A design-doc commit; flags make it wait for review, exactly as the upload checks do."""
    doc_id, h, _ = store.add_commit(title, "alice", "test", "upload", "doc.md", uuid.uuid4().hex, {"blocks": blocks},
                                    "", {}, [] if approved else ["needs a human look"])
    return doc_id, h


def doc(*sections: tuple[str, str]) -> list[dict]:
    return [b for head, body in sections for b in ({"t": "h2", "x": head}, {"t": "p", "x": body})]


def search(svc, query):
    return svc.search(query, CTX, repos=[designs.DESIGN_REPO], source="design", k=5)


@pytest.fixture
def unique():
    return uuid.uuid4().hex[:6]


def test_approved_docs_are_searchable_and_cited(svc, unique):
    doc_id, h = publish(f"Token storage {unique}", doc(("Storage", f"Refresh tokens rotate every {unique} hours."),
                                                       ("Audit", "Every rotation is logged.")))
    report = designs.sync(svc.ingestor)
    assert report.files_indexed >= 1
    hit = next(x for x in search(svc, f"how often do refresh tokens rotate {unique}") if x.path == f"{doc_id}.md")
    assert hit.source == "design" and hit.commit_sha == h and hit.symbol == "Storage"
    assert hit.citation.startswith(f"design-docs@main {doc_id}.md:") and f"@ {h[:10]} (Storage)" in hit.citation


def test_unapproved_and_quarantined_docs_are_not_searchable(svc, unique):
    pending, _ = publish(f"Pending {unique}", doc(("Plan", f"secret plan {unique}")), approved=False)
    hidden, _ = publish(f"Hidden {unique}", doc(("Plan", f"hidden plan {unique}")))
    designs.sync(svc.ingestor)
    assert any(x.path == f"{hidden}.md" for x in search(svc, f"hidden plan {unique}"))
    store.set_quarantine(hidden, True, "test")
    report = designs.sync(svc.ingestor)
    paths = {x.path for x in search(svc, f"plan {unique}")}
    assert f"{pending}.md" not in paths and f"{hidden}.md" not in paths and report.files_deleted >= 1


def test_a_new_approved_version_replaces_the_old_one_and_unchanged_text_is_not_re_embedded(svc, unique):
    title = f"Retry policy {unique}"
    publish(title, doc(("Retries", f"Retry three times {unique}.")))
    designs.sync(svc.ingestor)
    again = designs.sync(svc.ingestor)
    assert again.embeddings_computed == 0 and again.embeddings_reused >= 1
    _, h2 = publish(title, doc(("Retries", f"Retry five times with jitter {unique}.")))
    designs.sync(svc.ingestor)
    hits = [x for x in search(svc, f"retry times {unique}") if x.path.startswith("retry-policy")]
    assert hits and all(x.commit_sha == h2 for x in hits) and all("three" not in x.text for x in hits)


def test_design_source_is_a_valid_filter_and_code_searches_do_not_see_designs(svc, unique):
    publish(f"Charge rules {unique}", doc(("Validation", f"A charge amount must be positive {unique}.")))
    designs.sync(svc.ingestor)
    assert search(svc, f"charge amount positive {unique}")
    assert not svc.search(f"charge amount positive {unique}", CTX, repos=[designs.DESIGN_REPO], source="code", k=5)
    with pytest.raises(ValueError):
        svc.search("x", CTX, source="slides")
