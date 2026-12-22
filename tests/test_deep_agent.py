"""The Deep Agents runtime (WEAVE_AGENT_RUNTIME=deep): native tool calls through the gateway, every file tool
through the policy engine, a read-only sub-agent, Pydantic-validated reports, step budget, and crash resume."""
import json
import uuid
from pathlib import Path

import pytest

from test_graph import _change
from weave import config, db
from weave.cell import agents, orchestrator, reports, workspace
from weave.control import gateway
from weave.graph import deep_agent


class ScriptedModel:
    """Stands in for the Anthropic tool backend. `script(call)` returns the reply's content blocks; `call` holds
    what the gateway sent: system, messages, tool names, tool_choice."""

    def __init__(self, script):
        self.script, self.calls = script, []

    def __call__(self, model, system, messages, tools, tool_choice):
        call = {"system": system, "messages": messages, "tools": [t["name"] for t in tools], "tool_choice": tool_choice,
                "sub": "read-only research helper" in system}
        self.calls.append(call)
        return self.script(call), 100, 50, 0.001


def use(name, **args):
    return {"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:10], "name": name, "input": args}


def text(t):
    return {"type": "text", "text": t}


def results(call) -> list[dict]:
    """tool_result blocks of the newest user turn."""
    return [b for b in call["messages"][-1]["content"] if b.get("type") == "tool_result"]


def report_tool(call) -> str:
    return next(t for t in call["tools"] if t.endswith("Report"))


@pytest.fixture
def deep(monkeypatch):
    monkeypatch.setattr(config, "AGENT_RUNTIME", "deep")
    monkeypatch.setattr(config, "BACKEND", "anthropic")

    def install(script):
        m = ScriptedModel(script)
        monkeypatch.setitem(gateway.TOOL_BACKENDS, "anthropic", m)
        return m
    return install


def _worktree(cell, cid):
    _, wt, _ = workspace.create_worktree(cell, cid)
    return wt


def _audit(cid, kind):
    return [json.loads(r["data"]) for r in db.rows("SELECT data FROM audit WHERE change_id=? AND kind=? ORDER BY seq",
                                                   (cid, kind))]


def test_development_task_edits_through_policy_and_returns_a_typed_report(cell, deep):
    cid = _change(cell, "building")
    wt = _worktree(cell, cid)

    def script(call):
        n = len(call["messages"])
        if n == 1:  # first turn: read, then one allowed and one denied write
            return [text("reading first"), use("read_file", file_path="/src/restore/k8s/pvc.py")]
        if n == 3:
            return [use("write_file", file_path="/src/restore/k8s/deep_note.py", content="X = 1\n"),
                    use("write_file", file_path="/tests/sneaky.py", content="x = 1\n")]
        return [use(report_tool(call), summary="added note", files=["src/restore/k8s/deep_note.py"],
                    requirements={"R1": "src/restore/k8s/deep_note.py:1"})]
    m = deep(script)
    run = agents.Run(orchestrator.get(cid), cell, "development", "T1", wt, ["src/restore/k8s/pvc.py"])
    rep = agents.run_agent(run, agents.DEV.format(header="h"), "do T1", agents.DEV_SCHEMA, required=("summary",))

    assert rep["summary"] == "added note" and rep["files"] == ["src/restore/k8s/deep_note.py"]
    assert rep["decisions"] == [] and rep["responses"] == []  # Pydantic defaults fill the handoff record
    assert "DevelopmentReport" in m.calls[0]["tools"] and m.calls[0]["tool_choice"] == {"type": "any"}
    assert "execute" not in m.calls[0]["tools"]  # no shell, whatever Deep Agents offers by default
    read = results(m.calls[1])[0]
    assert "class" in read["content"] and "| " not in read["content"].splitlines()[0][:6]  # raw text, no gutter
    assert (wt / "src/restore/k8s/deep_note.py").read_text() == "X = 1\n"
    assert not (wt / "tests/sneaky.py").exists()
    denied = [r["content"] for r in results(m.calls[2]) if "DENIED" in r["content"]]
    assert denied and "scope.write" in denied[0]
    calls = _audit(cid, "tool.call")
    assert [c["tool"] for c in calls] == ["read_file", "write_file"]  # Deep Agents' tools, audited as WEAVE's
    assert _audit(cid, "policy.deny")[0]["rule"] == "scope.write"
    assert len(_audit(cid, "model.call")) == 3
    r = db.one("SELECT status, steps, cost FROM runs WHERE id=?", (run.id,))
    assert r["status"] == "finished" and r["steps"] == 3 and r["cost"] > 0
    assert _audit(cid, "agent.spawn")[0]["runtime"] == "deep"


def test_a_reviewer_is_never_offered_write_tools_and_a_forced_write_is_refused(cell, deep):
    cid = _change(cell, "reviewing")

    def script(call):
        if len(call["messages"]) == 1:
            return [use("write_file", file_path="/src/restore/k8s/pvc.py", content="pwned\n")]
        return [use(report_tool(call), verdict="approve", summary="ok", findings=[])]
    m = deep(script)
    run = agents.Run(orchestrator.get(cid), cell, "review", "R0-review", Path(cell["repo"]))
    before = (Path(cell["repo"]) / "src/restore/k8s/pvc.py").read_text()
    rep = agents.run_agent(run, agents.REVIEW.format(header="h"), "review", agents.REVIEW_SCHEMA,
                           required=("verdict", "findings"))

    assert rep["verdict"] == "approve"
    offered = set(m.calls[0]["tools"])
    assert {"read_file", "grep", "ls", "glob", "find_symbol", "task"} <= offered
    assert not offered & {"write_file", "edit_file", "execute", "run_tests", "propose_decision"}
    assert "DENIED by policy rule tool.allowlist" in results(m.calls[1])[0]["content"]
    assert (Path(cell["repo"]) / "src/restore/k8s/pvc.py").read_text() == before
    assert _audit(cid, "policy.deny")[0]["tool"] == "write_file"


def test_an_invalid_report_goes_back_to_the_model_with_the_pydantic_error(cell, deep):
    cid = _change(cell, "reviewing")
    replies = iter([{"verdict": "approved", "findings": []},  # not one of the verdicts the change graph routes on
                    {"verdict": "request_changes", "summary": "s", "findings": [
                        {"id": "F1", "severity": "major", "file": "a.py", "line": 3, "comment": "c"}]}])
    m = deep(lambda call: [use(report_tool(call), **next(replies))])
    run = agents.Run(orchestrator.get(cid), cell, "review", "R0-review", Path(cell["repo"]))
    rep = agents.run_agent(run, agents.REVIEW.format(header="h"), "review", agents.REVIEW_SCHEMA,
                           required=("verdict", "findings"))
    assert rep["verdict"] == "request_changes" and rep["findings"][0]["suggestion"] == ""
    feedback = results(m.calls[1])[0]["content"]
    assert "verdict" in feedback and len(m.calls) == 2


def test_the_sub_agent_is_read_only_and_runs_through_the_gateway(cell, deep):
    cid = _change(cell, "building")

    def script(call):
        if call["sub"]:
            if len(call["messages"]) == 1:
                return [use("grep", pattern="def restore")]
            return [text("restore is defined in src/restore/k8s/pvc.py:10")]
        if len(call["messages"]) == 1:
            return [use("task", description="Where is restore defined?", subagent_type="general-purpose")]
        return [use(report_tool(call), summary="found it")]
    m = deep(script)
    run = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    rep = agents.run_agent(run, agents.TEST.format(header="h"), "write tests", agents.TEST_SCHEMA, required=("summary",))

    assert rep["summary"] == "found it"
    sub = [c for c in m.calls if c["sub"]]
    assert len(sub) == 2
    assert not set(sub[0]["tools"]) & {"write_file", "edit_file", "execute", "run_tests", "propose_decision", "task"}
    assert "pvc.py:10" in results(m.calls[-1])[0]["content"]  # the sub-agent's answer came back to the main agent
    assert [c["tool"] for c in _audit(cid, "tool.call")] == ["search_code"]
    assert db.one("SELECT steps FROM runs WHERE id=?", (run.id,))["steps"] == 4  # sub-agent steps count too
    assert len(_audit(cid, "model.call")) == 4


def test_secrets_are_redacted_before_they_reach_the_model(cell, deep):
    cid = _change(cell, "building")
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    m = deep(lambda call: [use(report_tool(call), summary="ok")])
    run = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    agents.run_agent(run, agents.TEST.format(header="h"), f"the key is {key}", agents.TEST_SCHEMA, required=("summary",))
    sent = json.dumps(m.calls[0]["messages"])
    assert key not in sent and "[REDACTED AWS access key]" in sent
    assert _audit(cid, "model.call")[0]["guardrails"]["input_secrets_redacted"] == ["AWS access key"]


def test_the_step_budget_stops_an_agent_that_never_finishes(cell, deep, monkeypatch):
    monkeypatch.setattr(config, "AGENT_MAX_STEPS", 3)
    cid = _change(cell, "building")
    m = deep(lambda call: [use("ls", path="/")])
    run = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    with pytest.raises(gateway.GatewayError, match="did not finish within 3 steps"):
        agents.run_agent(run, agents.TEST.format(header="h"), "t", agents.TEST_SCHEMA, required=("summary",))
    assert len(m.calls) == 3
    assert db.one("SELECT status FROM runs WHERE id=?", (run.id,))["status"] == "failed"


def _explore_until_told_to_wrap_up(call):
    told = "WRAP UP NOW" in json.dumps(call["messages"])
    return [use(report_tool(call), summary="done with what I know")] if told else [use("ls", path="/")]


def test_an_agent_low_on_steps_is_told_to_wrap_up_and_reports(cell, deep, monkeypatch):
    monkeypatch.setattr(config, "AGENT_MAX_STEPS", 8)
    monkeypatch.setattr(config, "AGENT_WRAP_UP_STEPS", 5)
    cid = _change(cell, "building")
    m = deep(_explore_until_told_to_wrap_up)
    run = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    rep = agents.run_agent(run, agents.TEST.format(header="h"), "t", agents.TEST_SCHEMA, required=("summary",))
    assert rep["summary"] == "done with what I know" and len(m.calls) == 4  # 3 steps used, 5 left of 8: warned, reports on call 4
    assert [w["reason"] for w in _audit(cid, "agent.wrap_up")] == ["5 of your 8 steps are left"]


def test_an_agent_eating_the_change_budget_is_told_to_wrap_up(cell, deep, monkeypatch):
    cid = _change(cell, "building")
    db.run("UPDATE changes SET budget=spent+0.01 WHERE id=?", (cid,))  # room for ~10 scripted calls
    m = deep(_explore_until_told_to_wrap_up)
    run = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    rep = agents.run_agent(run, agents.TEST.format(header="h"), "t", agents.TEST_SCHEMA, required=("summary",))
    assert rep["summary"] == "done with what I know" and len(m.calls) < 10
    reasons = [w["reason"] for w in _audit(cid, "agent.wrap_up")]
    assert len(reasons) == 1 and "budget is left" in reasons[0]
    ch = orchestrator.get(cid)
    assert ch["spent"] < ch["budget"]  # finished inside the budget instead of escalating


def test_history_is_summarized_long_before_170k_tokens():
    from deepagents.middleware.summarization import compute_summarization_defaults
    model = deep_agent.GatewayChatModel(run=None)
    assert model.profile["max_input_tokens"] == config.AGENT_CONTEXT_TOKENS
    assert compute_summarization_defaults(model)["trigger"] == ("fraction", 0.85)  # i.e. at 85% of AGENT_CONTEXT_TOKENS


def test_budget_and_backend_guards(cell, deep, monkeypatch):
    cid = _change(cell, "building")
    db.run("UPDATE changes SET spent=budget WHERE id=?", (cid,))
    m = deep(lambda call: [use(report_tool(call), summary="ok")])
    run = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    with pytest.raises(gateway.BudgetExceeded):
        agents.run_agent(run, agents.TEST.format(header="h"), "t", agents.TEST_SCHEMA, required=("summary",))
    assert not m.calls

    monkeypatch.setattr(config, "BACKEND", "no-such-backend")
    with pytest.raises(gateway.GatewayError, match="has none"):
        agents.run_agent(agents.Run(orchestrator.get(cid), cell, "test", "R1-test", Path(cell["repo"])),
                         agents.TEST.format(header="h"), "t", agents.TEST_SCHEMA, required=("summary",))


def test_a_task_stopped_by_the_budget_continues_where_it_stopped(cell, deep):
    """Out of budget mid-task, then a human raises the budget and retries: the agent keeps everything it read."""
    cid = _change(cell, "building")
    state = {"done": False}

    def script(call):
        if state["done"]:
            return [use(report_tool(call), summary="finished after the raise")]
        if len(results(call)) and len([m for m in call["messages"] if m["role"] == "assistant"]) >= 2:
            db.run("UPDATE changes SET spent=budget WHERE id=?", (cid,))  # this call uses up the budget
        return [use("ls", path="/")]
    m = deep(script)
    first = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    with pytest.raises(gateway.BudgetExceeded):
        agents.run_agent(first, agents.TEST.format(header="h"), "t", agents.TEST_SCHEMA, required=("summary",))
    assert db.one("SELECT status FROM runs WHERE id=?", (first.id,))["status"] == "budget"
    before = len(m.calls)

    db.run("UPDATE changes SET budget=spent+5 WHERE id=?", (cid,))
    state["done"] = True
    again = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    rep = agents.run_agent(again, agents.TEST.format(header="h"), "t", agents.TEST_SCHEMA, required=("summary",))
    assert rep["summary"] == "finished after the raise" and again.id == first.id
    assert len(m.calls) == before + 1
    assert len([x for x in m.calls[-1]["messages"] if x["role"] == "assistant"]) >= 3  # the earlier steps are still there
    assert [r["after"] for r in _audit(cid, "agent.resume")] == ["budget"]
    assert db.one("SELECT status FROM runs WHERE id=?", (first.id,))["status"] == "finished"


def test_a_crashed_deep_task_resumes_from_its_last_step(cell, deep):
    cid = _change(cell, "building")
    m = deep(lambda call: [use("read_decisions")] if len(call["messages"]) == 1 else
             [use(report_tool(call), summary="done")])
    run = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    app = deep_agent.build(run, "Role: Test agent", agents.TEST_SCHEMA, reports.TestReport, "default")
    cfg = {"configurable": {"thread_id": deep_agent.thread_id(run)}, "recursion_limit": 100}
    from weave.graph import agent_graph
    agent_graph.record_spawn(run, "default", runtime="deep")
    from langchain_core.messages import HumanMessage
    app.invoke({"messages": [HumanMessage(content="t")], "run_id": run.id}, cfg, interrupt_after=["tools"])
    assert len(m.calls) == 1 and app.get_state(cfg).next  # "died" after the first tool step was saved

    again = agents.Run(orchestrator.get(cid), cell, "test", "R0-test", Path(cell["repo"]))
    rep = agents.run_agent(again, "Role: Test agent", "t", agents.TEST_SCHEMA, required=("summary",))
    assert rep["summary"] == "done"
    assert again.id == run.id and len(m.calls) == 2  # same run; only the missing step was paid for
    assert len(m.calls[1]["messages"]) == 3  # continued the saved conversation: task, reply, tool result
    assert _audit(cid, "agent.resume")[0]["run"] == run.id
    assert db.one("SELECT status FROM runs WHERE id=?", (run.id,))["status"] == "finished"
    assert app.get_state(cfg).values == {}  # a finished task deletes its thread


def test_glob_matching():
    g = deep_agent.glob_match
    assert g("a/b/c.py", "**/*.py") and g("c.py", "**/*.py") and g("a/c.py", "a/*.py")
    assert not g("a/b/c.py", "a/*.py") and not g("c.txt", "*.py")


def test_report_paths_are_repository_paths():
    rep = reports.dump(reports.ReviewReport(verdict="approve", findings=[
        {"id": "F1", "severity": "minor", "file": "/src/restore/k8s/pvc.py", "line": 3, "comment": "c"}]))
    assert rep["findings"][0]["file"] == "src/restore/k8s/pvc.py"
    plan = reports.PlanReport(tasks=[{"id": "T1", "agent": "development", "title": "t", "files": ["/src/a.py"]}])
    assert plan.tasks[0].files == ["src/a.py"]
