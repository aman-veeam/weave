"""Live view: which agents are running, on what, with which model and protocol, and the CDC event stream."""
import json
import re
import time

from fastapi import HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from . import config, db, narrate
from .control import bus, policy
from .web import _badge, _page, _when, app, e

RID = re.compile(r"^[0-9a-f]{12}$")
TID = re.compile(r"^[0-9a-f]{16}$")
TOPICS = ["", "agent.", "tool.call", "policy.deny", "model.call", "decision.", "kg.", "broadcast.", "gate.", "change.",
          "checks.", "guardrail."]
PROTOCOLS = [
    ("Human -> WEAVE", "Local console (form POST + CSRF token, no JavaScript)", "gates G1-G3, pause, kill, retry"),
    ("Agent -> model", f"WEAVE JSON-action protocol via the AI gateway; backend <b>{config.BACKEND}</b> "
                       "(claude-cli = headless <code>claude -p</code> with all tools off; anthropic = Messages API)",
     "every model call: budget, redaction, guardrails, trace"),
    ("Agent -> tools / knowledge", "Policy-checked tool calls (MCP-shaped: tool name + JSON args), executed in-process",
     "read/write files, search, code graph, design docs, tests"),
    ("Developer -> knowledge", "MCP over stdio (<code>python -m weave mcp</code>), read-only",
     "search_designs, get_design, find_code"),
    ("Agent <-> agent", "Cell bus: shared decision log + Broadcast inbox. Agents never call each other directly",
     "contracts, decisions, context refresh"),
    ("Async facts (CDC)", "Event bus: every audited action + kg.node.changed, read by cursor (<code>/api/events</code>)",
     "dashboards, broadcast, external consumers"),
]
AGENT_KIND = {"spec_analyst": "quarantined LLM extractor + deterministic grounding",
              "planner": "LLM agent (read-only tools)", "development": "LLM agent (writes src scope)",
              "test": "LLM agent (writes tests scope)", "review": "LLM agent (comment only)", "security": "LLM agent (comment and block)",
              "validator": "deterministic matrix + LLM semantic check", "broadcast": "rules + small-model judge"}
STATUS_CLS = {"running": "warn", "finished": "ok", "failed": "bad", "killed": "bad"}


def _ago(ts) -> str:
    s = int(time.time() - ts)
    return f"{s}s" if s < 90 else f"{s // 60}m {s % 60}s" if s < 3600 else f"{s // 3600}h {s % 3600 // 60}m"


def _summary(ev: dict) -> str:
    return narrate.describe(ev["topic"], ev["actor"], ev["payload"])["text"]


def _run_row(r: dict, now: bool) -> str:
    dur = _ago(r["started"]) if now else (_ago(r["started"]) if not r["ended"] else f"{int(r['ended'] - r['started'])}s")
    pending = db.one("SELECT COUNT(*) n FROM inbox WHERE run_id=? AND acked IS NULL", (r["id"],))["n"]
    return (f'<tr><td><a href="/run/{r["id"]}">{r["id"]}</a></td><td>{_badge(r["agent"])}</td>'
            f'<td><a href="/change/{r["change_id"]}">{e(r["change_id"])}</a><br><span class="muted small">{e(r["task"])}</span></td>'
            f'<td class="small">{e(r["model"])}<br><span class="muted">tier {e(r["tier"])} · L{r["level"]}</span></td>'
            f'<td>{_badge(r["status"], STATUS_CLS.get(r["status"], ""))}<br><span class="muted small">{dur}</span></td>'
            f'<td>{r["steps"]}</td><td class="small">{r["tokens"]}<br>${r["cost"]:.3f}</td>'
            f'<td class="small">{e(r["last_action"][:220])}{"<br>" + _badge(f"{pending} notice(s)", "warn") if pending else ""}</td></tr>')


RUN_HEAD = ("<tr><th>Run</th><th>Agent</th><th>Change / task</th><th>Model</th><th>Status</th><th>Steps</th>"
            "<th>Tokens / cost</th><th>Current action</th></tr>")


@app.get("/live", response_class=HTMLResponse)
def live(topic: str = ""):
    if topic not in TOPICS:
        raise HTTPException(404)
    running = db.rows("SELECT * FROM runs WHERE status='running' ORDER BY started")
    recent = db.rows("SELECT * FROM runs WHERE status!='running' ORDER BY ended DESC LIMIT 25")
    roster = []
    pol = policy.rules()["agents"]
    stats = {r["agent"]: r for r in db.rows("SELECT agent, COUNT(*) n, SUM(tokens) tok, SUM(cost) cost, "
                                            "SUM(status='running') live FROM runs GROUP BY agent")}
    calls = {r["agent"]: r for r in db.rows("SELECT agent, COUNT(*) n, SUM(cost) cost, GROUP_CONCAT(DISTINCT model) models "
                                            "FROM traces GROUP BY agent")}
    for a in ["spec_analyst", "planner", "development", "test", "review", "validator", "security", "broadcast"]:
        s, c = stats.get(a, {}), calls.get(a, {})
        tier = "small" if a == "broadcast" else "default"
        roster.append(f'<tr><td>{_badge(a, "warn" if s.get("live") else "")}</td><td class="small">{e(AGENT_KIND[a])}</td>'
                      f'<td class="small">{e(c.get("models") or config.MODEL_TIERS[tier])}</td>'
                      f'<td>L{pol.get(a, {}).get("max_level", 0)}</td><td>{len(pol.get(a, {}).get("tools", []))}</td>'
                      f'<td>{s.get("live") or 0}</td><td>{s.get("n") or 0}</td><td>{c.get("n") or 0}</td>'
                      f'<td>${(c.get("cost") or 0):.3f}</td></tr>')
    tabs = " ".join(f'<a class="btn{" primary" if t == topic else ""}" href="/live?topic={t}">{e(t or "all")}</a>' for t in TOPICS)
    events = "".join(f'<tr><td class="muted small">{ev["seq"]}<br>{_when(ev["ts"])}</td><td>{_badge(ev["topic"], "bad" if ev["topic"] == "policy.deny" else "")}</td>'
                     f'<td class="small">{e(ev["actor"])}</td><td class="small">{f'<a href="/change/{e(ev["change_id"])}">{e(ev["change_id"])}</a>' if ev["change_id"] else ""}</td>'
                     f'<td class="small">{e(_summary(ev))}{" <a href=/run/%s>run</a>" % ev["payload"]["run"] if RID.match(str(ev["payload"].get("run", ""))) else ""}'
                     f'{" <a href=/trace/%s>trace</a>" % ev["payload"]["trace"] if TID.match(str(ev["payload"].get("trace", ""))) else ""}</td></tr>'
                     for ev in bus.latest(60, topic))
    protos = "".join(f"<tr><td><b>{a}</b></td><td class='small'>{b}</td><td class='small muted'>{c}</td></tr>" for a, b, c in PROTOCOLS)
    body = (f'<h2>Live agents</h2><p class="muted">Refreshes every 3 seconds. Kill switch: {"<b>ON</b>" if db.setting("kill_all") == "1" else "off"}.</p>'
            f'<div class="card"><h3>Running now ({len(running)})</h3><table>{RUN_HEAD}'
            f'{"".join(_run_row(r, True) for r in running) or "<tr><td colspan=8 class=muted>No agent is running.</td></tr>"}</table></div>'
            f'<div class="card"><h3>Agent roster</h3><table><tr><th>Agent</th><th>Kind</th><th>Models used</th><th>Max level</th>'
            f'<th>Tools</th><th>Live</th><th>Runs</th><th>Model calls</th><th>Cost</th></tr>{"".join(roster)}</table></div>'
            f'<div class="card"><h3>Protocols</h3><table>{protos}</table></div>'
            f'<div class="card"><h3>Event stream (CDC)</h3><p>{tabs}</p><table>{events or "<tr><td class=muted>No events.</td></tr>"}</table>'
            f'<p class="muted small">Machine-readable: <code>/api/events?after=&lt;seq&gt;&amp;topic=&lt;prefix&gt;&amp;change=&lt;id&gt;</code></p></div>'
            f'<div class="card"><h3>Recently finished runs</h3><table>{RUN_HEAD}{"".join(_run_row(r, False) for r in recent)}</table></div>')
    return _page("Live", body, refresh=3)


@app.get("/run/{rid}", response_class=HTMLResponse)
def run_page(rid: str):
    r = db.one("SELECT * FROM runs WHERE id=?", (rid,)) if RID.match(rid) else None
    if not r:
        raise HTTPException(404)
    evs = db.rows("SELECT * FROM events WHERE json_extract(payload,'$.run')=? ORDER BY seq", (rid,))
    rows = []
    for ev in evs:
        ev["payload"] = json.loads(ev["payload"])
        p = ev["payload"]
        link = f' <a href="/trace/{p["trace"]}">trace</a>' if TID.match(str(p.get("trace", ""))) else ""
        cls = "bad" if ev["topic"] == "policy.deny" else "ok" if ev["topic"] == "agent.finish" else ""
        rows.append(f'<tr><td class="muted small">{_when(ev["ts"])}</td><td>{_badge(ev["topic"], cls)}</td>'
                    f'<td class="small">{e(_summary(ev))}{link}</td></tr>')
    inbox = "".join(f'<tr><td class="muted small">{_when(i["created"])}</td><td>{_badge("acked", "ok") if i["acked"] else _badge("delivered", "warn") if i["delivered"] else _badge("queued")}</td>'
                    f'<td class="small">{e(i["text"])}</td></tr>' for i in db.rows("SELECT * FROM inbox WHERE run_id=? ORDER BY id", (rid,)))
    subs = ", ".join(json.loads(r["subscriptions"]))
    report = json.dumps(json.loads(r["report"]), indent=1, ensure_ascii=False) if r["report"] else "(no report yet)"
    body = (f'<h2>{e(r["agent"])} run {rid}</h2><p class="muted"><a href="/change/{r["change_id"]}">{e(r["change_id"])}</a> · task {e(r["task"])} · '
            f'{e(r["model"])} (tier {e(r["tier"])}) · autonomy L{r["level"]} · {_badge(r["status"], STATUS_CLS.get(r["status"], ""))} · '
            f'{r["steps"]} steps · {r["tokens"]} tokens · ${r["cost"]:.3f} · started {_when(r["started"])}</p>'
            f'<div class="card"><h3>Subscriptions (Broadcast)</h3><p class="small">{e(subs) or "none"}</p>'
            f'<h4>Context refresh notices</h4><table>{inbox or "<tr><td class=muted>None.</td></tr>"}</table></div>'
            f'<div class="card"><h3>Timeline</h3><table>{"".join(rows) or "<tr><td class=muted>No events.</td></tr>"}</table></div>'
            f'<div class="card"><h3>Handoff report</h3><pre class="code">{e(report)}</pre></div>')
    return _page(f"Run {rid}", body, refresh=3 if r["status"] == "running" else 0)


@app.get("/api/events")
def api_events(after: int = 0, topic: str = "", change: str = "", limit: int = 200):
    return JSONResponse(bus.read(after, topic[:40], change[:20], limit))


def agents_card(cid: str) -> str:
    runs = db.rows("SELECT * FROM runs WHERE change_id=? ORDER BY started", (cid,))
    if not runs:
        return ""
    return f'<div class="card"><h3>Agents on this change</h3><table>{RUN_HEAD}{"".join(_run_row(r, r["status"] == "running") for r in runs)}</table></div>'


def authorship_card(cid: str) -> str:
    """Who wrote what: every successful write, by file, with the run that made it (click through to its traces)."""
    rows = db.rows("SELECT ts, actor, data FROM audit WHERE change_id=? AND kind='tool.call' AND "
                   "json_extract(data,'$.tool') IN ('write_file','replace_in_file') ORDER BY seq", (cid,))
    by_file: dict[str, list] = {}
    for r in rows:
        d = json.loads(r["data"])
        by_file.setdefault(str(d.get("args", {}).get("path")), []).append((r["ts"], r["actor"], d.get("task"), d.get("run"), d.get("tool")))
    if not by_file:
        return ""
    out = "".join(f'<tr><td><code>{e(f)}</code></td><td class="small">' + "<br>".join(
        f'{_when(ts)} {_badge(a)} {e(str(tool))} task {e(str(t))} ' + (f'<a href="/run/{run}">run {run}</a>' if run else "")
        for ts, a, t, run, tool in ws) + "</td></tr>" for f, ws in sorted(by_file.items()))
    return f'<div class="card"><details open><summary><b>Who wrote which file</b></summary><table>{out}</table></details></div>'
