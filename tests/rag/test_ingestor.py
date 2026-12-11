"""Ingestor on real git repos and real Postgres, with the deterministic fake embedder."""
import pytest
from llama_index.core.schema import MetadataMode

from weave.rag.embedding_cache import EmbeddingCache
from weave.rag.filters import FilterBuilder
from weave.rag.gitsource import GitRepo
from weave.rag.index_state import IndexStateRepository
from weave.rag.ingestor import Ingestor, ref_doc_id
from weave.rag.settings import VectorTableSettings
from weave.rag.sources import RepoSource
from weave.rag.vector_table import VectorTable

from .fakes import DIM, GitFixture, fake_embedder

PY = 'ISSUER = "https://auth.example.com"\n\n\ndef discovery_document() -> dict:\n    return {"issuer": ISSUER}\n'
MAIN = "from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get('/healthz')\ndef healthz():\n    return {'ok': True}\n"


@pytest.fixture
def origin(tmp_path):
    o = GitFixture(tmp_path / "origin")
    o.commit("initial", {"app/oidc.py": "﻿" + PY, "app/main.py": MAIN, "README.md": "# auth-service\n\nSample.\n",
                         ".github/CODEOWNERS": "* @team\n", "logo.png": b"\x89PNG\x00\x00", "src/.env": "KEY=1\n"})
    return o


class Env:
    def __init__(self, db, origin, tmp_path, model_id="fake-bow@1", branches=("*",)):
        self.db, self.origin = db, origin
        self.table = VectorTable(db, VectorTableSettings(table_name="ingest_test", embed_dim=DIM))
        self.table.setup()
        self.embedder = fake_embedder(model_id)
        self.states = IndexStateRepository(db)
        self.cache = EmbeddingCache(db)
        self.events = []
        self.ingestor = Ingestor(self.table, self.embedder, self.states, self.cache,
                                 on_change=lambda *a: self.events.append(a))
        self.source = RepoSource("auth-service", "https://h.example/o/auth-service.git", branches)
        self.git = GitRepo("auth-service", tmp_path / "clone", url=str(origin.path))

    def sync(self):
        return {(r.branch, r.mode): r for r in self.ingestor.sync_repo(self.source, self.git)}

    def nodes(self, branch="main", path=None):
        b = FilterBuilder().equals("repo", "auth-service").equals("branch", branch)
        if path:
            b.equals("path", path)
        return self.table.store.get_nodes(filters=b.build())

    def paths(self, branch="main"):
        return sorted({n.metadata["path"] for n in self.nodes(branch)})


@pytest.fixture
def env(migrated_db, origin, tmp_path):
    return Env(migrated_db, origin, tmp_path)


def test_first_sync_indexes_every_acceptable_file(env):
    (r,) = env.sync().values()
    assert (r.mode, r.commit, r.previous_commit) == ("full", env.origin.head(), None)
    assert env.paths() == ["README.md", "app/main.py", "app/oidc.py"]
    assert r.skipped == {".github/CODEOWNERS": "deny-listed by policy.toml", "logo.png": "binary",
                         "src/.env": "deny-listed by policy.toml"}
    assert (r.files_indexed, r.chunks_written, r.embeddings_computed) == (3, 3, 3)
    assert env.states.get("auth-service", "main").indexed_sha == env.origin.head()


def test_node_metadata_lines_and_text(env):
    env.sync()
    (n,) = env.nodes(path="app/oidc.py")
    m = n.metadata
    assert (m["repo"], m["branch"], m["language"], m["source"], m["kind"], m["symbol"]) == \
        ("auth-service", "main", "python", "code", "code", "discovery_document")
    assert (m["start_line"], m["end_line"], m["commit_sha"], m["access_class"]) == (1, 5, env.origin.head(), "normal")
    assert m["blob_sha"] == env.origin.blob_sha(env.origin.head(), "app/oidc.py")
    assert n.get_content() == PY.strip()  # byte-order mark removed
    assert n.ref_doc_id == ref_doc_id("auth-service", "main", "app/oidc.py")


def test_embedded_text_contains_path_symbol_language_only(env):
    env.sync()
    (n,) = env.nodes(path="app/oidc.py")
    embedded = n.get_content(metadata_mode=MetadataMode.EMBED)
    assert "path: app/oidc.py" in embedded and "symbol: discovery_document" in embedded and "language: python" in embedded
    assert "auth-service" not in embedded and "commit_sha" not in embedded and embedded.endswith(PY.strip())
    assert embedded in env.embedder.embed_model.texts_embedded


def test_second_sync_without_changes_does_nothing(env):
    env.sync()
    before = len(env.embedder.embed_model.texts_embedded)
    (r,) = env.sync().values()
    assert r.mode == "unchanged" and len(env.embedder.embed_model.texts_embedded) == before
    assert len(env.events) == 1


def test_incremental_sync_touches_only_changed_files(env):
    env.sync()
    old = env.origin.head()
    (env.origin.path / "docs").mkdir()
    env.origin.git("mv", "README.md", "docs/README.md")
    new = env.origin.commit("change", {"app/main.py": MAIN + "\n\ndef ready():\n    return True\n",
                                       "app/new.py": "def added():\n    return 1\n"}, remove=["app/oidc.py"])
    (r,) = env.sync().values()
    assert (r.mode, r.previous_commit, r.commit) == ("incremental", old, new)
    assert env.paths() == ["app/main.py", "app/new.py", "docs/README.md"]
    assert (r.files_indexed, r.files_deleted) == (3, 2)  # main.py, new.py, docs/README.md | oidc.py, README.md
    # The moved README needs a NEW vector: the path is part of the embedded text, so a move changes the input.
    assert r.embeddings_reused == 0 and r.embeddings_computed == 3
    assert {n.metadata["commit_sha"] for n in env.nodes()} == {new}  # every remaining file was touched here
    assert env.events[-1] == ("auth-service", "main", new, ["README.md", "app/main.py", "app/new.py", "app/oidc.py",
                                                           "docs/README.md"])


def test_untouched_files_keep_the_commit_they_were_indexed_at(env):
    env.sync()
    old = env.origin.head()
    new = env.origin.commit("one file", {"app/new.py": "def added():\n    return 1\n"})
    env.sync()
    assert env.nodes(path="app/oidc.py")[0].metadata["commit_sha"] == old
    assert env.nodes(path="app/new.py")[0].metadata["commit_sha"] == new


def test_every_branch_is_indexed_and_identical_text_is_embedded_once(env):
    env.origin.branch("develop")
    env.origin.checkout("develop")
    env.origin.commit("runbook", {"docs/runbook.md": "# Runbook\n\nOn-call steps for the most common alerts.\n"})
    env.origin.checkout("main")
    reports = env.sync()
    assert set(reports) == {("develop", "full"), ("main", "full")}
    assert reports[("develop", "full")].embeddings_reused + reports[("main", "full")].embeddings_reused == 3
    assert "docs/runbook.md" in env.paths("develop") and "docs/runbook.md" not in env.paths("main")
    assert env.cache.count("fake-bow@1") == 4


def test_branch_patterns_limit_what_is_indexed(migrated_db, origin, tmp_path):
    origin.branch("develop")
    e = Env(migrated_db, origin, tmp_path, branches=("main",))
    assert set(e.sync()) == {("main", "full")}


def test_branch_deleted_on_the_remote_is_removed(env):
    env.origin.branch("feature/x")
    env.sync()
    assert env.paths("feature/x")
    env.origin.git("branch", "-D", "feature/x")
    reports = env.sync()
    assert ("feature/x", "removed") in reports
    assert env.paths("feature/x") == [] and env.states.get("auth-service", "feature/x") is None


def test_model_change_reindexes_everything(migrated_db, origin, tmp_path):
    Env(migrated_db, origin, tmp_path).sync()
    e2 = Env(migrated_db, origin, tmp_path, model_id="fake-bow@2")
    (r,) = e2.sync().values()
    assert r.mode == "full" and r.embeddings_computed == 3
    assert len(e2.nodes()) == 3  # old rows were replaced, not duplicated
    assert e2.states.get("auth-service", "main").model_id == "fake-bow@2"


def test_file_that_becomes_binary_loses_its_chunks(env):
    env.sync()
    env.origin.commit("binary now", {"app/main.py": b"\x00\x01\x02"})
    (r,) = env.sync().values()
    assert r.skipped == {"app/main.py": "binary"} and "app/main.py" not in env.paths()


def test_crash_before_state_update_is_repaired_by_the_next_run(env, monkeypatch):
    env.sync()
    env.origin.commit("two files", {"app/a.py": "def a():\n    return 1\n", "app/b.py": "def b():\n    return 2\n"})
    store = env.table.store
    real_add, calls = type(store).add, []

    def flaky_add(self, nodes, **kw):
        calls.append(nodes[0].metadata["path"])
        if len(calls) == 2:
            raise RuntimeError("simulated crash")
        return real_add(self, nodes, **kw)

    monkeypatch.setattr(type(store), "add", flaky_add)
    with pytest.raises(RuntimeError):
        env.sync()
    assert env.states.get("auth-service", "main").indexed_sha != env.origin.head()  # state did not move
    monkeypatch.setattr(type(store), "add", real_add)
    (r,) = env.sync().values()
    assert r.mode == "incremental"
    assert env.paths() == ["README.md", "app/a.py", "app/b.py", "app/main.py", "app/oidc.py"]
    assert len(env.nodes(path="app/a.py")) == 1  # redone, not duplicated


def test_branch_with_unfilterable_name_is_skipped_not_crashed(env):
    env.origin.branch("feature/odd#name")
    reports = env.sync()
    assert reports[("feature/odd#name", "skipped")].skipped == {"*": "branch name has characters the index cannot filter on"}
    assert ("main", "full") in reports


def test_summary_lines(env):
    (r,) = env.sync().values()
    assert r.summary().startswith(f"auth-service@main {env.origin.head()[:10]} (full): 3 files, 3 chunks")
    (u,) = env.sync().values()
    assert u.summary() == "auth-service@main: unchanged"


def test_force_push_that_drops_the_indexed_commit_triggers_a_full_reindex(env):
    env.sync()
    gone = env.states.get("auth-service", "main").indexed_sha
    env.origin.git("checkout", "-q", "--orphan", "rewritten")
    env.origin.git("rm", "-rqf", ".")
    env.origin.commit("history rewritten", {"app/oidc.py": PY})
    env.origin.git("branch", "-M", "rewritten", "main")
    env.origin.git("reflog", "expire", "--expire=now", "--all")
    env.origin.git("gc", "-q", "--prune=now")
    env.git.fetch()
    env.git.run("update-ref", "-d", "refs/heads/main")  # the clone's own main still pointed at the old history
    env.git.run("reflog", "expire", "--expire=now", "--all")
    env.git.run("gc", "-q", "--prune=now")
    assert not env.git.has_commit(gone)
    (r,) = env.sync().values()
    assert r.mode == "full" and r.previous_commit == gone
    assert env.paths() == ["app/oidc.py"]  # the old files are gone with the old history


def test_has_commit(env):
    env.sync()
    assert env.git.has_commit(env.origin.head()) and not env.git.has_commit("0" * 40)


def test_skipped_branches_are_neither_indexed_nor_removed(env):
    env.origin.branch("develop")
    env.sync()
    env.origin.commit("main moves", {"app/x.py": "def x():\n    return 1\n"})
    reports = env.ingestor.sync_repo(env.source, env.git, skip={"main"})
    assert [(r.branch, r.mode) for r in reports] == [("develop", "unchanged")]
    assert "app/x.py" not in env.paths("main") and env.paths("main")  # main untouched, not deleted
    assert env.states.get("auth-service", "main") is not None


def test_ingest_writes_identifier_keywords_for_every_chunk(env):
    env.sync()
    assert env.table.missing_identifiers() == 0
    found = env.table.search_keywords(["discovery", "document"], FilterBuilder(), 5)
    assert [n.node.metadata["path"] for n in found] == ["app/oidc.py"]  # discovery_document, split
