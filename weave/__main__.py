import argparse
import os
import sys

if sys.argv[1:2] in (["fetch-models"], ["rag-fetch-models"]):
    os.environ["WEAVE_ALLOW_DOWNLOAD"] = "1"  # the one command allowed to use the network

from . import config


def main():
    ap = argparse.ArgumentParser(prog="weave")
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("web", help="start the WEAVE console (local only)")
    w.add_argument("--port", type=int, default=8765)
    d = sub.add_parser("demo-init", help="create the demo Kubernetes repo and build its code graph")
    d.add_argument("--force", action="store_true")
    d.add_argument("--if-missing", action="store_true", help="do nothing if the demo repo exists (for start-up scripts)")
    cc = sub.add_parser("cells-clone", help="clone the cells that have a url (RW-AMER-PROD-TEST repos) and build their graphs")
    cc.add_argument("--force", action="store_true", help="delete and re-clone existing ones")
    sub.add_parser("mcp", help="start the read-only knowledge MCP server (stdio) for Claude")
    sub.add_parser("agents", help="print the agent cards (policy.toml, cells.toml and the role prompts)")
    sub.add_parser("opa-sync", help="push policy.toml to the OPA policy server and print its status")
    sub.add_parser("verify", help="check the audit hash chain and every design doc history")
    g = sub.add_parser("graph", help="rebuild the code graph for a cell")
    g.add_argument("cell")
    pr = sub.add_parser("prune", help="delete old events, traces and overlay graphs of finished changes (never audit)")
    pr.add_argument("--days", type=int, default=30)
    sub.add_parser("fetch-models", help="download the local embedding/rerank models once")
    sub.add_parser("cache-clear", help="delete every entry of the gateway's semantic cache (needs Postgres)")
    sub.add_parser("reindex", help="rebuild the design-doc search index")
    s = sub.add_parser("search", help="search the design docs from the terminal")
    s.add_argument("query")
    sub.add_parser("rag-secret", help="create the knowledge-database password file (never overwrites)")
    sub.add_parser("rag-migrate", help="apply pending knowledge-database migrations")
    sub.add_parser("rag-status", help="show knowledge-database health, migrations and indexed repos")
    sub.add_parser("rag-backfill-identifiers", help="add split-identifier keywords to chunks indexed before migration 003")
    sub.add_parser("rag-fetch-models", help="download the pinned embedding and re-ranking models once")
    ri = sub.add_parser("rag-ingest", help="index every wanted branch of the repos in rag_sources.toml")
    ri.add_argument("--repo", action="append", help="only this repo (repeatable)")
    ri.add_argument("--no-fetch", action="store_true", help="use the local clones as they are")
    rs = sub.add_parser("rag-search", help="search the knowledge index")
    rs.add_argument("query")
    rs.add_argument("--repo", action="append")
    rs.add_argument("--branch", action="append")
    rs.add_argument("--source", choices=["code", "doc", "design"])
    rs.add_argument("-k", type=int, default=5)
    rs.add_argument("--no-rerank", action="store_true")
    rs.add_argument("--context", action="store_true", help="print the packed, cited context block")
    sub.add_parser("rag-designs-sync", help="index approved design docs as repo design-docs (side by side with "
                                            "search_designs, for comparison)")
    ab = sub.add_parser("rag-ablation", help="compare change outcomes with and without each knowledge source "
                                             "(real model calls; prints the plan unless --run)")
    ab.add_argument("--spec", action="append", help="spec file (repeatable); default demo/specs/pvc-single-restore.md")
    ab.add_argument("--variant", action="append", help="full, no-code-rag, no-designs, no-graph-tools, none")
    ab.add_argument("--repeats", type=int, default=1)
    ab.add_argument("--out", default="ablation-results")
    ab.add_argument("--timeout", type=int, default=3600, help="seconds per change")
    ab.add_argument("--run", action="store_true", help="actually run (spends model budget)")
    ao = sub.add_parser("rag-ablation-one", help=argparse.SUPPRESS)  # one run, inside its own WEAVE_HOME
    ao.add_argument("--variant", required=True)
    ao.add_argument("--spec", required=True)
    ao.add_argument("--repeat", type=int, default=0)
    ao.add_argument("--out", required=True)
    ao.add_argument("--timeout", type=int, default=3600)
    re_ = sub.add_parser("rag-eval", help="measure retrieval quality on a golden question set")
    re_.add_argument("--golden", default="tests/rag/golden_rw.toml")
    re_.add_argument("--no-rerank", action="store_true")
    a = ap.parse_args()

    if a.cmd.startswith("rag-"):
        from .rag import cli
        from .rag.settings import PostgresSettings
        pg = PostgresSettings.from_env()
        if a.cmd == "rag-fetch-models":
            print(cli.fetch_models())
        elif a.cmd == "rag-backfill-identifiers":
            print(cli.backfill_identifiers(pg))
        elif a.cmd == "rag-ingest":
            print(cli.ingest(pg, a.repo, fetch=not a.no_fetch))
        elif a.cmd == "rag-designs-sync":
            print(cli.sync_designs(pg))
        elif a.cmd in ("rag-ablation", "rag-ablation-one"):
            import json
            from dataclasses import asdict
            from pathlib import Path

            from .rag import ablation
            if a.cmd == "rag-ablation-one":
                res = ablation.run_one(a.variant, Path(a.spec), a.repeat, a.timeout)
                Path(a.out).write_text(json.dumps(asdict(res)), encoding="utf-8")
                return
            specs = [Path(s) for s in (a.spec or [config.ROOT / "demo" / "specs" / "pvc-single-restore.md"])]
            variants = a.variant or list(ablation.VARIANTS)
            if not a.run:
                print(ablation.plan(specs, variants, a.repeats))
                return
            ablation.run(specs, variants, a.repeats, Path(a.out), confirm=True, timeout_s=a.timeout)
            print((Path(a.out) / "report.md").read_text(encoding="utf-8"))
        elif a.cmd == "rag-eval":
            from pathlib import Path
            print(cli.evaluate_index(pg, Path(a.golden), rerank=not a.no_rerank))
        elif a.cmd == "rag-search":
            print(cli.search(pg, a.query, a.repo, a.branch, a.source, a.k, rerank=not a.no_rerank, show_context=a.context))
        else:
            print(getattr(cli, a.cmd.removeprefix("rag-"))(pg))
        return

    if a.cmd == "web":
        print("Starting the WEAVE console (first start can take a while)...", flush=True)
        from .web import run
        run(a.port)
    elif a.cmd == "demo-init":
        from .demo import init
        init(a.force, a.if_missing)
    elif a.cmd == "cells-clone":
        from .demo import clone_cells
        clone_cells(a.force)
    elif a.cmd == "mcp":
        from .mcp_server import serve
        serve()
    elif a.cmd == "agents":
        from .control import registry
        print("\n\n".join(registry.as_text(c) for c in registry.cards()))
    elif a.cmd == "opa-sync":
        from .control import opa
        print(opa.status())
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
    elif a.cmd == "cache-clear":
        from .control import semantic_cache
        print(f"Cleared {semantic_cache.clear()} semantic-cache entries.")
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
