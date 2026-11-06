import argparse
import os
import sys

if sys.argv[1:2] == ["fetch-models"]:
    os.environ["WEAVE_ALLOW_DOWNLOAD"] = "1"  # the one command allowed to use the network

from . import config


def main():
    ap = argparse.ArgumentParser(prog="weave")
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("web", help="start the WEAVE console (local only)")
    w.add_argument("--port", type=int, default=8765)
    d = sub.add_parser("demo-init", help="create the demo Kubernetes repo and build its code graph")
    d.add_argument("--force", action="store_true")
    sub.add_parser("mcp", help="start the read-only knowledge MCP server (stdio) for Claude")
    sub.add_parser("verify", help="check the audit hash chain and every design doc history")
    g = sub.add_parser("graph", help="rebuild the code graph for a cell")
    g.add_argument("cell")
    pr = sub.add_parser("prune", help="delete old events, traces and overlay graphs of finished changes (never audit)")
    pr.add_argument("--days", type=int, default=30)
    sub.add_parser("fetch-models", help="download the local embedding/rerank models once")
    sub.add_parser("reindex", help="rebuild the design-doc search index")
    s = sub.add_parser("search", help="search the design docs from the terminal")
    s.add_argument("query")
    a = ap.parse_args()

    if a.cmd == "web":
        print("Starting the WEAVE console (first start can take a while)...", flush=True)
        from .web import run
        run(a.port)
    elif a.cmd == "demo-init":
        from .demo import init
        init(a.force)
    elif a.cmd == "mcp":
        from .mcp_server import serve
        serve()
    elif a.cmd == "verify":
        from .control import audit
        from .knowledge import store
        ok, n, why = audit.verify()
        print(f"Audit chain: {'intact' if ok else 'BROKEN: ' + why} ({n} events verified)")
        bad = [x["title"] for x in store.all_docs() if not store.verify_chain(x["id"])]
        print("Design doc histories intact." if not bad else "BROKEN doc history: " + ", ".join(bad))
        sys.exit(0 if ok and not bad else 1)
    elif a.cmd == "graph":
        from .cell import cells
        from .knowledge import codegraph
        print(codegraph.build(cells.get(a.cell), force=True))
    elif a.cmd == "prune":
        from .maintenance import prune
        print(prune(max(1, a.days)))
    elif a.cmd == "fetch-models":
        from .knowledge import index
        index.fetch_models()
        print("Models are ready. The knowledge service now runs fully offline.")
    elif a.cmd == "reindex":
        from .knowledge import index, store
        for x in store.all_docs():
            print(x["title"], index.reindex_doc(x["id"]), "chunks")
    elif a.cmd == "search":
        from .knowledge import index
        for r in index.search(a.query):
            print(f"\n[{r['title']} > {r['section']}] v{r['version']} score={r['score']}\n{r['text'][:300]}")


main()
