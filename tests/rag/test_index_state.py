"""IndexState validation and IndexStateRepository get/set/all/delete against real Postgres."""
import dataclasses

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from weave.rag.index_state import IndexState, IndexStateRepository

SHA1 = "a" * 40
SHA1_B = "b" * 40
SHA256 = "c" * 64


@pytest.fixture
def repo(migrated_db):
    return IndexStateRepository(migrated_db)


# ---- IndexState (no database) ---------------------------------------------------------------------------------

def test_state_is_read_only():
    s = IndexState("r", "main", SHA1, "m")
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.indexed_sha = SHA1_B


@pytest.mark.parametrize("sha", [SHA1, SHA256])
def test_state_accepts_sha1_and_sha256(sha):
    assert IndexState("r", "main", sha, "m").indexed_sha == sha


@pytest.mark.parametrize("sha", ["", "a" * 39, "a" * 41, "A" * 40, "g" * 40, "a" * 63, None])
def test_state_rejects_bad_sha(sha):
    with pytest.raises(ValueError):
        IndexState("r", "main", sha, "m")


@pytest.mark.parametrize("field", ["repo", "branch", "model_id"])
@pytest.mark.parametrize("bad", ["", "x" * 201, None])
def test_state_rejects_bad_text_fields(field, bad):
    kwargs = {"repo": "r", "branch": "main", "indexed_sha": SHA1, "model_id": "m", field: bad}
    with pytest.raises(ValueError):
        IndexState(**kwargs)


# ---- repository ------------------------------------------------------------------------------------------------

def test_get_missing_returns_none(repo):
    assert repo.get("nope", "main") is None


def test_set_then_get_round_trip(repo):
    saved = repo.set(IndexState("k8s-restore", "main", SHA1, "qwen3-emb-0.6b@1024"))
    assert saved.updated_at is not None
    got = repo.get("k8s-restore", "main")
    assert got == saved
    assert (got.repo, got.branch, got.indexed_sha, got.model_id) == ("k8s-restore", "main", SHA1, "qwen3-emb-0.6b@1024")


def test_set_again_replaces_and_moves_updated_at(repo):
    first = repo.set(IndexState("r", "main", SHA1, "m1"))
    second = repo.set(IndexState("r", "main", SHA1_B, "m2"))
    assert (second.indexed_sha, second.model_id) == (SHA1_B, "m2")
    assert second.updated_at > first.updated_at
    assert len(repo.all()) == 1


def test_branches_are_separate(repo):
    repo.set(IndexState("r", "main", SHA1, "m"))
    repo.set(IndexState("r", "dev", SHA1_B, "m"))
    assert repo.get("r", "main").indexed_sha == SHA1 and repo.get("r", "dev").indexed_sha == SHA1_B


def test_all_is_sorted_by_repo_then_branch(repo):
    for r, b in [("zeta", "main"), ("alpha", "main"), ("alpha", "dev")]:
        repo.set(IndexState(r, b, SHA1, "m"))
    assert [(s.repo, s.branch) for s in repo.all()] == [("alpha", "dev"), ("alpha", "main"), ("zeta", "main")]


def test_all_empty(repo):
    assert repo.all() == []


def test_delete_reports_whether_a_row_went(repo):
    repo.set(IndexState("r", "main", SHA1, "m"))
    assert repo.delete("r", "main") is True
    assert repo.delete("r", "main") is False
    assert repo.get("r", "main") is None


def test_values_are_bound_not_pasted_into_sql(repo):
    sneaky = "x'); DROP TABLE knowledge.index_state; --"
    repo.set(IndexState(sneaky, "main", SHA1, "m"))
    assert repo.get(sneaky, "main").repo == sneaky
    assert len(repo.all()) == 1


def test_database_also_enforces_the_sha_rule(migrated_db):
    # Defence in depth: even SQL that bypasses IndexState cannot store a bad SHA.
    with pytest.raises(IntegrityError):
        with migrated_db.engine.begin() as c:
            c.execute(text("INSERT INTO knowledge.index_state(repo, branch, indexed_sha, model_id) "
                           "VALUES ('r', 'main', 'not-a-sha', 'm')"))
