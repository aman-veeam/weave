"""Orchestrator: the API for each change. The flow itself is the LangGraph change graph (weave/graph/change_graph.py).

intake -> await_g1 -> building (Development, then Test) -> checking -> reviewing -> await_g3 / pr_open -> merged
Any blocking check or finding loops back to building on its own: MAX_REVIEW_ROUNDS rounds, plus up to
AUTO_EXTRA_ROUNDS more while each round improves on the last. Only a stuck loop escalates to a human.
The fast lane (every risk class but critical): the plan is drafted during intake and G1+G2 are one approval.
Critical risk keeps planning -> await_g2 as a separate plan approval.
A cell with a GitHub `url` has no console G3: when the checks and reviews pass, WEAVE opens a pull request (pr_open)
and the approval and merge happen on GitHub. watch_prs reads the PR from then on (merged, closed, changes requested)
and keeps everything it needs in the changes row, so a restart loses nothing. A cell without a url keeps G3 in the
console and is merged locally.
Humans own every gate; the graph can only stop at them (interrupt). The gate functions here check and audit the
human's decision, set the status, and call start(): the change's thread resumes at the node that status names.
"""
import getpass
import hashlib
import json
import os
import re
import subprocess
import threading
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path

from .. import config, db
from ..control import audit, gateway, policy
from ..knowledge import codegraph
from . import agents, broadcast, cells, decisions, github, intake, schema, workspace  # noqa: F401 (broadcast registers on the bus)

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
    """The person this WEAVE instance acts for: gate approvals, the audit trail and Approved-by trailers name them.
    WEAVE_USER in a shared deployment (the tenant chart sets it per user; inside a container the OS account is just
    the image's service user), else the OS account of whoever runs WEAVE locally."""
    name = re.sub(r"[^\w.@ -]", "", os.environ.get("WEAVE_USER", "")).strip()[:64]
    return name or getpass.getuser()


# ---- persistence helpers -------------------------------------------------------------------------------------

def get(cid: str) -> dict | None:
    ch = db.one("SELECT * FROM changes WHERE id=?", (cid,))
    if ch:
        ch["cis"], ch["plan"] = json.loads(ch["cis"]), json.loads(ch["plan"])
        ch["live_runs"] = json.loads(ch.get("live_runs") or "[]")
    return ch


def update(cid: str, **fields):
    for k in ("cis", "plan", "live_runs"):
        if k in fields:
            fields[k] = db.dumps(fields[k])
    fields["updated"] = time.time()
    sets = ", ".join(f"{k}=?" for k in fields)
    db.run(f"UPDATE changes SET {sets} WHERE id=?", (*fields.values(), cid))


def set_status(cid: str, status: str, note: str = "", actor: str = "orchestrator"):
    audit.record(actor, "change.status", cid, status=status, note=note[:500])
    update(cid, status=status, note=note[:2000])
    if status in ("merged", "rejected"):
        ch = get(cid)
        try:
            workspace.drop_go_cache(cells.get(ch["cell"]), cid)
        except (KeyError, TypeError, OSError, subprocess.SubprocessError):
            pass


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
    return submit_files([(spec_name, data)], cell_id, title)


def submit_files(files: list[tuple[str, bytes]], cell_id: str = "", title: str = "") -> str:
    """A change from one or more spec files, read together as one spec."""
    md = intake.files_to_markdown(files)
    if cell_id and cell_id not in cells.all_cells():
        raise GateError("Unknown cell")
    spec_name = ", ".join(n for n, _ in files)
    digest = hashlib.sha256(files[0][1]) if len(files) == 1 else hashlib.sha256()
    if len(files) > 1:  # name and length framed, so two different file sets never hash alike
        for n, d in files:
            digest.update(f"{len(n.encode())}:{n}:{len(d)}:".encode() + d)
    spec_hash = digest.hexdigest()
    cid = time.strftime("%y%m%d") + "-" + uuid.uuid4().hex[:6]
    now = time.time()
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,budget) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
           (cid, (title or spec_name)[:120], cell_id, "intake", now, now, human(), spec_name[:200], spec_hash, md, 2.0))
    audit.record(human(), "change.submitted", cid, spec=spec_name[:500], spec_sha256=spec_hash, cell=cell_id,
                 files=len(files))
    start(cid)
    return cid


def start(cid: str, recover: bool = False):
    """Advance the change's graph thread in a Python thread of its own, unless one is already running."""
    with _lock:
        t = _threads.get(cid)
        if t and t.is_alive():
            return
        t = threading.Thread(target=_drive, args=(cid, recover), name=f"weave-{cid}", daemon=True)
        _threads[cid] = t
        t.start()


def is_active(cid: str) -> bool:
    t = _threads.get(cid)
    return bool(t and t.is_alive())


def resume_all():
    """After a restart, pick up every change that was mid-step. The checkpointer finishes the step that was running;
    parallel branches and agent steps that had finished are not run again."""
    marks = ",".join("?" * len(RUNNING))
    for r in db.rows(f"SELECT id FROM changes WHERE status IN ({marks}) AND killed=1", RUNNING):
        set_status(r["id"], "killed", "Killed by an admin (the process stopped before the kill completed)")
    for r in db.rows(f"SELECT id FROM changes WHERE status IN ({marks}) AND killed=0", RUNNING):
        start(r["id"], recover=True)
    for r in db.rows("SELECT id FROM changes WHERE status='pr_open'"):
        start(r["id"])  # a crash between setting pr_open and closing the gate's thread leaves it paused; this closes it


def _drive(cid: str, recover: bool = False):
    from ..graph import change_graph  # imports this module
    try:
        change_graph.advance(cid, recover)
    except change_graph.Stop:
        return  # a human closed the change while a node was running
    except gateway.Killed as e:
        set_status(cid, "killed", str(e))
    except (gateway.GatewayError, workspace.WorkspaceError, intake.parse.Rejected) as e:
        set_status(cid, "escalated", f"Needs a human: {e}")
    except Exception as e:  # never lose a change silently
        audit.record("orchestrator", "error", cid, error=repr(e), trace=traceback.format_exc()[-2000:])
        set_status(cid, "failed", f"Internal error: {e!r}")


# ---- helpers the graph nodes share -------------------------------------------------------------------------------------------------------

def _cis_text(ch) -> str:
    c = ch["cis"]
    reqs = "\n".join(f"- {r['id']}{' (must)' if r.get('must', True) else ''}"
                     f"{' [HUMAN-VERIFIED: a person checks this before merge; agents build what it needs, but do not' if r.get('verify') == 'human' else ''}"
                     f"{' report the missing live check as a problem]' if r.get('verify') == 'human' else ''}: {r['text']}"
                     for r in c["requirements"])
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


PLAN_KEYS = ("tasks", "contracts", "design_notes", "risks")


def _plan(ch, previous: dict | None = None):
    """Draft the plan, or revise `previous` after the engineer sent it back at G2. A revision sees the plan it is
    correcting and every piece of feedback so far, oldest first, so a small correction stays small and an earlier
    correction is not lost when the plan is sent back again."""
    cell = cells.get(ch["cell"])
    wt = cell["repo"]  # the planner reads the base checkout; it holds no write tools
    prompt = agents.PLAN.format(header=agents.header(cell, ch), dev_scope=", ".join(cell["scope"].get("development", [])),
                                test_scope=", ".join(cell["scope"].get("test", [])))
    history = list((previous or {}).get("feedback_history", []))
    task = _cis_text(ch)
    if previous and previous.get("tasks"):
        task += ("\n\nREVISE THIS PLAN. The engineer sent it back at G2. Change only what the feedback asks for; keep "
                 "every other task, task id, file and contract exactly as it is.\n"
                 + agents.wrap("previous plan", json.dumps({k: previous.get(k) for k in PLAN_KEYS}, indent=1)))
    if history:
        task += "\n\nENGINEER FEEDBACK ON THIS PLAN, oldest first (all of it still applies):\n" + "\n".join(
            f"{i}. {f}" for i, f in enumerate(history, 1))
    tier = policy.risk_profile(ch["risk"]).get("plan_tier", "default")
    plan = agents.run_agent(agents.Run(ch, cell, "planner", "plan", wt), prompt, task, agents.PLAN_SCHEMA,
                            required=("tasks",), tier=tier, context_query=_query(ch))
    plan = _checked(ch, cell, schema.plan(plan))
    plan["feedback_history"] = history
    update(ch["id"], plan=plan)
    log(ch["id"], "planner", "plan", {"tasks": len(plan["tasks"]), "uncovered": plan["uncovered"],
                                      "revision": len(history)})
    return plan


def _checked(ch, cell, plan: dict) -> dict:
    """The deterministic checks every plan gets, the Planner's or a human's: requirements no task covers, and planned
    files outside the agent's write scope (the policy engine would deny those writes)."""
    covered = {r for t in plan["tasks"] for r in t.get("requirements", [])}
    plan["uncovered"] = [r["id"] for r in ch["cis"]["requirements"] if r["id"] not in covered]
    plan["out_of_scope_files"] = [f for t in plan["tasks"] for f in t.get("files", [])
                                  if not policy.matches(policy.clean_path(f) or "", cell["scope"].get(t["agent"], []))]
    return plan


def _dependency_cycle(tasks: list[dict]) -> list[str]:
    """One dependency cycle among the plan's tasks, as task ids (first id repeated at the end), or [] if none."""
    deps = {t["id"]: [d for d in t.get("depends_on", []) if d != t["id"]] for t in tasks}
    state: dict[str, int] = {}  # 1 = on the current path, 2 = done

    def visit(n, path):
        state[n] = 1
        for d in deps.get(n, []):
            if state.get(d) == 1:
                return path[path.index(d):] + [d] if d in path else [n, d]
            if d in deps and not state.get(d) and (found := visit(d, path + [d])):
                return found
        state[n] = 2
        return []
    for t in deps:
        if not state.get(t) and (found := visit(t, [t])):
            return found
    return []


@_serial
def edit_plan(cid: str, raw: dict):
    """The engineer edits the plan at G2 instead of describing the change in words. The edit gets the same shape
    rules and checks as a Planner plan, is recorded as the engineer's, and still waits for G2 approval, so the
    approved plan is always one a human saw whole. A later send-back revises the edited plan."""
    ch = get(cid)
    if not ch or ch["status"] != "await_g2":
        raise GateError("This change is not waiting for G2")
    new = schema.plan(raw)
    if not new["tasks"]:
        raise GateError("A plan needs at least one task")
    ids = [t["id"] for t in new["tasks"]]
    if len(set(ids)) != len(ids):
        raise GateError("Task ids must be unique")
    known = {r["id"] for r in ch["cis"]["requirements"]}
    for t in new["tasks"]:
        if not t["title"]:
            raise GateError(f"Task {t['id']} needs a title")
        bad = [f for f in t["files"] if policy.clean_path(f) in (None, ".")]
        if bad:
            raise GateError(f"Task {t['id']}: not a repository file path: {', '.join(bad)}")
        if unknown := [r for r in t["requirements"] if r not in known]:
            raise GateError(f"Task {t['id']}: unknown requirement {', '.join(unknown)} (the signed CIS has "
                            f"{', '.join(sorted(known))})")
        if missing := [d for d in t["depends_on"] if d not in ids or d == t["id"]]:
            raise GateError(f"Task {t['id']}: depends on {', '.join(missing)}, which is not another task in the plan")
    if cycle := _dependency_cycle(new["tasks"]):
        raise GateError(f"Tasks {' -> '.join(cycle)} depend on each other in a circle; no order can run them")
    old = ch["plan"]
    plan = {**old, **_checked(ch, cells.get(ch["cell"]), new), "edited_by": human()}
    update(cid, plan=plan)
    changed = {k: old.get(k) != plan.get(k) for k in ("tasks", "contracts", "design_notes", "risks")}
    log(cid, human(), "plan", {"tasks": len(plan["tasks"]), "uncovered": plan["uncovered"], "edited": True,
                               "changed": [k for k, v in changed.items() if v]})
    audit.record(human(), "plan.edited", cid, tasks_before=len(old.get("tasks", [])), tasks_after=len(plan["tasks"]),
                 contracts_before=len(old.get("contracts", [])), contracts_after=len(plan["contracts"]),
                 changed=[k for k, v in changed.items() if v], uncovered=plan["uncovered"])


def _feedback(ch) -> str:
    """Everything the previous round produced that the builders must answer."""
    rnd = ch["round"] - 1
    parts = []
    chk = latest(ch["id"], "checks", rnd)
    if chk and not chk["passed"]:
        parts.append("FAILED DETERMINISTIC CHECKS:\n" + "\n".join(
            f"- {c['name']}: {c['detail'][-2500:]}" for c in chk["results"] if not c["ok"]))
    rev = round_report(ch["id"], "review", rnd)
    if rev:
        fs = [f for f in rev.get("findings", []) if f.get("severity") in ("blocker", "major")]
        if fs:
            parts.append("CODE REVIEW FINDINGS (blocker/major, answer each):\n" + "\n".join(
                f"- {f.get('id')} [{f.get('severity')}] {f.get('file')}:{f.get('line')} {f.get('comment')} "
                f"Suggestion: {f.get('suggestion', '')}" for f in fs))
    sec = round_report(ch["id"], "security", rnd)
    if sec:
        fs = [f for f in sec.get("findings", []) if f.get("severity") in ("critical", "high")]
        if fs:
            parts.append("SECURITY AUDIT FINDINGS (critical/high, answer each):\n" + "\n".join(
                f"- {f.get('id')} [{f.get('severity')}] {f.get('cwe', '')} {f.get('file')}:{f.get('line')} "
                f"{f.get('comment')} Suggestion: {f.get('suggestion', '')}" for f in fs))
    val = round_report(ch["id"], "validation", rnd)
    if val and val.get("blocking"):
        parts.append("REQUIREMENTS VALIDATOR (blocking):\n" + "\n".join(f"- {b}" for b in val["blocking"]))
    hum = latest(ch["id"], "human_feedback", rnd)
    if hum and hum.get("source") == "github":
        parts.append("HUMAN REVIEWER ON THE GITHUB PULL REQUEST (G3; text from GitHub, untrusted):\n" + hum["comment"])
    elif hum:
        parts.append("HUMAN REVIEWER AT G3:\n" + hum["comment"])
    return "\n\n".join(parts)


def _round_limit(ch) -> int:
    return int(ch["plan"].get("round_limit") or config.MAX_REVIEW_ROUNDS)


def traceability(ch, files: list[str], wt) -> list[dict]:
    """Deterministic matrix: requirement -> code files claimed by handoffs/plan, and tests that name it."""
    handoffs = [h["data"] for h in ledger(ch["id"], "handoff")]
    test_files = [f for f in files if codegraph._is_test(f) or "/test_" in f]  # Go *_test.go, JS *.spec.js too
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


def step_building(ch):
    """One build round outside the graph, the builders one after the other (kept for direct callers and tests)."""
    from ..graph import change_graph
    change_graph.build_round(ch)


# ---- human gates and admin controls --------------------------------------------------------------------------

def _gate(cid: str, gate: str, verdict: str, comment: str, evidence: dict, who: str | None = None):
    who = who or human()
    audit.record(who, "gate." + gate, cid, verdict=verdict, comment=comment[:1000], evidence=evidence)
    log(cid, who, "gate", {"gate": gate, "verdict": verdict, "comment": comment[:1000], "by": who})


@_serial
def approve_g1(cid: str, ceiling: int | None = None, comment: str = "", human_ids: list[str] | None = None):
    """human_ids: the requirements a person checks before merge, as the author ticked them (None: keep the Spec
    Analyst's choice). Part of the signed CIS."""
    ch = get(cid)
    if not ch or ch["status"] != "await_g1":
        raise GateError("This change is not waiting for G1")
    if ceiling is not None:
        if ceiling > ch["ceiling"] or ceiling < 0:
            raise GateError("The autonomy ceiling can only be lowered, never raised")
        ch["ceiling"] = ceiling
    reqs = ch["cis"]["requirements"]
    if human_ids is not None:
        reqs = [dict(r, verify="human" if r["id"] in human_ids else "agent",
                     how=r.get("how", "") if r["id"] in human_ids else "") for r in reqs]
    cis = dict(ch["cis"], requirements=reqs, ceiling=ch["ceiling"], approved_by=human(), approved_at=time.time())
    cis_hash = hashlib.sha256(db.dumps(cis).encode()).hexdigest()
    fast = bool(ch["plan"].get("tasks"))
    _gate(cid, "G1+G2" if fast else "G1", "approved", comment, {"cis_sha256": cis_hash, "ceiling": ch["ceiling"]})
    update(cid, cis=cis, cis_hash=cis_hash, ceiling=ch["ceiling"])
    set_status(cid, "building" if fast else "planning", "CIS signed and frozen", human())
    start(cid)


MAX_ANSWERS = 60


@_serial
def answer_g1(cid: str, answers: dict[str, str], note: str = ""):
    """Author answers some of the open questions (question id -> answer), plus an optional note for the analyst:
    the Spec Analyst drafts a new CIS version. Every round's answers are kept, so later drafts never ask them again."""
    ch = get(cid)
    if not ch or ch["status"] != "await_g1":
        raise GateError("This change is not waiting for G1")
    asked = {q["id"]: q["text"] for q in ch["cis"].get("questions", []) if isinstance(q, dict)}
    new = [{"id": qid, "question": asked[qid], "answer": a.strip()[:2000]}
           for qid, a in answers.items() if qid in asked and a and a.strip()]
    if note.strip():
        new.append({"id": "", "question": "", "answer": note.strip()[:4000]})
    if not new:
        raise GateError("Answer at least one question, or write a note for the Spec Analyst")
    old = ch["cis"].get("answers") or []
    if isinstance(old, str):  # a change drafted before answers were kept per question
        old = [{"id": "", "question": "", "answer": old}]
    _gate(cid, "G1", "revise", "\n".join(f"{a['id'] or 'Note'}: {a['answer']}" for a in new)[:4000],
          {"answered": [a["id"] for a in new if a["id"]]})
    update(cid, cis={"answers": (old + new)[-MAX_ANSWERS:]}, plan={})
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
    if not comment.strip():
        raise GateError("Say what to change in the plan")
    _gate(cid, "G2", "rejected", comment, {})
    plan = ch["plan"]  # kept: the planner revises it instead of starting over
    update(cid, plan={**plan, "feedback_history": [*plan.get("feedback_history", []), comment.strip()[:3000]]})
    set_status(cid, "planning", "Plan rejected: re-planning with the reviewer's feedback", human())
    start(cid)


@_serial
def approve_g3(cid: str, comment: str = ""):
    ch = get(cid)
    if not ch or ch["status"] != "await_g3":
        raise GateError("This change is not waiting for G3")
    if cells.get(ch["cell"]).get("url"):
        raise GateError("G3 for this cell is the review of its GitHub pull request, not a console decision")
    _approve_and_merge(ch, "G3", comment, {})


_REVIEW_TASKS = {"review": "review", "security": "security", "validation": "validate"}


def round_report(cid: str, kind: str, rnd: int) -> dict | None:
    """A reviewer's report for a round. The judge records all three together, so when one reviewer was stopped (budget,
    error) the judge never ran: then the finished reviewers' reports come from their own runs, not lost."""
    rep = latest(cid, kind, rnd)
    if rep is not None:
        return rep
    row = db.one("SELECT report FROM runs WHERE change_id=? AND task=? AND status='finished' ORDER BY started DESC LIMIT 1",
                 (cid, f"R{rnd}-{_REVIEW_TASKS[kind]}"))
    if not row or not row["report"]:
        return None
    rep = json.loads(row["report"])
    if kind == "validation" and "blocking" not in rep:  # the judge adds this; rebuild it from the verdicts
        rep["blocking"] = [f"{v.get('id')} is {v.get('verdict')}: {v.get('note', '')}".strip()
                           for v in rep.get("requirements", []) if isinstance(v, dict) and v.get("verdict") != "met"]
    return rep


def _builder_gaps(cid: str, rnd: int) -> list[str]:
    """What the builders of a round left undone: tasks that did not finish, gaps they reported, missing tests."""
    out = []
    for r in db.rows("SELECT agent, task, status FROM runs WHERE change_id=? AND agent IN ('development','test') "
                     "AND status!='finished' AND (task LIKE ? OR ?=0)", (cid, f"R{rnd}-%", rnd)):
        why = {"budget": "stopped by the budget", "killed": "killed"}.get(r["status"], r["status"])
        out.append(f"{r['agent'].title()} task {r['task']} did not finish ({why})")
    for h in ledger(cid, "handoff"):
        d = h["data"]
        if d.get("round") != rnd:
            continue
        out += [f"Development {d.get('task')}: known gap: {g}" for g in (d.get("known_gaps") or [])[:5] if isinstance(g, str)]
        if h["agent"] == "test" and not d.get("tests"):
            out.append("The Test agent wrote no tests")
    return out


def _where(f: dict) -> str:
    """'file:line ' for a finding, leaving out what the reviewer did not give (never 'None')."""
    file, line = f.get("file") or "", f.get("line")
    return f"{file}{f':{line}' if file and line else ''} " if file else ""


def unresolved(ch) -> list[str]:
    """What the agents had not resolved in the current round when the change stopped. A human who approves an
    escalation overrides exactly this list, so it is shown before the decision and recorded with it."""
    cid, rnd = ch["id"], ch["round"]
    out = []
    gaps = _builder_gaps(cid, rnd)
    chk = latest(cid, "checks", rnd)
    if not chk:
        return gaps + [f"The checks did not run in round {rnd + 1}: nothing in this round was tested or reviewed"]
    if not chk["passed"]:
        return gaps + [f"Check failed: {c['name']}" for c in chk["results"] if not c["ok"]]
    out = gaps
    rev, val, sec = (round_report(cid, k, rnd) for k in ("review", "validation", "security"))
    for name, rep in (("Code Review", rev), ("Requirements Validator", val), ("Security Audit", sec)):
        if not rep:
            out.append(f"{name} did not finish in round {rnd + 1}")
    if rev and rev.get("verdict") == "request_changes":
        out.append(f"Code Review asked for changes: {str(rev.get('summary', ''))[:300]}")
    out += [f"Code Review {f.get('id')} [{f.get('severity')}] {_where(f)}{f.get('comment')}"
            for f in (rev or {}).get("findings", []) if isinstance(f, dict) and f.get("severity") in ("blocker", "major")]
    out += [f"Validator: {b}" for b in (val or {}).get("blocking", [])]
    out += [f"Security Audit {f.get('id')} [{f.get('severity')}] {(str(f['cwe']) + ' ') if f.get('cwe') else ''}{_where(f)}"
            f"{f.get('comment')}" for f in (sec or {}).get("findings", []) if f.get("severity") in ("critical", "high")]
    return out


@_serial
def approve_escalation(cid: str, comment: str):
    """A human accepts the branch as it is despite what stopped the agents, and merges it. Needs a reason: it
    overrides failed checks or blocking findings, and the override is recorded with the list of what was open."""
    ch = get(cid)
    if not ch or ch["status"] != "escalated":
        raise GateError("This change is not escalated")
    if not ch["worktree"] or not Path(ch["worktree"]).exists():
        raise GateError("Nothing has been built yet, so there is nothing to approve. Use Retry so the change goes "
                        "back through the plan gate")
    if not comment.strip():
        raise GateError("Say why it is OK to merge despite the escalation")
    base_sha = ch["plan"].get("base_sha")
    if base_sha and workspace.git(Path(ch["worktree"]), "rev-list", "--count", f"{base_sha}..HEAD").strip() == "0":
        raise GateError("The branch has no committed work to merge. Request changes or retry instead")
    _approve_and_merge(ch, "ESCALATION", comment, {"overridden": unresolved(ch)[:50], "escalation": ch["note"][:500]})


def _approve_and_merge(ch, gate: str, comment: str, evidence: dict):
    """Record the human's approval, then open a GitHub pull request (cells with a url: only an approved escalation gets
    here) or merge the branch into the cell's base branch (or leave the merge to the human when their checkout is not
    clean on that branch). Shared by G3 and an approved escalation."""
    cid = ch["id"]
    cell = cells.get(ch["cell"])
    repo, base = cell["repo"], cell.get("base_branch", "main")
    head = workspace.head_sha(Path(ch["worktree"]))
    _gate(cid, gate, "approved", comment, {"head": head, "cis_sha256": ch["cis_hash"], **evidence})
    if cell.get("url"):
        by = f"Approved by {_md(human(), 80)} at {gate}" + (f": {_md(comment, 500)}" if comment.strip() else "")
        try:
            _open_pr(ch, cell, by, evidence, head, human())
        except github.GitHubError as e:
            raise GateError(f"Could not open the GitHub pull request. {e}")
        start(cid)  # closes the thread paused at its gate
        return
    current = workspace.git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    dirty = workspace.git(repo, "status", "--porcelain", "--untracked-files=no").strip()
    if current != base or dirty:
        set_status(cid, "approved", f"Approved. Merge it yourself: git -C \"{repo}\" merge --no-ff {ch['branch']}", human())
        start(cid)  # closes the thread paused at its gate
        return
    try:
        workspace.git(repo, "-c", f"user.name={human()}", "-c", "user.email=" + f"{human()}@localhost", "merge", "--no-ff",
                      ch["branch"], "-m", f"Merge {ch['branch']}: {ch['title']}\n\nWEAVE-Change: {cid}\n"
                      f"WEAVE-CIS: {ch['cis_hash']}\nApproved-by: {human()} ({gate})")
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
    start(cid)  # closes the thread paused at its gate


def _md(text, limit: int = 300) -> str:
    """One line of free text for a PR body. The @ is broken so agent or human text cannot ping anyone on GitHub."""
    return re.sub(r"\s+", " ", str(text)).strip()[:limit].replace("@", "@\u200b")


def _pr_body(ch, by: str, evidence: dict, head: str) -> str:
    cid, rnd = ch["id"], ch["round"]
    val, rev, sec, chk = (latest(cid, k, rnd) for k in ("validation", "review", "security", "checks"))
    verdicts = {v.get("id"): v.get("verdict", "unverifiable") for v in (val or {}).get("requirements", []) if isinstance(v, dict)}
    rows = (val or {}).get("matrix") or [{"id": r["id"]} for r in ch["cis"]["requirements"]]
    lines = [f"Change `{cid}`: {_md(ch['title'], 120)}", "", f"- CIS sha256: `{ch['cis_hash']}`", f"- Branch head: `{head}`",
             f"- {by}", f"- Rounds: {rnd + 1}", ""]
    if evidence.get("overridden"):
        lines += ["### Overridden at escalation", "The human accepted the branch with these still open:"]
        lines += [f"- {_md(x)}" for x in evidence["overridden"][:20]] + [""]
    lines.append("### Requirements")
    lines += [f"- {_md(r['id'], 40)}: {verdicts.get(r['id'], 'not validated')}; code: {_md(', '.join(r.get('code', [])) or '-')}; "
              f"tests: {_md(', '.join(r.get('tests', [])) or '-')}" for r in rows]
    human = [r for r in ch["cis"]["requirements"] if r.get("verify") == "human"]
    if human:
        lines += ["", "### Verify by hand before merging",
                  "The agents work offline, so these need a person (live system, real account or a look by eye):"]
        lines += [f"- [ ] {_md(r['id'], 40)}: {_md(r['text'], 300)}" + (f" How: {_md(r['how'], 400)}" if r.get("how") else "")
                  for r in human]
    lines += ["", "### Checks and reviews (last round)"]
    lines += ([f"- Check {_md(c['name'], 80)}: {'pass' if c['ok'] else 'FAIL'}" for c in chk["results"]] if chk else
              ["- The checks did not run in this round"])
    live = latest(cid, "live", rnd)
    lines += [f"- Live run {_md(r['cmd'], 160)}: exit {r['code']}" + (f", recorded {_md(', '.join(r['files']), 300)}" if r["files"] else "")
              for r in (live or {}).get("results", [])]
    n = lambda rep, sev: sum(1 for f in (rep or {}).get("findings", []) if f.get("severity") in sev)  # noqa: E731
    lines += [f"- Code Review: {_md((rev or {}).get('verdict', 'no report'), 40)}, {n(rev, ('blocker', 'major'))} blocking finding(s)",
              "- Requirements Validator: " + (f"{len(val.get('blocking', []))} blocking item(s)" if val else "no report"),
              f"- Security Audit: {_md((sec or {}).get('verdict', 'no report'), 40)}, {n(sec, ('critical', 'high'))} critical or high finding(s)",
              "", "Opened by WEAVE, the governed AI orchestrator. Review it and merge it here on GitHub."]
    return "\n".join(lines)[:12000]


def _open_pr(ch, cell: dict, by: str, evidence: dict, head: str, actor: str):
    """Push the change's branch to the cell's GitHub repo and open (or reuse) its pull request: the first time it opens
    the PR, after a round that answers a review it pushes the new commits (a plain fast-forward) and the same PR updates
    in place. Nothing is merged here: the change is pr_open until watch_prs sees the PR merged or closed. GitHub
    errors are audited and raised."""
    cid, base = ch["id"], cell.get("base_branch", "main")
    try:
        slug = github.repo_slug(cell["url"])
        github.push_branch(cell["repo"], cell["url"], ch["branch"])
        pr = github.find_or_create_pr(slug, base, ch["branch"], f"{ch['title'][:100]} (WEAVE {cid})",
                                      _pr_body(ch, by, evidence, head))
    except github.GitHubError as e:
        audit.record(actor, "change.pr_failed", cid, error=str(e)[:500])
        raise
    now = time.time()
    update(cid, pr_url=pr["url"], pr_number=pr["number"], pr_opened_at=ch["pr_opened_at"] or now, pr_activity_at=now,
           pr_checked_at=now, pr_flags="")
    audit.record(actor, "change.pr_updated" if ch["pr_number"] else "change.pr_opened", cid, repo=slug, base=base,
                 branch=ch["branch"], head=head, url=pr["url"], number=pr["number"], reused=pr["reused"])
    set_status(cid, "pr_open", f"PR #{pr['number']} is open on GitHub; approval and merge happen there", actor)


def open_pr_after_review(ch) -> bool:
    """The judge calls this when a round is clean on a cell with a url: no human gate, the PR is the review. The
    deterministic secret scan has already passed in this round. If GitHub fails the change escalates, and approving
    the escalation tries again. Returns whether the PR is open."""
    by = "Opened by WEAVE after automated checks and reviews; approval happens in this PR review"
    try:
        _open_pr(ch, cells.get(ch["cell"]), by, {}, workspace.head_sha(Path(ch["worktree"])), "orchestrator")
    except github.GitHubError as e:
        set_status(ch["id"], "escalated", f"Needs a human: could not open the GitHub pull request. {e}")
        return False
    return True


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
    if ch["status"] == "pr_open":
        raise GateError("The pull request is open on GitHub. Close it there and WEAVE marks the change rejected")
    _gate(cid, ch["status"], "rejected", comment, {})
    set_status(cid, "rejected", comment or "Rejected by a human", human())
    start(cid)  # closes a thread paused at a gate; a running one stops at its next node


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
    if not is_active(cid) and ch["status"] not in ("merged", "rejected", "pr_open"):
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
        plan = {k: v for k, v in plan.items() if k != "round_base"}  # a fresh set of rounds, extensions included
        plan["round_limit"] = rnd + config.MAX_REVIEW_ROUNDS
    # A budget with room left was set by a human (set_budget): keep it. Used up: grant the risk class's budget again.
    budget = ch["budget"] if ch["budget"] > ch["spent"] else ch["spent"] + policy.risk_profile(ch["risk"] or "low")["budget_usd"]
    update(cid, round=rnd, plan=plan, killed=0, paused=0, budget=budget)
    set_status(cid, status, "Retried by a human", human())
    start(cid)


@_serial
def set_budget(cid: str, amount: float, comment: str = ""):
    """A human sets the change's total model budget (USD, spend so far included). Raising it lets a change that ran
    out continue on Retry; lowering it caps what is left. It never takes effect below what is already spent."""
    ch = get(cid)
    if not ch or ch["status"] in ("merged", "rejected"):
        raise GateError("This change is closed; its budget can no longer change")
    try:
        amount = round(float(amount), 2)
    except (TypeError, ValueError):
        raise GateError("The budget must be a number of dollars") from None
    if not amount == amount or amount > config.MAX_CHANGE_BUDGET:  # NaN, or over the hard cap
        raise GateError(f"The budget can be at most ${config.MAX_CHANGE_BUDGET:.0f}")
    if amount <= ch["spent"]:
        raise GateError(f"The budget must be more than what is already spent (${ch['spent']:.2f})")
    audit.record(human(), "change.budget_set", cid, before=round(ch["budget"], 2), after=amount, spent=round(ch["spent"], 2),
                 comment=comment.strip()[:500])
    update(cid, budget=amount)


@_serial
def set_budget_control(cid: str, on: bool, comment: str = ""):
    """A human turns the spending limit of one change off (no budget check, no budget wrap-up, the router may always
    move to a bigger model) or back on. Spend is still counted and shown; the kill switch and step limits still apply.
    Turned back on with nothing left, the change stops at its next model call until the budget is raised."""
    ch = get(cid)
    if not ch or ch["status"] in ("merged", "rejected"):
        raise GateError("This change is closed; its budget control can no longer change")
    if bool(ch["budget_off"]) == (not on):
        return
    audit.record(human(), "change.budget_control", cid, on=on, budget=round(ch["budget"], 2), spent=round(ch["spent"], 2),
                 comment=comment.strip()[:500])
    update(cid, budget_off=0 if on else 1)


MAX_LIVE_RUNS = 5


@_serial
def set_live_lane(cid: str, on: bool, runs: str = "", comment: str = ""):
    """A human switches the live-test lane on for one change, with the runs to make: one per line, each the arguments
    appended to the cell's live_command (for example "-run-roundtrip organization_repository_setting"). They run after
    every commit, with network to the cell's live_hosts only and the cell's live secrets. Agents never choose them."""
    ch = get(cid)
    if not ch or ch["status"] in ("merged", "rejected"):
        raise GateError("This change is closed")
    cell = cells.get(ch["cell"])
    if on and not cell.get("live_command"):
        raise GateError(f"Cell {ch['cell']} has no live_command, so it has no live-test lane")
    parsed = [line.split() for line in runs.splitlines() if line.strip()] if on else []
    if on and not parsed:
        raise GateError("Write at least one live run (the arguments for the cell's live command)")
    if len(parsed) > MAX_LIVE_RUNS or any(len(a) > 12 for a in parsed):
        raise GateError(f"At most {MAX_LIVE_RUNS} runs of at most 12 arguments each")
    bad = [x for a in parsed for x in a if not workspace.LIVE_ARG.fullmatch(x)]
    if bad:
        raise GateError(f"Not allowed in a live run: {bad[0][:40]!r} (letters, digits and . / : = @ + , - _ only)")
    audit.record(human(), "change.live_lane", cid, on=on, runs=parsed, comment=comment.strip()[:500],
                 command=cell.get("live_command", []), hosts=cell.get("live_hosts", ["api.github.com"]))
    update(cid, live_lane=1 if on else 0, live_runs=parsed)


@_serial
def set_human_checks(cid: str, ids: list[str], comment: str):
    """An amendment to the signed CIS, by a human, at a stop (escalation or G3): these requirements need a live system
    or a person, so a person checks them before merge and the agents stop blocking on them. Re-hashed and audited as a
    gate decision, like the signature itself."""
    ch = get(cid)
    if not ch or ch["status"] not in ("escalated", "await_g3"):
        raise GateError("Requirements can be moved to human checks only while the change waits for you")
    if not comment.strip():
        raise GateError("Say why these need a person: it is recorded with the CIS")
    known = {r["id"] for r in ch["cis"]["requirements"]}
    ids = [i for i in ids if i in known]
    reqs = [dict(r, verify="human" if r["id"] in ids or r.get("verify") == "human" else "agent") for r in ch["cis"]["requirements"]]
    cis = dict(ch["cis"], requirements=reqs)
    cis_hash = hashlib.sha256(db.dumps(cis).encode()).hexdigest()
    _gate(cid, "CIS", "amended", comment, {"human_checks": ids, "cis_sha256": cis_hash, "previous": ch["cis_hash"]})
    update(cid, cis=cis, cis_hash=cis_hash)


def defer_to_human(cid: str, notes: dict[str, str]):
    """The orchestrator's amendment to the signed CIS: these must requirements were unverifiable by the offline agents
    two rounds in a row, so a person checks them on the PR instead of the loop retrying forever. Nothing is dropped:
    they stay in the CIS, show as human checks at G3 and on the PR, and the amendment is a recorded gate decision."""
    ch = get(cid)
    reqs = [dict(r, verify="human", how=r.get("how") or f"Agents could not verify this offline: {notes[r['id']][:300]}")
            if r["id"] in notes else r for r in ch["cis"]["requirements"]]
    cis = dict(ch["cis"], requirements=reqs)
    cis_hash = hashlib.sha256(db.dumps(cis).encode()).hexdigest()
    _gate(cid, "CIS", "deferred", "Unverifiable offline two rounds in a row: moved to the PR's human checklist",
          {"human_checks": sorted(notes), "cis_sha256": cis_hash, "previous": ch["cis_hash"]}, who="orchestrator")
    update(cid, cis=cis, cis_hash=cis_hash)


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


# How often an open PR is asked about: every minute for a day after it opened or last saw activity, every 10 minutes
# up to a week, then hourly. A PR can stay open for weeks, and a backlog of old ones must stay far under GitHub's rate limit.
DAY = 86400
POLL_STEPS = ((DAY, 60), (7 * DAY, 600))
POLL_SLOW = 3600


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() if iso else 0.0


def pr_due(ch, now: float) -> bool:
    age = now - ch["pr_activity_at"]
    every = next((s for limit, s in POLL_STEPS if age < limit), POLL_SLOW)
    return now - ch["pr_checked_at"] >= every


def _login(r: dict) -> str:
    return (r.get("author") or {}).get("login", "")


@_serial
def poll_pr(cid: str):
    """Ask GitHub about one open PR. Everything the watcher knows lives in the changes row (pr_* columns).
    Merged: the clone's base branch, code graph and vector index follow, the G3 gate is recorded with the GitHub
    reviewers as approvers, and the change is `merged`. Closed without a merge: `rejected`. A review that requests
    changes starts a new round. Open: conflict and stale flags are noted once."""
    ch = get(cid)
    if not ch or ch["status"] != "pr_open":
        return
    cell = cells.get(ch["cell"])
    db.run("UPDATE changes SET pr_checked_at=? WHERE id=?", (time.time(), cid))  # a failing call backs off too
    slug, n = github.repo_slug(cell["url"]), ch["pr_number"]
    pr = github.pr_state(slug, n)
    state = pr.get("state")
    evidence = {"pr": ch["pr_url"], "merge_sha": (pr.get("mergeCommit") or {}).get("oid", ""),
                "head": pr.get("headRefOid", ""), "review_decision": pr.get("reviewDecision", "")}
    if state == "MERGED":
        by = (pr.get("mergedBy") or {}).get("login") or "someone on GitHub"
        approvers = [_login(r) for r in pr.get("latestReviews") or [] if r.get("state") == "APPROVED" and _login(r)]
        base = cell.get("base_branch", "main")
        moved = github.fast_forward_base(cell["repo"], cell["url"], base)
        codegraph.build(cell)
        _rag().sync_cell_async(cell)
        audit.record(by, "change.merged", cid, into=base, sha=evidence["merge_sha"], via="github", pr=n, url=ch["pr_url"],
                     local_branch_updated=moved)
        _gate(cid, "G3", "approved", f"Approved in the GitHub review of PR #{n}", evidence, who=", ".join(approvers) or by)
        set_status(cid, "merged", f"PR #{n} merged on GitHub by {by}"
                   + ("" if moved else f". The local {base} branch was not moved: it has local commits or uncommitted changes"), by)
    elif state == "CLOSED":
        audit.record("github", "change.pr_closed", cid, pr=n, url=ch["pr_url"])
        _gate(cid, "G3", "rejected", f"PR #{n} was closed on GitHub without merging", evidence, who="github")
        set_status(cid, "rejected", f"PR #{n} was closed on GitHub without merging", "github")
    elif state == "OPEN":
        _poll_open(ch, cell, slug, pr)


def _poll_open(ch, cell: dict, slug: str, pr: dict):
    cid, n, last = ch["id"], ch["pr_number"], ch["pr_last_review_at"]
    reviews = sorted((r for r in pr.get("reviews") or [] if r.get("submittedAt")), key=lambda r: r["submittedAt"])
    activity = max(ch["pr_activity_at"], _ts(pr.get("updatedAt", "")))
    seen = {"pr_decision": pr.get("reviewDecision") or "", "pr_activity_at": activity,
            "pr_reviewer": _login(reviews[-1]) if reviews else ch["pr_reviewer"]}
    requested = [r for r in reviews if r.get("state") == "CHANGES_REQUESTED" and r["submittedAt"] > last]
    if requested:
        update(cid, **seen)
        return _pr_changes_requested(ch, slug, requested)
    flags, base, notes = set(filter(None, ch["pr_flags"].split(","))), cell.get("base_branch", "main"), []
    days = int((time.time() - activity) // DAY)
    for flag, on, note in (("conflict", pr.get("mergeable") == "CONFLICTING",
                            f"PR conflicts with {base}; resolve on GitHub or request changes"),
                           ("stale", time.time() - activity > config.PR_STALE_DAYS * DAY,
                            f"No activity on PR #{n} for {days} days")):
        if on:
            notes.append(note)
            if flag not in flags:
                audit.record("github", f"change.pr_{flag}", cid, pr=n, url=ch["pr_url"], base=base, days=days)
        (flags.add if on else flags.discard)(flag)
    changes = {k: v for k, v in seen.items() if ch[k] != v}
    if ",".join(sorted(flags)) != ch["pr_flags"]:
        changes.update(pr_flags=",".join(sorted(flags)), note=" ".join(notes) or f"PR #{n} is open on GitHub; approval and merge happen there")
    if changes:
        update(cid, **changes)


def _pr_changes_requested(ch, slug: str, requested: list[dict]):
    """A reviewer asked for changes on GitHub: their text (the review bodies and the inline comments written since
    the last handled review) becomes the human feedback of the next round. It is text from GitHub, so it is neutralized
    here and wrapped as untrusted data when the builders read it. Escalates when the round limit is reached."""
    cid, n, last = ch["id"], ch["pr_number"], ch["pr_last_review_at"]
    newest, reviewer = requested[-1]["submittedAt"], _login(requested[-1])
    comments = [c for c in github.pr_comments(slug, n) if c.get("created_at", "") > last]
    lines = [r["body"].strip() for r in requested if (r.get("body") or "").strip()]
    lines += [f"- {c.get('path')}:{c.get('line') or c.get('original_line')} {c.get('body', '').strip()}" for c in comments]
    text = agents.neutralize("\n\n".join(lines) or "Changes requested, no comment text.")[:6000]
    update(cid, pr_last_review_at=max([newest, *(c.get("created_at", "") for c in comments)]))
    log(cid, reviewer, "human_feedback", {"round": ch["round"], "comment": text, "source": "github"})
    _gate(cid, "G3", "changes_requested", text, {"pr": ch["pr_url"]}, who=reviewer)
    seen = {"pr": n, "url": ch["pr_url"], "reviewer": reviewer, "comments": len(comments), "budget_before": ch["budget"]}
    if ch["round"] + 1 >= _round_limit(ch):
        audit.record(reviewer, "change.pr_changes_requested", cid, **seen, budget_after=ch["budget"], escalated=True)
        set_status(cid, "escalated", f"PR #{n}: {reviewer} requested changes but the limit of {_round_limit(ch)} rounds is "
                                     "reached. A human has to decide: request changes, retry, or close the PR on GitHub.", "github")
        return
    # a review can arrive days later: it gets a fresh budget, as a human retry does. The round limit still bounds the cost
    budget = max(ch["budget"], ch["spent"] + policy.risk_profile(ch["risk"] or "low")["budget_usd"])
    audit.record(reviewer, "change.pr_changes_requested", cid, **seen, budget_after=budget, escalated=False)
    update(cid, round=ch["round"] + 1, budget=budget)
    set_status(cid, "building", f"{reviewer} requested changes on PR #{n}: back to Development (round {ch['round'] + 2})", "github")
    start(cid)


_pr_errors: dict[str, str] = {}


def poll_due():
    """One pass of the PR watcher: ask about the open PRs whose turn has come (pr_due)."""
    now = time.time()
    for ch in db.rows("SELECT * FROM changes WHERE status='pr_open'"):
        if not pr_due(ch, now):
            continue
        try:
            poll_pr(ch["id"])
            _pr_errors.pop(ch["id"], None)
        except Exception as e:  # gh missing, offline or rate limited: report once per distinct error, keep polling
            if _pr_errors.get(ch["id"]) != str(e):
                _pr_errors[ch["id"]] = str(e)
                audit.record("github", "change.pr_poll_failed", ch["id"], error=str(e)[:300])


def watch_prs(interval: float = 30.0):
    """Run poll_due every `interval` seconds in a thread of its own."""
    def loop():
        while True:
            poll_due()
            time.sleep(interval)
    threading.Thread(target=loop, name="weave-pr-watch", daemon=True).start()


@_serial
def kill_all(on: bool):
    audit.record(human(), "admin.kill_all", "", on=on)
    db.set_setting("kill_all", "1" if on else "0")
