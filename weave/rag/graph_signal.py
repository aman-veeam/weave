"""The code graph as a retrieval signal: which places in the code the question names, and which sit next to them.

A WEAVE cell has one graph (`codegraph.build`), only for its base branch. RAG indexes repos and branches, so a graph
applies to the chunks of (the cell's repo, its base branch) and to nothing else, and only while that branch is indexed
at the commit the graph was built at (otherwise line numbers may not match). The cell's RAG repo name is the cell id
(how `sync_cell` indexes the clone) or the name in its `url` (how a GitHub source is named in rag_sources.toml).

For a question we resolve the symbols it names and rank their places:
  tier 1: where the symbol is defined;
  tier 2: its 1-hop callers, the tests linked by `tested_by`, and what it calls;
  tier 3: the files that import its module and the modules its file imports (their first chunk, where the imports are).
Turning places into chunks, behind the access filter, is `lists.GraphRetriever`'s job.
"""
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath

from .. import db
from ..knowledge import codegraph
from .identifiers import TOKEN, expand

MIN_PHRASE = 5  # shorter joined words ("isa") are noise, not symbol names
MAX_WORDS = 3  # "restore pvc snapshot" -> restorepvcsnapshot
NON_SYMBOL_KINDS = ("file", "module")
# camelCase, HTTPServer, k8s, snake_case, kebab-case
CODE_SHAPED = re.compile(r"[a-z][A-Z]|[A-Z]{2}[a-z]|[A-Za-z]\d|\d[A-Za-z]|[_-]")


@dataclass(frozen=True)
class GraphTarget:
    repos: tuple[str, ...]  # names the cell's chunks may carry in the index
    branch: str
    sha: str                # the commit the graph was built at: the branch must be indexed at this commit
    path: str
    line: int               # the chunk that contains this line (file and module nodes sit on line 1)


def symbol_keys(query: str) -> list[str]:
    """Names to look up, most specific first, compared without case, underscores or hyphens.

    A code-shaped token (`restorePvc`, `discovery_document`, `PvcRestorer`) names a symbol by itself. Plain words only
    count joined as a phrase ("discovery document" -> discoverydocument), so "run" or "find" in a sentence do not pull
    in every function with that name."""
    keys = [expand(t)[0] for t in TOKEN.findall(query) if CODE_SHAPED.search(t)]
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", query)]
    phrases = ["".join(words[i:i + n]) for n in range(MAX_WORDS, 1, -1) for i in range(len(words) - n + 1)]
    return list(dict.fromkeys([*keys, *(p for p in phrases if len(p) >= MIN_PHRASE)]))


class GraphSignal:
    def __init__(self, cells: Callable[[], dict[str, dict]]):
        self._cells = cells

    def targets(self, query: str) -> list[GraphTarget]:
        """Places in the code for the query, best first; empty when no cell has a graph that names a symbol of it."""
        keys = symbol_keys(query)
        if not keys:
            return []
        ranked: list[tuple[int, GraphTarget]] = []
        for cid, cell in self._cells().items():
            sha = db.setting(f"graph_sha:{cid}")
            if not sha or sha.startswith("worktree:"):  # overlays belong to one change, never to the index
                continue
            names = tuple(dict.fromkeys([cid, PurePosixPath(cell.get("url", "")).stem or cid]))
            ranked += _cell_targets(cid, names, cell.get("base_branch", "main"), sha, keys)
        ranked.sort(key=lambda t: t[0])  # stable: within a tier, the order of the query's keys and then of the cells
        return list(dict.fromkeys(t for _, t in ranked))


def _cell_targets(cid: str, repos: tuple[str, ...], branch: str, sha: str,
                  keys: list[str]) -> list[tuple[int, GraphTarget]]:
    def at(node: dict) -> GraphTarget:
        return GraphTarget(repos, branch, sha, node["file"], node["line"])

    def related(nid: str, kind: str, direction: str) -> list[dict]:  # fixed order: the graph returns rows unordered
        return sorted(codegraph.related(cid, nid, kind, direction), key=lambda n: (n["file"], n["line"]))

    out = []
    for d in _definitions(cid, keys):
        out.append((1, at(d)))
        for kind, way in (("calls", "in"), ("tested_by", "out"), ("tested_by", "in"), ("calls", "out")):
            out += [(2, at(n)) for n in related(d["id"], kind, way)]
        file = f"file:{d['file']}"
        importers = [i for m in related(file, "module_of", "in") for i in related(m["id"], "imports", "in")]
        out += [(3, at(n)) for n in importers + related(file, "imports", "out")]
    return out


def _definitions(cid: str, keys: list[str]) -> list[dict]:
    """Graph nodes whose name matches a key, in the order of the keys."""
    marks = ",".join("?" * len(keys))
    rows = db.rows(f"SELECT id, kind, name, file, line FROM nodes WHERE cell=? AND kind NOT IN ('file','module') "
                   f"AND lower(replace(name,'_','')) IN ({marks})", (cid, *keys))
    return sorted(rows, key=lambda r: (keys.index(r["name"].replace("_", "").lower()), r["file"], r["line"]))

