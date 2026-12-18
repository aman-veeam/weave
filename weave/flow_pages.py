"""Live flow of one change: the LangGraph change graph drawn as blocks, showing which agent is running now and
what can happen next. Server-rendered SVG (the console runs without JavaScript); CSS animates the running block and
the edges leading to the next nodes. Positions come from the graph's thread (LangGraph checkpoint) when there is one,
and from the change's status otherwise."""
import time

from fastapi.responses import HTMLResponse

from . import db
from . import web as _web
from .web import _badge, _page, app, e

W, H = 124, 46  # block size

# node: (x, y, label, kind) on the same layout as the architecture page. kind: agent | step | gate | end
NODES = {
    "start": (40, 110, "Start", "end"),
    "intake": (160, 110, "Spec Analyst", "agent"),
    "fast_plan": (300, 190, "Planner (fast)", "agent"),
    "gate_g1": (440, 110, "G1 · sign CIS", "gate"),
    "plan": (620, 110, "Planner", "agent"),
    "gate_g2": (800, 110, "G2 · the plan", "gate"),
    "prepare_round": (80, 330, "Prepare round", "step"),
    "dev": (245, 285, "Development", "agent"),
    "test": (245, 375, "Test", "agent"),
    "commit": (410, 330, "Commit", "step"),
    "check": (565, 330, "Checks", "step"),
    "review": (730, 265, "Code Review", "agent"),
    "security": (730, 335, "Security Audit", "agent"),
    "validate": (730, 405, "Validator", "agent"),
    "judge": (895, 330, "Judge", "step"),
    "gate_g3": (1055, 330, "G3 · the PR", "gate"),
    "end": (1215, 330, "Merged", "end"),
    "next_round": (565, 500, "Next round", "step"),
    "escalate": (370, 500, "Escalated", "gate"),
}
ORDER = ["start", "intake", "fast_plan", "gate_g1", "plan", "gate_g2", "prepare_round", "dev", "test", "commit",
         "check", "review", "security", "validate", "judge", "gate_g3", "end"]
GROUPS = (("dev", "test"), ("review", "security", "validate"))  # parallel branches

# (from, to, paths, label): the last path carries the arrowhead
EDGES = [
    ("start", "intake", ["M50 110 H94"], None),
    ("intake", "gate_g1", ["M222 110 H374"], (298, 102, "standard risk", "middle")),
    ("intake", "fast_plan", ["M160 133 V190 H234"], (168, 168, "low risk", "start")),
    ("fast_plan", "gate_g1", ["M362 190 H440 V137"], None),
    ("gate_g1", "plan", ["M502 110 H554"], (528, 102, "approve", "middle")),
    ("plan", "gate_g2", ["M682 110 H734"], None),
    ("gate_g1", "intake", ["M420 80 C420 44 180 44 180 75"], (300, 46, "answers, new CIS", "middle")),
    ("gate_g2", "plan", ["M800 80 C800 48 640 48 640 75"], (720, 50, "send back", "middle")),
    ("gate_g1", "prepare_round", ["M470 80 V22 H900 V228", "M900 228 H80 V295"],
     (685, 16, "approve G1 and G2 together (fast lane)", "middle")),
    ("gate_g2", "prepare_round", ["M800 133 V228", "M800 228 H80 V295"], (808, 186, "approve", "start")),
    ("prepare_round", "dev", ["M142 330 H162 V285 H181"], None),
    ("prepare_round", "test", ["M162 330 V375 H181"], None),
    ("dev", "commit", ["M307 285 H328 V330 H346"], None),
    ("test", "commit", ["M307 375 H328 V330 H346"], None),
    ("commit", "check", ["M472 330 H501"], None),
    ("check", "review", ["M627 330 H647 V265 H666"], (657, 252, "all pass", "end")),
    ("check", "security", ["M627 335 H666"], None),
    ("check", "validate", ["M627 330 H647 V405 H666"], None),
    ("review", "judge", ["M792 265 H813 V330 H831"], None),
    ("security", "judge", ["M792 335 H813 V330 H831"], None),
    ("validate", "judge", ["M792 405 H813 V330 H831"], None),
    ("judge", "gate_g3", ["M957 330 H991"], (975, 295, "clean", "middle")),
    ("gate_g3", "end", ["M1117 330 H1199"], (1158, 322, "approve", "middle")),
    ("check", "next_round", ["M565 353 V463"], (573, 420, "a check fails", "start")),
    ("judge", "next_round", ["M895 353 V490 H641"], (903, 420, "blockers", "start")),
    ("gate_g3", "prepare_round", ["M1055 353 V590 H565", "M565 590 H80 V357"], (1063, 420, "request changes", "start")),
    ("next_round", "prepare_round", ["M565 523 V590 H80 V357"], (330, 582, "next round", "middle")),
    ("next_round", "escalate", ["M503 500 H446"], (474, 492, "limit", "middle")),
    ("escalate", "prepare_round", ["M308 500 H80", "M80 500 V357"], (200, 492, "retry", "middle")),
]

# Edges that only count as travelled in one lane, and loop edges whose use the page cannot know: never shown as done.
FAST_EDGES = {("intake", "fast_plan"), ("fast_plan", "gate_g1"), ("gate_g1", "prepare_round")}
STANDARD_EDGES = {("intake", "gate_g1"), ("gate_g1", "plan"), ("plan", "gate_g2"), ("gate_g2", "prepare_round")}
LOOP_EDGES = {("gate_g1", "intake"), ("gate_g2", "plan"), ("check", "next_round"), ("judge", "next_round"),
              ("next_round", "prepare_round"), ("gate_g3", "prepare_round"), ("escalate", "prepare_round"),
              ("next_round", "escalate")}

STATUS_NODES = {"intake": ["intake"], "planning": ["plan"], "building": ["dev", "test"], "checking": ["check"],
                "reviewing": ["review", "security", "validate"], "await_g1": ["gate_g1"], "await_g2": ["gate_g2"],
                "await_g3": ["gate_g3"], "escalated": ["escalate"], "merged": ["end"], "approved": ["end"], "pr_open": ["end"]}
AGENT_NODE = {"development": "dev", "test": "test", "review": "review", "validator": "validate", "security": "security"}

DOING = {
    "intake": "Spec Analyst reads the spec and drafts the Change Intent Spec, with risk, autonomy ceiling and budget.",
    "fast_plan": "Low risk: the Planner drafts the plan now, so you can approve the spec and the plan together.",
    "gate_g1": "Waiting for you to sign the Change Intent Spec. Nothing is built before you do.",
    "plan": "The Planner splits the spec into tasks for Development and Test, with interface contracts.",
    "gate_g2": "Waiting for you to approve the plan.",
    "prepare_round": "Creating the worktree and committing the plan's interface contracts.",
    "dev": "Development writes the code, inside its write scope.",
    "test": "Test writes acceptance tests against the same contracts.",
    "commit": "Committing this round's work to the change's branch.",
    "check": "Running the deterministic checks: tests, secret scan, write scope, dependency files.",
    "review": "Code Review reads the diff and reports findings.",
    "security": "Security Audit looks for injection, auth gaps, secrets, traversal and unsafe crypto in the diff.",
    "validate": "The Validator checks every requirement against code, tests and the traceability matrix.",
    "judge": "Counting blocking findings and unmet requirements.",
    "gate_g3": "Waiting for you to approve the pull request.",
    "next_round": "Starting another build round with the feedback.",
    "escalate": "The agents stopped. You decide: approve and merge anyway, request changes, retry or reject.",
    "end": "Done.",
}


def _then(node: str, ch: dict, fast: bool) -> list[tuple[str, str]]:
    """(condition, next node) for everything that can follow a node."""
    limit = int(ch["plan"].get("round_limit") or 0) or None
    rnd = f"round {ch['round'] + 2}" + (f" of {limit}" if limit else "")
    return {
        "start": [("always", "intake")],
        "intake": [("low risk", "fast_plan"), ("otherwise, wait for your signature", "gate_g1")],
        "fast_plan": [("then, wait for your approval", "gate_g1")],
        "gate_g1": ([("you approve the spec and the plan", "prepare_round")] if fast else
                    [("you sign the spec", "plan")]) + [("you answer the open questions", "intake")],
        "plan": [("then, wait for your approval", "gate_g2")],
        "gate_g2": [("you approve the plan", "prepare_round"), ("you send it back with feedback", "plan")],
        "prepare_round": [("then, in parallel", "dev"), ("and", "test")],
        "dev": [("when Test has finished too", "commit")],
        "test": [("when Development has finished too", "commit")],
        "commit": [("then", "check")],
        "check": [("all checks pass, in parallel", "review"), ("and", "security"), ("and", "validate"),
                  (f"a check fails: {rnd}, or escalate at the limit", "next_round")],
        "review": [("when Security Audit and the Validator have finished too", "judge")],
        "security": [("when Code Review and the Validator have finished too", "judge")],
        "validate": [("when Code Review and Security Audit have finished too", "judge")],
        "judge": [("no blockers, wait for your approval", "gate_g3"),
                  (f"blockers: {rnd}, or escalate at the limit", "next_round")],
        "next_round": [("rounds left", "prepare_round"), ("round limit reached", "escalate")],
        "gate_g3": [("you approve: merge into main", "end"), ("you request changes", "prepare_round")],
        "escalate": [("you approve anyway: merge into main", "end"),
                     ("you request changes or retry", "prepare_round")],
        "end": [],
    }.get(node, [])


def _thread(cid: str):
    """The change's LangGraph snapshot, or None for a change without a thread."""
    try:
        from .graph import change_graph
        snap = change_graph.graph().get_state(change_graph.config_for(cid))
        return snap if snap.values else None
    except Exception:
        return None


def state(ch: dict) -> dict:
    """Which nodes are done, running, waiting, failed, next or skipped, and which agents run where."""
    from .cell import orchestrator
    cid, st = ch["id"], ch["status"]
    snap = _thread(cid)
    tasks = list(snap.tasks) if snap else []
    gates = [t.name for t in tasks if t.interrupts]
    errored = [t.name for t in tasks if t.error]
    pending = [t.name for t in tasks if not t.interrupts and not t.error and t.result is None and t.name in NODES]
    fast = (any(g["data"].get("gate") == "G1+G2" for g in orchestrator.ledger(cid, "gate"))
            or (st == "await_g1" and bool(ch["plan"].get("tasks"))) or "fast_plan" in pending)
    decided = bool(ch["cis"].get("feature")) and st != "intake"  # intake has run, so the lane is known
    skipped = set()
    if decided or fast:
        skipped = {"plan", "gate_g2"} if fast else {"fast_plan"}

    if st in orchestrator.RUNNING:
        now, mode = (pending if pending and orchestrator.is_active(cid) else STATUS_NODES.get(st, [])), "run"
    elif gates and st in ("await_g1", "await_g2", "await_g3", "escalated"):
        now, mode = gates[:1], "wait"
    else:
        now, mode = STATUS_NODES.get(st, []), ("wait" if st.startswith("await") or st == "escalated" else "done")
    if st in ("failed", "killed"):
        now, mode = (errored or STATUS_NODES.get(st, []) or ["escalate"]), "fail"
    if st == "rejected":
        now, mode = ["end"], "fail"

    runs = db.rows("SELECT * FROM runs WHERE change_id=? AND status='running' ORDER BY started", (cid,))
    by_node: dict[str, list] = {}
    for r in runs:
        node = AGENT_NODE.get(r["agent"])
        if r["agent"] == "planner":
            node = "fast_plan" if "fast_plan" in now or fast and st == "intake" else "plan"
        if node:
            by_node.setdefault(node, []).append(r)
            if mode == "run" and node not in now:
                now = list(now) + [node]

    nodes = {n: "idle" for n in NODES}
    for n in skipped:
        nodes[n] = "skip"
    path = [n for n in ORDER if n not in skipped]
    first = min((path.index(n) for n in now if n in path), default=len(path))
    if st in ("merged", "approved", "pr_open"):
        first = len(path)
    for n in path[:first]:
        nodes[n] = "done"
    for group in GROUPS:  # parallel branches that finished while a sibling still runs
        if any(n in now for n in group):
            for n in group:
                if n not in now:
                    nodes[n] = "done"
    if ch["round"] > 0:
        nodes["next_round"] = "done"
    if st in ("merged", "approved", "pr_open"):
        nodes["end"] = "done"
        if any(g["data"].get("gate") == "ESCALATION" for g in orchestrator.ledger(cid, "gate")):
            nodes["gate_g3"], nodes["escalate"] = "skip", "done"  # a human approved the escalation instead of G3
    for n in now:
        nodes[n] = mode
    nxt = []
    if mode in ("run", "wait"):
        for n in now:
            for _, m in _then(n, ch, fast):
                if nodes.get(m) not in ("run", "wait") and m not in nxt:
                    nxt.append(m)
                    if nodes[m] in ("idle", "done"):
                        nodes[m] = "next" if nodes[m] == "idle" else nodes[m]
    return {"nodes": nodes, "now": list(now), "next": nxt, "mode": mode, "fast": fast, "runs": by_node,
            "thread": snap is not None}


# ---- drawing -----------------------------------------------------------------------------------------------------

SUB = {"done": "done", "run": "running", "wait": "waiting for you", "next": "next", "skip": "skipped", "idle": "",
       "fail": "stopped here"}
IDLE_SUB = {"agent": "agent", "gate": "human approval", "step": "automatic"}
TONE = {"run": "info", "wait": "human", "fail": "bad", "done": "ok"}


def _icon(st: str, cx: float, cy: float) -> str:
    """Status glyph on the left of a block."""
    g = {"done": '<circle class="fl-i-bg" r="8"/><path class="fl-i-fg" d="M-3.6 0.2l2.6 2.6l4.8-5"/>',
         "run": '<circle class="fl-i-ring" r="8"/><circle class="fl-spin" r="8"/>',
         "wait": '<circle class="fl-i-bg" r="8"/><path class="fl-i-fg" d="M-2.2 -3.2v6.4M2.2 -3.2v6.4"/>',
         "fail": '<circle class="fl-i-bg" r="8"/><path class="fl-i-fg" d="M-3 -3l6 6M3 -3l-6 6"/>',
         "next": '<circle class="fl-i-hollow fl-i-dash" r="7.5"/><path class="fl-i-arrow" d="M-2.5 -3l4 3l-4 3"/>',
         }.get(st, '<circle class="fl-i-hollow" r="7.5"/>')
    return f'<g class="fl-icon" transform="translate({cx} {cy})">{g}</g>'


def _block(n: str, st: str, sub: str, label: str, rag: bool = False) -> str:
    x, y, _, kind = NODES[n]
    tip = f"{label}: {SUB.get(st) or IDLE_SUB.get(kind, '')}. Click for details."
    if kind == "end":
        r = 12 if n == "end" else 9
        return (f'<a class="fl-node fl-end fl-{st} n-{n}" href="#fl-d-{n}" aria-label="{e(tip)}"><title>{e(tip)}</title>'
                f'<circle class="fl-ring-c" cx="{x}" cy="{y}" r="{r + 5}"/><circle class="fl-f" cx="{x}" cy="{y}" r="{r}"/>'
                f'<text class="fl-sub" x="{x}" y="{y + r + 20}" text-anchor="middle">{e(label)}</text></a>')
    x0, y0, x1, y1 = x - W // 2, y - H // 2, x + W // 2, y + H // 2
    return (f'<a class="fl-node fl-{kind} fl-{st} n-{n}" href="#fl-d-{n}" aria-label="{e(tip)}"><title>{e(tip)}</title>'
            f'<rect class="fl-ring" x="{x0 - 4}" y="{y0 - 4}" width="{W + 8}" height="{H + 8}" rx="12"/>'
            f'<rect class="fl-f" x="{x0}" y="{y0}" width="{W}" height="{H}" rx="8"/>' + _icon(st, x0 + 15, y) +
            f'<text class="fl-name" x="{x0 + 29}" y="{y - 3}">{e(label)}</text>'
            f'<text class="fl-sub" x="{x0 + 29}" y="{y + 12}">{e(sub)}</text></a>' + (
                f'<a class="fl-rag-link" href="/rag"><g class="fl-rag"><title>This agent can search the approved design docs (RAG)</title>'
                f'<rect x="{x1 - 24}" y="{y0 - 7}" width="30" height="14" rx="7"/>'
                f'<text x="{x1 - 9}" y="{y0 + 3}" text-anchor="middle">RAG</text></g></a>' if rag else ""))


def svg(ch: dict, s: dict) -> str:
    nodes = s["nodes"]
    out = ['<svg class="flow3d" viewBox="0 0 1290 625" role="img" aria-label="Live flow of this change">',
           '<defs>' + "".join(f'<marker id="fl-ah-{k}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
                              f'orient="auto-start-reverse"><path class="fl-ah-{k}" d="M0 0L10 5L0 10z"/></marker>'
                              for k in ("idle", "done", "go")) + '</defs>',
           '<rect class="fl-zone" x="8" y="2" width="934" height="230" rx="10"/>',
           '<rect class="fl-zone" x="150" y="250" width="990" height="362" rx="10"/>',
           '<text class="fl-zl" x="22" y="220">SPEC AND PLAN</text>',
           f'<text class="fl-zl" x="1126" y="600" text-anchor="end">BUILD AND REVIEW LOOP · ROUND {ch["round"] + 1}</text>']
    for a, b, paths, lab in EDGES:
        sa, sb = nodes.get(a), nodes.get(b)
        if a in s["now"] and b in s["next"]:
            cls = "go"
        elif (sa == "done" and sb in ("done", "run", "wait", "fail") and (a, b) not in LOOP_EDGES
              and not ((a, b) in FAST_EDGES and not s["fast"]) and not ((a, b) in STANDARD_EDGES and s["fast"])):
            cls = "done"
        else:
            cls = "idle"
        ends = f"ef-{a} et-{b}"
        for i, d in enumerate(paths):
            arrow = f' marker-end="url(#fl-ah-{cls})"' if i == len(paths) - 1 else ""
            out.append(f'<path class="fl-ed fl-ed-{cls} {ends}" d="{d}"{arrow}/>')
        if lab:
            out.append(f'<text class="fl-el fl-el-{cls} {ends}" x="{lab[0]}" y="{lab[1]}" text-anchor="{lab[3]}">{e(lab[2])}</text>')
    end_label = {"rejected": "Rejected", "approved": "Approved", "pr_open": "PR open"}.get(ch["status"], "Merged")
    from .rag_pages import rag_nodes
    rag = rag_nodes()
    for n in sorted(NODES, key=lambda k: (NODES[k][1], NODES[k][0])):
        st = nodes[n]
        sub = SUB[st] or IDLE_SUB.get(NODES[n][3], "")
        runs = s["runs"].get(n)
        if runs and st == "run":
            sub = f"running · step {runs[0]['steps'] + 1}"
        out.append(_block(n, st, sub, end_label if n == "end" else NODES[n][2], n in rag))
    out.append("</svg>")
    return "".join(out)


def css() -> str:
    """Hover and selection rules, one set per node: the console's CSP allows no script and no inline style."""
    r = []
    for n in NODES:
        hov = f".flow3d:has(.n-{n}:hover)", f".flow3d:has(.n-{n}:focus-visible)"
        r.append(",".join(f"{h} path.{k}-{n}" for h in hov for k in ("ef", "et")) +
                 "{stroke:#01804A;stroke-width:2.6;stroke-dasharray:none;animation:none}")
        r.append(",".join(f"{h} text.{k}-{n}" for h in hov for k in ("ef", "et")) + "{fill:#01804A;font-weight:700}")
        r.append(f".fl-card:has(#fl-d-{n}:target) .n-{n} .fl-ring,.fl-card:has(#fl-d-{n}:target) .n-{n} .fl-ring-c{{opacity:1}}")
        r.append(f".fl-card:has(#fl-d-{n}:target) .fl-default{{display:none}}#fl-d-{n}:target{{display:block}}")
    return "\n".join(r)


def details(ch: dict, s: dict) -> str:
    """One hidden pane per block, shown by :target when its block is clicked, plus a default hint."""
    panes = ['<div class="fl-default">Click a step in the diagram to see what it does, what it is doing now and where it can '
             'go next. Hover a step to trace its connections.</div>']
    for n, (_, _, label, kind) in NODES.items():
        st = s["nodes"][n]
        runs = "".join(
            f'<div class="fl-run"><a href="/run/{r["id"]}">{e(r["agent"])} · {e(r["task"])}</a> '
            f'<span class="muted">{e(r["model"])} · L{r["level"]} · step {r["steps"] + 1} · {_ago(r["started"])}</span>'
            f'<br><span class="small">{e(r["last_action"][:200]) or "starting"}</span></div>' for r in s["runs"].get(n, []))
        nxt = "".join(f'<li><span class="muted">{e(c)}</span> → <a href="#fl-d-{m}">{e(NODES[m][2])}</a></li>'
                      for c, m in _then(n, ch, s["fast"]) if s["nodes"].get(m) != "skip")
        what = {"agent": "AI agent", "gate": "Human gate", "step": "Automatic step", "end": "Start / finish"}[kind]
        panes.append(
            f'<div class="fl-pane" id="fl-d-{n}"><div class="fl-ph"><b>{e(label)}</b> <span class="fl-kind">{what}</span> '
            f'{_badge(SUB[st] or "not reached", TONE.get(st, ""))}<a class="fl-x" href="#fl-none" title="Close">&times;</a></div>'
            f'<p>{e(DOING.get(n, ""))}</p>{runs}'
            + (f'<h4>What can happen next</h4><ul class="fl-list">{nxt}</ul>' if nxt else "") + '</div>')
    return f'<div class="fl-details" id="fl-none">{"".join(panes)}</div>'


def _ago(ts: float) -> str:
    s = int(time.time() - ts)
    return f"{s}s" if s < 90 else f"{s // 60}m {s % 60}s"


def panel(ch: dict, s: dict) -> str:
    now_rows = []
    for n in s["now"]:
        if n not in NODES:
            continue
        runs = s["runs"].get(n, [])
        detail = "".join(
            f'<div class="fl-run"><a href="/run/{r["id"]}">{e(r["agent"])} · {e(r["task"])}</a> '
            f'<span class="muted">{e(r["model"])} · L{r["level"]} · step {r["steps"] + 1} · {_ago(r["started"])}</span>'
            f'<br><span class="small">{e(r["last_action"][:200]) or "starting"}</span></div>' for r in runs)
        tone = {"run": "info", "wait": "human", "fail": "bad", "done": "ok"}.get(s["mode"], "")
        now_rows.append(f'<li>{_badge(NODES[n][2], tone)} {e(DOING.get(n, ""))}{detail}</li>')
    nxt_rows = []
    seen = set()
    for n in s["now"]:
        for cond, m in _then(n, ch, s["fast"]):
            if (cond, m) in seen or s["nodes"].get(m) == "skip":
                continue
            seen.add((cond, m))
            nxt_rows.append(f'<li><span class="muted">{e(cond)}</span> → <b>{e(NODES[m][2])}</b></li>')
    title = {"run": "Running now", "wait": "Waiting for a human", "fail": "Stopped", "done": "Finished"}.get(s["mode"], "Now")
    src = ("from the change's LangGraph thread" if s["thread"] else "from the change's status (no graph thread yet)")
    return (f'<div class="fl-panel"><div><h4>{title}</h4><ul class="fl-list">{"".join(now_rows) or "<li class=muted>Nothing.</li>"}</ul></div>'
            f'<div><h4>What can happen next</h4><ul class="fl-list">{"".join(nxt_rows) or "<li class=muted>Nothing: the change is finished.</li>"}</ul>'
            f'<p class="muted small">Positions {src}. Updates every few seconds while agents work.</p></div></div>')


LEGEND = ('<div class="fl-legend"><span class="fl-pill fl-pill-run"><i></i>running</span>'
          '<span class="fl-pill fl-pill-wait"><i></i>waiting for you</span><span class="fl-pill fl-pill-done"><i></i>done</span>'
          '<span class="fl-pill fl-pill-next"><i></i>next</span><span class="fl-pill fl-pill-fail"><i></i>stopped</span>'
          '<span class="fl-pill fl-pill-skip"><i></i>skipped</span>'
          '<a class="fl-pill fl-pill-rag" href="/rag"><i>RAG</i>agent can search the design docs</a></div>')


def flow_card(ch: dict, full_link: bool = True) -> str:
    s = state(ch)
    link = f' <a class="small" href="/change/{ch["id"]}/flow">Open full screen</a>' if full_link else ""
    return (f'<div class="card fl-card"><h3>Live flow{link}</h3>{LEGEND}<div class="fl-wrap">{svg(ch, s)}</div>'
            f'{details(ch, s)}{panel(ch, s)}</div>')


@app.get("/change/{cid}/flow", response_class=HTMLResponse)
def flow_page(cid: str):
    from .cell import orchestrator
    from .console import _change, status_badge
    ch = _change(cid)
    head = (f'<h2>{e(ch["title"])}</h2><p class="muted">{cid} · {status_badge(ch["status"])} · '
            f'<a href="/change/{cid}">back to the change</a></p>')
    return _page(f'Flow: {ch["title"]}', head + flow_card(ch, False),
                 refresh=3 if ch["status"] in orchestrator.RUNNING else 0)

_web.CSS += css()
