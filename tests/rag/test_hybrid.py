"""Hybrid search: identifier keywords, the code-graph list, weighted three-way fusion, and the audit `lists` field.
Real Postgres and real git repos, the fake embedder, and a real code graph built by `codegraph.build`."""
import uuid

import pytest
from llama_index.core.schema import NodeRelationship, NodeWithScore, RelatedNodeInfo, TextNode
from llama_index.core.vector_stores.types import VectorStoreQuery, VectorStoreQueryMode
from sqlalchemy import text

from weave.knowledge import codegraph
from weave.rag.embedding_cache import EmbeddingCache
from weave.rag.fusion import fuse
from weave.rag.gitsource import GitRepo
from weave.rag.graph_signal import GraphSignal, symbol_keys
from weave.rag.index_state import IndexStateRepository
from weave.rag.ingestor import Ingestor
from weave.rag.lists import GraphRetriever
from weave.rag.retriever import AccessContext, KnowledgeRetriever, RetrievalSettings
from weave.rag.settings import VectorTableSettings
from weave.rag.sources import RepoSource
from weave.rag.vector_table import VectorTable

from .fakes import DIM, GitFixture, bag_of_words, fake_embedder

CTX = AccessContext(caller="test-agent")
SHA = "a" * 40
ONLY_GRAPH = {"dense_weight": 0, "keyword_weight": 0, "identifier_weight": 0}
ONLY_KEYWORD = {"dense_weight": 0, "graph_weight": 0, "identifier_weight": 0}
ONLY_IDENTIFIER = {"dense_weight": 0, "graph_weight": 0, "keyword_weight": 0}

OIDC = 'ISSUER = "https://auth.example.com"\n\n\ndef discovery_document() -> dict:\n    return {"issuer": ISSUER}\n'
MAIN = "from app.oidc import discovery_document\n\n\ndef well_known():\n    return discovery_document()\n"
OTHER = "def unrelated():\n    return 1\n"
# under secrets/: the policy never indexes it, the graph still knows it
KEYS = "def sign_payload(data):\n    return data\n"


def node(i, body, path="app/pvc.py", repo="r1", branch="main"):
    n = TextNode(id_=str(uuid.UUID(int=i)), text=body, embedding=bag_of_words(f"path: {path}\n\n{body}"),
                 metadata={"repo": repo, "branch": branch, "path": path, "source": "code", "access_class": "normal",
                           "start_line": 1, "end_line": 3, "symbol": "", "language": "python", "commit_sha": SHA})
    n.relationships[NodeRelationship.SOURCE] = RelatedNodeInfo(node_id=f"{repo}:{branch}:{path}")
    return n


def scored(*ids):
    return [NodeWithScore(node=TextNode(id_=i, text=i), score=0.0) for i in ids]


def order(fused):
    return [f.node.node.node_id for f in fused]


def paths(hits):
    return [h.path for h in hits]


def restrict(table, where):
    with table._db.engine.begin() as c:
        c.execute(text(f"UPDATE {table.settings.qualified_table_name} SET metadata_ = jsonb_set(metadata_, "
                       f"'{{access_class}}', '\"restricted\"') WHERE {where}"))


# ---- fusion ------------------------------------------------------------------------------------------------------

RANKED = {"dense": scored("a", "b", "c"), "keyword": scored("b", "c"), "graph": scored("c", "a")}


def test_three_way_fusion_orders_by_reciprocal_rank_and_names_the_lists():
    out = fuse(RANKED, {"dense": 1, "keyword": 1, "graph": 1})
    assert order(out) == ["c", "a", "b"]  # a and b tie (1/61 + 1/62 each); a was seen first
    assert out[0].score == pytest.approx(1 / 63 + 1 / 62 + 1 / 61)
    assert [f.lists for f in out] == [("dense", "keyword", "graph"), ("dense", "graph"), ("dense", "keyword")]


def test_weights_change_the_order():
    assert order(fuse(RANKED, {"dense": 1, "keyword": 5, "graph": 1})) == ["c", "b", "a"]
    assert order(fuse(RANKED, {"dense": 1, "keyword": 1, "graph": 5})) == ["c", "a", "b"]


def test_a_chunk_found_by_one_list_only_keeps_just_that_list():
    out = fuse({"dense": scored("a"), "graph": scored("z")}, {"dense": 1, "graph": 1})
    assert [(order([f])[0], f.lists) for f in out] == [("a", ("dense",)), ("z", ("graph",))]


def test_k_sets_how_much_rank_matters():
    assert fuse({"dense": scored("a")}, {"dense": 1}, k=10)[0].score == pytest.approx(1 / 11)


# ---- keyword list (identifiers split into words) ----------------------------------------

@pytest.fixture
def table(migrated_db):
    t = VectorTable(migrated_db, VectorTableSettings(table_name="hybrid_test", embed_dim=DIM))
    t.setup()
    nodes = [node(1, "def restorePvc(name): return name", path="app/pvc.py"),
             node(2, "def restore_volume(name): return name", path="app/volume.py"),
             node(3, "class HTTPServer: pass", path="app/server.py"),
             node(4, "def rotate_keys(): pass", path="app/secrets/keys.py", repo="r2")]
    t.store.add(nodes)
    t.index_identifiers(nodes)
    return t


def retriever(table, graph=None, audit=None, **settings):
    return KnowledgeRetriever(table, fake_embedder(), None, RetrievalSettings(**settings), audit, graph)


def test_plain_full_text_misses_a_camel_case_identifier(table):
    # The gap RAG-PLAN A.6.2 describes: `restorePvc` is the single word `restorepvc` in the plain tsvector.
    plain = table.store.query(VectorStoreQuery(query_str="restore pvc", sparse_top_k=10, similarity_top_k=10,
                                               mode=VectorStoreQueryMode.SPARSE))
    assert "app/pvc.py" not in [n.metadata["path"] for n in plain.nodes]


def test_keyword_search_finds_restorePvc_for_restore_pvc(table):
    hits = retriever(table, **ONLY_KEYWORD).search("restore pvc", CTX, k=10)
    assert paths(hits)[0] == "app/pvc.py"  # both words match there, only one in volume.py
    assert "app/volume.py" in paths(hits)  # restore_volume splits into restore + volume
    assert all(h.lists == ("keyword",) for h in hits)


def test_keyword_search_finds_acronym_parts_and_path_parts(table):
    r = retriever(table, **ONLY_KEYWORD)
    assert paths(r.search("http server", CTX)) == ["app/server.py"]
    assert paths(r.search("volume py", CTX))[0] == "app/volume.py"  # the path is indexed too


def test_keyword_search_applies_the_access_filter(table):
    r = retriever(table, **ONLY_KEYWORD)
    assert paths(r.search("rotate keys", CTX, repos=["r1"])) == []
    assert paths(r.search("rotate keys", CTX, repos=["r2"])) == ["app/secrets/keys.py"]
    restrict(table, "metadata_->>'repo' = 'r2'")
    assert paths(r.search("rotate keys", CTX)) == []
    assert paths(r.search("rotate keys", AccessContext("admin", allow_restricted=True))) == ["app/secrets/keys.py"]


def test_a_query_without_search_words_finds_nothing(table):
    r = retriever(table, **ONLY_KEYWORD)
    assert r.search("?!", CTX) == [] and r.search("what is the", CTX) == []  # punctuation, or only question words


def test_backfill_fills_only_rows_without_identifiers(table):
    assert table.missing_identifiers() == 0
    with table._db.engine.begin() as c:
        c.execute(text(f"UPDATE {table.settings.qualified_table_name} SET identifier_tsv = NULL"))
    assert table.missing_identifiers() == 4
    assert retriever(table, **ONLY_KEYWORD).search("restore pvc", CTX) == []
    assert table.backfill_identifiers(batch=3) == 4  # needs two batches
    assert table.missing_identifiers() == 0 and table.backfill_identifiers() == 0
    assert paths(retriever(table, **ONLY_KEYWORD).search("restore pvc", CTX))[0] == "app/pvc.py"


def test_the_audit_event_names_the_lists_that_found_each_hit(table):
    calls = []
    r = retriever(table, audit=lambda *a, **kw: calls.append(kw))
    hits = r.search("restore pvc", CTX, k=5)
    assert "app/pvc.py" in paths(hits) and any("keyword" in h.lists for h in hits)
    assert calls[0]["lists"] == [list(h.lists) for h in hits]
    assert all(set(h.lists) <= {"dense", "keyword"} for h in hits)


def test_identifier_list_finds_the_chunk_that_names_the_whole_identifier(table):
    r = retriever(table, **ONLY_IDENTIFIER)
    for query in ("restore_pvc", "restorePvc", "Where is RestorePvc defined?"):
        hits = r.search(query, CTX)
        assert paths(hits) == ["app/pvc.py"] and hits[0].lists == ("identifier",)  # not restore_volume


def test_identifier_list_is_silent_for_plain_words_and_respects_the_filter(table):
    r = retriever(table, **ONLY_IDENTIFIER)
    assert r.search("restore pvc", CTX) == []  # no compound identifier in the query
    assert r.search("restore_pvc", CTX, repos=["r2"]) == []
    assert paths(r.search("rotate_keys", CTX)) == ["app/secrets/keys.py"]
    restrict(table, "metadata_->>'repo' = 'r2'")
    assert r.search("rotate_keys", CTX) == []
    assert paths(r.search("rotate_keys", AccessContext("admin", allow_restricted=True))) == ["app/secrets/keys.py"]


def test_identifier_list_joins_the_fusion_only_for_the_named_chunk(table):
    hits = retriever(table, dense_weight=0, graph_weight=0).search("restore_volume pvc", CTX)
    assert paths(hits)[0] == "app/volume.py" and set(hits[0].lists) == {"keyword", "identifier"}
    assert all(h.lists == ("keyword",) for h in hits[1:])  # pvc.py shares words, not the identifier


def test_list_weights_are_validated():
    all_off = {"dense_weight": 0, "keyword_weight": 0, "graph_weight": 0, "identifier_weight": 0}
    for bad in ({"dense_weight": -1}, {"graph_weight": 101}, {"rrf_k": 0}, all_off):
        with pytest.raises(ValueError):
            RetrievalSettings(**bad)


# ---- graph list --------------------------------------------------------------------------------------------------

class GraphEnv:
    """An origin repo, its code graph as a cell, and the same commit indexed as RAG repo 'auth-service'."""

    def __init__(self, db, tmp_path):
        self.origin = GitFixture(tmp_path / "origin")
        self.origin.commit("initial", {"app/oidc.py": OIDC, "app/main.py": MAIN, "app/other.py": OTHER,
                                       "app/secrets/keys.py": KEYS})
        self.cell_id = f"graphtest-{uuid.uuid4().hex[:8]}"  # not the RAG repo name: the cell url maps it
        self.cell = {"id": self.cell_id, "repo": self.origin.path, "base_branch": "main",
                     "url": "https://h.example/o/auth-service.git"}
        self.table = VectorTable(db, VectorTableSettings(table_name="graph_test", embed_dim=DIM))
        self.table.setup()
        self.ingestor = Ingestor(self.table, fake_embedder(), IndexStateRepository(db), EmbeddingCache(db))
        self.source = RepoSource("auth-service", "https://h.example/o/auth-service.git", ("*",))
        self.git = GitRepo("auth-service", tmp_path / "clone", url=str(self.origin.path))
        self.graph = GraphSignal(lambda: {self.cell_id: self.cell})

    def index(self):
        self.ingestor.sync_repo(self.source, self.git)

    def build_graph(self):
        codegraph.build(self.cell)

    def search(self, query, ctx=CTX, **kw):
        return retriever(self.table, self.graph, **ONLY_GRAPH).search(query, ctx, **kw)


@pytest.fixture
def genv(migrated_db, tmp_path):
    e = GraphEnv(migrated_db, tmp_path)
    e.index()
    e.build_graph()
    return e


def test_graph_list_ranks_the_defining_chunk_first_then_a_caller(genv):
    hits = genv.search("where is discovery_document defined?")
    assert paths(hits) == ["app/oidc.py", "app/main.py"]  # not app/other.py
    assert all(h.lists == ("graph",) for h in hits)
    assert (hits[0].symbol, hits[1].symbol) == ("discovery_document", "well_known")


def test_graph_finds_symbols_written_as_plain_words(genv):
    assert paths(genv.search("which function builds the discovery document"))[0] == "app/oidc.py"
    assert paths(genv.search("the well known endpoint"))[0] == "app/main.py"


def test_a_query_that_names_no_symbol_gets_no_graph_hits(genv):
    assert genv.search("how do we handle errors in general") == []
    assert genv.search("unrelated") == []  # a single plain word is not taken for a symbol name


def test_a_symbol_the_policy_kept_out_of_the_index_comes_back_as_nothing(genv):
    assert codegraph.find(genv.cell_id, "sign_payload")  # the graph knows it
    assert genv.search("sign_payload") == []             # but no chunk exists for it


@pytest.mark.parametrize("scope, expect", [
    ({"repos": ["auth-service"]}, ["app/oidc.py", "app/main.py"]),
    ({"repos": ["payments-api"]}, []),
    ({"branches": ["main"]}, ["app/oidc.py", "app/main.py"]),
    ({"branches": ["develop"]}, []),
    ({"source": "code"}, ["app/oidc.py", "app/main.py"]),
    ({"source": "doc"}, []),
])
def test_repo_branch_and_source_filters_apply_to_the_graph_list(genv, scope, expect):
    assert paths(genv.search("where is discovery_document defined?", **scope)) == expect


def test_the_graph_list_never_returns_a_restricted_chunk(genv):
    restrict(genv.table, "metadata_->>'path' = 'app/oidc.py'")
    builder = retriever(genv.table).build_filters(CTX)
    found = GraphRetriever(genv.table, genv.graph, builder, 20).retrieve("discovery_document")
    assert [n.node.metadata["path"] for n in found] == ["app/main.py"]  # the caller stays, the restricted chunk is gone
    assert paths(genv.search("discovery_document")) == ["app/main.py"]
    assert paths(genv.search("discovery_document", AccessContext("admin", allow_restricted=True)))[0] == "app/oidc.py"


def test_the_graph_applies_only_to_the_base_branch_it_was_built_for(genv):
    genv.origin.branch("develop")
    genv.origin.checkout("develop")
    genv.origin.commit("develop work", {"app/oidc.py": OIDC + "\n\ndef extra():\n    pass\n"})
    genv.origin.checkout("main")
    genv.index()
    assert {h.branch for h in genv.search("discovery_document", k=10)} == {"main"}
    assert genv.search("discovery_document", branches=["develop"]) == []


def test_a_graph_at_another_commit_than_the_index_is_not_used(genv):
    genv.origin.commit("main moved", {"app/oidc.py": "# header\n" + OIDC})
    genv.index()  # the index is at the new commit, the graph still at the old one: line numbers would not match
    assert genv.search("discovery_document") == []
    genv.build_graph()
    assert paths(genv.search("discovery_document"))[0] == "app/oidc.py"


def test_without_a_graph_service_there_is_no_graph_list(genv):
    assert retriever(genv.table, None, **ONLY_GRAPH).search("discovery_document", CTX) == []


def test_all_three_lists_together_report_where_each_hit_came_from(genv):
    calls = []
    r = retriever(genv.table, genv.graph, audit=lambda *a, **kw: calls.append(kw))
    hits = r.search("discovery_document", CTX, k=5)
    by_path = {h.path: h for h in hits}
    assert {"keyword", "graph"} <= set(by_path["app/oidc.py"].lists)
    assert "graph" in by_path["app/main.py"].lists
    assert calls[0]["lists"] == [list(h.lists) for h in hits]


# ---- symbols in a query ------------------------------------------------------------------------------------------

def test_symbol_keys_put_code_shaped_tokens_first_then_phrases():
    keys = symbol_keys("Fix restorePvc and PvcRestorer.restore_all for k8s")
    assert keys[:4] == ["restorepvc", "pvcrestorer", "restoreall", "k8s"]
    assert "fixrestorepvc" in keys  # a phrase of plain words, after the tokens


def test_symbol_keys_ignore_plain_single_words():
    assert symbol_keys("run the job") == ["runthejob", "runthe", "thejob"]  # only phrases of 5+ letters, never "run"
    assert "nightlyload" in symbol_keys("the nightly load job")
    assert symbol_keys("") == []
