"""EmbeddingCache on real Postgres (migration 002)."""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from weave.rag.embedding_cache import EmbeddingCache, content_hash

H1, H2 = content_hash("one"), content_hash("two")


@pytest.fixture
def cache(migrated_db):
    return EmbeddingCache(migrated_db)


def test_content_hash_is_sha256_hex():
    import hashlib
    assert content_hash("é") == hashlib.sha256("é".encode()).hexdigest()


def test_round_trip_keeps_float32_precision(cache):
    v = [0.1, -0.25, 3.0e-5, 1.0]
    assert cache.put_many("m", {H1: v}) == 1
    got = cache.get_many("m", [H1])[H1]
    assert got == pytest.approx(v, rel=1e-6)  # Postgres real = 4-byte float


def test_missing_hashes_are_simply_absent(cache):
    cache.put_many("m", {H1: [1.0]})
    assert set(cache.get_many("m", [H1, H2])) == {H1}


def test_models_are_kept_apart(cache):
    cache.put_many("m1", {H1: [1.0]})
    cache.put_many("m2", {H1: [2.0]})
    assert cache.get_many("m1", [H1])[H1] == [1.0] and cache.get_many("m2", [H1])[H1] == [2.0]
    assert (cache.count("m1"), cache.count("m2"), cache.count()) == (1, 1, 2)


def test_existing_rows_are_not_overwritten(cache):
    cache.put_many("m", {H1: [1.0]})
    assert cache.put_many("m", {H1: [9.0], H2: [2.0]}) == 1
    assert cache.get_many("m", [H1])[H1] == [1.0]


def test_empty_inputs(cache):
    assert cache.get_many("m", []) == {} and cache.put_many("m", {}) == 0


def test_duplicate_hashes_in_a_request_are_fine(cache):
    cache.put_many("m", {H1: [1.0]})
    assert list(cache.get_many("m", [H1, H1])) == [H1]


@pytest.mark.parametrize("bad", ["abc", "G" * 64, "a" * 63, "'; DROP TABLE x; --"])
def test_hashes_are_validated(cache, bad):
    with pytest.raises(ValueError):
        cache.get_many("m", [bad])
    with pytest.raises(ValueError):
        cache.put_many("m", {bad: [1.0]})


def test_empty_vector_is_rejected(cache):
    with pytest.raises(ValueError):
        cache.put_many("m", {H1: []})


def test_database_constraints_back_up_the_checks(migrated_db):
    with pytest.raises(IntegrityError):
        with migrated_db.engine.begin() as c:
            c.execute(text("INSERT INTO knowledge.embedding_cache(content_hash, model_id, embedding) "
                           "VALUES ('nothex', 'm', ARRAY[1.0]::real[])"))
