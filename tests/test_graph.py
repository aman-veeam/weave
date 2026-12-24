"""The LangGraph runtime: agent threads resume after a crash, change threads pause at gates and resume after a
restart, and a human closing a change closes its thread."""
import json
import time
import uuid
from pathlib import Path

import conftest
from test_e2e import CIS, FakeModel, act, wait
from weave import config, db
from weave.cell import agents, orchestrator
from weave.control import gateway
from weave.graph import agent_graph, change_graph


def _change(cell, status):
    cid = time.strftime("%y%m%d") + "-" + uuid.uuid4().hex[:6]
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,cis,risk,"
           "ceiling,budget) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
           (cid, "t", cell["id"], status, 0, 0, "me", "s", "h", "m", json.dumps(CIS), "high", 3, 5.0))
    conftest.MADE.append(cid)  # closed when the test ends
    return cid


def test_agent_resumes_from_its_last_step_after_a_crash(cell, monkeypatch):
    calls = []

    def model(m, system, messages):
        calls.append(len(messages))
        if len(calls) == 1:
            return act(("read_decisions", {})), 10, 10, 0.001
        return act(("finish", {"summary": "done"})), 10, 10, 0.001
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, model)
    cid = _change(cell, "building")
    run = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    app, tid = agent_graph.graph(), agent_graph.thread_id(run)
    cfg = {"configurable": {"thread_id": tid}, "recursion_limit": 50}
    agent_graph._live[run.id] = run
    try:  # the process "dies" after the first step was saved: stop the graph there, skip run()'s cleanup
        app.invoke({"run_id": run.id, "agent": "test", "task_id": "R0-test", "role_prompt": "Role: Test agent",
                    "task": "write tests", "report_schema": "{}", "required": ["summary"], "tier": "default",
                    "system": "", "messages": [], "step": 0, "reply": None, "report": None},
                   cfg, interrupt_after=["trim"])
    finally:
        agent_graph._live.pop(run.id)
    assert app.get_state(cfg).next == ("refresh",) and len(calls) == 1
    assert db.one("SELECT status FROM runs WHERE id=?", (run.id,))["status"] == "running"

    again = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    report = agents.run_agent(again, "Role: Test agent", "write tests", "{}", required=("summary",))
    assert report == {"summary": "done"}
    assert again.id == run.id and len(calls) == 2  # same run, only the missing step was paid for
    assert calls[1] == 3  # it continued the saved conversation: task, reply, tool results
    r = db.one("SELECT status, steps FROM runs WHERE id=?", (run.id,))
    assert r["status"] == "finished" and r["steps"] == 1
    assert db.one("SELECT 1 FROM audit WHERE kind='agent.resume' AND change_id=?", (cid,))
    assert app.get_state(cfg).values == {}  # a finished task deletes its thread


def test_a_failed_agent_task_starts_fresh_next_time(cell, monkeypatch):
    replies = iter(["not json"] * 5 + [act(("finish", {"summary": "ok"}))])  # 2 tries on default, 3 on high
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: (next(replies), 10, 10, 0.0))
    cid = _change(cell, "building")
    first = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    try:
        agents.run_agent(first, "Role: Test agent", "t", "{}", required=("summary",))
        raise AssertionError("expected the gateway to give up")
    except gateway.GatewayError:
        pass
    assert db.one("SELECT status FROM runs WHERE id=?", (first.id,))["status"] == "failed"
    second = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    assert agents.run_agent(second, "Role: Test agent", "t", "{}", required=("summary",)) == {"summary": "ok"}
    assert second.id != first.id


def test_change_waits_at_a_gate_and_resumes_after_a_restart(cell, monkeypatch):
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, FakeModel())
    cid = orchestrator.submit("pvc-single-restore.md", b"Restore one PVC by name.")
    assert wait(cid)["status"] == "await_g1"
    assert change_graph.waiting(cid)

    # The engineer approves, and the process stops before the thread is resumed.
    real_start = orchestrator.start
    monkeypatch.setattr(orchestrator, "start", lambda *a, **k: None)
    orchestrator.approve_g1(cid)
    monkeypatch.setattr(orchestrator, "start", real_start)
    assert orchestrator.get(cid)["status"] == "planning" and change_graph.waiting(cid)

    orchestrator.resume_all()  # what web.py does on startup
    ch = wait(cid)
    assert ch["status"] == "await_g2", ch["note"]
    assert ch["plan"]["tasks"] and change_graph.waiting(cid)

    orchestrator.reject(cid, "test cleanup")
    end = time.time() + 10
    while change_graph.waiting(cid) and time.time() < end:
        time.sleep(0.1)
    assert not change_graph.waiting(cid)  # rejecting closed the thread


def test_a_change_created_without_a_thread_enters_by_status(cell, monkeypatch):
    """Changes from before the graph existed (or retried ones) start at the node their status names."""
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, FakeModel())
    cid = _change(cell, "planning")
    orchestrator.start(cid)
    ch = wait(cid)
    assert ch["status"] == "await_g2" and ch["plan"]["tasks"], ch["note"]
    assert [r["agent"] for r in db.rows("SELECT agent FROM runs WHERE change_id=?", (cid,))] == ["planner"]
    orchestrator.reject(cid, "test cleanup")


def test_graph_shape():
    g = change_graph.graph().get_graph()
    edges = {(e.source, e.target) for e in g.edges}
    assert ("prepare_round", "test") not in edges and ("dev", "commit") not in edges  # Test runs after Development
    assert {("prepare_round", "dev"), ("dev", "test"), ("test", "commit"),
            ("review", "judge"), ("validate", "judge"), ("security", "judge"), ("check", "security"),
            ("check", "next_round"), ("next_round", "escalate"),
            ("judge", "gate_g3")} <= edges


def test_flow_state_follows_the_lane_and_the_gate(cell):
    from weave import flow_pages
    cid = _change(cell, "await_g1")
    orchestrator.update(cid, plan={"tasks": [{"id": "T1", "agent": "development"}]})  # fast lane: plan drafted at intake
    s = flow_pages.state(orchestrator.get(cid))
    assert s["now"] == ["gate_g1"] and s["mode"] == "wait" and s["fast"]
    assert s["nodes"]["plan"] == s["nodes"]["gate_g2"] == "skip" and s["nodes"]["fast_plan"] == "done"
    assert "prepare_round" in s["next"] and "intake" in s["next"]
    orchestrator.update(cid, status="merged")
    s = flow_pages.state(orchestrator.get(cid))
    assert s["mode"] == "done" and s["nodes"]["end"] == "done" and s["next"] == []
