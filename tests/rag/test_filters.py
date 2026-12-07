"""FilterBuilder: only safe keys/values reach PGVectorStore, and equality is built on the text-only IN path."""
import pytest
from llama_index.core.vector_stores.types import FilterCondition, FilterOperator

from weave.rag.filters import FilterBuilder, check_key, check_value


@pytest.mark.parametrize("key", ["repo", "access_class", "_x", "a" * 41])
def test_accepts_safe_keys(key):
    assert check_key(key) == key


@pytest.mark.parametrize("key", ["", "Repo", "1repo", "re-po", "repo'", "repo name", "a" * 42, None, 1])
def test_rejects_unsafe_keys(key):
    with pytest.raises(ValueError):
        check_key(key)


@pytest.mark.parametrize("value", ["k8s-restore", "main", "feature/x-1", "src/restore/api.py", "restricted",
                                   "user@host", "v1.2+build:3", "2024", "a" * 200])
def test_accepts_safe_values(value):
    assert check_value(value) == value


@pytest.mark.parametrize("value", ["", "x' OR '1'='1", "a;b", 'say "hi"', "a b", "back\\slash", "pct%", "new\nline",
                                   "a" * 201, None, 3, ["x"]])
def test_rejects_unsafe_values(value):
    with pytest.raises(ValueError):
        check_value(value)


def test_empty_builder_builds_none():
    b = FilterBuilder()
    assert b.count == 0 and b.build() is None


def test_equals_is_built_as_in_with_one_value():
    f = FilterBuilder().equals("repo", "k8s-restore").build()
    assert f.condition == FilterCondition.AND
    (only,) = f.filters
    assert (only.key, only.operator, only.value) == ("repo", FilterOperator.IN, ["k8s-restore"])


def test_not_equals_is_built_as_not_in():
    (only,) = FilterBuilder().not_equals("access_class", "restricted").build().filters
    assert (only.operator, only.value) == (FilterOperator.NIN, ["restricted"])


def test_one_of_keeps_order_and_values():
    (only,) = FilterBuilder().one_of("repo", ["a", "b", "c"]).build().filters
    assert (only.operator, only.value) == (FilterOperator.IN, ["a", "b", "c"])


def test_conditions_chain_and_count():
    b = FilterBuilder().equals("repo", "a").not_equals("access_class", "restricted").one_of("source", ["code", "doc"])
    assert b.count == 3
    assert [f.key for f in b.build().filters] == ["repo", "access_class", "source"]


def test_build_returns_independent_lists():
    b = FilterBuilder().equals("repo", "a")
    first = b.build()
    b.equals("branch", "main")
    assert len(first.filters) == 1 and len(b.build().filters) == 2


@pytest.mark.parametrize("values", [[], "abc", None, ["ok", "bad value"], ["ok", "x'y"]])
def test_one_of_rejects_bad_lists(values):
    with pytest.raises(ValueError):
        FilterBuilder().one_of("repo", values)


def test_rejected_condition_is_not_added():
    b = FilterBuilder().equals("repo", "a")
    with pytest.raises(ValueError):
        b.equals("repo", "x' OR '1'='1")
    assert b.count == 1
