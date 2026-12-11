"""Registry page: one agent card per role (what it is, what it may do, which version is running).

Server-rendered and escaped like every other console page, no JavaScript. /api/agents is the same cards as JSON for
tooling and, later, A2A peers. Both check the card versions first, so a changed prompt or policy version is audited
(registry.changed) the next time anyone looks.
"""
from fastapi.responses import HTMLResponse, JSONResponse

from .control import registry
from .web import _badge, _page, app, e

KIND_LABEL = {"llm": "model", "deterministic": "rules", "mixed": "rules + model", "unknown": "unknown"}


def _tools(card: dict) -> str:
    rows = "".join(f'<tr><td>{e(t["tool"])}</td><td>L{e(str(t["level"]))}</td></tr>' for t in card["tools"])
    return (f'<table class="small"><tr><th>Tool</th><th>Needs</th></tr>{rows}</table>' if rows else
            '<p class="muted">No tools (quarantined).</p>')


def _scope(card: dict) -> str:
    rows = "".join(f'<tr><td>{e(cid)}</td><td>{e(", ".join(s) or "read only")}</td></tr>' for cid, s in card["write_scope"].items())
    return f'<table class="small"><tr><th>Cell</th><th>May write</th></tr>{rows}</table>' if rows else ""


def _card_html(c: dict) -> str:
    tier = f'{c["tier"]} ({c["model"]})' if c["tier"] else "-"
    if c.get("tier_by_risk"):
        tier += "; by risk: " + ", ".join(f"{r} {t}" for r, t in c["tier_by_risk"].items())
    facts = [("Autonomy", f'up to L{c["max_level"]}'), ("Model tier", tier),
             ("Router starts at", c["router_start_tier"] or "-"), ("Takes", c["input"] or "-"),
             ("Returns", ", ".join(c["output"]) or "-"), ("Prompt sha256", c["prompt_sha256"][:16] or "-")]
    kv = "".join(f"<tr><td>{e(k)}</td><td>{e(v)}</td></tr>" for k, v in facts)
    return (f'<div class="card"><h3>{e(c["role"])} {_badge(KIND_LABEL.get(c["kind"], c["kind"]), "info")}'
            f'{_badge("v " + c["version"])}</h3><p class="muted">{e(c["name"])}: {e(c["description"])}</p>'
            f'<table class="kv">{kv}</table><div class="cols"><div><h4>Tools</h4>{_tools(c)}</div>'
            f'<div><h4>Write scope</h4>{_scope(c)}</div></div></div>')


@app.get("/registry", response_class=HTMLResponse)
def registry_page():
    cards = registry.sync_versions()
    head = ('<h2>Agent registry</h2><p class="muted">Built live from policy.toml, cells.toml and the role prompts, so a card '
            'cannot disagree with what the policy engine enforces. The version changes whenever the prompt or the policy '
            'version does, and each change is audited. Agents never see these cards. JSON: <code>/api/agents</code>.</p>')
    return _page("Registry", head + "".join(_card_html(c) for c in cards))


@app.get("/api/agents")
def api_agents():
    return JSONResponse(registry.sync_versions())
