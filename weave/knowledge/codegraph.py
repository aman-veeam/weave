"""Code knowledge graph per cell, versioned by commit SHA.

Parsers: Python `ast` for .py; tree-sitter (treesitter.py) for Go, TypeScript, JavaScript and Kotlin, with the same
records: definitions, calls, imports and tests. A regex pass that finds declarations only remains for .vue files and
as the fallback when a grammar cannot load.
"""
import ast
import hashlib
import re
import threading
from collections import defaultdict
from pathlib import PurePosixPath

from .. import db
from ..control import bus
from ..cell import workspace
from . import treesitter

DECL = {
    ".go": [r"^func\s+(?:\([^)]*\)\s*)?(\w+)", r"^type\s+(\w+)\s+(?:struct|interface)"],
    ".ts": [r"^\s*(?:export\s+)?(?:async\s+)?function\s+(\w+)", r"^\s*(?:export\s+)?(?:abstract\s+)?class\s+(\w+)",
            r"^\s*(?:export\s+)?interface\s+(\w+)"],
}
DECL[".tsx"] = DECL[".js"] = DECL[".vue"] = DECL[".ts"]


def _module_of(path: str) -> str:
    p = PurePosixPath(path)
    parts = list(p.with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _is_test(path: str) -> bool:
    name = PurePosixPath(path).name
    return (path.startswith("tests/") or name.startswith("test_") or "/__tests__/" in f"/{path}"
            or "/src/test/" in f"/{path}" or "/androidTest/" in f"/{path}"
            or name.endswith(("_test.py", "_test.go", "Test.kt", "Tests.kt"))
            or any(name.endswith(f".{kind}{ext}") for kind in ("test", "spec")
                   for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs")))


def _sig(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:16]


def _python(path, src, nodes, edges, calls):
    try:
        tree = ast.parse(src.removeprefix("\ufeff"))  # a byte-order mark is valid UTF-8 but not valid Python
    except SyntaxError:
        return
    fid = f"file:{path}"
    test_file = _is_test(path)
    lines = src.splitlines()

    def seg(n) -> str:  # O(lines of n); ast.get_source_segment re-splits the whole file per node (O(n^2))
        return "\n".join(lines[n.lineno - 1:getattr(n, "end_lineno", n.lineno)])

    def visit(body, prefix, cls):
        for n in body:
            if isinstance(n, ast.ClassDef):
                sid = f"py:{path}::{prefix}{n.name}"
                nodes.append((sid, "class", n.name, path, n.lineno, _sig(seg(n))))
                edges.append((fid, sid, "defines"))
                visit(n.body, f"{prefix}{n.name}.", n.name)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                sid = f"py:{path}::{prefix}{n.name}"
                kind = "test" if test_file and n.name.startswith("test") else ("method" if cls else "function")
                nodes.append((sid, kind, n.name, path, n.lineno, _sig(seg(n))))
                edges.append((fid, sid, "defines"))
                for c in ast.walk(n):
                    if isinstance(c, ast.Call):
                        f = c.func
                        name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
                        if name:
                            calls.append((sid, name, kind == "test"))

    visit(tree.body, "", None)
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                edges.append((fid, f"mod:{a.name}", "imports"))
        elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
            edges.append((fid, f"mod:{n.module}", "imports"))


def _extract(files):
    """files: iterable of (path, source). Returns (nodes, edges); a node is (id, kind, name, file, line, sig)."""
    nodes, edges, calls, modules = [], [], [], []
    for path, src in files:
        ext = PurePosixPath(path).suffix
        nodes.append((f"file:{path}", "file", PurePosixPath(path).name, path, 1, _sig(src)))
        if ext == ".py":
            _python(path, src, nodes, edges, calls)
            mod = _module_of(path)
            nodes.append((f"mod:{mod}", "module", mod, path, 1, ""))
            edges.append((f"mod:{mod}", f"file:{path}", "module_of"))
        elif ext in treesitter.LANGUAGES and (
                m := treesitter.extract(path, src, _sig, nodes, edges, calls, _is_test(path))) is not None:
            modules.append(m)
        elif ext in DECL:
            for i, line in enumerate(src.removeprefix("\ufeff").splitlines(), 1):
                for rx in DECL[ext]:
                    m = re.match(rx, line)
                    if m:
                        sid = f"{ext[1:]}:{path}::{m.group(1)}"
                        nodes.append((sid, "symbol", m.group(1), path, i, _sig(line)))
                        edges.append((f"file:{path}", sid, "defines"))
    treesitter.link_imports(modules, edges)
    by_name = {}
    for sid, kind, name, *_ in nodes:
        if kind in ("function", "method", "class"):
            by_name.setdefault(name, []).append(sid)
    for src_id, name, from_test in calls:
        for dst in by_name.get(name, [])[:5]:  # name-based resolution; ambiguous names link to every match
            edges.append((src_id, dst, "calls"))
            if from_test:
                edges.append((dst, src_id, "tested_by"))
    ids = {n[0] for n in nodes}
    return nodes, [e for e in set(edges) if e[0] in ids and e[1] in ids]


def _wanted(path: str) -> bool:
    ext = PurePosixPath(path).suffix
    return ext == ".py" or ext in DECL or ext in treesitter.LANGUAGES


_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)  # one writer per graph (main or overlay)


def _old_callers(cid: str, ids: list[str]) -> set[str]:
    """Files that call these nodes, from the edges that are about to be replaced (removed nodes lose theirs)."""
    files = set()
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        files |= {r["file"] for r in db.rows(
            f"SELECT n.file FROM edges e JOIN nodes n ON n.cell=e.cell AND n.id=e.src WHERE e.cell=? AND e.kind='calls' "
            f"AND e.dst IN ({','.join('?' * len(chunk))})", (cid, *chunk))}
    return files


def _store(cid: str, sha: str, nodes, edges, change_id: str = "", source_run: str = "") -> dict:
    """Replace the cell's graph, then publish kg.node.changed (CDC) with exactly what moved. Caller holds _locks[cid]."""
    old = {r["id"]: (r["sig"], r["file"]) for r in db.rows("SELECT id, sig, file FROM nodes WHERE cell=?", (cid,))}
    new = {n[0]: (n[5], n[3]) for n in nodes}
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    # A node without an old signature (graph built before signatures existed) is unknown, not changed.
    modified = sorted(i for i in set(new) & set(old) if new[i][0] and old[i][0] and new[i][0] != old[i][0])
    ripple = _old_callers(cid, modified + removed) if old else set()  # 1 hop, as in the design doc
    with db.tx() as c:
        c.execute("DELETE FROM nodes WHERE cell=?", (cid,))
        c.execute("DELETE FROM edges WHERE cell=?", (cid,))
        c.executemany("INSERT OR REPLACE INTO nodes(cell,id,kind,name,file,line,sig,sha) VALUES(?,?,?,?,?,?,?,?)",
                      [(cid, n[0], n[1], n[2], n[3], n[4], n[5], sha) for n in nodes])
        c.executemany("INSERT INTO edges VALUES(?,?,?,?)", [(cid, *e) for e in edges])
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (f"graph_sha:{cid}", sha))
    changed = added + removed + modified
    if changed and old:  # the very first build is a load, not a change
        files = {new.get(i, old.get(i))[1] for i in changed} | ripple
        bus.publish("kg.node.changed", change_id, "knowledge_ingestor", cell=cid, sha=sha, added=added[:200],
                    removed=removed[:200], modified=modified[:200], files=sorted(files), source_run=source_run)
    return {**stats(cid), "added": len(added), "removed": len(removed), "modified": len(modified)}


def build(cell: dict, force: bool = False) -> dict:
    """(Re)build the graph for the cell's base branch HEAD. Skips when the SHA has not moved."""
    with _locks[cell["id"]]:
        return _build(cell, force)


def _build(cell: dict, force: bool) -> dict:
    repo, cid = cell["repo"], cell["id"]
    sha = workspace.git(repo, "rev-parse", cell.get("base_branch", "main")).strip()
    unsigned = db.one("SELECT 1 FROM nodes WHERE cell=? AND sig='' AND kind!='module' LIMIT 1", (cid,))
    if not force and db.setting(f"graph_sha:{cid}") == sha and not unsigned:
        return stats(cid)
    paths = [p for p in workspace.git(repo, "ls-tree", "-z", "-r", "--name-only", sha).split("\0") if p and _wanted(p)]
    nodes, edges = _extract(workspace.show_many(repo, sha, paths))
    return _store(cid, sha, nodes, edges)


def overlay_id(cell_id: str, change_id: str) -> str:
    return f"{cell_id}@{change_id}"


def build_overlay(cell: dict, change_id: str, wt, source_run: str = "") -> dict:
    """Branch overlay for one change, read from the worktree on disk (uncommitted edits included). Rebuilt after
    every agent write, so other agents in the change see new symbols at once. Never touches the main graph."""
    with _locks[overlay_id(cell["id"], change_id)]:  # Development and Test write in parallel
        return _build_overlay(cell, change_id, wt, source_run)


def _build_overlay(cell: dict, change_id: str, wt, source_run: str) -> dict:
    paths = [p for p in workspace.git(wt, "ls-files", "-z", "-co", "--exclude-standard").split("\0") if p and _wanted(p)]
    files = []
    for p in paths:
        f = wt / p
        if f.is_file():
            files.append((p, f.read_text("utf-8", "replace")))
    nodes, edges = _extract(files)
    oid = overlay_id(cell["id"], change_id)
    if not db.one("SELECT 1 FROM nodes WHERE cell=? LIMIT 1", (oid,)):  # seed from main so the first diff is real
        base = db.rows("SELECT id,kind,name,file,line,sig,sha FROM nodes WHERE cell=?", (cell["id"],))
        with db.tx() as c:
            c.executemany("INSERT OR REPLACE INTO nodes(cell,id,kind,name,file,line,sig,sha) VALUES(?,?,?,?,?,?,?,?)",
                          [(oid, b["id"], b["kind"], b["name"], b["file"], b["line"], b["sig"], b["sha"]) for b in base])
    return _store(oid, "worktree:" + workspace.head_sha(wt)[:12], nodes, edges, change_id, source_run)


def stats(cid: str) -> dict:
    r = db.one("SELECT COUNT(*) n, MAX(sha) sha FROM nodes WHERE cell=?", (cid,))
    e = db.one("SELECT COUNT(*) n FROM edges WHERE cell=?", (cid,))
    return {"nodes": r["n"], "edges": e["n"], "sha": r["sha"] or ""}


def find(cid: str, name: str, limit: int = 10) -> list[dict]:
    name = (name or "").strip()
    if not name:
        return []
    last = re.split(r"[.:/]", name)[-1]
    hits = db.rows("SELECT * FROM nodes WHERE cell=? AND kind!='module' AND (name=? OR id LIKE ?) LIMIT ?",
                   (cid, last, f"%::{name}", limit))
    if not hits:
        hits = db.rows("SELECT * FROM nodes WHERE cell=? AND kind!='module' AND (name LIKE ? OR file LIKE ?) LIMIT ?",
                       (cid, f"%{last}%", f"%{name}%", limit))
    return hits


def node(cid: str, nid: str):
    return db.one("SELECT * FROM nodes WHERE cell=? AND id=?", (cid, nid))


def related(cid: str, nid: str, kind: str, direction: str = "in") -> list[dict]:
    col, other = ("dst", "src") if direction == "in" else ("src", "dst")
    return db.rows(f"SELECT n.* FROM edges e JOIN nodes n ON n.cell=e.cell AND n.id=e.{other} "
                   f"WHERE e.cell=? AND e.{col}=? AND e.kind=?", (cid, nid, kind))


def impact(cid: str, node_ids: list[str]) -> dict:
    """Blast radius: the nodes themselves, their callers (1 hop), and the tests that exercise them."""
    files, callers, tests = set(), set(), set()
    for nid in node_ids:
        n = node(cid, nid)
        if not n:
            continue
        files.add(n["file"])
        for m in related(cid, f"file:{n['file']}", "module_of", "in"):
            for imp in related(cid, m["id"], "imports", "in"):
                (tests if _is_test(imp["file"]) else callers).add(imp["file"])
        targets = [nid] + ([x["id"] for x in related(cid, nid, "defines", "out")] if n["kind"] == "file" else [])
        for t in targets:
            for c in related(cid, t, "calls", "in"):
                (tests if _is_test(c["file"]) else callers).add(c["file"])
            for t2 in related(cid, t, "tested_by", "out"):
                tests.add(t2["file"])
    callers -= files
    return {"files": sorted(files), "callers": sorted(callers), "tests": sorted(tests - files)}
