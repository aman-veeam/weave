"""Orchestrator: owns each change end to end as a persisted state machine.

intake -> await_g1 -> planning -> await_g2 -> building -> checking -> reviewing -> await_g3 -> merged
Any blocking check or finding loops back to building (max MAX_REVIEW_ROUNDS) and then escalates to a human.
Low-risk changes take the fast lane: the plan is drafted during intake and G1+G2 are one approval.
Humans own every gate; the orchestrator can only stop at them.
"""
import getpass
import hashlib
import json
import re
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import config, db
from ..control import audit, gateway, policy
from ..knowledge import codegraph
from . import agents, broadcast, cells, decisions, intake, schema, workspace  # noqa: F401 (broadcast registers on the bus)

RUNNING = ("intake", "planning", "building", "checking", "reviewing")
_threads: dict[str, threading.Thread] = {}
_lock = threading.Lock()
_gate_lock = threading.RLock()  # human actions are serialized: a double click or two tabs cannot pass a gate twice


def _serial(fn):
    def wrapper(*a, **kw):
        with _gate_lock:
            return fn(*a, **kw)
    wrapper.__name__, wrapper.__doc__ = fn.__name__, fn.__doc__
    return wrapper


class GateError(Exception):
    """Safe-to-show message."""


def human() -> str:
    return getpass.getuser()


# ---- persistence helpers -------------------------------------------------------------------------------------

def get(cid: str) -> dict | None:
    ch = db.one("SELECT * FROM changes WHERE id=?", (cid,))
    if ch:
        ch["cis"], ch["plan"] = json.loads(ch["cis"]), json.loads(ch["plan"])
    return ch


def update(cid: str, **fields):
    for k in ("cis", "plan"):
        if k in fields:
            fields[k] = db.dumps(fields[k])
    fields["updated"] = time.time()
    sets = ", ".join(f"{k}=?" for k in fields)
    db.run(f"UPDATE changes SET {sets} WHERE id=?", (*fields.values(), cid))


def set_status(cid: str, status: str, note: str = "", actor: str = "orchestrator"):
    audit.record(actor, "change.status", cid, status=status, note=note[:500])
    update(cid, status=status, note=note[:2000])


def log(cid: str, agent: str, kind: str, data):
    db.run("INSERT INTO ledger(change_id,ts,agent,kind,data) VALUES(?,?,?,?,?)",
           (cid, time.time(), agent, kind, db.dumps(data)))


def ledger(cid: str, kind: str | None = None) -> list[dict]:
    if kind:
        rs = db.rows("SELECT * FROM ledger WHERE change_id=? AND kind=? ORDER BY seq", (cid, kind))
    else:
        rs = db.rows("SELECT * FROM ledger WHERE change_id=? ORDER BY seq", (cid,))
    for r in rs:
        r["data"] = json.loads(r["data"])
    return rs


def latest(cid: str, kind: str, rnd: int | None = None):
    rs = [r for r in ledger(cid, kind) if rnd is None or r["data"].get("round") == rnd]
    return rs[-1]["data"] if rs else None


# ---- entry points ----------------------------------------------------------------------------------------------

def submit(spec_name: str, data: bytes, cell_id: str = "", title: str = "") -> str:
    md = intake.to_markdown(spec_name, data)
    cid = time.strftime("%y%m%d") + "-" + uuid.uuid4().hex[:6]
    now = time.time()
    if cell_id and cell_id not in cells.all_cells():
        raise GateError("Unknown cell")
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,budget) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
           (cid, (title or spec_name)[:120], cell_id, "intake", now, now, human(), spec_name[:200],
            hashlib.sha256(data).hexdigest(), md, 2.0))
    audit.record(human(), "change.submitted", cid, spec=spec_name, spec_sha256=hashlib.sha256(data).hexdigest(), cell=cell_id)
    start(cid)
    return cid


def start(cid: str):
    with _lock:
        t = _threads.get(cid)
        if t and t.is_alive():
            return
        t = threading.Thread(target=_drive, args=(cid,), name=f"weave-{cid}", daemon=True)
        _threads[cid] = t
        t.start()


def is_active(cid: str) -> bool:
    t = _threads.get(cid)
    return bool(t and t.is_alive())


def resume_all():
    """After a restart, pick up every change that was mid-step. Agent tasks already handed off in the current round
    are not re-run, so a crash costs at most the task that was in flight."""
    marks = ",".join("?" * len(RUNNING))
    for r in db.rows(f"SELECT id FROM changes WHERE status IN ({marks}) AND killed=1", RUNNING):
        set_status(r["id"], "killed", "Killed by an admin (the process stopped before the kill completed)")
    for r in db.rows(f"SELECT id FROM changes WHERE status IN ({marks}) AND killed=0", RUNNING):
        start(r["id"])


def _drive(cid: str):
    try:
        while True:
            ch = get(cid)
            if not ch:
                return
            why = policy.killed(cid)
            if why and ch["status"] not in ("merged", "rejected", "killed"):
                raise gateway.Killed(why)
            if ch["status"] not in RUNNING:
                return
            STEPS[ch["status"]](ch)
    except gateway.Killed as e:
        set_status(cid, "killed", str(e))
    except (gateway.GatewayError, workspace.WorkspaceError, intake.parse.Rejected) as e:
        set_status(cid, "escalated", f"Needs a human: {e}")
    except Exception as e:  # never lose a change silently
        audit.record("orchestrator", "error", cid, error=repr(e), trace=traceback.format_exc()[-2000:])
        set_status(cid, "failed", f"Internal error: {e!r}")


# ---- steps -------------------------------------------------------------------------------------------------------

def step_intake(ch):
    answers = ch["cis"].get("answers", "") if ch["cis"] else ""
    out = intake.analyze(ch, answers)
    out["cis"]["answers"] = answers  # kept, so a second round of questions builds on the first
    update(ch["id"], cell=out["cell"], cis=out["cis"], risk=out["risk"], ceiling=out["ceiling"],
           budget=out["budget"] + ch["spent"], title=out["title"])
    log(ch["id"], "spec_analyst", "cis", {"version": len(ledger(ch["id"], "cis")) + 1, "risk": out["risk"]})
    if policy.risk_profile(out["risk"]).get("fast_lane"):
        ch = get(ch["id"])
        _plan(ch)
        set_status(ch["id"], "await_g1", "Fast lane: low risk, the CIS and the plan are approved together")
    else:
        set_status(ch["id"], "await_g1", "Waiting for the engineer to sign the CIS (G1)")


def _cis_text(ch) -> str:
    c = ch["cis"]
    reqs = "\n".join(f"- {r['id']}{' (must)' if r.get('must', True) else ''}: {r['text']}" for r in c["requirements"])
    acc = "\n".join(f"- {a.get('requirement')}: GIVEN {a.get('given')} WHEN {a.get('when')} THEN {a.get('then')}"
                    for a in c["acceptance"])
    cons = "\n".join(f"- {x['text']}" for x in c["constraints"]) or "- none"
    oos = "\n".join(f"- {x['text']}" for x in c["out_of_scope"]) or "- none"
    imp = c.get("impact", {})
    return (f"CHANGE INTENT SPEC (signed, sha256 {ch['cis_hash'][:12] or 'draft'})\nFeature: {c.get('feature')}\n"
            f"Type: {c.get('change_type')}  Risk: {ch['risk']}\nRequirements:\n{reqs}\nAcceptance criteria:\n{acc}\n"
            f"Constraints:\n{cons}\nOut of scope:\n{oos}\nImpact set (from the code graph): files {imp.get('files')}, "
            f"callers {imp.get('callers')}, tests {imp.get('tests')}\nResolved entities: {c.get('resolved_entities')}")


def _query(ch, *extra) -> str:
    """What the Context step retrieves for an agent: the CIS feature and requirements, plus role-specific text."""
    c = ch["cis"]
    parts = [str(c.get("feature", "")), *(str(r.get("text", "")) for r in c["requirements"][:5]), *map(str, extra)]
    return " ".join(p for p in parts if p)[:2000]


def _plan(ch, feedback: str = ""):
    cell = cells.get(ch["cell"])
    wt = cell["repo"]  # the planner reads the base checkout; it holds no write tools
    prompt = agents.PLAN.format(header=agents.header(cell, ch), dev_scope=", ".join(cell["scope"].get("development", [])),
                                test_scope=", ".join(cell["scope"].get("test", [])))
    task = _cis_text(ch) + (f"\n\nThe engineer rejected the previous plan with this feedback:\n{feedback}" if feedback else "")
    tier = policy.risk_profile(ch["risk"]).get("plan_tier", "default")
    plan = agents.run_agent(agents.Run(ch, cell, "planner", "plan", wt), prompt, task, agents.PLAN_SCHEMA,
                            required=("tasks",), tier=tier, context_query=_query(ch))
    plan = schema.plan(plan)
    tasks = plan["tasks"]
    covered = {r for t in tasks for r in t.get("requirements", [])}
    plan["uncovered"] = [r["id"] for r in ch["cis"]["requirements"] if r["id"] not in covered]
    plan["out_of_scope_files"] = [f for t in tasks for f in t.get("files", [])
                                  if not policy.matches(policy.clean_path(f) or "", cell["scope"].get(t["agent"], []))]
    update(ch["id"], plan=plan)
    log(ch["id"], "planner", "plan", {"tasks": len(tasks), "uncovered": plan["uncovered"]})
    return plan


def step_planning(ch):
    _plan(ch, ch["plan"].get("feedback", "") if ch["plan"] else "")
    set_status(ch["id"], "await_g2", "Waiting for the plan review (G2)")


def _feedback(ch) -> str:
    """Everything the previous round produced that the builders must answer."""
    rnd = ch["round"] - 1
    parts = []
    chk = latest(ch["id"], "checks", rnd)
    if chk and not chk["passed"]:
        parts.append("FAILED DETERMINISTIC CHECKS:\n" + "\n".join(
            f"- {c['name']}: {c['detail'][-2500:]}" for c in chk["results"] if not c["ok"]))
    rev = latest(ch["id"], "review", rnd)
    if rev:
        fs = [f for f in rev.get("findings", []) if f.get("severity") in ("blocker", "major")]
        if fs:
            parts.append("CODE REVIEW FINDINGS (blocker/major, answer each):\n" + "\n".join(
                f"- {f.get('id')} [{f.get('severity')}] {f.get('file')}:{f.get('line')} {f.get('comment')} "
                f"Suggestion: {f.get('suggestion', '')}" for f in fs))
    val = latest(ch["id"], "validation", rnd)
    if val and val.get("blocking"):
        parts.append("REQUIREMENTS VALIDATOR (blocking):\n" + "\n".join(f"- {b}" for b in val["blocking"]))
    hum = latest(ch["id"], "human_feedback", rnd)
    if hum:
        parts.append("HUMAN REVIEWER AT G3:\n" + hum["comment"])
    return "\n\n".join(parts)


def step_building(ch):
    cell = cells.get(ch["cell"])
    if not ch["worktree"]:
        branch, wt, base = workspace.create_worktree(cell, ch["id"])
        update(ch["id"], branch=branch, worktree=str(wt))
        plan = dict(ch["plan"], base_sha=base)
        update(ch["id"], plan=plan)
        audit.record("orchestrator", "workspace.created", ch["id"], branch=branch, base=base)
        ch = get(ch["id"])
    wt = Path(ch["worktree"])
    if ch["round"] == 0 and not decisions.committed(ch["id"]):
        for c in ch["plan"].get("contracts", []):  # contract-first: both builders code against these
            decisions.propose(ch["id"], "interface_contract", [c.get("name", "contract")], "planner",
                              f"{c.get('signature', '')} -- {c.get('semantics', '')}")
    feedback = _feedback(ch) if ch["round"] else ""
    tasks = ch["plan"].get("tasks", [])
    base_task = _cis_text(ch) + f"\n\nDesign notes from the approved plan:\n{ch['plan'].get('design_notes', '')}"
    if feedback:
        base_task += (f"\n\nROUND {ch['round'] + 1} of {_round_limit(ch)}. Fix what the previous round found:\n"
                      + agents.wrap("the previous round's checks, reviewers and humans", feedback))
    done = {h["data"].get("task") for h in ledger(ch["id"], "handoff") if h["data"].get("round") == ch["round"]}

    def dev_chain():
        dev_tasks = [t for t in tasks if t["agent"] == "development"] or [{"id": "T-dev", "title": "Implement the CIS"}]
        if ch["round"]:  # later rounds: one instance answers all feedback at once
            dev_tasks = [{"id": f"R{ch['round']}-dev", "title": "Address the feedback above",
                          "files": sorted({f for t in dev_tasks for f in t.get("files", [])})}]
        for t in dev_tasks:
            if t["id"] in done:  # already handed off before a restart: do not pay for it twice
                continue
            prompt = agents.DEV.format(header=agents.header(cell, ch))
            task = base_task + f"\n\nYOUR TASK {t['id']}: {t.get('title')}\nFiles: {t.get('files', [])}\n" \
                               f"Requirements: {t.get('requirements', [])}"
            rep = agents.run_agent(agents.Run(ch, cell, "development", t["id"], wt, t.get("files", [])), prompt, task, agents.DEV_SCHEMA,
                                   required=("summary",),
                                   context_query=_query(ch, t.get("title", ""), *t.get("files", [])))
            rep = schema.report(rep, list_keys=("files", "decisions", "assumptions", "known_gaps", "responses"),
                                dict_keys=("requirements", "confidence"))
            log(ch["id"], "development", "handoff", {**rep, "round": ch["round"], "task": t["id"]})

    def test_task():
        if "test" in done or (ch["round"] and not re.search(r"tests?/|test_|TEST|VALIDATOR|HUMAN", feedback)):
            return  # handed off already, or nothing for the Test agent to answer this round
        ts = [t for t in tasks if t["agent"] == "test"]
        prompt = agents.TEST.format(header=agents.header(cell, ch))
        task = base_task + "\n\nYOUR TASKS:\n" + ("\n".join(f"- {t['id']}: {t.get('title')} files {t.get('files', [])}"
                                                            for t in ts) or "- write acceptance tests for every requirement")
        task += "\n\nCommitted decisions:\n" + agents.wrap("the decision log (agent-authored)", decisions.render(ch["id"]))
        rep = agents.run_agent(agents.Run(ch, cell, "test", f"R{ch['round']}-test", wt,
                                           [f for t in tasks for f in t.get("files", [])]), prompt, task,
                               agents.TEST_SCHEMA, required=("summary",),
                               context_query=_query(ch, "tests for", *(f"{a.get('given')} {a.get('when')} {a.get('then')}"
                                                                           for a in ch["cis"]["acceptance"][:4])))
        rep = schema.report(rep, list_keys=("tests", "expected_failures", "notes"), dict_keys=("requirements",))
        log(ch["id"], "test", "handoff", {**rep, "round": ch["round"], "task": "test"})

    with ThreadPoolExecutor(2) as ex:  # Development and Test run in parallel from the same contracts
        futs = [ex.submit(dev_chain), ex.submit(test_task)]
        for f in futs:
            f.result()
    sha = workspace.commit(wt, f"weave({ch['id']}): round {ch['round'] + 1} - {ch['title']}\n\n"
                               f"WEAVE-Change: {ch['id']}\nWEAVE-CIS: {ch['cis_hash']}\nWEAVE-Agents: development, test\n"
                               f"Sponsored-by: {ch['sponsor']}")
    audit.record("orchestrator", "workspace.commit", ch["id"], sha=sha, round=ch["round"])
    set_status(ch["id"], "checking", f"Round {ch['round'] + 1}: running deterministic checks")


def step_checking(ch):
    cell, wt = cells.get(ch["cell"]), Path(ch["worktree"])
    base = ch["plan"]["base_sha"]
    results = []
    for cmd in cell.get("checks", []):
        r = workspace.run_in_cell(cell, wt, cmd)
        results.append({"name": r["cmd"], "ok": r["code"] == 0, "detail": r["output"]})
    diff = workspace.diff(wt, base)
    added = "\n".join(l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++"))
    _, secrets = gateway.redact(added)
    results.append({"name": "secret scan", "ok": not secrets, "detail": ", ".join(secrets) or "clean"})
    files = workspace.changed_files(wt, base)
    allowed = cell["scope"].get("development", []) + cell["scope"].get("test", [])
    outside = [f for f in files if not policy.matches(f, allowed)]
    results.append({"name": "write scope", "ok": not outside, "detail": ", ".join(outside) or f"{len(files)} files, all in scope"})
    deps = [f for f in files if policy.matches(f, policy.rules()["paths"]["dependency_files"])]
    results.append({"name": "dependency change", "ok": not deps, "detail": ", ".join(deps) or "none"})
    if not files:
        results.append({"name": "non-empty change", "ok": False, "detail": "the round produced no file changes"})
    passed = all(r["ok"] for r in results)
    log(ch["id"], "checks", "checks", {"round": ch["round"], "passed": passed, "results": results, "files": files})
    audit.record("orchestrator", "checks.run", ch["id"], round=ch["round"], passed=passed,
                 failed=[r["name"] for r in results if not r["ok"]])
    if passed:
        set_status(ch["id"], "reviewing", "Checks passed: Code Review and Requirements Validator are running")
    else:
        _next_round(ch, "Deterministic checks failed")


def _round_limit(ch) -> int:
    return int(ch["plan"].get("round_limit") or config.MAX_REVIEW_ROUNDS)


def _next_round(ch, why: str):
    if ch["round"] + 1 >= _round_limit(ch):
        set_status(ch["id"], "escalated", f"{why} after {ch['round'] + 1} rounds. A human has to decide.")
        return
    update(ch["id"], round=ch["round"] + 1)
    set_status(ch["id"], "building", f"{why}: back to Development (round {ch['round'] + 2})")


def traceability(ch, files: list[str], wt) -> list[dict]:
    """Deterministic matrix: requirement -> code files claimed by handoffs/plan, and tests that name it."""
    handoffs = [h["data"] for h in ledger(ch["id"], "handoff")]
    test_files = [f for f in files if f.startswith("tests/") or "/test_" in f or f.startswith("test_")]
    rows = []
    for r in ch["cis"]["requirements"]:
        rid = r["id"]
        rx = re.compile(rf"\b{re.escape(rid)}\b|test_{re.escape(rid.lower())}_", re.I)
        tests = []
        for tf in test_files:
            p = wt / tf
            if p.is_file():
                for i, line in enumerate(p.read_text("utf-8", "replace").splitlines(), 1):
                    if rx.search(line):
                        tests.append(f"{tf}:{i}")
        code = sorted({f for t in ch["plan"].get("tasks", []) if rid in t.get("requirements", []) and t["agent"] == "development"
                       for f in t.get("files", []) if f in files} |
                      {f for h in handoffs for f in files
                       if isinstance(h.get("requirements"), dict) and f in str(h["requirements"].get(rid, ""))})
        rows.append({"id": rid, "must": r.get("must", True), "text": r["text"], "code": code, "tests": tests[:8],
                     "gap": ("no test" if not tests else "") + (" no code" if not code else "")})
    return rows


def step_reviewing(ch):
    cell, wt = cells.get(ch["cell"]), Path(ch["worktree"])
    base = ch["plan"]["base_sha"]
    diff = workspace.diff(wt, base)
    files = workspace.changed_files(wt, base)
    matrix = traceability(ch, files, wt)
    chk = latest(ch["id"], "checks", ch["round"]) or {}
    handoffs = "\n".join(json.dumps(h["data"], ensure_ascii=False)[:3000] for h in ledger(ch["id"], "handoff")[-3:])
    imp = ch["cis"].get("impact", {})
    planned = {f for t in ch["plan"].get("tasks", []) for f in t.get("files", [])}
    creep = [f for f in files if f not in set(imp.get("files", [])) | set(imp.get("callers", [])) | set(imp.get("tests", [])) | planned
             and not f.startswith("tests/")]
    ctx = (_cis_text(ch) + "\n\nCommitted decisions:\n" + agents.wrap("the decision log (agent-authored)", decisions.render(ch["id"]))
           + "\n\nDevelopment/Test handoffs:\n" + agents.wrap("the Development and Test agents", handoffs)
           + f"\n\nDIFF (base {base[:10]}..HEAD):\n" + agents.wrap("the change's diff", diff[:60000]))

    def review():
        return agents.run_agent(agents.Run(ch, cell, "review", f"R{ch['round']}-review", wt, files),
                                agents.REVIEW.format(header=agents.header(cell, ch)), ctx, agents.REVIEW_SCHEMA,
                                required=("verdict", "findings"), context_query=_query(ch, *files[:10]))

    def validate():
        extra = (f"\n\nTRACEABILITY MATRIX (deterministic):\n{json.dumps(matrix, indent=1)}\n\nCHECK RESULTS:\n" +
                 "\n".join(f"- {c['name']}: {'pass' if c['ok'] else 'FAIL'}\n{c['detail'][-1500:]}" for c in chk.get("results", [])) +
                 f"\n\nFiles changed outside the CIS impact set and plan: {creep or 'none'}")
        return agents.run_agent(agents.Run(ch, cell, "validator", f"R{ch['round']}-validate", wt, files),
                                agents.VALIDATE.format(header=agents.header(cell, ch)), ctx + extra,
                                agents.VALIDATE_SCHEMA, required=("requirements",), context_query=_query(ch))

    with ThreadPoolExecutor(2) as ex:  # verdicts are never cached; both run fresh every round
        fr, fv = ex.submit(review), ex.submit(validate)
        rev = schema.report(fr.result(), list_keys=("findings",))
        val = schema.report(fv.result(), list_keys=("requirements",), str_keys=("scope_creep", "constraint_violations"))

    must = {r["id"] for r in ch["cis"]["requirements"] if r.get("must", True)}
    verdicts = {v.get("id"): v for v in val.get("requirements", []) if isinstance(v, dict)}
    blocking = []
    for r in matrix:
        v = verdicts.get(r["id"], {}).get("verdict", "unverifiable")
        if r["id"] in must and v != "met":
            blocking.append(f"{r['id']} is {v}: {verdicts.get(r['id'], {}).get('note', 'no verdict returned')}")
        if r["id"] in must and "no test" in r["gap"]:
            blocking.append(f"{r['id']} has no test that names it (traceability gap)")
    blocking += [f"constraint violated: {c}" for c in val.get("constraint_violations", []) if c]
    findings = [f for f in rev.get("findings", []) if isinstance(f, dict)]
    rev_block = [f for f in findings if f.get("severity") in ("blocker", "major")]
    log(ch["id"], "review", "review", {**rev, "round": ch["round"], "findings": findings})
    log(ch["id"], "validator", "validation", {**val, "round": ch["round"], "matrix": matrix, "blocking": blocking,
                                              "scope_creep_files": creep})
    audit.record("orchestrator", "review.done", ch["id"], round=ch["round"], review_blocking=len(rev_block),
                 validator_blocking=len(blocking))
    if rev_block or blocking:
        _next_round(ch, f"{len(rev_block)} review finding(s) and {len(blocking)} validator block(s)")
    else:
        set_status(ch["id"], "await_g3", "Ready for PR approval (G3)")


STEPS = {"intake": step_intake, "planning": step_planning, "building": step_building, "checking": step_checking,
         "reviewing": step_reviewing}


# ---- human gates and admin controls --------------------------------------------------------------------------

def _gate(cid: str, gate: str, verdict: str, comment: str, evidence: dict):
    who = human()
    audit.record(who, "gate." + gate, cid, verdict=verdict, comment=comment[:1000], evidence=evidence)
    log(cid, who, "gate", {"gate": gate, "verdict": verdict, "comment": comment[:1000], "by": who})


@_serial
def approve_g1(cid: str, ceiling: int | None = None, comment: str = ""):
    ch = get(cid)
    if not ch or ch["status"] != "await_g1":
        raise GateError("This change is not waiting for G1")
    if ceiling is not None:
        if ceiling > ch["ceiling"] or ceiling < 0:
            raise GateError("The autonomy ceiling can only be lowered, never raised")
        ch["ceiling"] = ceiling
    cis = dict(ch["cis"], ceiling=ch["ceiling"], approved_by=human(), approved_at=time.time())
    cis_hash = hashlib.sha256(db.dumps(cis).encode()).hexdigest()
    fast = bool(ch["plan"].get("tasks"))
    _gate(cid, "G1+G2" if fast else "G1", "approved", comment, {"cis_sha256": cis_hash, "ceiling": ch["ceiling"]})
    update(cid, cis=cis, cis_hash=cis_hash, ceiling=ch["ceiling"])
    set_status(cid, "building" if fast else "planning", "CIS signed and frozen", human())
    start(cid)


@_serial
def answer_g1(cid: str, answers: str):
    """Author answers the open questions: Spec Analyst drafts a new CIS version."""
    ch = get(cid)
    if not ch or ch["status"] != "await_g1":
        raise GateError("This change is not waiting for G1")
    if not answers.strip():
        raise GateError("Write the answers first")
    _gate(cid, "G1", "revise", answers, {})
    allans = (ch["cis"].get("answers", "") + "\n\n" + answers.strip()).strip()[-8000:]
    update(cid, cis={"answers": allans}, plan={})
    set_status(cid, "intake", "Spec Analyst is drafting a new CIS version with the author's answers", human())
    start(cid)


@_serial
def approve_g2(cid: str, comment: str = ""):
    ch = get(cid)
    if not ch or ch["status"] != "await_g2":
        raise GateError("This change is not waiting for G2")
    _gate(cid, "G2", "approved", comment, {"tasks": len(ch["plan"].get("tasks", []))})
    set_status(cid, "building", "Plan approved", human())
    start(cid)


@_serial
def reject_g2(cid: str, comment: str):
    ch = get(cid)
    if not ch or ch["status"] != "await_g2":
        raise GateError("This change is not waiting for G2")
    _gate(cid, "G2", "rejected", comment, {})
    update(cid, plan={"feedback": comment.strip()[:3000]})
    set_status(cid, "planning", "Plan rejected: re-planning with the reviewer's feedback", human())
    start(cid)


@_serial
def approve_g3(cid: str, comment: str = ""):
    ch = get(cid)
    if not ch or ch["status"] != "await_g3":
        raise GateError("This change is not waiting for G3")
    cell = cells.get(ch["cell"])
    repo, base = cell["repo"], cell.get("base_branch", "main")
    head = workspace.head_sha(Path(ch["worktree"]))
    _gate(cid, "G3", "approved", comment, {"head": head, "cis_sha256": ch["cis_hash"]})
    current = workspace.git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    dirty = workspace.git(repo, "status", "--porcelain", "--untracked-files=no").strip()
    if current != base or dirty:
        set_status(cid, "approved", f"Approved. Merge it yourself: git -C \"{repo}\" merge --no-ff {ch['branch']}", human())
        return
    try:
        workspace.git(repo, "-c", f"user.name={human()}", "-c", "user.email=" + f"{human()}@localhost", "merge", "--no-ff",
                      ch["branch"], "-m", f"Merge {ch['branch']}: {ch['title']}\n\nWEAVE-Change: {cid}\n"
                      f"WEAVE-CIS: {ch['cis_hash']}\nApproved-by: {human()} (G3)")
    except workspace.WorkspaceError as e:
        workspace.git(repo, "merge", "--abort", check=False)  # never leave the developer's checkout mid-merge
        audit.record(human(), "change.merge_failed", cid, into=base, error=str(e)[:500])
        update(cid, note="Approved, but the merge conflicts with the current main. Your checkout is unchanged. "
                         "Request changes so Development rebases, or merge it by hand.")
        raise GateError("Merge failed: main has moved and conflicts with this branch. Your checkout was left unchanged.")
    audit.record(human(), "change.merged", cid, into=base, sha=workspace.head_sha(repo))
    codegraph.build(cell)  # knowledge update on merge: the graph follows main
    _rag().sync_cell_async(cell)  # ...and so does the vector index (re-index the merged files)
    set_status(cid, "merged", f"Merged into {base} by {human()}", human())


@_serial
def request_changes_g3(cid: str, comment: str):
    ch = get(cid)
    if not ch or ch["status"] not in ("await_g3", "escalated"):
        raise GateError("This change is not waiting for a human decision")
    if not ch["worktree"]:  # escalated before any build: going to building would skip the plan gate
        raise GateError("Nothing has been built yet. Use Retry so the change goes back through the plan gate")
    if not comment.strip():
        raise GateError("Say what has to change")
    _gate(cid, "G3", "changes_requested", comment, {})
    log(cid, human(), "human_feedback", {"round": ch["round"], "comment": comment.strip()[:3000]})
    update(cid, round=ch["round"] + 1)
    set_status(cid, "building", "Human requested changes", human())
    start(cid)


@_serial
def reject(cid: str, comment: str = ""):
    ch = get(cid)
    if not ch or ch["status"] in ("merged", "rejected"):
        raise GateError("Nothing to reject")
    _gate(cid, ch["status"], "rejected", comment, {})
    set_status(cid, "rejected", comment or "Rejected by a human", human())


def pause(cid: str, on: bool):
    audit.record(human(), "admin.pause" if on else "admin.resume", cid)
    update(cid, paused=int(on))


@_serial
def kill(cid: str):
    audit.record(human(), "admin.kill", cid)
    update(cid, killed=1)
    t = _threads.get(cid)
    if t and t.is_alive():
        t.join(timeout=3)  # a thread between steps notices the flag at once; one mid-call marks itself killed later
    ch = get(cid)
    if not is_active(cid) and ch["status"] not in ("merged", "rejected"):
        set_status(cid, "killed", "Killed by an admin", human())


@_serial
def retry(cid: str):
    """Human restarts an escalated/failed change from the furthest step it safely can. A build retry keeps the
    reason it stopped as feedback and grants a fresh set of review rounds."""
    ch = get(cid)
    if not ch or ch["status"] not in ("escalated", "failed", "killed"):
        raise GateError("Only escalated, failed or killed changes can be retried")
    if policy.killed(cid) and db.setting("kill_all") == "1":
        raise GateError("The global kill switch is on")
    status = "building" if ch["worktree"] else "planning" if ch["cis_hash"] else "intake"
    audit.record(human(), "admin.retry", cid, from_status=ch["status"], to=status)
    rnd, plan = ch["round"], ch["plan"]
    if status == "building":
        log(cid, human(), "human_feedback", {"round": rnd, "comment": f"Retried after: {ch['note']}"})
        rnd += 1
        plan = dict(plan, round_limit=rnd + config.MAX_REVIEW_ROUNDS)
    update(cid, round=rnd, plan=plan, killed=0, paused=0,
           budget=max(ch["budget"], ch["spent"] + policy.risk_profile(ch["risk"] or "low")["budget_usd"]))
    set_status(cid, status, "Retried by a human", human())
    start(cid)


def _rag():
    from ..rag.integration import knowledge  # heavy import, loaded on first use
    return knowledge()


def watch_knowledge(interval: float = 15.0):
    """Keep every cell's graph and vector index on main@HEAD: a new commit (merge, push, pull) rebuilds them."""
    last_error: dict[str, str] = {}

    def loop():
        while True:
            for cell in cells.all_cells().values():
                try:
                    codegraph.build(cell)  # no-op unless the base branch moved
                    _rag().sync_cell(cell)  # same for the vector index; no-op when RAG is off or unchanged
                    last_error.pop(cell["id"], None)
                except Exception as e:  # repo missing or busy: report once per distinct error, keep watching
                    if last_error.get(cell["id"]) != str(e):
                        last_error[cell["id"]] = str(e)
                        audit.record("knowledge_ingestor", "kg.build_failed", "", cell=cell["id"], error=str(e)[:300])
            time.sleep(interval)
    threading.Thread(target=loop, name="weave-kg-watch", daemon=True).start()


@_serial
def kill_all(on: bool):
    audit.record(human(), "admin.kill_all", "", on=on)
    db.set_setting("kill_all", "1" if on else "0")
