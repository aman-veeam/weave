"""Change graph: one LangGraph thread per change (thread_id = change id), checkpointed after every step.

    START --by status--> intake --standard--> gate_g1 --> plan --> gate_g2 --> prepare_round
                           +--low risk--> fast_plan --> gate_g1 (G1 and G2 in one approval) --> prepare_round
    prepare_round --> [dev | test] --> commit --> check --pass--> [review | validate | security] --> judge --clean--> gate_g3 (a cell with a GitHub url: open the PR and END)
                                                   +--fail--> next_round <--blockers--+
    next_round --rounds left--> prepare_round;  --round limit--> escalate

START routes by the change's status, so a new change, a retried one and one created before this graph existed all
enter at the right node. Gates pause the thread with interrupt(). The gate functions in orchestrator.py check and
audit the human's decision, set the status and resume the thread; the gate node then goes to the node that the
status names (ENTRY). Nodes keep writing the changes, ledger and audit tables, which is what the UI reads.

Errors leave the graph: the runner in orchestrator.py marks the change escalated, failed or killed, as before.
"""
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from .. import config
from ..cell import agents, cells, decisions, intake, orchestrator as o, schema, workspace
from ..control import audit, gateway, policy
from . import checkpoints


class ChangeState(TypedDict, total=False):
    cid: str
    why: str           # why the last round failed, for next_round
    review: dict       # Code Review report of this round, for judge
    validation: dict   # Requirements Validator report of this round, for judge
    security: dict     # Security Audit report of this round, for judge


class Stop(Exception):
    """The change left the running statuses (a human rejected it) while the thread was running."""


# Where a thread continues for each status: a node, nodes that run in parallel, or END.
REVIEWERS = ["review", "validate", "security"]  # run in parallel after checks pass, joined at judge
ENTRY = {"intake": "intake", "planning": "plan", "building": "prepare_round", "checking": "check",
         "reviewing": REVIEWERS}
CLOSED = ("rejected", "merged", "approved", "pr_open")  # a thread still paused at a gate is closed when it reaches these
RECURSION_LIMIT = 500                        # supersteps per invoke; one review round is seven
GATES = ("gate_g1", "gate_g2", "gate_g3", "escalate")


def entry(status: str):
    return ENTRY.get(status, END)


def _load(state: ChangeState) -> dict:
    """Every node starts here: the kill switch and a human's reject stop the thread between steps."""
    ch = o.get(state["cid"])
    if not ch:
        raise Stop()
    why = policy.killed(ch["id"])
    if why and ch["status"] not in ("merged", "rejected", "killed"):
        raise gateway.Killed(why)
    if ch["status"] not in o.RUNNING:
        raise Stop()
    return ch


# ---- spec and plan -----------------------------------------------------------------------------------------------

def route_start(state: ChangeState):
    ch = o.get(state["cid"])
    return entry(ch["status"]) if ch else END


def intake_node(state: ChangeState):
    ch = _load(state)
    answers = ch["cis"].get("answers", "") if ch["cis"] else ""
    out = intake.analyze(ch, answers)
    out["cis"]["answers"] = answers  # kept, so a second round of questions builds on the first
    o.update(ch["id"], cell=out["cell"], cis=out["cis"], risk=out["risk"], ceiling=out["ceiling"],
             budget=out["budget"] + ch["spent"], title=out["title"])
    o.log(ch["id"], "spec_analyst", "cis", {"version": len(o.ledger(ch["id"], "cis")) + 1, "risk": out["risk"]})
    if policy.risk_profile(out["risk"]).get("fast_lane"):
        return Command(goto="fast_plan")
    o.set_status(ch["id"], "await_g1", "Waiting for the engineer to sign the CIS (G1)")
    return Command(goto="gate_g1")


def fast_plan(state: ChangeState):
    ch = _load(state)
    o._plan(ch)
    o.set_status(ch["id"], "await_g1", "Fast lane: low risk, the CIS and the plan are approved together")
    return {}


def plan_node(state: ChangeState):
    ch = _load(state)
    o._plan(ch, ch["plan"] or None)
    o.set_status(ch["id"], "await_g2", "Waiting for the plan review (G2)")
    return {}


def _gate(name: str):
    def gate(state: ChangeState):
        # Nothing runs before interrupt(): on resume this node runs again from the top.
        return Command(goto=interrupt({"gate": name, "change": state["cid"]}))
    gate.__name__ = name
    return gate


# ---- build round -------------------------------------------------------------------------------------------------

def prepare_round(state: ChangeState):
    _prepare(_load(state))
    return {}


def _prepare(ch: dict) -> dict:
    cell = cells.get(ch["cell"])
    if not ch["worktree"]:
        branch, wt, base = workspace.create_worktree(cell, ch["id"])
        o.update(ch["id"], branch=branch, worktree=str(wt))
        o.update(ch["id"], plan=dict(ch["plan"], base_sha=base))
        audit.record("orchestrator", "workspace.created", ch["id"], branch=branch, base=base)
        ch = o.get(ch["id"])
    if ch["round"] == 0 and not decisions.committed(ch["id"]):
        for c in ch["plan"].get("contracts", []):  # contract-first: both builders code against these
            decisions.propose(ch["id"], "interface_contract", [c.get("name", "contract")], "planner",
                              f"{c.get('signature', '')} -- {c.get('semantics', '')}")
    return ch


def _round(ch: dict):
    """What both builders see this round, and which of their tasks were handed off before a restart."""
    feedback = o._feedback(ch) if ch["round"] else ""
    base_task = o._cis_text(ch) + f"\n\nDesign notes from the approved plan:\n{ch['plan'].get('design_notes', '')}"
    if feedback:
        base_task += (f"\n\nROUND {ch['round'] + 1} of {o._round_limit(ch)}. Fix what the previous round found:\n"
                      + agents.wrap("the previous round's checks, reviewers and humans", feedback))
    done = {h["data"].get("task") for h in o.ledger(ch["id"], "handoff") if h["data"].get("round") == ch["round"]}
    return cells.get(ch["cell"]), Path(ch["worktree"]), ch["plan"].get("tasks", []), base_task, feedback, done


def waves(tasks: list[dict]) -> tuple[list[list[dict]], bool]:
    """The plan's Development tasks as waves: a wave holds the tasks whose dependencies all finished in earlier
    waves, and runs them at the same time; the waves run one after another. Two tasks that write the same file never
    share a wave (one writer per file). A dependency on a task that is not a Development task (the Test agent runs
    alongside anyway) is ignored. Returns (waves, cyclic): with a dependency cycle the rest runs in plan order."""
    ids = {t["id"] for t in tasks}
    left, finished, out, cyclic = list(tasks), set(), [], False
    while left:
        ready = [t for t in left if all(d in finished for d in t.get("depends_on", []) if d in ids and d != t["id"])]
        if not ready:
            ready, cyclic = left[:1], True
        wave, files = [], set()
        for t in ready:
            fs = set(t.get("files", []))
            if wave and fs & files:
                continue
            wave.append(t)
            files |= fs
        out.append(wave)
        finished |= {t["id"] for t in wave}
        left = [t for t in left if t["id"] not in finished]
    return out, cyclic


def _develop(ch: dict):
    cell, wt, tasks, base_task, feedback, done = _round(ch)
    dev_tasks = [t for t in tasks if t["agent"] == "development"] or [{"id": "T-dev", "title": "Implement the CIS"}]
    if ch["round"]:  # later rounds: one instance answers all feedback at once
        dev_tasks = [{"id": f"R{ch['round']}-dev", "title": "Address the feedback above",
                      "files": sorted({f for t in dev_tasks for f in t.get("files", [])})}]
    plan, cyclic = waves(dev_tasks)
    if cyclic:
        audit.record("orchestrator", "plan.cycle", ch["id"], round=ch["round"],
                     note="the tasks' dependencies form a cycle; the rest ran in plan order")
    for n, wave in enumerate(plan, 1):
        todo = [t for t in wave if t["id"] not in done]  # handed off before a restart: do not pay for it twice
        if not todo:
            continue
        audit.record("orchestrator", "build.wave", ch["id"], round=ch["round"], wave=n, of=len(plan),
                     tasks=[t["id"] for t in todo])
        if len(todo) == 1:
            _develop_task(ch, cell, wt, base_task, todo[0])
            continue
        with ThreadPoolExecutor(max_workers=min(config.MAX_PARALLEL_TASKS, len(todo)), thread_name_prefix=f"weave-{ch['id']}-dev") as ex:
            for f in [ex.submit(_develop_task, ch, cell, wt, base_task, t) for t in todo]:
                f.result()  # the first failure stops the round, after the wave's other tasks finish


def _develop_task(ch: dict, cell: dict, wt: Path, base_task: str, t: dict):
    """One Development task: its own agent run and handoff. Runs in a worker thread when its wave has others."""
    prompt = agents.DEV.format(header=agents.header(cell, ch))
    task = base_task + f"\n\nYOUR TASK {t['id']}: {t.get('title')}\nFiles: {t.get('files', [])}\n" \
                       f"Requirements: {t.get('requirements', [])}"
    rep = agents.run_agent(agents.Run(ch, cell, "development", t["id"], wt, t.get("files", [])), prompt, task,
                           agents.DEV_SCHEMA, required=("summary",),
                           context_query=o._query(ch, t.get("title", ""), *t.get("files", [])))
    rep = schema.report(rep, list_keys=("files", "decisions", "assumptions", "known_gaps", "responses"),
                        dict_keys=("requirements", "confidence"))
    o.log(ch["id"], "development", "handoff", {**rep, "round": ch["round"], "task": t["id"]})


def _test(ch: dict):
    cell, wt, tasks, base_task, feedback, done = _round(ch)
    if "test" in done or (ch["round"] and not re.search(r"tests?/|test_|TEST|VALIDATOR|HUMAN", feedback)):
        return  # handed off already, or nothing for the Test agent to answer this round
    ts = [t for t in tasks if t["agent"] == "test"]
    prompt = agents.TEST.format(header=agents.header(cell, ch))
    task = base_task + "\n\nYOUR TASKS:\n" + ("\n".join(f"- {t['id']}: {t.get('title')} files {t.get('files', [])}"
                                                        for t in ts) or "- write acceptance tests for every requirement")
    task += "\n\nCommitted decisions:\n" + agents.wrap("the decision log (agent-authored)", decisions.render(ch["id"]))
    rep = agents.run_agent(agents.Run(ch, cell, "test", f"R{ch['round']}-test", wt,
                                      [f for t in tasks for f in t.get("files", [])]), prompt, task,
                           agents.TEST_SCHEMA, required=("summary",),  # policy.toml denies Test the knowledge service
                           context_query=o._query(ch, "tests for", *(f"{a.get('given')} {a.get('when')} {a.get('then')}"
                                                                      for a in ch["cis"]["acceptance"][:4])))
    rep = schema.report(rep, list_keys=("tests", "expected_failures", "notes"), dict_keys=("requirements",))
    o.log(ch["id"], "test", "handoff", {**rep, "round": ch["round"], "task": "test"})


def _commit(ch: dict):
    sha = workspace.commit(Path(ch["worktree"]), f"weave({ch['id']}): round {ch['round'] + 1} - {ch['title']}\n\n"
                           f"WEAVE-Change: {ch['id']}\nWEAVE-CIS: {ch['cis_hash']}\nWEAVE-Agents: development, test\n"
                           f"Sponsored-by: {ch['sponsor']}")
    audit.record("orchestrator", "workspace.commit", ch["id"], sha=sha, round=ch["round"])
    o.set_status(ch["id"], "checking", f"Round {ch['round'] + 1}: running deterministic checks")


def dev_node(state: ChangeState):
    _develop(_load(state))
    return {}


def test_node(state: ChangeState):
    _test(_load(state))
    return {}


def commit_node(state: ChangeState):
    _commit(_load(state))
    return {}


def build_round(ch: dict):
    """One build round without the graph, the builders one after the other (kept for direct callers and tests)."""
    ch = _prepare(ch)
    _develop(ch)
    _test(ch)
    _commit(ch)


# ---- checks and review -------------------------------------------------------------------------------------------

def check_node(state: ChangeState):
    ch = _load(state)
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
    o.log(ch["id"], "checks", "checks", {"round": ch["round"], "passed": passed, "results": results, "files": files})
    audit.record("orchestrator", "checks.run", ch["id"], round=ch["round"], passed=passed,
                 failed=[r["name"] for r in results if not r["ok"]])
    if passed:
        o.set_status(ch["id"], "reviewing", "Checks passed: Code Review, Requirements Validator and Security Audit are running")
        return Command(goto=REVIEWERS)
    return Command(goto="next_round", update={"why": "Deterministic checks failed"})


def _review_context(ch: dict) -> dict:
    """What both reviewers and the judge work from. Deterministic, so each computes the same thing."""
    cell, wt = cells.get(ch["cell"]), Path(ch["worktree"])
    base = ch["plan"]["base_sha"]
    diff = workspace.diff(wt, base)
    files = workspace.changed_files(wt, base)
    matrix = o.traceability(ch, files, wt)
    handoffs = "\n".join(json.dumps(h["data"], ensure_ascii=False)[:3000] for h in o.ledger(ch["id"], "handoff")[-3:])
    imp = ch["cis"].get("impact", {})
    planned = {f for t in ch["plan"].get("tasks", []) for f in t.get("files", [])}
    creep = [f for f in files if f not in set(imp.get("files", [])) | set(imp.get("callers", [])) | set(imp.get("tests", [])) | planned
             and not f.startswith("tests/")]
    text = (o._cis_text(ch) + "\n\nCommitted decisions:\n" + agents.wrap("the decision log (agent-authored)", decisions.render(ch["id"]))
            + "\n\nDevelopment/Test handoffs:\n" + agents.wrap("the Development and Test agents", handoffs)
            + f"\n\nDIFF (base {base[:10]}..HEAD):\n" + agents.wrap("the change's diff", diff[:60000]))
    return {"cell": cell, "wt": wt, "files": files, "matrix": matrix, "creep": creep, "text": text}


def review_node(state: ChangeState):
    ch = _load(state)
    c = _review_context(ch)
    rev = agents.run_agent(agents.Run(ch, c["cell"], "review", f"R{ch['round']}-review", c["wt"], c["files"]),
                           agents.REVIEW.format(header=agents.header(c["cell"], ch)), c["text"], agents.REVIEW_SCHEMA,
                           required=("verdict", "findings"), context_query=o._query(ch, *c["files"][:10]))
    return {"review": schema.report(rev, list_keys=("findings",))}


def validate_node(state: ChangeState):
    ch = _load(state)
    c = _review_context(ch)
    chk = o.latest(ch["id"], "checks", ch["round"]) or {}
    extra = (f"\n\nTRACEABILITY MATRIX (deterministic):\n{json.dumps(c['matrix'], indent=1)}\n\nCHECK RESULTS:\n" +
             "\n".join(f"- {r['name']}: {'pass' if r['ok'] else 'FAIL'}\n{r['detail'][-1500:]}" for r in chk.get("results", [])) +
             f"\n\nFiles changed outside the CIS impact set and plan: {c['creep'] or 'none'}")
    val = agents.run_agent(agents.Run(ch, c["cell"], "validator", f"R{ch['round']}-validate", c["wt"], c["files"]),
                           agents.VALIDATE.format(header=agents.header(c["cell"], ch)), c["text"] + extra,
                           agents.VALIDATE_SCHEMA, required=("requirements",), context_query=o._query(ch))
    return {"validation": schema.report(val, list_keys=("requirements",), str_keys=("scope_creep", "constraint_violations"))}


def security_node(state: ChangeState):
    ch = _load(state)
    c = _review_context(ch)
    sec = agents.run_agent(agents.Run(ch, c["cell"], "security", f"R{ch['round']}-security", c["wt"], c["files"]),
                           agents.SECURITY.format(header=agents.header(c["cell"], ch)), c["text"], agents.SECURITY_SCHEMA,
                           required=("verdict", "findings"))
    return {"security": schema.report(sec, list_keys=("findings",))}


def judge_node(state: ChangeState):
    ch = _load(state)
    c = _review_context(ch)
    rev, val, sec, matrix = state["review"], state["validation"], state.get("security") or {}, c["matrix"]
    must = {r["id"] for r in ch["cis"]["requirements"] if r.get("must", True)}
    verdicts = {v.get("id"): v for v in val.get("requirements", []) if isinstance(v, dict)}
    blocking = []
    for r in matrix:
        v = verdicts.get(r["id"], {}).get("verdict", "unverifiable")
        if r["id"] in must and v != "met":
            blocking.append(f"{r['id']} is {v}: {verdicts.get(r['id'], {}).get('note', 'no verdict returned')}")
        if r["id"] in must and "no test" in r["gap"]:
            blocking.append(f"{r['id']} has no test that names it (traceability gap)")
    blocking += [f"constraint violated: {x}" for x in val.get("constraint_violations", []) if x]
    findings = [f for f in rev.get("findings", []) if isinstance(f, dict)]
    rev_block = [f for f in findings if f.get("severity") in ("blocker", "major")]
    sec_findings = [f for f in sec.get("findings", []) if isinstance(f, dict)]
    sec_block = [f for f in sec_findings if f.get("severity") in ("critical", "high")]
    o.log(ch["id"], "review", "review", {**rev, "round": ch["round"], "findings": findings})
    o.log(ch["id"], "security", "security", {**sec, "round": ch["round"], "findings": sec_findings})
    o.log(ch["id"], "validator", "validation", {**val, "round": ch["round"], "matrix": matrix, "blocking": blocking,
                                                "scope_creep_files": c["creep"]})
    audit.record("orchestrator", "review.done", ch["id"], round=ch["round"], review_blocking=len(rev_block),
                 validator_blocking=len(blocking), security_blocking=len(sec_block))
    if rev_block or blocking or sec_block:
        return Command(goto="next_round",
                       update={"why": f"{len(rev_block)} review finding(s), {len(blocking)} validator block(s) and "
                                      f"{len(sec_block)} security finding(s)"})
    if c["cell"].get("url"):  # G3 is the GitHub review: open the PR and end the thread
        return Command(goto=END if o.open_pr_after_review(ch) else "escalate")
    o.set_status(ch["id"], "await_g3", "Ready for PR approval (G3)")
    return Command(goto="gate_g3")


def next_round(state: ChangeState):
    ch = _load(state)
    why = state.get("why") or "The round failed"
    if ch["round"] + 1 >= o._round_limit(ch):
        o.set_status(ch["id"], "escalated", f"{why} after {ch['round'] + 1} rounds. A human has to decide.")
        return Command(goto="escalate")
    o.update(ch["id"], round=ch["round"] + 1)
    o.set_status(ch["id"], "building", f"{why}: back to Development (round {ch['round'] + 2})")
    return Command(goto="prepare_round")


# ---- the graph ---------------------------------------------------------------------------------------------------

NEXT = list(ENTRY.values())[:-1] + REVIEWERS + [END]  # anywhere a gate can send the thread


def build() -> StateGraph:
    g = StateGraph(ChangeState)
    g.add_node("intake", intake_node, destinations=("fast_plan", "gate_g1"))
    g.add_node("fast_plan", fast_plan)
    g.add_node("plan", plan_node)
    g.add_node("prepare_round", prepare_round)
    g.add_node("dev", dev_node)
    g.add_node("test", test_node)
    g.add_node("commit", commit_node)
    g.add_node("check", check_node, destinations=(*REVIEWERS, "next_round"))
    g.add_node("review", review_node)
    g.add_node("validate", validate_node)
    g.add_node("security", security_node)
    g.add_node("judge", judge_node, destinations=("gate_g3", "next_round", "escalate", END))
    g.add_node("next_round", next_round, destinations=("prepare_round", "escalate"))
    for name in GATES:
        g.add_node(name, _gate(name), destinations=tuple(NEXT))
    g.add_conditional_edges(START, route_start, NEXT)
    g.add_edge("fast_plan", "gate_g1")
    g.add_edge("plan", "gate_g2")
    g.add_edge("prepare_round", "dev")
    g.add_edge("prepare_round", "test")
    g.add_edge(["dev", "test"], "commit")
    g.add_edge("commit", "check")
    g.add_edge(REVIEWERS, "judge")
    return g


_app = None
_app_lock = threading.Lock()


def graph():
    global _app
    with _app_lock:
        if _app is None:
            _app = build().compile(checkpointer=checkpoints.saver())
        return _app


def config_for(cid: str) -> dict:
    return {"configurable": {"thread_id": cid}, "recursion_limit": RECURSION_LIMIT}


def waiting(cid: str) -> bool:
    """True when the change's thread is paused at a gate."""
    return any(t.interrupts for t in graph().get_state(config_for(cid)).tasks)


def advance(cid: str, recover: bool = False):
    """Run the change's thread until it pauses at a gate or ends. Runs in the change's own Python thread.

    Paused at a gate: resume it toward the node the status names (a human just decided), or close it.
    recover=True after a restart: finish the step that was running when the process stopped, keeping the work of
    parallel branches that had finished. Otherwise start from START, which routes by status."""
    ch = o.get(cid)
    if not ch:
        return
    app, cfg = graph(), config_for(cid)
    snap = app.get_state(cfg)
    if any(t.interrupts for t in snap.tasks):
        if ch["status"] in o.RUNNING:
            app.invoke(Command(resume=entry(ch["status"])), cfg)
        elif ch["status"] in CLOSED:
            app.invoke(Command(resume=END), cfg)
        return  # still waiting for a human (await_*, escalated, killed, failed)
    if ch["status"] not in o.RUNNING:
        return
    if recover and snap.next:
        app.invoke(None, cfg)
    else:
        app.invoke({"cid": cid, "why": ""}, cfg)
