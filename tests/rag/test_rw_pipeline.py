"""End to end on the real RW-AMER-PROD-TEST clones: ingest every branch with the real models into a throwaway
database, then search. Uses the local clones as they are (no fetch), so results do not move when GitHub changes.

Quality floors sit just below what was measured (see test_quality_without_reranker; 2026-12-09, no re-ranker: recall@5 0.83, MRR@10 0.82;
re-ranker: recall@5 0.96, MRR@10 0.965; a second index build gave recall@5 0.79). The full re-ranked run takes ~23 s per query on CPU, so here it is
checked on the two questions it is known to fix; `python -m weave rag-eval` runs all of them.
"""
import os
import uuid
from pathlib import Path

import pytest

from weave.rag.database import create_database, drop_database
from weave.rag.evaluation import evaluate, load_golden
from weave.rag.reranker import QwenReranker
from weave.rag.retriever import AccessContext, KnowledgeRetriever, RetrievalSettings
from weave.rag.service import KnowledgeService
from weave.rag.sources import Sources, load_sources

pytestmark = pytest.mark.models

RW_DIR = Path(os.environ.get("WEAVE_RW_REPOS", r"C:\weave-data\repos\rw"))
GOLDEN = Path(__file__).with_name("golden_rw.toml")
RW_SOURCES = Path(__file__).with_name("rw_sources.toml")  # not the live rag_sources.toml
CTX = AccessContext("test")


@pytest.fixture(scope="module")
def ingested(admin_db):
    sources = Sources(RW_DIR, load_sources(RW_SOURCES).repos)
    missing = [r.name for r in sources.repos if not (RW_DIR / r.name / ".git").exists()]
    if missing:
        pytest.fail(f"RW clones missing in {RW_DIR}: {missing}. Run `python -m weave rag-ingest` once.", pytrace=False)
    name = f"weave_t_{uuid.uuid4().hex[:10]}"
    db = create_database(admin_db, name)
    svc = KnowledgeService(db.settings, use_reranker=False)
    reports = svc.ingest(sources, fetch=False)
    yield svc, sources, reports
    svc.close()
    db.dispose()
    drop_database(admin_db, name)


def test_every_wanted_branch_was_indexed_in_full(ingested):
    svc, sources, reports = ingested
    expected = {(r.name, b) for r in sources.repos for b in r.git(sources.checkout_dir).branches()}
    assert {(r.repo, r.branch) for r in reports} == expected
    assert {r.mode for r in reports} == {"full"}


def test_only_policy_denied_files_were_skipped(ingested):
    reasons = {(p, why) for r in ingested[2] for p, why in r.skipped.items()}
    denied = {p for p, why in reasons if why == "deny-listed by policy.toml"}
    assert denied and all(p.startswith(".github/") or p == ".gitignore" for p in denied)
    # The other skips are the filter's own: license text and empty files (the RW-WEAVE repos have both).
    others = reasons - {(p, "deny-listed by policy.toml") for p in denied}
    assert all((why == "license boilerplate" and p.split("/")[-1].upper().startswith("LICENSE"))
               or why == "empty" for p, why in others), others


def test_chunks_carry_their_branch_commit(ingested):
    svc, sources, reports = ingested
    from weave.rag.filters import FilterBuilder
    for r in reports:
        nodes = svc.table.store.get_nodes(filters=FilterBuilder().equals("repo", r.repo).equals("branch", r.branch).build())
        assert nodes and {n.metadata["commit_sha"] for n in nodes} == {r.commit}


def test_second_run_is_unchanged(ingested):
    svc, sources, _ = ingested
    assert {r.mode for r in svc.ingest(sources, fetch=False)} == {"unchanged"}


def test_branch_aware_answers(ingested):
    svc = ingested[0]
    develop = svc.search("on-call steps for common alerts", CTX, repos=["auth-service"], branches=["develop"], k=3)
    assert develop[0].path == "docs/runbook.md"
    main = svc.search("on-call steps for common alerts", CTX, repos=["auth-service"], branches=["main"], k=10)
    assert "docs/runbook.md" not in [h.path for h in main]  # the runbook does not exist on main


def test_quality_without_reranker(ingested):
    # Scoped like a cell's search (and like the 2026-12-11 measurement, MRR 0.84): the question's repo, else the
    # RW-AMER-PROD-TEST repos, so the weave-* copies of the same services do not compete with the answer key.
    amer = [r.name for r in ingested[1].repos if not r.name.startswith("weave-")]
    res = evaluate(ingested[0].retriever, load_golden(GOLDEN), "no-rerank", scope=amer)
    print(res.summary())
    # Measured 2026-12-17, scoped: recall@5 0.92, MRR 0.757 here; the live index gives MRR 0.790 because it also has
    # the cells' code graphs, which this test's empty WEAVE_HOME lacks. Floors leave one question of margin.
    assert res.recall_at(5) >= 0.75 and res.mrr >= 0.72, {q: r for q, r in res.ranks.items() if r != 1}


def test_reranker_fixes_known_misses(ingested):
    svc = ingested[0]
    r = KnowledgeRetriever(svc.table, svc.embedder, QwenReranker(), RetrievalSettings(fused_top_k=20, final_k=5))
    pin = r.search("Which versions of fastapi and authlib does the auth service pin?", CTX)
    assert (pin[0].repo, pin[0].path) == ("auth-service", "requirements.txt")
    android = r.search("What is the entry point of the Android app?", CTX)
    assert (android[0].repo, android[0].path) == ("mobile-app", "app/src/main/kotlin/Main.kt")


def test_packed_context_cites_sources(ingested):
    svc = ingested[0]
    hits = svc.search("Which CIDR block does the VPC use?", CTX, k=3)
    ctx = svc.context(hits)
    assert "infra-terraform@" in ctx.text and "modules/vpc/main.tf:" in ctx.text and ctx.tokens <= 6000
    assert ctx.text.startswith("<untrusted_data")
