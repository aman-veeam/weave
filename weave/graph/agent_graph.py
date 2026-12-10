"""Agent subgraph: the tool loop every agent role runs, as a LangGraph graph checkpointed after every step.

    prepare -> refresh -> call_model -> act --finished--> finalize -> END
                  ^                      |
                  +---- trim <-----------+ (step limit reached: step_limit raises, the change escalates)

Governance is unchanged: every model call goes through gateway.call_json (kill and pause, budget, redaction,
model tier, trace, audit) and every tool call through agents.dispatch (policy check, file lease, audit, code graph
overlay). Agents keep the JSON action protocol instead of native tool calling, because the default claude CLI
backend runs with tools turned off.

Each agent task has its own thread. If the process dies mid-task, the next call for the same task continues from
the last finished step with the same run id, instead of paying for the whole task again.
"""
import contextvars
import json
import threading
import time
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .. import config, db
from ..cell import agents, broadcast
from ..control import audit, gateway, policy
from . import checkpoints


class AgentState(TypedDict, total=False):
    run_id: str
    agent: str
    task_id: str
    role_prompt: str
    task: str
    report_schema: str
    required: list[str]
    tier: str
    system: str
    messages: list[dict]
    step: int
    reply: dict | None
    report: dict | None


_live: dict[str, agents.Run] = {}  # run id -> the caller's Run: change, cell, worktree and task files
_live_lock = threading.Lock()
_app = None
_app_lock = threading.Lock()


def _run(s: AgentState) -> agents.Run:
    return _live[s["run_id"]]


# ---- nodes -------------------------------------------------------------------------------------------------------

def record_spawn(run: agents.Run, tier: str, runtime: str = "classic") -> int:
    """The runs row and the agent.spawn audit entry for a new agent task. Returns its autonomy level."""
    ch = run.change
    level = policy.effective_level(run.agent, ch, run.cell)
    subs = sorted(set(run.files))
    model = config.MODEL_TIERS[tier]
    db.run("INSERT INTO runs(id,change_id,cell,agent,task,tier,model,level,status,started,subscriptions) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
           (run.id, ch["id"], run.cell["id"], run.agent, run.task_id, tier, model, level, "running", time.time(),
            json.dumps(subs)))
    audit.record("orchestrator", "agent.spawn", ch["id"], agent=run.agent, task=run.task_id, level=level, tier=tier,
                 run=run.id, model=model, subscriptions=subs, runtime=runtime)
    return level


def prepare(s: AgentState) -> dict:
    run = _run(s)
    level = record_spawn(run, s["tier"])
    system = agents._system(s["role_prompt"], run.agent, s["report_schema"], level)
    return {"system": system, "messages": [{"role": "user", "content": s["task"]}], "step": 0, "reply": None,
            "report": None}


def refresh(s: AgentState) -> dict:
    """Context refresh from the Broadcast agent, delivered before the next model call."""
    notices = broadcast.drain(_run(s).id)
    if not notices:
        return {}
    msgs = [dict(m) for m in s["messages"]]
    msgs[-1]["content"] += "\n\nCONTEXT REFRESH from the Broadcast agent:\n" + agents.wrap(
        "the Broadcast agent (decisions and code-graph changes made by other agents)",
        "\n".join(f"- {n}" for n in notices))
    return {"messages": msgs}


def call_model(s: AgentState) -> dict:
    run = _run(s)
    obj = gateway.call_json(run.change["id"], run.agent, s["system"], s["messages"], s["tier"], required=("actions",),
                            run_id=run.id)
    broadcast.ack(run.id, run.change["id"])
    return {"reply": obj}


def act(s: AgentState) -> dict:
    """Run the reply's actions in order, up to six. A complete finish ends the task; anything else is fed back."""
    run, obj, step = _run(s), s.get("reply") or {}, s["step"]
    actions = obj.get("actions") if isinstance(obj.get("actions"), list) else []
    results = []
    for a in actions[:6]:
        if not isinstance(a, dict):
            continue
        tool, args = str(a.get("tool", "")), a.get("args") if isinstance(a.get("args"), dict) else {}
        if tool == "finish":
            missing = [k for k in s["required"] if k not in args]
            if not missing:
                return {"report": args}
            results.append(f"### finish rejected: report is missing {', '.join(missing)}")
            break
        out = agents.dispatch(run, tool, args)
        results.append(f"### {tool} {json.dumps(agents._summ(args), ensure_ascii=False)[:300]}\n"
                       f"{agents.neutralize(out[:config.TOOL_OUTPUT_CHARS])}")
    if not results:
        results.append("### no valid actions in your reply; use the JSON format from the system prompt")
    last = str(obj.get("thought", ""))[:200] + " | " + ", ".join(str(a.get("tool")) for a in actions[:6] if isinstance(a, dict))
    db.run("UPDATE runs SET steps=?, last_action=? WHERE id=?", (step + 1, last[:400], run.id))
    msgs = [dict(m) for m in s["messages"]]
    msgs.append({"role": "assistant", "content": json.dumps(obj, ensure_ascii=False)[:20000]})
    msgs.append({"role": "user", "content": agents.ENVELOPE.format(body="\n\n".join(results))})
    return {"messages": msgs}


def trim(s: AgentState) -> dict:
    """Keep the context bounded: only the last 3 turns keep their full content."""
    msgs = [dict(m) for m in s["messages"]]
    for m in msgs[1:-6]:
        if len(m["content"]) > 1500 and not m.get("trimmed"):
            m["content"] = (agents.ENVELOPE.format(body=m["content"][:1200] + "\n... (older tool output trimmed)")
                            if m["role"] == "user" else m["content"][:1200] + " ... (older reply trimmed)")
            m["trimmed"] = True
    return {"messages": msgs, "step": s["step"] + 1}


def finalize(s: AgentState) -> dict:
    run = _run(s)
    audit.record(run.agent, "agent.finish", run.change["id"], task=run.task_id, steps=s["step"] + 1, run=run.id)
    db.run("UPDATE runs SET report=? WHERE id=?", (db.dumps(s["report"])[:50000], run.id))
    return {}


def step_limit(s: AgentState) -> dict:
    raise gateway.GatewayError(f"{s['agent']} did not finish within {config.AGENT_MAX_STEPS} steps")


def after_act(s: AgentState) -> str:
    return "finalize" if s.get("report") is not None else "trim"


def after_trim(s: AgentState) -> str:
    return "refresh" if s["step"] < config.AGENT_MAX_STEPS else "step_limit"


def build() -> StateGraph:
    g = StateGraph(AgentState)
    for name, fn in (("prepare", prepare), ("refresh", refresh), ("call_model", call_model), ("act", act),
                     ("trim", trim), ("finalize", finalize), ("step_limit", step_limit)):
        g.add_node(name, fn)
    g.add_edge(START, "prepare")
    g.add_edge("prepare", "refresh")
    g.add_edge("refresh", "call_model")
    g.add_edge("call_model", "act")
    g.add_conditional_edges("act", after_act, ["finalize", "trim"])
    g.add_conditional_edges("trim", after_trim, ["refresh", "step_limit"])
    g.add_edge("finalize", END)
    g.add_edge("step_limit", END)
    return g


def graph():
    global _app
    with _app_lock:
        if _app is None:
            _app = build().compile(checkpointer=checkpoints.saver())
        return _app


# ---- entry point -------------------------------------------------------------------------------------------------

def thread_id(run: agents.Run) -> str:
    ch = run.change
    return f"agent:{ch['id']}:{run.agent}:{run.task_id}:r{ch.get('round', 0)}"


def run(run: agents.Run, role_prompt: str, task: str, report_schema: str, required=(), tier="default") -> dict:
    """Run one agent task to completion. Returns the finish report (the handoff record)."""
    ch, app, tid = run.change, graph(), thread_id(run)
    cfg = {"configurable": {"thread_id": tid}, "recursion_limit": config.AGENT_MAX_STEPS * 4 + 10}
    snap = app.get_state(cfg)
    prev = snap.values.get("run_id") if snap.next else None
    row = db.one("SELECT status FROM runs WHERE id=?", (prev,)) if prev else None
    resume = bool(row and row["status"] == "running" and prev not in _live)  # the process died mid-task
    if resume:
        run.id = prev
        audit.record("orchestrator", "agent.resume", ch["id"], agent=run.agent, task=run.task_id, run=run.id,
                     step=snap.values.get("step", 0))
    with _live_lock:
        _live[run.id] = run
    status = "failed"
    try:
        inp = None if resume else {
            "run_id": run.id, "agent": run.agent, "task_id": run.task_id, "role_prompt": role_prompt, "task": task,
            "report_schema": report_schema, "required": list(required), "tier": tier, "system": "", "messages": [],
            "step": 0, "reply": None, "report": None}
        # A fresh context: this graph is its own thread, not a subgraph of whichever change-graph node called it.
        out = contextvars.Context().run(app.invoke, inp, cfg)
        status = "finished"
        return out["report"]
    except gateway.Killed:
        status = "killed"
        raise
    finally:
        db.run("UPDATE runs SET status=?, ended=? WHERE id=?", (status, time.time(), run.id))
        agents.release_leases(ch["id"], run.task_id)
        with _live_lock:
            _live.pop(run.id, None)
        checkpoints.saver().delete_thread(tid)  # finished or failed: the run row and ledger keep the record
