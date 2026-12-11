"""Safe metadata filters for PGVectorStore.

PGVectorStore 0.10.0 pastes filter keys and values straight into SQL text (`metadata_->>'{key}' = '{value}'`),
without escaping. So every key and value must be checked here before it reaches LlamaIndex. Only a small,
quote-free character set is allowed; anything else is rejected, never escaped.

Second trap: for EQ/NE the library first tries float(value) and, if that works ("2024", "1e5", "nan"), compares
`(metadata_->>key)::float`, which crashes on any row whose value is not a number. So equals/not_equals are built
as IN/NOT IN with one value: that path always compares text. Both traps are shown in tests/rag/test_vector_table.py.
"""
import re

from llama_index.core.vector_stores.types import (
    FilterCondition,
    FilterOperator,
    MetadataFilter,
    MetadataFilters,
)

KEY = re.compile(r"^[a-z_][a-z0-9_]{0,40}$")
VALUE = re.compile(r"^[A-Za-z0-9._/@+:-]{1,200}$")  # repo names, branches, paths without spaces, access classes


def check_key(key: str) -> str:
    if not isinstance(key, str) or not KEY.match(key):
        raise ValueError(f"filter key must match {KEY.pattern}, got {key!r}")
    return key


def check_value(value: str) -> str:
    if not isinstance(value, str) or not VALUE.match(value):
        raise ValueError(f"filter value must match {VALUE.pattern}, got {value!r}")
    return value


class FilterBuilder:
    """Collects conditions and builds one MetadataFilters (all conditions must hold, AND)."""

    def __init__(self):
        self._filters: list[MetadataFilter] = []

    def equals(self, key: str, value: str) -> "FilterBuilder":
        return self.one_of(key, [value])

    def not_equals(self, key: str, value: str) -> "FilterBuilder":
        """Rows whose value differs. Rows without the key are excluded too (SQL NULL never matches NOT IN)."""
        return self._add(key, [value], FilterOperator.NIN)

    def one_of(self, key: str, values: list[str]) -> "FilterBuilder":
        return self._add(key, values, FilterOperator.IN)

    def _add(self, key: str, values: list[str], operator: FilterOperator) -> "FilterBuilder":
        if not isinstance(values, list) or not values:
            raise ValueError("a non-empty list of values is required")
        self._filters.append(MetadataFilter(key=check_key(key), value=[check_value(v) for v in values], operator=operator))
        return self

    @property
    def count(self) -> int:
        return len(self._filters)

    def sql(self) -> tuple[str, dict]:
        """The same conditions as a WHERE fragment with bound parameters, for the searches we run in SQL ourselves
        (keywords, graph). One builder feeds every list, so no list can apply a different filter."""
        clauses, params = [], {}
        for i, f in enumerate(self._filters):
            op = "= ANY" if f.operator == FilterOperator.IN else "<> ALL"  # NULL (key missing) matches neither
            clauses.append(f"metadata_->>'{f.key}' {op}(CAST(:f{i} AS text[]))")
            params[f"f{i}"] = list(f.value)
        return (" AND ".join(clauses) or "TRUE"), params

    def build(self) -> MetadataFilters | None:
        """None when no condition was added (PGVectorStore then filters nothing)."""
        if not self._filters:
            return None
        return MetadataFilters(filters=list(self._filters), condition=FilterCondition.AND)
