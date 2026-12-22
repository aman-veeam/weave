"""GitRepo against real git repositories: clone, fetch/prune, branches, file lists, changes, blob reads."""
import pytest

from weave.rag.gitsource import Changes, GitError, GitRepo

from .fakes import GitFixture


@pytest.fixture
def origin(tmp_path):
    o = GitFixture(tmp_path / "origin")
    o.commit("initial", {"app/main.py": "print('hi')\n", "README.md": "# r\n", "docs/a.md": "a\n"})
    return o


@pytest.fixture
def clone(origin, tmp_path):
    g = GitRepo("demo", tmp_path / "clone", url=str(origin.path))
    g.ensure_cloned()
    return g


def test_ensure_cloned_clones_once(origin, tmp_path):
    g = GitRepo("demo", tmp_path / "c2", url=str(origin.path))
    assert g.ensure_cloned() is True
    assert g.ensure_cloned() is False


def test_ensure_cloned_without_url_or_repo_fails(tmp_path):
    with pytest.raises(GitError, match="no clone URL"):
        GitRepo("x", tmp_path / "none").ensure_cloned()


def test_clone_does_not_check_out_files(clone):
    assert not (clone.path / "app" / "main.py").exists()  # indexing reads git objects, never the working tree


def test_branches_lists_remote_branches_without_head(origin, clone):
    origin.branch("develop")
    origin.branch("feature/x-1")
    clone.fetch()
    sha = origin.head()
    assert clone.branches() == {"main": sha, "develop": sha, "feature/x-1": sha}


def test_fetch_picks_up_new_commits_and_prunes_deleted_branches(origin, clone):
    origin.branch("gone")
    clone.fetch()
    assert "gone" in clone.branches()
    new = origin.commit("more", {"app/new.py": "x = 1\n"})
    origin.git("branch", "-D", "gone")
    clone.fetch()
    assert clone.branches() == {"main": new}


def test_list_files_is_sorted_and_recursive(origin, clone):
    assert clone.list_files(origin.head()) == ["README.md", "app/main.py", "docs/a.md"]


def test_list_files_leaves_out_symlinks(origin, clone):
    origin.add_symlink("link.py", "app/main.py")
    sha = origin.commit("link")
    clone.fetch()
    assert "link.py" not in clone.list_files(sha)


def test_changes_classifies_add_modify_delete_and_rename(origin, clone):
    old = origin.head()
    origin.git("mv", "docs/a.md", "docs/b.md")
    new = origin.commit("changes", {"app/main.py": "print('bye')\n", "app/added.py": "y = 2\n"}, remove=["README.md"])
    clone.fetch()
    ch = clone.changes(old, new)
    assert ch == Changes(upserted=("app/added.py", "app/main.py", "docs/b.md"), deleted=("README.md", "docs/a.md"))
    assert not ch.is_empty


def test_changes_between_equal_commits_is_empty(origin, clone):
    assert clone.changes(origin.head(), origin.head()).is_empty


def test_changes_ignore_new_symlinks(origin, clone):
    old = origin.head()
    origin.add_symlink("link.py", "app/main.py")
    new = origin.commit("link")
    clone.fetch()
    assert clone.changes(old, new).is_empty


def test_read_files_returns_blob_sha_and_exact_bytes(origin, clone):
    data = b"\xef\xbb\xbfline1\r\nline2\x00binary"
    sha = origin.commit("bytes", {"raw.bin": data})
    clone.fetch()
    got = clone.read_files(sha, ["raw.bin", "app/main.py"])
    assert got["raw.bin"] == (origin.blob_sha(sha, "raw.bin"), data)
    assert got["app/main.py"][1] == b"print('hi')\n"


def test_read_files_handles_spaces_and_unicode_in_paths(origin, clone):
    sha = origin.commit("names", {"dir with space/naïve file.py": "z = 3\n"})
    clone.fetch()
    assert "dir with space/naïve file.py" in clone.list_files(sha)
    assert clone.read_files(sha, ["dir with space/naïve file.py"])["dir with space/naïve file.py"][1] == b"z = 3\n"


def test_read_files_skips_missing_paths(origin, clone):
    assert set(clone.read_files(origin.head(), ["nope.py", "README.md"])) == {"README.md"}


def test_read_files_empty_list(origin, clone):
    assert clone.read_files(origin.head(), []) == {}


@pytest.mark.parametrize("bad", ["main", "HEAD", "abc", "g" * 40, "A" * 40, "--all", None])
def test_commit_arguments_must_be_full_shas(clone, bad):
    with pytest.raises(GitError, match="not a full commit SHA"):
        clone.list_files(bad)
    with pytest.raises(GitError):
        clone.changes(bad, "a" * 40)


def test_git_errors_name_the_repo(clone):
    with pytest.raises(GitError, match="in demo"):
        clone.list_files("b" * 40)  # well-formed but unknown commit


# ---- narrowed fetch: only the wanted branches (a big repo has thousands) --------------------------------------------

def _narrow(origin, tmp_path, patterns):
    g = GitRepo("demo", tmp_path / "narrow", url=str(origin.path), patterns=patterns)
    g.ensure_cloned()
    return g


def test_narrow_clone_fetches_only_wanted_branches(origin, tmp_path):
    origin.branch("develop")
    origin.branch("feature/x-1")
    g = _narrow(origin, tmp_path, ("main",))
    assert g.branches() == {"main": origin.head()}


def test_narrow_clone_does_not_check_out_files(origin, tmp_path):
    g = _narrow(origin, tmp_path, ("main",))
    assert not (g.path / "app" / "main.py").exists()


def test_narrow_clone_has_the_objects_to_read(origin, tmp_path):
    g = _narrow(origin, tmp_path, ("main",))
    assert g.list_files(origin.head()) == ["README.md", "app/main.py", "docs/a.md"]


def test_narrow_fetch_supports_glob_patterns(origin, tmp_path):
    origin.branch("release/1.0")
    origin.branch("release/1.1")
    origin.branch("feature/y")
    g = _narrow(origin, tmp_path, ("main", "release/*"))
    assert set(g.branches()) == {"main", "release/1.0", "release/1.1"}


def test_narrow_fetch_picks_up_new_commits(origin, tmp_path):
    g = _narrow(origin, tmp_path, ("main",))
    new = origin.commit("more", {"app/new.py": "x = 1\n"})
    g.fetch()
    assert g.branches() == {"main": new}


def test_narrow_fetch_drops_a_wanted_branch_deleted_on_the_remote(origin, tmp_path):
    origin.branch("release/1.0")
    g = _narrow(origin, tmp_path, ("main", "release/*"))
    origin.git("branch", "-D", "release/1.0")
    g.fetch()
    assert set(g.branches()) == {"main"}


def test_narrow_fetch_leaves_unwanted_refs_alone(origin, tmp_path):
    g = _narrow(origin, tmp_path, ("main",))
    g.run("update-ref", "refs/remotes/origin/other", origin.head())  # e.g. fetched earlier by a wider source
    g.fetch()
    assert set(g.branches()) == {"main", "other"}


def test_narrow_fetch_with_no_matching_branch_fetches_nothing(origin, tmp_path):
    g = _narrow(origin, tmp_path, ("nope",))
    assert g.branches() == {}


def test_narrow_fetch_into_an_existing_single_branch_clone(origin, tmp_path):
    origin.branch("develop")
    dst = tmp_path / "cell"
    origin_url = str(origin.path)
    GitRepo("x", tmp_path).run("clone", "-q", "--single-branch", "--branch", "main", origin_url, str(dst))
    g = GitRepo("demo", dst, url=origin_url, patterns=("main",))
    assert g.ensure_cloned() is False
    new = origin.commit("more", {"app/new.py": "x = 1\n"})
    g.fetch()
    assert g.branches() == {"main": new}


def test_star_pattern_keeps_fetching_every_branch(origin, clone):
    assert clone.fetches_all
    origin.branch("develop")
    clone.fetch()
    assert set(clone.branches()) == {"main", "develop"}
