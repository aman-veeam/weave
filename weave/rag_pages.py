"""RAG page: how agents use retrieval-augmented generation, drawn as the real pipeline with live numbers. It has a
query box that returns exactly what an agent would get back, and lists every retrieval agents made (audit kind
rag.retrieve). Also the per-change retrieval card and the set of graph nodes whose agent may retrieve."""
import json
import threading
import time

from fastapi.responses import HTMLResponse

from . import config, db
from .web import _badge, _page, _when, app, e

W, H, DX, DY = 150, 46, 12, -8

# Change-graph node -> the agent that runs there; a node gets a RAG tag when its agent holds search_designs.
NODE_AGENT = {"intake": "spec_analyst", "fast_plan": "planner", "plan": "planner", "dev": "development", "test": "test",
              "review": "review", "security": "security", "validate": "validator"}
NAMES = {"spec_analyst": "Spec Analyst", "planner": "Planner", "development": "Development", "test": "Test",
         "review": "Code Review", "validator": "Validator", "security": "Security Audit", "broadcast": "Broadcast"}


def rag_agents() -> list[str]:
    from .control import policy
    return [a for a, r in policy.rules().get("agents", {}).items() if "search_designs" in (r.get("tools") or [])]


def rag_nodes() -> set[str]:
    allowed = set(rag_agents())
    return {n for n, a in NODE_AGENT.items() if a in allowed}


def _chunks() -> int:
    """Chunks in the local vector index, read from the persisted docstore so the page never loads a model."""
    f = config.VECTORS / "docstore.json"
    try:
        return len(json.loads(f.read_text()).get("docstore/data", {})) if f.exists() else 0
    except (OSError, ValueError):
        return 0


def _docs() -> dict:
    from .knowledge import store
    docs = store.all_docs()
    approved = [d for d in docs if not d["quarantined"] and store.head(d["id"])]
    pending = sum(1 for d in docs for c in store.commits(d["id"]) if c["review"] == "needs_review")
    return {"docs": len(docs), "approved": len(approved), "pending": pending,
            "quarantined": sum(1 for d in docs if d["quarantined"])}


def _models() -> list[str]:
    return sorted(p.name[len("models--"):].replace("--", "/") for p in config.MODELS.glob("models--*"))


_pg = {"at": 0.0, "text": ""}
_pg_lock = threading.Lock()


def _postgres() -> str:
    """rag-status for the Postgres knowledge database (RAG plan phase 0), cached for 30 seconds."""
    with _pg_lock:
        if time.time() - _pg["at"] > 30:
            try:
                from dataclasses import replace
                from .rag import cli
                from .rag.settings import PostgresSettings
                _pg["text"] = cli.status(replace(PostgresSettings.from_env(), connect_timeout_s=2))
            except Exception as ex:
                _pg["text"] = f"Not available: {type(ex).__name__}: {str(ex)[:200]}"
            _pg["at"] = time.time()
        return _pg["text"]


def retrievals(change_id: str | None = None, limit: int = 40) -> list[dict]:
    sql = "SELECT * FROM audit WHERE kind='rag.retrieve'" + (" AND change_id=?" if change_id else "") + \
          " ORDER BY seq DESC LIMIT ?"
    rows = db.rows(sql, ((change_id,) if change_id else ()) + (limit,))
    for r in rows:
        r["data"] = json.loads(r["data"])
    return rows


# ---- the pipeline drawing --------------------------------------------------------------------------------------

def _block(x, y, st, name, sub) -> str:
    x0, y0, x1, y1 = x - W // 2, y - H // 2, x + W // 2, y + H // 2
    top = f"{x0},{y0} {x0 + DX},{y0 + DY} {x1 + DX},{y0 + DY} {x1},{y0}"
    side = f"{x1},{y0} {x1 + DX},{y0 + DY} {x1 + DX},{y1 + DY} {x1},{y1}"
    return (f'<g class="fl-node fl-agent fl-{st}"><ellipse class="fl-shadow" cx="{x + 6}" cy="{y1 + 7}" rx="{W // 2 + 4}" ry="6"/>'
            f'<g class="fl-lift"><polygon class="fl-s" points="{side}"/><polygon class="fl-t" points="{top}"/>'
            f'<rect class="fl-f" x="{x0}" y="{y0}" width="{W}" height="{H}" rx="3"/>'
            f'<text class="fl-name" x="{x}" y="{y - 3}" text-anchor="middle">{e(name)}</text>'
            f'<text class="fl-sub" x="{x}" y="{y + 13}" text-anchor="middle">{e(sub)}</text></g></g>')


def _edge(d: str, cls: str, label=None) -> str:
    out = f'<path class="fl-ed fl-ed-{cls}" d="{d}" marker-end="url(#fl-ah-{cls})"/>'
    if label:
        out += f'<text class="fl-el fl-el-{cls}" x="{label[0]}" y="{label[1]}" text-anchor="middle">{e(label[2])}</text>'
    return out


def pipeline_svg(s: dict, trace: dict | None) -> str:
    """Two lanes: indexing (when a human approves a design doc) and retrieval (when an agent calls search_designs)."""
    chunks, d = s["chunks"], s["docs"]
    ok = "done" if chunks else "idle"
    embed_ok = any("bge-small" in m for m in s["models"])
    rerank_ok = any("MiniLM" in m for m in s["models"])
    q = trace is not None
    hit = bool(trace and trace.get("returned"))
    live = ("go" if chunks else "idle") if q else ("done" if s["used"] else "idle")
    qst = ("run" if hit else "fail") if q else ("done" if s["used"] else "idle")
    stage = "run" if q and chunks else ok
    pool = f"top {config.POOL}"
    out = ['<svg class="flow3d" viewBox="0 0 1160 420" role="img" aria-label="How retrieval-augmented generation works in WEAVE">',
           '<defs>' + "".join(f'<marker id="fl-ah-{k}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
                              f'orient="auto-start-reverse"><path class="fl-ah-{k}" d="M0 0L10 5L0 10z"/></marker>'
                              for k in ("idle", "done", "go")) + '</defs>',
           '<polygon class="fl-floor" points="8,140 18,134 1150,134 1140,140"/><rect class="fl-zone" x="8" y="22" width="1132" height="118" rx="4"/>',
           '<text class="fl-zl" x="20" y="40">1 · Indexing: runs when a human approves a design doc version</text>',
           '<polygon class="fl-floor" points="8,410 18,404 1150,404 1140,410"/><rect class="fl-zone" x="8" y="196" width="1132" height="214" rx="4"/>',
           '<text class="fl-zl" x="1128" y="398" text-anchor="end">2 · Retrieval and augmentation: runs every time an agent calls search_designs</text>']
    # lane 1
    out += [_edge("M175 85 H203", "done" if d["docs"] else "idle"),
            _edge("M365 85 H393", "done" if d["approved"] else "idle"),
            _edge("M555 85 H583", ok), _edge("M745 85 H773", ok),
            _edge("M860 108 V168 H290 V218", "go" if q and chunks else ok, (575, 162, "both retrievers read this index"))]
    out += [_block(100, 85, "done" if d["docs"] else "idle", "Design docs", f'{d["docs"]} doc(s) uploaded at /kb'),
            _block(290, 85, "wait" if d["pending"] else ("done" if d["approved"] else "idle"), "Human review",
                   f'{d["approved"]} approved · {d["pending"]} pending'),
            _block(480, 85, ok, "Chunk per section", f"{config.CHUNK_TOKENS} tokens, {config.CHUNK_OVERLAP} overlap"),
            _block(670, 85, ok if embed_ok else "fail", "Embed (local)", config.EMBED_MODEL.split("/")[-1]),
            _block(860, 85, ok, "Vector index", f"{chunks} chunk(s)" if chunks else "empty: no approved docs")]
    # lane 2
    out += [_edge("M175 300 H195 V250 H203", live), _edge("M195 300 V330 H203", live),
            _edge("M365 250 H385 V300 H393", live), _edge("M365 330 H385 V300 H393", live),
            _edge("M555 300 H583", live), _edge("M745 300 H773", live), _edge("M935 300 H963", live, (949, 262, "tool result"))]
    fused = f'{trace["fused"]} candidate(s)' if q else "reciprocal rank"
    kept = f'{trace["kept"]} at or above {config.MIN_SCORE:g}' if q else f"cross-encoder, min {config.MIN_SCORE:g}"
    top = f'{trace["returned"]} section(s)' if q else "with doc, section, version"
    out += [_block(100, 300, qst, "Agent", "search_designs(query)"),
            _block(290, 250, stage, "Vector search", f"{pool} by meaning"),
            _block(290, 330, stage, "BM25 keywords", f"{pool} by exact words"),
            _block(480, 300, stage, "Fuse (RRF)", fused),
            _block(670, 300, stage if rerank_ok else "fail", "Re-rank", kept),
            _block(860, 300, ("run" if hit else "idle") if q else ok, f"Top {_top_k()} sections", top),
            _block(1050, 300, qst, "Agent's next prompt", "LLM answers from it")]
    out.append("</svg>")
    return "".join(out)


LEGEND = ('<div class="fl-legend"><span class="fl-key fl-key-done"></span>ready / used '
          '<span class="fl-key fl-key-run"></span>your search just went through it <span class="fl-key fl-key-wait"></span>waiting for a human '
          '<span class="fl-key fl-key-fail"></span>returned nothing or missing <span class="fl-key"></span>not used yet</div>')


def _top_k() -> int:
    from .cell import agents
    return agents.RAG_TOP_K


def where(h: dict) -> str:
    """'Doc > section'; the section already starts with the doc title when it is a heading path."""
    t, sec = str(h.get("title")), str(h.get("section"))
    return sec if sec.startswith(t) else f"{t} > {sec}"


def _hits_table(hits: list[dict]) -> str:
    rows = "".join(f'<tr><td><b>{e(str(h.get("score")))}</b></td><td><a href="/kb/doc/{e(str(h.get("doc") or h.get("doc_id")))}">'
                   f'{e(where(h))}</a></td><td>v{e(str(h.get("version")))}</td></tr>'
                   for h in hits)
    return f'<table><tr><th>Score</th><th>Design doc &gt; section</th><th>Version</th></tr>{rows}</table>' if rows else ""


def change_card(ch: dict) -> str:
    """RAG retrievals made in one change, for the change page."""
    rs = retrievals(ch["id"], 30)
    who = ", ".join(NAMES.get(a, a) for a in rag_agents())
    if not rs:
        body = (f'<p class="muted">No agent has searched the design docs in this change yet. Agents that can: {e(who)}. '
                f'<a href="/rag">How RAG works here</a></p>')
    else:
        body = "".join(
            f'<details><summary>{_badge(NAMES.get(r["actor"], r["actor"]), "info")} “{e(r["data"].get("query", ""))}” · '
            f'{_badge(f"{len(r["data"].get("hits") or [])} hit(s)", "ok" if r["data"].get("hits") else "warn")} '
            f'<span class="muted small">{e(r["data"].get("task", ""))} · {_when(r["ts"])}</span></summary>'
            f'{_hits_table(r["data"].get("hits") or []) or "<p class=muted>Nothing relevant: the agent was told the design docs do not cover this.</p>"}'
            f'</details>' for r in rs)
        body += '<p class="small"><a href="/rag">How RAG works here</a></p>'
    return f'<div class="card"><h3>RAG: design-doc retrievals ({len(rs)})</h3>{body}</div>'


@app.get("/rag", response_class=HTMLResponse)
def rag_page(q: str = ""):
    from .cell import agents
    q = q.strip()[:300]
    s = {"chunks": _chunks(), "docs": _docs(), "models": _models(), "used": bool(retrievals(limit=1))}
    trace, hits, err = None, [], ""
    if q:
        trace = {"chunks": s["chunks"], "pool": config.POOL, "fused": 0, "kept": 0, "returned": 0}
        if s["chunks"]:
            try:
                from .knowledge import index
                hits = index.search(q, agents.RAG_TOP_K, trace=trace)
            except Exception as ex:
                err = f"{type(ex).__name__}: {str(ex)[:300]}"
    who = rag_agents()
    no_rag = [a for a in NAMES if a not in who and a != "broadcast"]
    intro = ('<div class="card"><h3>How agents use RAG</h3>'
             '<p>RAG means <b>retrieval-augmented generation</b>. Before an agent answers, it can call <code>search_designs(query)</code>. '
             'WEAVE then searches the team\'s <b>approved</b> design documents and puts the best matching sections into the agent\'s '
             'next prompt as the tool result. The model answers from those sections, with the doc, section and version cited.</p>'
             f'<p>Agents that can retrieve: {" ".join(_badge(NAMES.get(a, a), "info") for a in who)}. '
             f'Agents that cannot: {" ".join(_badge(NAMES.get(a, a)) for a in no_rag)} (they hold no <code>search_designs</code> tool in '
             '<a href="/policy">policy</a>). These agents carry a RAG tag in each change\'s live flow.</p>'
             '<p class="small muted">Everything runs locally: LlamaIndex, fastembed embeddings, BM25 and a cross-encoder. Nothing goes to the network. '
             'Only the latest approved version of a non-quarantined doc is searchable. A human approves each version on the Design docs page.</p></div>')
    banner = ""
    if not s["chunks"]:
        banner = ('<div class="banner warn">The index is empty: no design doc has an approved version yet. Agents can call '
                  '<code>search_designs</code>, but they get back “(the design docs do not cover this)”. '
                  '<a href="/kb">Upload and approve a design doc</a> to turn retrieval on.</div>')
    form = (f'<form method="get" action="/rag"><p><label>Try a search, exactly as an agent would run it'
            f'<input type="text" name="q" maxlength="300" value="{e(q)}" placeholder="e.g. how are PVC restores retried?"></label></p>'
            f'<button class="primary">Search</button></form>')
    result = ""
    if q:
        result = (f'<h4>Result for “{e(q)}”</h4>' + (f'<div class="banner bad">{e(err)}</div>' if err else "") +
                  (_hits_table(hits) or '<p class="muted">No section scored high enough.</p>') +
                  f'<h4>What the agent receives as the tool result</h4><pre class="code">{e(agents.format_hits(hits)[:6000])}</pre>')
    pipe = (f'<div class="card"><h3>The pipeline, live</h3>{banner}{LEGEND}<div class="fl-wrap">{pipeline_svg(s, trace)}</div>'
            f'{form}{result}</div>')
    d = s["docs"]
    status = (f'<div class="card"><h3>Status</h3><table>'
              f'<tr><td>Design docs</td><td>{d["docs"]} uploaded · {d["approved"]} searchable · {d["pending"]} version(s) awaiting review · '
              f'{d["quarantined"]} quarantined</td></tr>'
              f'<tr><td>Local vector index</td><td>{s["chunks"]} chunk(s) in <code>{e(str(config.VECTORS))}</code></td></tr>'
              f'<tr><td>Models (cached locally)</td><td>{e(", ".join(s["models"]) or "none: run the model fetch once")}</td></tr>'
              f'<tr><td>Settings</td><td>chunk {config.CHUNK_TOKENS} tokens · overlap {config.CHUNK_OVERLAP} · '
              f'{config.POOL} candidates per retriever · min re-rank score {config.MIN_SCORE:g} · top {agents.RAG_TOP_K} to the agent</td></tr>'
              f'<tr><td>Postgres knowledge DB<br><span class="muted small">RAG plan phase 0: schema only, not used by agents yet</span></td>'
              f'<td><pre class="code">{e(_postgres())}</pre></td></tr></table></div>')
    rs = retrievals(limit=40)
    rows = "".join(
        f'<tr><td class="muted small">{_when(r["ts"])}</td><td><a href="/change/{e(r["change_id"])}">{e(r["change_id"])}</a></td>'
        f'<td>{_badge(NAMES.get(r["actor"], r["actor"]), "info")}</td><td>“{e(r["data"].get("query", ""))}”</td>'
        f'<td>{_badge(str(len(r["data"].get("hits") or [])), "ok" if r["data"].get("hits") else "warn")}</td>'
        f'<td class="small">{e("; ".join(where(h) for h in (r["data"].get("hits") or [])[:3]))}</td></tr>'
        for r in rs)
    log = (f'<div class="card"><h3>Recent retrievals by agents</h3><table><tr><th>When</th><th>Change</th><th>Agent</th><th>Query</th>'
           f'<th>Hits</th><th>Top sections</th></tr>{rows or "<tr><td colspan=6 class=muted>No agent has called search_designs yet.</td></tr>"}</table></div>')
    return _page("RAG", intro + pipe + log + status)
