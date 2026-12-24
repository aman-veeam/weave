"""WEAVE console pages: changes, human gates, admin controls, audit, traces, policy, code graph."""
import json
import re
import time
from pathlib import Path

from fastapi import File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUpload

from . import config, db, narrate
from .cell import cells, decisions, intake, orchestrator, schema, workspace
from .control import audit, policy
from .knowledge import codegraph, parse
from .web import _badge, _csrf, _error, _mac, _page, _post, _when, app, e
from . import flow_pages, live_pages, rag_pages, replay  # noqa: E402

# What "cost" means: with claude-cli it is what the Claude CLI reports, priced at API list prices. It is an estimate
# of the model use, not an invoice: a claude.ai login is billed by its plan.
COST_NOTE = ("Costs are estimates at API list prices, as the Claude CLI reports them, not an invoice: your "
             "claude.ai plan's own limits and billing apply." if config.BACKEND == "claude-cli" else
             "Costs are computed from the API's token usage at list prices.")
SPEC_SLOTS = 5  # one file picker each: a browser replaces a picker's files when it is used again
CID = re.compile(r"^\d{6}-[0-9a-f]{6}$")
TID = re.compile(r"^[0-9a-f]{16}$")
FLOW = [("intake", "Spec Analyst"), ("await_g1", "G1 sign CIS"), ("planning", "Planner"), ("await_g2", "G2 plan"),
        ("building", "Dev → Test"), ("checking", "Checks"), ("reviewing", "Review + Validator"), ("await_g3", "G3 PR"),
        ("merged", "Merged")]
STATUS_CLS = {"merged": "ok", "approved": "ok", "pr_open": "info", "await_g1": "warn", "await_g2": "warn", "await_g3": "warn",
              "escalated": "bad", "failed": "bad", "killed": "bad", "rejected": "bad"}


def _change(cid: str) -> dict:
    ch = orchestrator.get(cid) if CID.match(cid) else None
    if not ch:
        raise HTTPException(404, "Unknown change")
    return ch


def _src(item: dict, sentences: dict) -> str:
    chips = "".join(f'<span class="badge" title="{e(sentences.get(s, ""))}">{e(s)}</span>' for s in item.get("source", []))
    return chips + (_badge("untraced", "bad") if item.get("untraced") else "")


def _money(v: float) -> str:
    return f"${v:.3f}"


# ---- dashboard -----------------------------------------------------------------------------------------------

STATUS_LABEL = {"intake": "Spec Analyst is reading the spec", "await_g1": "Waiting for you: sign the spec (G1)",
                "planning": "Planner is drafting the plan", "await_g2": "Waiting for you: approve the plan (G2)",
                "building": "Development, then Test, are working", "checking": "Running deterministic checks",
                "reviewing": "Code Review, Validator and Security Audit are reviewing", "await_g3": "Waiting for you: approve the PR (G3)",
                "escalated": "Needs you: agents stopped", "merged": "Merged", "approved": "Approved (merge by hand)", "pr_open": "PR open on GitHub (merge there)",
                "rejected": "Rejected", "failed": "Failed", "killed": "Killed"}
YOU_NEED = {"await_g1": ("Sign the Change Intent Spec", "Check the requirements, answer open questions, then sign. "
                                                         "Nothing is built before you do."),
            "await_g2": ("Approve the plan", "Check the task list and interface contracts, then approve or send it back."),
            "await_g3": ("Approve the pull request", "Check the diff, test results, traceability and review findings. "
                                                     "Approving merges it (a GitHub cell: opens the pull request)."),
            "escalated": ("Decide what happens next", "The build loop is stuck: rounds stopped getting better. Send feedback, retry, approve anyway or reject.")}


def status_badge(st: str) -> str:
    cls = "human" if st in YOU_NEED else STATUS_CLS.get(st, "info" if st in orchestrator.RUNNING else "")
    return _badge(STATUS_LABEL.get(st, st), cls)


@app.get("/", response_class=HTMLResponse)
def dashboard():
    kill_on = db.setting("kill_all") == "1"
    intact, n, why = audit.verify()
    rows, running, waiting, open_prs = [], False, [], []
    for ch in db.rows("SELECT * FROM changes ORDER BY created DESC LIMIT 100"):
        running |= ch["status"] in orchestrator.RUNNING
        if ch["status"] in YOU_NEED:
            waiting.append(ch)
        if ch["status"] == "pr_open":
            open_prs.append(ch)
        flags = (_badge("paused", "warn") if ch["paused"] else "") + (_badge("killed", "bad") if ch["killed"] else "")
        rows.append(f'<tr><td><a href="/change/{ch["id"]}"><b>{e(ch["title"])}</b></a><br><span class="muted">{ch["id"]} · '
                    f'{e(ch["sponsor"])} · {_when(ch["created"])}</span></td><td class="small">{e(ch["cell"] or "routing")}</td>'
                    f'<td>{status_badge(ch["status"])}{flags}</td>'
                    f'<td>{_badge(ch["risk"] or "-", "bad" if ch["risk"] in ("high", "critical") else "")}<br><span class="muted">autonomy L{ch["ceiling"]}</span></td>'
                    f'<td>{ch["round"] + 1 if ch["worktree"] else "-"}</td>'
                    f'<td>{_money(ch["spent"])}<br><span class="muted">{"no limit" if ch["budget_off"] else "of " + _money(ch["budget"])}</span></td></tr>')
    you = "".join(
        f'<tr><td><a href="/change/{ch["id"]}"><b>{e(ch["title"])}</b></a><br><span class="muted">{ch["id"]} · waiting since '
        f'{_when(ch["updated"])}</span></td><td><b>{e(YOU_NEED[ch["status"]][0])}</b><br><span class="small muted">'
        f'{e(YOU_NEED[ch["status"]][1])}</span></td><td><a class="btn primary" href="/change/{ch["id"]}">Review and decide</a></td></tr>'
        for ch in waiting)
    you_card = (f'<div class="card you" id="you"><h3>Waiting for you ({len(waiting)})</h3><table>{you}</table></div>' if waiting else
                '<div class="card" id="you"><h3>Waiting for you</h3><p class="empty">Nothing needs a human decision right now. '
                'You sign each spec (with its plan) and review each PR; the build, test and review loop in between runs '
                'on its own and only comes back here when it is stuck.</p></div>')
    prs = "".join(
        f'<tr><td><a href="/change/{ch["id"]}"><b>{e(ch["title"])}</b></a><br><span class="muted">{ch["id"]}</span></td>'
        f'<td>{_pr_link(ch)}</td><td>{_days(ch["pr_opened_at"])}</td><td>{e(ch["pr_decision"] or "no review yet")}</td></tr>'
        for ch in open_prs)
    prs_card = (f'<div class="card" id="prs"><h3>Open PRs on GitHub ({len(open_prs)})</h3><table><tr><th>Change</th><th>PR</th>'
                f'<th>Open for</th><th>Review</th></tr>{prs}</table></div>' if open_prs else "")
    agg = db.one("SELECT COUNT(*) n, SUM(status='merged') merged, COALESCE(SUM(spent),0) spent FROM changes")
    live = db.one("SELECT COUNT(*) n FROM runs WHERE status='running'")["n"]
    blocked = db.one("SELECT COUNT(*) n FROM audit WHERE kind='policy.deny' AND ts>?", (time.time() - 86400,))["n"]
    stats = (f'<div class="stats"><div class="stat"><b>{len(waiting)}</b><span>waiting for you</span></div>'
             f'<div class="stat"><b><a href="/live">{live}</a></b><span>agents running now</span></div>'
             f'<div class="stat"><b>{agg["n"]}</b><span>changes ({agg["merged"] or 0} merged)</span></div>'
             f'<div class="stat"><b><a href="/audit?cat=blocked">{blocked}</a></b><span>actions blocked by policy (24h)</span></div>'
             f'<div class="stat"><b>{_money(agg["spent"])}</b><span>model spend, all changes</span></div></div>')
    banner = ""
    if kill_on:
        banner += '<div class="banner bad"><b>Global kill switch is ON.</b> No agent can call a model or a tool.</div>'
    if not intact:
        banner += f'<div class="banner bad">Audit chain BROKEN after {n} events: {e(why)}. Someone edited the audit store.</div>'
    form = ('<div class="card"><h3>New change from a spec</h3><p>Upload one or more spec files or paste a spec; the Spec Analyst drafts the Change Intent Spec.</p><p><a class="btn primary" href="/change/new">New change</a></p></div>')
    admin = (f'<div class="card"><h3>Control plane</h3><table class="kv"><tr><td>Model backend</td><td>{e(config.BACKEND)} '
             f'<span class="muted">(tiers: {e(", ".join(f"{k}={v}" for k, v in config.MODEL_TIERS.items()))})</span></td></tr>'
             f'<tr><td>Agents</td><td><a href="/live">{db.one("SELECT COUNT(*) n FROM runs WHERE status='running'")["n"]} running now</a></td></tr>'
             f'<tr><td>Policy</td><td><a href="/policy">version {e(policy.rules().get("version", "?"))}</a></td></tr>'
             f'<tr><td>Audit chain</td><td>{_badge("intact", "ok") if intact else _badge("BROKEN", "bad")} {n} events · '
             f'<a href="/audit">view</a></td></tr><tr><td>Kill switch</td><td>'
             + (_post("/admin/kill-all/off", "Release global kill switch", "primary") if kill_on else
                _post("/admin/kill-all/on", "Kill all agents now", "danger")) + "</td></tr></table></div>")
    table = (f'<div class="card"><h3>All changes</h3><table><tr><th>Change</th><th>Cell</th><th>Where it is</th><th>Risk</th>'
             f'<th>Round</th><th>Cost</th></tr>{"".join(rows) or "<tr><td colspan=6 class=empty>No changes yet. Submit a spec above.</td></tr>"}</table></div>')
    return _page("Changes", banner + stats + you_card + prs_card + f'<div class="cols">{form}{admin}</div>' + table, refresh=5 if running else 0)


@app.get("/change/new", response_class=HTMLResponse)
def new_change_page():
    """The spec form on a page of its own: the home page reloads every few seconds while agents work, and a
    reload forgets the files picked in a form."""
    opts = "".join(f'<option value="{e(cid)}">{e(cid)}: {e(c["workload"])} / {e(c["platform"])}</option>'
                   for cid, c in cells.all_cells().items())
    form = (f'<div class="card"><h3>New change from a spec</h3><form method="post" action="/change/new" enctype="multipart/form-data">'
            f'<input type="hidden" name="csrf" value="{_mac("csrf")}">'
            f'<p class="muted small">Spec files: .md, .docx, .pdf or .txt, up to {intake.MAX_SPEC_FILES} in all (the spec '
            f'plus its gotchas, research notes...), read together as one spec. Use one slot per file, or Ctrl-click several '
            f'files in one slot. Pasted text below is added to them.</p>'
            + "".join(f'<p><label class="small">{"Main spec" if i == 0 else f"Extra file {i}"} '
                      f'<input type="file" name="file" accept=".md,.docx,.pdf,.txt" multiple></label></p>'
                      for i in range(SPEC_SLOTS))
            + f'<p><textarea name="text" placeholder="Paste a spec, or a Jira/Confluence export"></textarea></p>'
            f'<p><label>Title <input type="text" name="title" maxlength="120" placeholder="optional"></label></p>'
            f'<p><label>Cell <select name="cell"><option value="">auto (intent qualifier; asks you if unsure)</option>{opts}</select></label> '
            f'<button class="primary">Submit to Spec Analyst</button></p></form></div>')
    return _page("New change", form)


@app.post("/change/new")
async def new_change(request: Request):
    # Read by hand: a file slot left empty arrives as a plain string, which a list[UploadFile] parameter refuses (422).
    form = await request.form()
    _csrf(str(form.get("csrf") or ""))
    text, title, cell = (str(form.get(k) or "") for k in ("text", "title", "cell"))
    picked = [f for f in form.getlist("file") if isinstance(f, StarletteUpload) and f.filename]
    uploads, total = [], 0
    for f in picked[:intake.MAX_SPEC_FILES + 1]:
        data = await f.read(config.MAX_UPLOAD + 1)
        total += len(data)
        if len(data) > config.MAX_UPLOAD or total > 3 * config.MAX_UPLOAD:
            return _error(f"{f.filename} is too large" if len(data) > config.MAX_UPLOAD else "The files are too large together", 413)
        if data.strip():
            uploads.append((f.filename, data))
    if text.strip():
        uploads.append(((title.strip() or "pasted-spec") + ".txt", text.encode("utf-8")))
    if not uploads:
        return _error("Upload a spec file or paste the spec text")
    try:
        cid = await run_in_threadpool(orchestrator.submit_files, uploads, cell, title.strip())
    except (parse.Rejected, orchestrator.GateError) as ex:
        return _error(str(ex))
    return RedirectResponse(f"/change/{cid}", 303)


# ---- change page ---------------------------------------------------------------------------------------------

def _steps(ch) -> str:
    order = [s for s, _ in FLOW]
    cur = ch["status"]
    idx = order.index(cur) if cur in order else -1
    if cur in ("approved", "pr_open"):
        idx = order.index("await_g3") + 1
    out = []
    for i, (s, label) in enumerate(FLOW):
        cls = "now" if s == cur else "done" if i < idx else ""
        out.append(f'<span class="step {cls}{" gate" if s.startswith("await") else ""}">{e(label)}</span>')
    if idx < 0:
        out.append(_badge(cur, STATUS_CLS.get(cur, "")))
    return f'<div class="steps">{"".join(out)}</div>'


def _intent_html(i) -> str:
    """The intent qualifier's pick and its evidence (cis["intent"], written by cell/intent.py). Every value is escaped."""
    if not isinstance(i, dict) or not i.get("cell"):
        return '<span class="muted">not recorded</span>'
    rows = "".join(f'<br><span class="muted">{e(str(c))}: {e(str(s.get("total")))} (profile {e(str(s.get("profile")))}, '
                   f'history {e(str(s.get("history")))}, name match {e(str(s.get("analyst")))})</span>'
                   for c, s in (i.get("scores") or {}).items() if isinstance(s, dict))
    return (f'{e(str(i["cell"]))} · {e(str(i.get("method")))}'
            + (f' · margin {e(str(i["margin"]))}, confidence {e(str(i.get("confidence")))}' if i.get("margin") is not None else "")
            + f' · early risk hint {_badge(str(i.get("risk_hint")), "bad" if i.get("risk_hint") == "high" else "")} '
            f'<span class="muted">{e("; ".join(map(str, i.get("risk_hint_why") or [])))}</span>{rows}')


def _human_picker(ch) -> str:
    """At G1 the author decides which requirements a person checks before merge (the agents work offline)."""
    rows = "".join(f'<label class="small"><input type="checkbox" name="human" value="{e(r["id"])}"'
                   f'{" checked" if r.get("verify") == "human" else ""}> <b>{e(r["id"])}</b> {e(r["text"][:160])}</label><br>'
                   for r in ch["cis"].get("requirements", []))
    return ('<input type="hidden" name="human_set" value="1"><details><summary>Checked by a person before merge '
            f'({sum(r.get("verify") == "human" for r in ch["cis"].get("requirements", []))})</summary>'
            '<p class="small muted">Tick what only a person can check: a live API, a real account, a look by eye. '
            'Agents never block on these; they become a checklist on the PR. The live-test lane (below the change '
            'header) can record fixtures for them.</p>' + rows + '</details>')


def _cis_html(ch) -> str:
    c, s = ch["cis"], ch["cis"].get("sentences", {})
    if not c.get("requirements"):
        return '<p class="muted">The Spec Analyst has not drafted the CIS yet.</p>'
    reqs = "".join(f'<tr><td><b>{e(r["id"])}</b>{" " + _badge("must") if r.get("must", True) else ""}'
                   f'{" " + _badge("human check", "warn") if r.get("verify") == "human" else ""}</td><td>{e(r["text"])}'
                   + (f'<br><span class="small muted">Checked by a person before merge. How: {e(r.get("how") or "not given")}</span>'
                      if r.get("verify") == "human" else "") + f'</td><td>{_src(r, s)}</td></tr>' for r in c["requirements"])
    acc = "".join(f'<tr><td>{e(str(a.get("requirement")))}</td><td><b>Given</b> {e(str(a.get("given")))} <b>When</b> '
                  f'{e(str(a.get("when")))} <b>Then</b> {e(str(a.get("then")))}</td><td>{_src(a, s)}</td></tr>' for a in c["acceptance"])
    lst = lambda xs: "".join(f"<li>{e(x['text'])} {_src(x, s)}</li>" for x in xs) or "<li class=muted>none</li>"
    imp = c.get("impact", {})
    ents = "".join(f"<li>{e(k)} &rarr; <code>{e(', '.join(v))}</code></li>" for k, v in c.get("resolved_entities", {}).items())
    designs = "".join(f'<li><b>{e(d["title"])} &gt; {e(d["section"])}</b> v{d["version"]}<br><span class="muted">{e(d["text"][:300])}</span></li>'
                      for d in c.get("designs", []))
    code = "".join(f'<li><code>{e(str(k.get("citation", "")))}</code><br><span class="muted">{e(str(k.get("text", ""))[:300])}</span></li>'
                   for k in c.get("knowledge", []) if isinstance(k, dict))
    warn = "".join(f'<div class="banner bad"><b>Red flag:</b> {e(w)}</div>' for w in c.get("warnings", []))
    notes = "".join(f"<li>{e(n)}</li>" for n in c.get("notes", []))
    qs = "".join(f'<li><b>{e(q["id"])}</b> {e(q["text"])} {_src(q, s)}</li>' for q in schema.questions(c.get("questions")))
    return (f'{warn}<table class="kv"><tr><td>Feature</td><td>{e(str(c.get("feature")))}</td></tr>'
            f'<tr><td>Workload / platform</td><td>{e(str(c.get("workload")))} / {e(str(c.get("platform")))}</td></tr>'
            f'<tr><td>Change type</td><td>{e(str(c.get("change_type")))}</td></tr>'
            f'<tr><td>Cell (intent)</td><td>{_intent_html(c.get("intent"))}</td></tr>'
            f'<tr><td>Risk class</td><td>{_badge(ch["risk"], "bad" if ch["risk"] in ("high", "critical") else "warn")} '
            f'{e("; ".join(c.get("risk_reasons", [])))}</td></tr>'
            f'<tr><td>Autonomy ceiling</td><td>L{ch["ceiling"]} · budget {_money(ch["budget"])}</td></tr>'
            f'<tr><td>Source</td><td>{e(ch["spec_name"])} <span class="muted">sha256 {ch["spec_hash"][:16]} · '
            f'graph @ {e(c.get("source_sha", "")[:10])}</span></td></tr>'
            + (f'<tr><td>Signed</td><td>{e(c.get("approved_by", ""))} · CIS sha256 {ch["cis_hash"][:16]}</td></tr>' if ch["cis_hash"] else "")
            + f'</table><h4>Requirements</h4><table>{reqs}</table><h4>Acceptance criteria</h4><table>{acc}</table>'
            f'<div class="cols"><div><h4>Constraints</h4><ul>{lst(c["constraints"])}</ul></div>'
            f'<div><h4>Out of scope</h4><ul>{lst(c["out_of_scope"])}</ul></div></div>'
            f'<h4>Grounding and blast radius</h4><ul>{ents or "<li class=muted>no entities resolved</li>"}</ul>'
            f'<p class="small">Files: {e(", ".join(imp.get("files", [])) or "-")}<br>Callers: {e(", ".join(imp.get("callers", [])) or "-")}'
            f'<br>Tests: {e(", ".join(imp.get("tests", [])) or "-")}</p>'
            + (f'<h4>Open questions</h4><ul>{qs}</ul><p class="small muted">Answer them in the G1 panel above.</p>' if qs else "")
            + _answered_html(c.get("answers"))
            + (f'<h4>Notes from the Spec Analyst <span class="muted small">(no answer needed)</span></h4><ul class="small">{notes}</ul>'
               if notes else "")
            + (f"<h4>Related design docs</h4><ul>{designs}</ul>" if designs else "")
            + (f"<h4>Related code and docs (knowledge service)</h4><ul>{code}</ul>" if code else ""))


def _answered_html(answers) -> str:
    if not answers:
        return ""
    if isinstance(answers, str):  # changes drafted before answers were kept per question
        return f'<h4>Your answers so far</h4><pre class="code">{e(answers)}</pre>'
    rows = "".join(f'<tr><td class="small">{e(a.get("question") or "Note to the Spec Analyst")}</td><td><b>{e(a["answer"])}</b></td></tr>'
                   for a in answers if isinstance(a, dict) and a.get("answer"))
    return f"<h4>Your answers so far</h4><table><tr><th>Question</th><th>Answer</th></tr>{rows}</table>" if rows else ""


def _questions_form(ch) -> str:
    """One block per open question: the options as radio buttons, plus a box for a free answer or details.
    Unanswered questions may be left empty; only the answered ones go to the Spec Analyst."""
    s = ch["cis"].get("sentences", {})
    blocks = []
    for q in schema.questions(ch["cis"].get("questions")):
        qid = q["id"]
        opts = "".join(f'<label class="opt"><input type="radio" name="opt_{qid}" value="{e(o)}"> {e(o)}</label><br>'
                       for o in q["options"])
        blocks.append(
            f'<fieldset><legend>{e(qid)} · {"Decision" if q["kind"] == "decision" else "Question"}</legend>'
            f'<p><b>{e(q["text"])}</b> {_src(q, s)}</p>'
            + (f'<p class="small muted">Why it matters: {e(q["why"])}</p>' if q["why"] else "")
            + opts
            + f'<p><label class="small">{"Details or another answer (optional)" if opts else "Your answer"}<br>'
            f'<input type="text" name="ans_{qid}" maxlength="2000" class="wide"></label></p></fieldset>')
    return (f'<form method="post" action="/change/{e(ch["id"])}/g1/answer"><input type="hidden" name="csrf" value="{_mac("csrf")}">'
            + "".join(blocks)
            + '<p><label class="small">Anything else the Spec Analyst should know (optional)<br>'
            '<textarea name="note" placeholder="Corrections, extra context, a decision the questions missed"></textarea></label></p>'
            f'<button class="{"primary" if blocks else ""}">Send answers and redraft the CIS</button> '
            '<span class="small muted">Leave a question empty to skip it.</span></form>')


def _plan_html(ch) -> str:
    p = ch["plan"]
    if not p.get("tasks"):
        return '<p class="muted">No plan yet.</p>'
    rows = "".join(f'<tr><td>{e(t["id"])}</td><td>{_badge(t["agent"])}</td><td>{e(str(t.get("title")))}</td>'
                   f'<td class="small">{e(", ".join(t.get("files", [])))}</td><td>{e(", ".join(t.get("requirements", [])))}</td>'
                   f'<td>{e(", ".join(map(str, t.get("depends_on", []))))}</td></tr>' for t in p["tasks"])
    cons = "".join(f'<li><code>{e(str(c.get("signature")))}</code><br><span class="muted">{e(str(c.get("semantics")))}</span></li>'
                   for c in p.get("contracts", []))
    warn = ""
    if p.get("uncovered"):
        warn += f'<div class="banner bad">Requirements with no task: {e(", ".join(p["uncovered"]))}</div>'
    if p.get("out_of_scope_files"):
        warn += f'<div class="banner warn">Planned files outside the agent write scope (writes will be denied): {e(", ".join(p["out_of_scope_files"]))}</div>'
    if p.get("edited_by"):
        warn += f'<p class="small">Edited at G2 by {e(p["edited_by"])}, after the Planner drafted it.</p>'
    level = {a: policy.effective_level(a, ch, cells.get(ch["cell"])) for a in ("development", "test", "review", "validator", "security")}
    return (f'{warn}<table><tr><th>Task</th><th>Agent</th><th>Title</th><th>Files</th><th>Reqs</th><th>After</th></tr>{rows}</table>'
            f'<h4>Interface contracts</h4><ul>{cons or "<li class=muted>none</li>"}</ul>'
            f'<h4>Design notes</h4><p>{e(str(p.get("design_notes", "")))}</p>'
            f'<h4>Risks</h4><ul>{"".join(f"<li>{e(str(r))}</li>" for r in p.get("risks", []))}</ul>'
            f'<p class="small">Autonomy per agent for this change: {e(", ".join(f"{a} L{l}" for a, l in level.items()))}</p>')


def _plan_form(ch) -> str:
    """G2: edit the plan in place. Plain form fields, one block per task and per contract, plus one empty block of each
    to add one; no JavaScript (the console's CSP allows none). Every value is escaped."""
    p, cid = ch["plan"], ch["id"]
    tasks = [*p.get("tasks", []), {"id": "", "agent": "development", "title": "", "files": [], "requirements": [],
                                   "depends_on": []}]
    contracts = [*p.get("contracts", []), {"name": "", "signature": "", "semantics": ""}]
    blocks = []
    for i, t in enumerate(tasks):
        new = not t["id"]
        agent = "".join(f'<option value="{a}"{" selected" if t["agent"] == a else ""}>{a}</option>'
                        for a in ("development", "test"))
        blocks.append(
            f'<fieldset><legend>{"New task (leave the title empty to skip)" if new else "Task " + e(t["id"])}</legend>'
            f'<input type="hidden" name="t{i}_id" value="{e(t["id"])}">'
            f'<p><label>Title <input name="t{i}_title" maxlength="300" value="{e(str(t.get("title", "")))}"></label> '
            f'<label>Agent <select name="t{i}_agent">{agent}</select></label></p>'
            f'<p><label>Files, one per line<br><textarea name="t{i}_files" rows="3">{e(chr(10).join(t.get("files", [])))}</textarea></label></p>'
            f'<p><label>Requirements <input name="t{i}_reqs" value="{e(", ".join(t.get("requirements", [])))}" placeholder="R1, R2"></label> '
            f'<label>After tasks <input name="t{i}_after" value="{e(", ".join(map(str, t.get("depends_on", []))))}" placeholder="T1"></label>'
            + ("" if new else f' <label><input type="checkbox" name="t{i}_delete" value="1"> delete this task</label>')
            + "</p></fieldset>")
    for i, c in enumerate(contracts):
        new = not (c.get("name") or c.get("signature"))
        blocks.append(
            f'<fieldset><legend>{"New contract (leave it empty to skip)" if new else "Contract " + e(str(c.get("name")))}</legend>'
            f'<p><label>Name <input name="c{i}_name" maxlength="200" value="{e(str(c.get("name", "")))}"></label></p>'
            f'<p><label>Signature <input name="c{i}_signature" value="{e(str(c.get("signature", "")))}"></label></p>'
            f'<p><label>Semantics<br><textarea name="c{i}_semantics" rows="2">{e(str(c.get("semantics", "")))}</textarea></label>'
            + ("" if new else f' <label><input type="checkbox" name="c{i}_delete" value="1"> delete this contract</label>')
            + "</p></fieldset>")
    blocks.append(f'<p><label>Design notes<br><textarea name="design_notes" rows="3">{e(str(p.get("design_notes", "")))}</textarea></label></p>'
                  f'<p><label>Risks, one per line<br><textarea name="risks" rows="2">{e(chr(10).join(map(str, p.get("risks", []))))}</textarea></label></p>'
                  f'<input type="hidden" name="n_tasks" value="{len(tasks)}"><input type="hidden" name="n_contracts" value="{len(contracts)}">')
    return ('<details><summary><b>Or edit the plan yourself</b> <span class="muted">(saved as your edit, checked like any '
            'plan; you still approve it above)</span></summary>' + _post(f"/change/{cid}/g2/edit", "Save my edits", "", "".join(blocks))
            + "</details>")


def _plan_from_form(form) -> dict:
    """The form fields of _plan_form back into a raw plan; orchestrator.edit_plan validates it."""
    def lines(v): return [x.strip() for x in str(v or "").splitlines() if x.strip()]
    def items(v): return [x.strip() for x in str(v or "").split(",") if x.strip()]
    def count(k): return min(int(form.get(k) or 0), 60) if str(form.get(k) or "0").isdigit() else 0
    tasks, contracts = [], []
    for i in range(count("n_tasks")):
        title = str(form.get(f"t{i}_title") or "").strip()
        if form.get(f"t{i}_delete") or (not form.get(f"t{i}_id") and not title):
            continue
        tasks.append({"id": str(form.get(f"t{i}_id") or ""), "agent": form.get(f"t{i}_agent"), "title": title,
                      "files": lines(form.get(f"t{i}_files")), "requirements": items(form.get(f"t{i}_reqs")),
                      "depends_on": items(form.get(f"t{i}_after"))})
    used = {t["id"] for t in tasks}
    n = 1
    for t in tasks:
        if not t["id"]:  # a new task gets the next free id
            while f"T{n}" in used:
                n += 1
            t["id"] = f"T{n}"
            used.add(t["id"])
    for i in range(count("n_contracts")):
        c = {k: str(form.get(f"c{i}_{k}") or "").strip() for k in ("name", "signature", "semantics")}
        if not form.get(f"c{i}_delete") and (c["name"] or c["signature"]):
            contracts.append(c)
    return {"tasks": tasks, "contracts": contracts, "design_notes": str(form.get("design_notes") or ""),
            "risks": lines(form.get("risks"))}


def _diff_html(diff: str) -> str:
    lines = diff.splitlines()[:3000]
    if not lines:
        return '<p class="muted">Empty diff.</p>'
    out = []
    for l in lines:
        cls = "add" if l.startswith("+") and not l.startswith("+++") else "del" if l.startswith("-") and not l.startswith("---") else ""
        out.append(f'<div class="{cls}"><pre>{e(l)}</pre></div>')
    return f'<div class="diff">{"".join(out)}</div>'


def _evidence_html(ch) -> str:
    rnd = ch["round"]
    val = orchestrator.latest(ch["id"], "validation", rnd) or orchestrator.latest(ch["id"], "validation")
    rev = orchestrator.latest(ch["id"], "review", rnd) or orchestrator.latest(ch["id"], "review")
    sec = orchestrator.latest(ch["id"], "security", rnd) or orchestrator.latest(ch["id"], "security")
    chk = orchestrator.latest(ch["id"], "checks", rnd) or orchestrator.latest(ch["id"], "checks")
    out = ""
    if chk:
        out += "<h4>Deterministic checks</h4><table>" + "".join(
            f'<tr><td>{_badge("pass", "ok") if c["ok"] else _badge("FAIL", "bad")}</td><td>{e(c["name"])}</td>'
            f'<td><details><summary class="small">output</summary><pre class="code">{e(c["detail"][-4000:])}</pre></details></td></tr>'
            for c in chk["results"]) + "</table>"
    if val:
        verdicts = {v.get("id"): v for v in val.get("requirements", []) if isinstance(v, dict)}
        rows = ""
        for r in val.get("matrix", []):
            v = verdicts.get(r["id"], {})
            vd = v.get("verdict", "unverifiable")
            rows += (f'<tr><td><b>{e(r["id"])}</b></td><td>{_badge(vd, "ok" if vd == "met" else "bad")}</td>'
                     f'<td class="small">{e(", ".join(r["code"]) or "-")}</td><td class="small">{e(", ".join(r["tests"]) or "-")}</td>'
                     f'<td class="small">{e(str(v.get("note", "")))}<br>{e(", ".join(map(str, v.get("evidence", []))))}</td></tr>')
        blocks = "".join(f"<li>{e(b)}</li>" for b in val.get("blocking", []))
        out += (f'<h4>Requirements traceability (Validator)</h4><table><tr><th>Req</th><th>Verdict</th><th>Code</th><th>Tests</th>'
                f'<th>Evidence</th></tr>{rows}</table>' + (f'<div class="banner bad"><ul>{blocks}</ul></div>' if blocks else "")
                + (f'<p class="small">Scope creep: {e(", ".join(map(str, list(val.get("scope_creep") or []) + list(val.get("scope_creep_files") or []))))}</p>'
                   if val.get("scope_creep") or val.get("scope_creep_files") else ""))
    if rev:
        fs = "".join(f'<tr><td>{_badge(str(f.get("severity")), "bad" if f.get("severity") in ("blocker", "major") else "")}</td>'
                     f'<td class="small">{e(str(f.get("file")))}:{e(str(f.get("line")))}</td><td>{e(str(f.get("comment")))}'
                     f'<br><span class="muted">{e(str(f.get("suggestion", "")))}</span></td></tr>' for f in rev.get("findings", []))
        out += (f'<h4>Code Review: {e(str(rev.get("verdict")))}</h4><p>{e(str(rev.get("summary", "")))}</p>'
                f'<table>{fs or "<tr><td class=muted>No findings.</td></tr>"}</table>')
    if sec:
        fs = "".join(f'<tr><td>{_badge(str(f.get("severity")), "bad" if f.get("severity") in ("critical", "high") else "")}</td>'
                     f'<td class="small">{e(str(f.get("cwe", "")))}</td>'
                     f'<td class="small">{e(str(f.get("file")))}:{e(str(f.get("line")))}</td><td>{e(str(f.get("comment")))}'
                     f'<br><span class="muted">{e(str(f.get("suggestion", "")))}</span></td></tr>' for f in sec.get("findings", []))
        out += (f'<h4>Security Audit: {e(str(sec.get("verdict")))}</h4><p>{e(str(sec.get("summary", "")))}</p>'
                f'<table>{fs or "<tr><td class=muted>No findings.</td></tr>"}</table>')
    return out or '<p class="muted">No evidence yet.</p>'


def _ledger_html(ch) -> str:
    rows = []
    for r in orchestrator.ledger(ch["id"]):
        d = r["data"]
        summary = d.get("summary") or d.get("comment") or d.get("verdict") or ""
        if r["kind"] == "checks":
            summary = "passed" if d["passed"] else "failed: " + ", ".join(c["name"] for c in d["results"] if not c["ok"])
        rows.append(f'<tr><td class="muted small">{_when(r["ts"])}</td><td>{_badge(r["agent"])}</td><td>{e(r["kind"])}'
                    f'{" r" + str(d["round"] + 1) if "round" in d else ""}</td><td>{e(str(summary)[:300])}'
                    f'<details><summary class="small">record</summary><pre class="code">{e(json.dumps(d, indent=1, ensure_ascii=False)[:8000])}</pre></details></td></tr>')
    return f'<table>{"".join(rows) or "<tr><td class=muted>Nothing yet.</td></tr>"}</table>'


def _pr_link(ch) -> str:
    return (f'<a href="{e(ch["pr_url"])}" rel="noopener noreferrer">#{ch["pr_number"]}</a>'
            if ch["pr_url"].startswith("https://github.com/") else f'#{ch["pr_number"]}')


def _days(since: float) -> str:
    return f"{int((time.time() - since) // 86400)} days"


def _pr_card(ch) -> str:
    """The G3 panel of a GitHub cell: the review happens on GitHub, so this only shows where it stands."""
    if not ch["pr_url"]:
        return ""
    if ch["status"] != "pr_open":
        state = {"merged": "merged", "rejected": "closed without merging"}.get(ch["status"], "unknown")
        return f'<div class="card"><b>GitHub pull request</b> {_pr_link(ch)} · {_badge(state, "ok" if state == "merged" else "info")}</div>'
    flags = ch["pr_flags"].split(",")
    rows = [("Pull request", _pr_link(ch)), ("Review decision", e(ch["pr_decision"] or "no review yet")),
            ("Last reviewer", e(ch["pr_reviewer"] or "-")), ("Open for", _days(ch["pr_opened_at"])),
            ("Flags", (_badge("conflicts with base", "bad") if "conflict" in flags else "")
             + (_badge("stale", "warn") if "stale" in flags else "") or "none"),
            ("Last checked", _when(ch["pr_checked_at"]) if ch["pr_checked_at"] else "not yet")]
    return ('<div class="card"><h3>GitHub review</h3><p>Approval (G3) and merge happen on GitHub, not here. '
            'Close the PR there to reject the change.</p><table class="kv">'
            + "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in rows) + "</table></div>")


@app.get("/change/{cid}", response_class=HTMLResponse)
def change_page(cid: str):
    ch = _change(cid)
    st = ch["status"]
    active = orchestrator.is_active(cid)
    tone = "bad" if st in ("escalated", "failed", "killed") else "warn"
    banner = f'<div class="banner {tone}">{e(ch["note"])}</div>' if ch["note"] else ""
    if ch["paused"]:
        banner += '<div class="banner warn">Paused by an admin. Agents wait before their next model call.</div>'
    ctl = [_post(f"/change/{cid}/{'resume' if ch['paused'] else 'pause'}", "Resume" if ch["paused"] else "Pause")]
    if st not in ("merged", "rejected", "killed", "pr_open"):
        ctl.append(_post(f"/change/{cid}/kill", "Kill", "danger"))
    if st in ("escalated", "failed", "killed"):
        ctl.append(_post(f"/change/{cid}/retry", "Retry from last safe step"))
    if st not in ("merged", "rejected", "pr_open"):
        ctl.append(_post(f"/change/{cid}/reject", "Reject change", "danger"))
    budget_form = ""
    if st not in ("merged", "rejected") and ch["budget_off"]:
        budget_form = (f'<div class="banner warn"><b>Budget control is OFF</b> for this change: no spending limit. '
                       f'{_money(ch["spent"])} spent so far. <span class="small">{COST_NOTE}</span> '
                       + _post(f"/change/{cid}/budget-control/on", "Turn budget control back on", "",
                               '<input type="text" name="comment" maxlength="500" placeholder="Why (optional)"> ')
                       + "</div>")
    elif st not in ("merged", "rejected"):
        used_up = ch["spent"] >= ch["budget"]
        suggest = ch["spent"] + policy.risk_profile(ch["risk"] or "low")["budget_usd"] if used_up else ch["budget"]
        risk = ch["risk"] or "low"
        budget_form = (f'<p class="small">Budget: {_money(ch["spent"])} spent of {_money(ch["budget"])}. '
                       f'<span class="muted">Starts at the {e(risk)} risk class budget '
                       f'({_money(policy.risk_profile(risk)["budget_usd"])}, policy.toml [risk.{e(risk)}]). {COST_NOTE}</span> '
                       + _post(f"/change/{cid}/budget", "Set budget", "primary" if used_up else "",
                               f'$<input type="number" name="amount" step="0.5" min="{ch["spent"] + 0.01:.2f}" '
                               f'max="{config.MAX_CHANGE_BUDGET:.0f}" value="{suggest:.2f}" required class="money"> '
                               '<input type="text" name="comment" maxlength="500" placeholder="Why (optional)"> ')
                       + " " + _post(f"/change/{cid}/budget-control/off", "Stop budget control", "danger",
                                     '<input type="hidden" name="comment" value="">')
                       + ("<br><b>The budget is used up:</b> set a higher one or stop budget control, then Retry from "
                          "last safe step." if used_up and st in ("escalated", "failed", "killed") else "")
                       + '<br><span class="muted">Stop budget control removes the spending limit for this change only. '
                       'Spend is still counted; the kill switch, pause and step limits still apply.</span></p>')
    gate = ""
    comment = '<textarea name="comment" placeholder="Comment (optional)"></textarea>'
    if st == "await_g1":
        fast = bool(ch["plan"].get("tasks"))
        lv = "".join(f'<option value="{i}"{" selected" if i == ch["ceiling"] else ""}>L{i}</option>' for i in range(ch["ceiling"] + 1))
        n_open = len(schema.questions(ch["cis"].get("questions")))
        sign = ((f'<div class="banner warn">{n_open} question(s) are still open. If you sign now, agents work without '
                 f'those answers.</div>' if n_open else "")
                + _post(f"/change/{cid}/g1/approve", "Sign CIS" + (" and approve plan" if fast else ""), "" if n_open else "primary",
                        _human_picker(ch) +
                        f'<label>Autonomy ceiling (lower only) <select name="ceiling">{lv}</select></label> {comment}'))
        gate = (f'<div class="card you"><h3>{"G1 + G2 (fast lane)" if fast else "G1"}: sign the Change Intent Spec</h3>'
                + (f'<h4>1. Answer the open questions ({n_open})</h4>' if n_open else
                   '<h4>No open questions</h4><p class="small muted">You can still correct the CIS with a note below.</p>')
                + _questions_form(ch)
                + f'<h4>{"2. " if n_open else ""}Sign</h4><p>Signing freezes the CIS. Agents cannot widen scope without a new version.</p>'
                + sign + "</div>")
    elif st == "await_g2":
        gate = (f'<div class="card you"><h3>G2: approve the plan</h3>'
                + _post(f"/change/{cid}/g2/approve", "Approve plan", "primary", comment)
                + "<h4>Or send it back</h4>" + _post(f"/change/{cid}/g2/reject", "Re-plan", "",
                                                     '<textarea name="comment" required placeholder="What should change in the plan?"></textarea>')
                + _plan_form(ch) + "</div>")
    elif st == "await_g3" or (st == "escalated" and ch["worktree"]):
        on_github = bool(cells.all_cells().get(ch["cell"], {}).get("url"))  # only an escalation can be here on a GitHub cell
        verb = "Approve and open GitHub PR" if on_github else "Approve and merge"
        pr_note = ('<p>Approving pushes the branch <b>' + e(ch["branch"]) + '</b> to GitHub and opens a pull request. '
                   'Nothing is merged here: someone merges it on GitHub.</p>') if on_github else ""
        if st == "await_g3":
            gate = (f'<div class="card you"><h3>G3: approve the pull request</h3>'
                    + pr_note + _human_checks_html(ch) + _post(f"/change/{cid}/g3/approve", verb, "primary", comment)
                    + "<h4>Or request changes (goes back to Development with your feedback)</h4>"
                    + _post(f"/change/{cid}/g3/changes", "Request changes", "",
                            '<textarea name="comment" required placeholder="What has to change?"></textarea>')
                    + f"{_evidence_html(ch)}</div>")
        else:
            gate = _escalation_html(ch, verb, pr_note)
    elif st == "escalated":
        gate = ('<div class="card you"><h3>Escalated before anything was built</h3><p>There is no branch to approve yet. '
                'Use <b>Retry from last safe step</b> (above) to send the change back through intake or the plan gate, '
                'or reject it.</p></div>')
    diff = ""
    if ch["worktree"] and ch["plan"].get("base_sha") and Path(ch["worktree"]).exists():
        try:
            d = workspace.diff(Path(ch["worktree"]), ch["plan"]["base_sha"])
            diff = f'<details><summary><b>Diff</b> <span class="muted">{e(ch["branch"])}</span></summary>{_diff_html(d)}</details>'
        except workspace.WorkspaceError as ex:
            diff = f'<p class="muted">Diff unavailable: {e(str(ex))}</p>'
    decs = "".join(f'<tr><td>#{d["seq"]}</td><td>{_badge(d["status"], "ok" if d["status"] == "committed" else "bad" if d["status"] == "rejected" else "")}</td>'
                   f'<td>{e(d["type"])}</td><td class="small">{e(", ".join(d["scope"]))}</td><td>{e(d["author"])}</td><td>{e(d["text"])}</td></tr>'
                   for d in decisions.all_for(cid))
    trace_rows = db.rows("SELECT id,agent,model,tokens_in,tokens_out,cost,ts FROM traces WHERE change_id=? ORDER BY ts DESC LIMIT 200", (cid,))
    traces = "".join(f'<tr><td><a href="/trace/{t["id"]}">{t["id"]}</a></td><td>{e(t["agent"])}</td><td>{e(t["model"])}</td>'
                     f'<td>{t["tokens_in"]}/{t["tokens_out"]}</td><td>{_money(t["cost"])}</td><td class="muted small">{_when(t["ts"])}</td></tr>'
                     for t in trace_rows)
    head = (f'<h2>{e(ch["title"])}</h2><p class="muted">{cid} · cell {e(ch["cell"] or "routing")} · sponsor {e(ch["sponsor"])} · '
            f'{_money(ch["spent"])} {"spent, no budget limit" if ch["budget_off"] else "of " + _money(ch["budget"])} · {ch["tokens"]} tokens · '
            f'{"agents working" if active else "idle"}'
            + (f' · round {ch["round"] + 1} of {orchestrator._round_limit(ch)}, automatic' if ch["worktree"] and st in orchestrator.RUNNING else "")
            + f' · <a href="/change/{cid}/flow">live flow</a> · <a href="/audit?change={cid}">audit trail</a></p>')
    body = (head + _steps(ch) + banner + _pr_card(ch) + f'<p>{" ".join(ctl)}</p>' + budget_form + _live_card(ch) + gate + flow_pages.flow_card(ch) + rag_pages.change_card(ch)
            + f'<div class="card"><details {"open" if st == "await_g1" else ""}><summary><b>Change Intent Spec</b></summary>{_cis_html(ch)}</details></div>'
            + f'<div class="card"><details {"open" if st in ("await_g2", "await_g1") else ""}><summary><b>Plan (task DAG)</b></summary>{_plan_html(ch)}</details></div>'
            + (f'<div class="card"><details><summary><b>Evidence</b></summary>{_evidence_html(ch)}</details></div>' if st not in ("await_g3", "escalated") and ch["worktree"] else "")
            + live_pages.agents_card(cid) + live_pages.authorship_card(cid)
            + (f'<div class="card">{diff}</div>' if diff else "")
            + f'<div class="card"><details><summary><b>Decision log</b></summary><table>{decs or "<tr><td class=muted>No decisions.</td></tr>"}</table></details></div>'
            + human_card(cid)
            + f'<div class="card"><h3>Activity, in plain English</h3>{timeline(audit.events(cid, 40), False)}'
            f'<p><a href="/audit?change={cid}">Full audit trail for this change</a> · <a href="/audit?change={cid}&cat=human">human decisions only</a>'
            f' · <a href="/audit?change={cid}&cat=blocked">blocked actions only</a></p></div>'
            + f'<div class="card"><details><summary><b>Run ledger</b> (raw handoffs, reviews, checks, gates)</summary>{_ledger_html(ch)}</details></div>'
            + f'<div class="card"><details><summary><b>Model calls</b> ({len(trace_rows)})</summary><table>{traces}</table></details></div>'
            + f'<details><summary class="muted">Original spec (normalized)</summary><pre class="code">{e(ch["spec_md"][:20000])}</pre></details>')
    return _page(ch["title"], body, refresh=4 if st in orchestrator.RUNNING else 0)


def _escalation_html(ch, verb: str, pr_note: str) -> str:
    """The agents stopped with a branch: why, what is not done, and the ways to finish it first. Opening the PR as it
    is stays possible, but folded away as an override, since it ships whatever the list says is missing."""
    cid = ch["id"]
    open_items = orchestrator.unresolved(ch)
    items = "".join(f"<li>{e(x)}</li>" for x in open_items) or "<li>Nothing recorded as open in this round.</li>"
    budget_stop = not ch["budget_off"] and ch["budget"] > 0 and ch["spent"] >= ch["budget"]  # 0: no limit
    fix = []
    if budget_stop:
        more = ch["spent"] + policy.risk_profile(ch["risk"] or "low")["budget_usd"]
        fix.append('<p><b>The budget ran out.</b> Give the agents more room and they continue from where they stopped.</p>'
                   + _post(f"/change/{cid}/continue/budget", "Raise budget and continue", "primary",
                           f'$<input type="number" name="amount" step="0.5" min="{ch["spent"] + 0.01:.2f}" '
                           f'max="{config.MAX_CHANGE_BUDGET:.0f}" value="{more:.2f}" required class="money"> ')
                   + " " + _post(f"/change/{cid}/continue/no-budget", "Stop budget control and continue"))
    fix.append("<p><b>Continue with your feedback.</b> Development gets the list above plus what you write.</p>"
               + _post(f"/change/{cid}/g3/changes", "Send feedback and continue", "" if budget_stop else "primary",
                       '<textarea name="comment" required placeholder="What has to change or be finished?"></textarea>'))
    fix.append("<p><b>Or retry without new feedback:</b> a fresh set of rounds that answers the list above.</p>"
               + _post(f"/change/{cid}/retry", "Retry from last safe step"))
    agent_reqs = [r for r in ch["cis"]["requirements"] if r.get("verify") != "human"]
    if agent_reqs:
        boxes = "".join(f'<label class="small"><input type="checkbox" name="ids" value="{e(r["id"])}"> <b>{e(r["id"])}</b> '
                        f'{e(r["text"][:160])}</label><br>' for r in agent_reqs)
        fix.append("<details><summary><b>Some items need a live system or a person?</b> Move them to human checks</summary>"
                   "<p class=\"small muted\">Agents work offline and can never verify against a live API or a real account. "
                   "Moved requirements stop blocking; they become a checklist on the PR. This amends the signed CIS and "
                   "is recorded. Then continue with one of the buttons above.</p>"
                   + _post(f"/change/{cid}/human-checks", "Move to human checks", "", boxes +
                           '<input type="text" name="comment" required maxlength="500" class="wide" placeholder="Why do these need a person?">')
                   + "</details>")
    override = (f'<details><summary><b>Override: {verb.lower()} as it is</b> '
                f'<span class="muted">(not recommended: {len(open_items)} open item(s) above)</span></summary>'
                f'<p>You accept the branch as it is and override every item listed above.</p>' + pr_note
                + _post(f"/change/{cid}/escalation/approve", verb, "danger",
                        '<textarea name="comment" required placeholder="Why is it OK despite the open items? '
                        '(recorded in the audit trail)"></textarea>') + "</details>")
    return (f'<div class="card you"><h3>Escalated: the agents stopped</h3>'
            f'<p><b>Why:</b> {e(ch["note"])}</p>'
            f'<h4>Not done in round {ch["round"] + 1}</h4><div class="banner warn"><ul>{items}</ul></div>'
            + _human_checks_html(ch) +
            f'<h4>Fix it and continue</h4>' + "".join(fix) + override + f"{_evidence_html(ch)}</div>")


def _live_card(ch) -> str:
    """The opt-in live-test lane of one change: off by default; a human turns it on with the exact runs to make."""
    cell = cells.all_cells().get(ch["cell"], {})
    if not cell.get("live_command") or ch["status"] in ("merged", "rejected"):
        return ""
    cid, cmd = ch["id"], " ".join(cell["live_command"])
    hosts = ", ".join(cell.get("live_hosts", ["api.github.com"]))
    env = workspace.live_secrets(cell) / "env"
    setup = ("" if env.is_file() else f'<br><b>Not set up yet:</b> create <code>{e(str(env))}</code> with KEY=VALUE lines; '
             'key files go in the same folder and appear at /secrets inside the run.')
    last = orchestrator.latest(cid, "live")
    results = "".join(f'<li><code>{e(r["cmd"])}</code>: exit {r["code"]}' + (f', recorded {e(", ".join(r["files"]))}' if r["files"] else "")
                      + "</li>" for r in (last or {}).get("results", []))
    results = f'<p class="small">Last live runs (round {last["round"] + 1}):</p><ul class="small">{results}</ul>' if last else ""
    if ch["live_lane"]:
        runs = "".join(f"<li><code>{e(cmd + ' ' + ' '.join(a))}</code></li>" for a in ch["live_runs"])
        return (f'<div class="banner warn"><b>Live-test lane is ON</b> for this change. After every commit WEAVE runs:'
                f'<ul class="small">{runs}</ul><span class="small">Network: only {e(hosts)}, through the allowlist proxy. '
                f'Credentials: the live secrets of {e(ch["cell"])}. Agent-written code runs with them.</span>{setup}{results}'
                + _post(f"/change/{cid}/live-lane/off", "Turn the live-test lane off", "", '<input type="hidden" name="comment" value="">')
                + "</div>")
    return (f'<details><summary><b>Live-test lane</b> <span class="muted">(off: agents work offline)</span></summary>'
            f'<p class="small">Turn it on to run the live command of {e(ch["cell"])} (<code>{e(cmd)}</code>) after every '
            f'commit, against the real service: verify API behaviour, record fixtures. The run can reach only {e(hosts)} and '
            'uses the cell\'s live secrets; files matching the cell\'s live outputs are committed. <b>Agent-written code '
            'runs with those credentials</b>, so give them a test account only.</p>' + setup + results
            + _post(f"/change/{cid}/live-lane/on", "Turn the live-test lane on", "",
                    '<textarea name="runs" required placeholder="One run per line: the arguments after the live command, '
                    'e.g. -run-roundtrip organization_repository_setting"></textarea>'
                    '<input type="text" name="comment" maxlength="500" class="wide" placeholder="Why (optional)">')
            + "</details>")


def _human_checks_html(ch) -> str:
    """Requirements a person checks before merge: never blocking, always visible where the merge is decided."""
    human = [r for r in ch["cis"]["requirements"] if r.get("verify") == "human"]
    if not human:
        return ""
    rows = "".join(f'<li><b>{e(r["id"])}</b> {e(r["text"])}' + (f'<br><span class="small muted">How: {e(r["how"])}</span>' if r.get("how") else "")
                   + "</li>" for r in human)
    return (f'<h4>Checked by a person before merge ({len(human)})</h4><p class="small muted">Not blocking: the agents '
            f'work offline. These are on the PR as a checklist.</p><ul>{rows}</ul>')


def human_card(cid: str) -> str:
    """Human in the loop, made visible: every gate decision on this change, who made it and why."""
    rows = []
    for r in orchestrator.ledger(cid, "gate"):
        d = r["data"]
        v = d.get("verdict", "")
        rows.append(f'<tr><td>{_badge(str(d.get("gate")), "human")}</td><td>{_badge(narrate.VERDICT.get(v, v), "ok" if v == "approved" else "bad" if v == "rejected" else "warn")}</td>'
                    f'<td><b>{e(str(d.get("by", "")))}</b><br><span class="muted">{_when(r["ts"])}</span></td><td class="small">{e(str(d.get("comment", "")))}</td></tr>')
    pending = {"await_g1": "G1", "await_g2": "G2", "await_g3": "G3", "escalated": "escalation"}.get(orchestrator.get(cid)["status"])
    if pending:
        rows.append(f'<tr><td>{_badge(pending, "human")}</td><td>{_badge("waiting for you", "human")}</td><td colspan=2 class="small">'
                    f'Agents are stopped at this gate until a human decides (panel above).</td></tr>')
    return (f'<div class="card"><h3>Human decisions</h3><p class="muted">Agents can only stop at a gate; only a human can pass it. '
            f'G1 signs the scope and the plan (critical risk: G2 approves the plan separately), G3 approves the merge. '
            f'The orchestrator may move a requirement it cannot verify offline to the PR checklist; that shows here too.</p>'
            f'<table><tr><th>Gate</th><th>Decision</th><th>Who / when</th><th>Comment</th></tr>'
            f'{"".join(rows) or "<tr><td colspan=4 class=empty>No human decision yet.</td></tr>"}</table></div>')


def _act(cid: str, csrf: str, fn, *args):
    _csrf(csrf)
    _change(cid)
    try:
        fn(*args)
    except (orchestrator.GateError, workspace.WorkspaceError) as ex:
        return _error(str(ex))
    return RedirectResponse(f"/change/{cid}", 303)


@app.post("/change/{cid}/g1/approve")
def g1_approve(cid: str, csrf: str = Form(...), ceiling: int = Form(...), comment: str = Form(""),
               human: list[str] = Form([]), human_set: str = Form("")):
    return _act(cid, csrf, orchestrator.approve_g1, cid, ceiling, comment, human if human_set else None)


@app.post("/change/{cid}/g1/answer")
async def g1_answer(cid: str, request: Request):
    form = await request.form()
    ch = _change(cid)
    answers = {}
    for q in schema.questions(ch["cis"].get("questions")):
        picked, text = str(form.get(f"opt_{q['id']}") or "").strip(), str(form.get(f"ans_{q['id']}") or "").strip()
        if picked and picked not in q["options"]:  # only the offered choices; anything else goes in the text box
            picked = ""
        answers[q["id"]] = f"{picked}: {text}" if picked and text else picked or text
    return await run_in_threadpool(_act, cid, str(form.get("csrf") or ""), orchestrator.answer_g1, cid, answers,
                                   str(form.get("note") or ""))


@app.post("/change/{cid}/human-checks")
def human_checks(cid: str, csrf: str = Form(...), comment: str = Form(""), ids: list[str] = Form([])):
    return _act(cid, csrf, orchestrator.set_human_checks, cid, ids, comment)


@app.post("/change/{cid}/g2/approve")
def g2_approve(cid: str, csrf: str = Form(...), comment: str = Form("")):
    return _act(cid, csrf, orchestrator.approve_g2, cid, comment)


@app.post("/change/{cid}/g2/reject")
def g2_reject(cid: str, csrf: str = Form(...), comment: str = Form(...)):
    return _act(cid, csrf, orchestrator.reject_g2, cid, comment)


@app.post("/change/{cid}/g2/edit")
async def g2_edit(cid: str, request: Request):
    form = await request.form()
    return await run_in_threadpool(_act, cid, str(form.get("csrf") or ""), orchestrator.edit_plan, cid, _plan_from_form(form))


@app.post("/change/{cid}/g3/approve")
def g3_approve(cid: str, csrf: str = Form(...), comment: str = Form("")):
    return _act(cid, csrf, orchestrator.approve_g3, cid, comment)


@app.post("/change/{cid}/g3/changes")
def g3_changes(cid: str, csrf: str = Form(...), comment: str = Form(...)):
    return _act(cid, csrf, orchestrator.request_changes_g3, cid, comment)


@app.post("/change/{cid}/escalation/approve")
def escalation_approve(cid: str, csrf: str = Form(...), comment: str = Form(...)):
    return _act(cid, csrf, orchestrator.approve_escalation, cid, comment)


@app.post("/change/{cid}/reject")
def change_reject(cid: str, csrf: str = Form(...)):
    return _act(cid, csrf, orchestrator.reject, cid, "")


@app.post("/change/{cid}/pause")
def change_pause(cid: str, csrf: str = Form(...)):
    return _act(cid, csrf, orchestrator.pause, cid, True)


@app.post("/change/{cid}/resume")
def change_resume(cid: str, csrf: str = Form(...)):
    return _act(cid, csrf, orchestrator.pause, cid, False)


@app.post("/change/{cid}/kill")
def change_kill(cid: str, csrf: str = Form(...)):
    return _act(cid, csrf, orchestrator.kill, cid)


@app.post("/change/{cid}/retry")
def change_retry(cid: str, csrf: str = Form(...)):
    return _act(cid, csrf, orchestrator.retry, cid)


@app.post("/change/{cid}/budget")
def change_budget(cid: str, csrf: str = Form(...), amount: str = Form(...), comment: str = Form("")):
    return _act(cid, csrf, orchestrator.set_budget, cid, amount, comment)


@app.post("/change/{cid}/budget-control/{state}")
def change_budget_control(cid: str, state: str, csrf: str = Form(...), comment: str = Form("")):
    if state not in ("on", "off"):
        raise HTTPException(404, "Unknown state")
    return _act(cid, csrf, orchestrator.set_budget_control, cid, state == "on", comment)


@app.post("/change/{cid}/live-lane/{state}")
def change_live_lane(cid: str, state: str, csrf: str = Form(...), runs: str = Form(""), comment: str = Form("")):
    if state not in ("on", "off"):
        raise HTTPException(404, "Unknown state")
    return _act(cid, csrf, orchestrator.set_live_lane, cid, state == "on", runs, comment)


@app.post("/change/{cid}/continue/budget")
def continue_with_budget(cid: str, csrf: str = Form(...), amount: str = Form(...)):
    def go():
        orchestrator.set_budget(cid, amount, "raised to continue an escalated change")
        orchestrator.retry(cid)
    return _act(cid, csrf, go)


@app.post("/change/{cid}/continue/no-budget")
def continue_without_budget(cid: str, csrf: str = Form(...)):
    def go():
        orchestrator.set_budget_control(cid, False, "turned off to continue an escalated change")
        orchestrator.retry(cid)
    return _act(cid, csrf, go)


@app.post("/admin/kill-all/{state}")
def kill_all(state: str, csrf: str = Form(...)):
    _csrf(csrf)
    if state not in ("on", "off"):
        raise HTTPException(404)
    orchestrator.kill_all(state == "on")
    return RedirectResponse("/", 303)


# ---- audit, traces, policy, graph ------------------------------------------------------------------------------

def timeline(events, show_change: bool = True) -> str:
    """Audit events as plain-English sentences; the signed raw record stays behind 'details'."""
    reads = ("read_file", "list_files", "search_code", "find_symbol", "callers_of", "search_designs", "read_decisions")
    merged = []
    for ev in events:  # consecutive reads by one agent run collapse into one line, so decisions stand out
        d = ev["data"]
        prev = merged[-1] if merged else None
        if (prev and ev["kind"] == prev["kind"] == "tool.call" and d.get("tool") in reads
                and prev["data"].get("tool") in reads and d.get("run") and prev["data"].get("run") == d.get("run")):
            prev.setdefault("group", [prev]).append(ev)
            continue
        merged.append(ev)
    items = []
    for ev in merged:
        d = ev["data"]
        n = narrate.describe(ev["kind"], ev["actor"], d)
        if ev.get("group"):
            def target(x):
                args = x["data"].get("args", {})
                return str(args.get("path") or args.get("pattern") or args.get("name") or args.get("node_id")
                           or args.get("query") or ("the decision log" if x["data"].get("tool") == "read_decisions" else "the repository"))
            names = list(dict.fromkeys(target(x) for x in ev["group"]))
            n["text"] = f"{n['actor']} looked at {len(ev['group'])} things: " + ", ".join(names[:10]) + (" …" if len(names) > 10 else "")
        who = (_badge("HUMAN", "human") if n["human"] else _badge("AGENT", "info") if ev["actor"] in narrate.AGENTS
               and ev["actor"] not in ("orchestrator", "gateway", "knowledge_ingestor", "admin") else _badge("SYSTEM"))
        links = []
        if TID.match(str(d.get("trace", ""))):
            links.append(f'<a href="/trace/{d["trace"]}">prompt and reply</a>')
        if re.fullmatch(r"[0-9a-f]{12}", str(d.get("run", ""))):
            links.append(f'<a href="/run/{d["run"]}">agent run</a>')
        if show_change and ev["change_id"] and CID.match(ev["change_id"]):
            links.append(f'<a href="/change/{ev["change_id"]}">change {ev["change_id"]}</a>')
        tone = f' {_badge({"ok": "done", "warn": "attention", "bad": "blocked" if n["category"] == "blocked" else "problem"}[n["tone"]], n["tone"])}' if n["tone"] else ""
        items.append(
            f'<li class="{n["category"]}"><div class="when">{time.strftime("%H:%M:%S", time.localtime(ev["ts"]))}<br>'
            f'{time.strftime("%b %d", time.localtime(ev["ts"]))}</div><div class="who">{who}<br>{e(n["actor"])}</div>'
            f'<div><div class="txt">{e(n["text"])}{tone}</div><div class="raw muted">{" · ".join(links)}'
            f'<details><summary class="small">signed record #{ev["seq"]} · {ev["hash"][:12]}</summary>'
            f'<pre class="code">{e(json.dumps({"kind": ev["kind"], "actor": ev["actor"], "data": d}, indent=1, ensure_ascii=False)[:4000])}</pre>'
            f'</details></div></div></li>')
    return f'<ul class="tl">{"".join(items)}</ul>' if items else '<p class="empty">No events match.</p>'


@app.get("/audit", response_class=HTMLResponse)
def audit_page(change: str = "", cat: str = ""):
    if (change and not CID.match(change)) or cat not in {c for c, _ in narrate.CATEGORIES}:
        raise HTTPException(404)
    intact, n, why = audit.verify()
    evs = audit.events(change or None, 1500)
    if cat:
        evs = [ev for ev in evs if narrate.describe(ev["kind"], ev["actor"], ev["data"])["category"] == cat]
    evs = evs[:400]
    q = f"&change={change}" if change else ""
    tabs = "".join(f'<a class="{"on" if c == cat else ""}" href="/audit?cat={c}{q}">{e(label)}</a>' for c, label in narrate.CATEGORIES)
    banner = (f'<div class="banner {"ok" if intact else "bad"}"><b>{"Tamper check passed." if intact else "TAMPERING DETECTED."}</b> '
              f'{n} signed events verified (hash chain + HMAC + head anchor){"" if intact else ": " + e(why)}.</div>')
    head = (f'<h2>Audit trail{" for change " + e(change) if change else ""}</h2><p class="muted">Every action by every agent and '
            f'human, in plain English, newest first. Each line is a signed, hash-chained record: open “signed record” '
            f'for the raw data, “prompt and reply” for the exact model call.</p>')
    return _page("Audit trail", head + banner + f'<div class="card"><div class="tabs">{tabs}</div>{timeline(evs, not change)}</div>')


@app.get("/trace/{tid}", response_class=HTMLResponse)
def trace_page(tid: str):
    t = db.one("SELECT * FROM traces WHERE id=?", (tid,)) if TID.match(tid) else None
    if not t:
        raise HTTPException(404)
    msgs = "".join(f'<h4>{e(m["role"])}</h4><pre class="code">{e(m["content"][:30000])}</pre>' for m in json.loads(t["prompt"]))
    return _page("Trace", f'<h2>Model call {tid}</h2><p class="muted">{e(t["agent"])} · {e(t["model"])} · '
                 f'{t["tokens_in"]} in / {t["tokens_out"]} out · {_money(t["cost"])} · guardrails {e(t["guardrails"])} · '
                 f'<a href="/change/{t["change_id"]}">change</a></p><div class="card"><h4>system</h4><pre class="code">{e(t["system"])}</pre>'
                 f'{msgs}<h4>completion</h4><pre class="code">{e(t["completion"])}</pre></div>' + replay.panel(t))


@app.get("/policy", response_class=HTMLResponse)
def policy_page():
    pol = policy.rules()
    agents = list(pol["agents"])
    head = "".join(f"<th>{e(r)} (L{p['ceiling']})</th>" for r, p in pol["risk"].items())
    rows = ""
    for cid, cell in cells.all_cells().items():
        for a in agents:
            cellv = "".join(f"<td>L{policy.effective_level(a, {'ceiling': p['ceiling']}, cell)}</td>" for p in pol["risk"].values())
            rows += (f'<tr><td>{e(cid)}</td><td>{e(a)}</td>{cellv}<td class="small">{e(", ".join(cell["scope"].get(a, [])) or "-")}</td>'
                     f'<td class="small">{e(", ".join(pol["agents"][a]["tools"]) or "none (quarantined)")}</td></tr>')
    return _page("Policy", f'<h2>Policy {e(pol.get("version", ""))}</h2><p class="muted">Effective autonomy = min(agent, CIS ceiling, cell). '
                 f'Change these files by reviewed PR; agents cannot read them.</p><div class="card"><table><tr><th>Cell</th><th>Agent</th>'
                 f'{head}<th>Write scope</th><th>Tools</th></tr>{rows}</table></div>'
                 f'<div class="cols"><div class="card"><h4>{e(str(config.POLICY_FILE))}</h4><pre class="code">{e(config.POLICY_FILE.read_text("utf-8"))}</pre></div>'
                 f'<div class="card"><h4>{e(str(config.CELLS_FILE))}</h4><pre class="code">{e(config.CELLS_FILE.read_text("utf-8"))}</pre></div></div>')


@app.get("/graph", response_class=HTMLResponse)
def graph_page(cell: str = "", q: str = ""):
    cs = cells.all_cells()
    cell = cell if cell in cs else next(iter(cs), "")
    if not cell:
        return _page("Code graph", "<p>No cells configured.</p>")
    st = codegraph.stats(cell)
    res = ""
    if q.strip():
        for n in codegraph.find(cell, q[:200], 15):
            callers = ", ".join(c["id"] for c in codegraph.related(cell, n["id"], "calls", "in")[:8])
            tests = ", ".join(t["id"] for t in codegraph.related(cell, n["id"], "tested_by", "out")[:8])
            res += (f'<tr><td><code>{e(n["id"])}</code></td><td>{e(n["kind"])}</td><td class="small">{e(n["file"])}:{n["line"]}</td>'
                    f'<td class="small">{e(callers) or "-"}</td><td class="small">{e(tests) or "-"}</td></tr>')
        res = f'<table><tr><th>Node</th><th>Kind</th><th>Where</th><th>Called by</th><th>Tested by</th></tr>{res or "<tr><td class=muted>No match.</td></tr>"}</table>'
    opts = "".join(f'<option{" selected" if c == cell else ""}>{e(c)}</option>' for c in cs)
    return _page("Code graph", f'<h2>Code graph</h2><div class="card"><form method="get" action="/graph"><select name="cell">{opts}</select> '
                 f'<input type="text" name="q" value="{e(q)}" placeholder="symbol or file name" style="width:300px"> <button>Find</button></form>'
                 f'<p class="muted">{st["nodes"]} nodes, {st["edges"]} edges @ {e(st["sha"][:10] or "not built")} · '
                 f'{_post("/graph/rebuild/" + cell, "Rebuild")}</p>{res}</div>')


@app.post("/graph/rebuild/{cell}")
def graph_rebuild(cell: str, csrf: str = Form(...)):
    _csrf(csrf)
    cs = cells.all_cells()
    if cell not in cs:
        raise HTTPException(404)
    try:
        codegraph.build(cs[cell], force=True)
    except workspace.WorkspaceError as ex:
        return _error(str(ex))
    return RedirectResponse(f"/graph?cell={cell}", 303)
