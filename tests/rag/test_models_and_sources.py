"""ModelSpec, the Embedder wrapper (with a fake model), the reranker's sigmoid, and rag_sources.toml loading."""
import dataclasses
import math

import pytest

from weave import config
from weave.rag.embeddings import CODE_TASK, OFFICIAL_TASK, Embedder, query_prompt
from weave.rag.models import EMBEDDER, RERANKER, ModelSpec, models_dir
from weave.rag.reranker import sigmoid
from weave.rag.sources import RepoSource, load_sources, sources_file

from .fakes import DIM, HashEmbedding, fake_embedder

# ---- ModelSpec -----------------------------------------------------------------------------------------------


def test_pinned_models():
    assert EMBEDDER.repo_id == "Qwen/Qwen3-Embedding-0.6B" and len(EMBEDDER.revision) == 40
    assert RERANKER.repo_id == "Qwen/Qwen3-Reranker-0.6B" and len(RERANKER.revision) == 40


def test_model_id_and_local_dir():
    m = ModelSpec("Org/Model-1", "a" * 40)
    assert m.name == "Model-1" and m.model_id == "Org/Model-1@aaaaaaaaaaaa"
    assert m.local_dir == models_dir() / "Model-1@aaaaaaaaaaaa"


def test_models_dir_default_and_override(monkeypatch, tmp_path):
    monkeypatch.delenv("WEAVE_MODELS", raising=False)
    assert models_dir() == config.DATA / "models"
    monkeypatch.setenv("WEAVE_MODELS", str(tmp_path))
    assert models_dir() == tmp_path


@pytest.mark.parametrize("repo,rev", [("noslash", "a" * 40), ("a/b/c", "a" * 40), ("a/b", "main"), ("a/b", "A" * 40),
                                      ("a/b", "a" * 39)])
def test_model_spec_validation(repo, rev):
    with pytest.raises(ValueError):
        ModelSpec(repo, rev)


def test_require_says_how_to_download(tmp_path, monkeypatch):
    monkeypatch.setenv("WEAVE_MODELS", str(tmp_path))
    m = ModelSpec("Org/Absent", "b" * 40)
    assert m.is_downloaded() is False
    with pytest.raises(FileNotFoundError, match="rag-fetch-models"):
        m.require()


def test_is_downloaded_needs_config_and_weights(monkeypatch, tmp_path):
    monkeypatch.setattr("weave.rag.models.models_dir", lambda: tmp_path)
    m = ModelSpec("Org/M", "c" * 40)
    m.local_dir.mkdir(parents=True)
    (m.local_dir / "config.json").write_text("{}")
    assert m.is_downloaded() is False
    (m.local_dir / "model.safetensors").write_bytes(b"x")
    assert m.is_downloaded() is True and m.require() == m.local_dir


# ---- Embedder wrapper ----------------------------------------------------------------------------------------

def test_query_prompt_format_matches_the_model_card():
    assert query_prompt("Find code") == "Instruct: Find code\nQuery:"
    assert query_prompt(OFFICIAL_TASK).startswith("Instruct: Given a web search query")
    assert "\n" not in CODE_TASK


@pytest.mark.parametrize("task", ["", "two\nlines"])
def test_query_prompt_rejects_bad_tasks(task):
    with pytest.raises(ValueError):
        query_prompt(task)


def test_embedder_embeds_batches_and_queries():
    e = fake_embedder()
    vs = e.embed_texts(["alpha beta", "gamma"])
    assert len(vs) == 2 and all(len(v) == DIM for v in vs)
    assert len(e.embed_query("alpha")) == DIM
    assert e.embed_texts([]) == []


def test_embedder_rejects_wrong_dimensions():
    e = Embedder(HashEmbedding(model_name="x"), "x", DIM + 1)
    with pytest.raises(ValueError, match="dimensions"):
        e.embed_texts(["a"])


def test_embedder_is_read_only():
    with pytest.raises(dataclasses.FrozenInstanceError):
        fake_embedder().dim = 3


# ---- reranker score conversion -------------------------------------------------------------------------------

@pytest.mark.parametrize("x", [0.0, 3.375, -7.6875, 50.0, -800.0])
def test_sigmoid_matches_the_formula_and_never_overflows(x):
    expected = 1 / (1 + math.exp(-x)) if x > -700 else 0.0
    assert sigmoid(x) == pytest.approx(expected, abs=1e-12)
    assert 0.0 <= sigmoid(x) <= 1.0


# ---- sources -------------------------------------------------------------------------------------------------

def test_real_sources_file_lists_the_veeam_repos_on_their_default_branch():
    s = load_sources(sources_file())
    assert [(r.name, r.branches) for r in s.repos] == [("github-workload", ("main",)), ("rapid-workloads", ("main",)),
                                                       ("dcc-frontend", ("dev",)), ("dcc-backend", ("dev",))]
    assert all(r.url == f"git@github.com:Veeam-Cloud/{r.name}.git" for r in s.repos)
    assert s.checkout_dir == config.DATA / "repos"  # the cells' clones: one clone per repo


def test_branch_patterns():
    r = RepoSource("x", "https://h.example/o/x.git", ("main", "release/*"))
    assert r.wants("main") and r.wants("release/1.0") and not r.wants("develop") and not r.wants("feature/release/x")


@pytest.mark.parametrize("kw", [{"name": "bad name"}, {"name": "../x"}, {"url": "http://h/o/x.git"},
                                {"url": "https://h/o/x"}, {"url": "git@github.com:o/x"}, {"url": "git@github.com:-oProxyCommand=x.git"},
                                {"url": "ssh://git@github.com/o/x.git"}, {"url": "git@github.com:o/x.git --upload-pack=x"}, {"branches": ()},
                                {"branches": ("",)}])
def test_repo_source_validation(kw):
    args = {"name": "x", "url": "https://h.example/o/x.git", "branches": ("*",), **kw}
    with pytest.raises(ValueError):
        RepoSource(**args)


def test_sources_file_options(tmp_path):
    f = tmp_path / "s.toml"
    f.write_text(f'checkout_dir = "{(tmp_path / "co").as_posix()}"\n[[repos]]\nname = "a"\n'
                 'url = "https://h.example/o/a.git"\n', encoding="utf-8")
    s = load_sources(f)
    assert s.checkout_dir == tmp_path / "co" and s.repos[0].branches == ("*",)
    assert s.get("a").git(s.checkout_dir).path == tmp_path / "co" / "a"
    with pytest.raises(KeyError):
        s.get("b")


def test_duplicate_repo_names_are_refused(tmp_path):
    f = tmp_path / "s.toml"
    f.write_text('[[repos]]\nname = "a"\nurl = "https://h.example/o/a.git"\n'
                 '[[repos]]\nname = "a"\nurl = "https://h.example/o/b.git"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        load_sources(f)


def test_source_git_fetches_only_its_branches(tmp_path):
    src = RepoSource("a", "https://h.example/o/a.git", ("dev",))
    g = src.git(tmp_path)
    assert g.patterns == ("dev",) and not g.fetches_all
    assert g.wants("dev") and not g.wants("feature/x")


def test_ssh_urls_are_accepted():
    assert RepoSource("x", "git@github.com:Veeam-Cloud/dcc-backend.git").url.startswith("git@")


@pytest.mark.parametrize("url", ["git@-oProxyCommand=x:o/r.git", "https://-x/o/r.git", "git@github.com:.x/r.git"])
def test_urls_that_could_read_as_options_are_refused(url):
    with pytest.raises(ValueError):
        RepoSource("x", url)


@pytest.mark.parametrize("url,ok", [("git@github.com:Veeam-Cloud/dcc-backend.git", True),
                                    ("https://github.com/o/r.git", True), ("git@-oProxyCommand=x:o/r.git", False),
                                    ("git@github.com:-x/r.git", False), ("http://github.com/o/r.git", False)])
def test_cell_clone_urls(url, ok):
    from weave import demo
    assert bool(demo.CLONE_URL.match(url)) is ok
