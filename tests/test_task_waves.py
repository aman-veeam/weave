"""A plan's Development tasks run in waves: tasks with no open dependency run at the same time, a task that depends on
others waits for them. Covered on the scheduler alone and on a whole new piece of work through every gate."""
import re
import threading
import time
from pathlib import Path

import pytest

from test_e2e import act, wait
from weave import config, db
from weave.cell import orchestrator, workspace
from weave.control import audit, gateway
from weave.graph.change_graph import waves


def t(tid, files=(), deps=(), agent="development"):
    return {"id": tid, "agent": agent, "title": tid, "files": list(files), "requirements": ["R1"], "depends_on": list(deps)}


def ids(ws):
    return [[x["id"] for x in w] for w in ws]


# ---- the scheduler -------------------------------------------------------------------------------------------------

def test_independent_tasks_share_a_wave_and_dependent_ones_follow():
    plan = [t("T1", ["a.py"]), t("T2", ["b.py"]), t("T3", ["c.py"], ["T1", "T2"]), t("T4", ["d.py"], ["T3"]), t("T5", ["e.py"])]
    assert waves(plan) == (waves(plan)[0], False)
    assert ids(waves(plan)[0]) == [["T1", "T2", "T5"], ["T3"], ["T4"]]


def test_a_task_listed_before_its_dependency_still_runs_after_it():
    assert ids(waves([t("T2", ["b.py"], ["T1"]), t("T1", ["a.py"])])[0]) == [["T1"], ["T2"]]


def test_two_writers_of_one_file_never_share_a_wave():
    assert ids(waves([t("T1", ["a.py"]), t("T2", ["a.py", "b.py"]), t("T3", ["c.py"])])[0]) == [["T1", "T3"], ["T2"]]


def test_a_cycle_falls_back_to_plan_order_and_says_so():
    ws, cyclic = waves([t("T1", ["a.py"], ["T2"]), t("T2", ["b.py"], ["T1"]), t("T3", ["c.py"])])
    assert cyclic and ids(ws) == [["T3"], ["T1"], ["T2"]]


def test_dependencies_on_test_tasks_or_unknown_ids_do_not_block():
    assert ids(waves([t("T1", ["a.py"], ["T9-test", "nope"]), t("T2", ["b.py"])])[0]) == [["T1", "T2"]]


def test_the_g2_editor_refuses_a_dependency_circle():
    assert orchestrator._dependency_cycle([t("A", deps=["B"]), t("B", deps=["C"]), t("C", deps=["A"])]) == ["A", "B", "C", "A"]
    assert orchestrator._dependency_cycle([t("A"), t("B", deps=["A"]), t("C", deps=["A", "B"])]) == []


# ---- a whole new piece of work, end to end ------------------------------------------------------------------------

SPEC = b"""# Restore report

Operators want one line that sums up a restore run. Add a restore report package under src/restore/report.
It counts the outcome of every PVC restore (restored, unchanged, failed) and renders the counts as one line.
An empty run reads "nothing restored". Nothing else changes.
"""

CIS = {"title": "Restore report", "workload": "Kubernetes", "platform": "Linux agent", "feature": "Restore report",
       "change_type": "feature",
       "requirements": [{"id": "R1", "text": "Count restore outcomes", "must": True, "source": ["S3"]},
                        {"id": "R2", "text": "Render the counts as one line; empty run reads 'nothing restored'",
                         "must": True, "source": ["S3", "S4"]}],
       "acceptance": [{"requirement": "R1", "given": "3 results", "when": "build_report", "then": "counts", "source": ["S3"]},
                      {"requirement": "R2", "given": "no results", "when": "build_report", "then": "nothing restored", "source": ["S4"]}],
       "constraints": [], "out_of_scope": [{"text": "Nothing else changes", "source": ["S5"]}],
       "entities": [], "questions": [], "warnings": []}

FILES = {
    "T1": ("src/restore/report/summary.py",
           'def summarize(results):\n    """R1: how many restores ended in each outcome."""\n    counts = {}\n'
           "    for r in results:\n        counts[r] = counts.get(r, 0) + 1\n    return counts\n"),
    "T2": ("src/restore/report/format.py",
           'def render(counts):\n    """R2: the counts as one line, sorted by outcome."""\n'
           '    return ", ".join(f"{k}={counts[k]}" for k in sorted(counts)) or "nothing restored"\n'),
    "T3": ("src/restore/report/__init__.py",
           "from restore.report.format import render\nfrom restore.report.summary import summarize\n\n\n"
           'def build_report(results):\n    """R1 + R2: one line for a restore run."""\n    return render(summarize(results))\n'),
}
TESTS = '''from restore.report import build_report


def test_r1_counts_each_outcome():
    """R1"""
    assert build_report(["restored", "unchanged", "restored"]) == "restored=2, unchanged=1"


def test_r2_empty_run():
    """R2"""
    assert build_report([]) == "nothing restored"
'''


class NewWorkModel:
    """Scripted agents for the restore report. T1 and T2 meet at a barrier: if the scheduler ran them one after the
    other, the first would wait there alone and the run would fail."""

    def __init__(self):
        self.lock, self.events = threading.Lock(), []
        self.together = threading.Barrier(2, timeout=20)

    def mark(self, what, task):
        with self.lock:
            self.events.append((what, task, time.monotonic()))

    def __call__(self, model, system, messages):
        turn = sum(1 for m in messages if m["role"] == "assistant")
        if "quarantined extractor" in system:
            return __import__("json").dumps(CIS), 1000, 500, 0.01
        if "Role: Planner" in system:
            return act(("finish", {"tasks": [
                {"id": "T1", "agent": "development", "title": "Count outcomes", "requirements": ["R1"],
                 "files": [FILES["T1"][0]], "depends_on": []},
                {"id": "T2", "agent": "development", "title": "Render one line", "requirements": ["R2"],
                 "files": [FILES["T2"][0]], "depends_on": []},
                {"id": "T3", "agent": "development", "title": "build_report from both", "requirements": ["R1", "R2"],
                 "files": [FILES["T3"][0]], "depends_on": ["T1", "T2"]},
                {"id": "T4", "agent": "test", "title": "Acceptance tests", "requirements": ["R1", "R2"],
                 "files": ["tests/test_report.py"], "depends_on": []}],
                "contracts": [{"name": "build_report", "signature": "build_report(results: list[str]) -> str",
                               "semantics": "outcome=count, sorted, comma separated; 'nothing restored' when empty"}],
                "design_notes": "New package; nothing existing changes", "risks": []})), 800, 300, 0.01
        if "Role: Development agent" in system:
            task = re.search(r"YOUR TASK (\S+):", messages[0]["content"]).group(1)
            path, body = FILES[task]
            if turn == 0:
                self.mark("start", task)
                if task in ("T1", "T2"):
                    self.together.wait()  # both independent tasks are running at the same moment
                if task == "T3":  # the files of its dependencies are already in the worktree
                    return act(("read_file", {"path": FILES["T1"][0]}), ("read_file", {"path": FILES["T2"][0]}),
                               ("write_file", {"path": path, "content": body})), 900, 300, 0.01
                return act(("write_file", {"path": path, "content": body})), 900, 300, 0.01
            self.mark("end", task)
            return act(("finish", {"summary": f"{task} done", "files": [path],
                                   "requirements": {"R1": path, "R2": path}})), 500, 100, 0.01
        if "Role: Test agent" in system:
            if turn == 0:
                return act(("write_file", {"path": "tests/test_report.py", "content": TESTS})), 700, 300, 0.01
            return act(("finish", {"summary": "2 tests", "tests": [{"name": "test_r1_counts_each_outcome", "requirement": "R1"},
                                                                   {"name": "test_r2_empty_run", "requirement": "R2"}]})), 300, 100, 0.01
        if "Role: Code Review agent" in system:
            return act(("finish", {"verdict": "approve", "summary": "small and clear", "findings": []})), 900, 100, 0.01
        if "Role: Security Audit agent" in system:
            return act(("finish", {"verdict": "pass", "summary": "no input handling", "findings": []})), 900, 100, 0.01
        if "Role: Requirements Validator" in system:
            return act(("finish", {"summary": "all met", "requirements": [
                {"id": "R1", "verdict": "met", "evidence": ["tests/test_report.py:4"]},
                {"id": "R2", "verdict": "met", "evidence": ["tests/test_report.py:9"]}]})), 900, 200, 0.01
        raise AssertionError("unexpected prompt: " + system[:200])


def test_new_work_runs_parallel_tasks_together_and_the_dependent_task_after(cell, sandboxed, monkeypatch):
    fake = NewWorkModel()
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, fake)
    cid = orchestrator.submit("restore-report.md", SPEC, cell_id="k8s-linux")
    assert wait(cid)["status"] == "await_g1"
    orchestrator.approve_g1(cid)
    ch = wait(cid)
    assert ch["status"] == "await_g2", ch["note"]
    assert [x["depends_on"] for x in ch["plan"]["tasks"]] == [[], [], ["T1", "T2"], []]
    orchestrator.approve_g2(cid)
    ch = wait(cid, timeout=180)
    assert ch["status"] == "await_g3", ch["note"]

    # parallel: T1 and T2 both started before either finished; sequence: T3 started after both finished
    at = {(w, k): ts for w, k, ts in fake.events}
    assert at[("start", "T2")] < at[("end", "T1")] and at[("start", "T1")] < at[("end", "T2")]
    assert at[("start", "T3")] > max(at[("end", "T1")], at[("end", "T2")])
    built = sorted((e["data"] for e in audit.events(cid) if e["kind"] == "build.wave"), key=lambda d: d["wave"])
    assert [(d["wave"], d["of"], d["tasks"]) for d in built] == [(1, 2, ["T1", "T2"]), (2, 2, ["T3"])]
    assert not [e for e in audit.events(cid) if e["kind"] == "plan.cycle"]

    # the whole new feature is on the branch, every file from its own task, and its tests pass
    wt = Path(ch["worktree"])
    assert sorted(workspace.changed_files(wt, ch["plan"]["base_sha"])) == sorted(
        [p for p, _ in FILES.values()] + ["tests/test_report.py"])
    assert orchestrator.latest(cid, "checks", 0)["passed"]
    r = workspace.run_command(wt, cell["test_command"], env=cell.get("env"))
    assert r["code"] == 0 and "passed" in r["output"], r["output"]
    handoffs = {h["data"]["task"] for h in orchestrator.ledger(cid, "handoff")}
    assert handoffs == {"T1", "T2", "T3", "test"}
    runs = db.rows("SELECT task, status FROM runs WHERE change_id=? AND agent='development'", (cid,))
    assert sorted(r["task"] for r in runs) == ["T1", "T2", "T3"] and all(r["status"] == "finished" for r in runs)
    orchestrator.reject(cid, "test cleanup")


def test_a_failing_parallel_task_stops_the_round(cell, sandboxed, monkeypatch):
    fake = NewWorkModel()

    def model(m, system, messages):
        if "Role: Development agent" in system and "YOUR TASK T2:" in messages[0]["content"]:
            raise gateway.GatewayError("model unavailable")
        if "Role: Development agent" in system and "YOUR TASK T1:" in messages[0]["content"]:
            fake.together = threading.Barrier(1)  # T2 never arrives
        return fake(m, system, messages)
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, model)
    cid = orchestrator.submit("restore-report.md", SPEC, cell_id="k8s-linux")
    assert wait(cid)["status"] == "await_g1"
    orchestrator.approve_g1(cid)
    assert wait(cid)["status"] == "await_g2"
    orchestrator.approve_g2(cid)
    ch = wait(cid, timeout=180)
    assert ch["status"] in ("escalated", "failed"), ch["status"]
    assert not any(task == "T3" for _, task, _ in fake.events)  # the dependent task never started
    orchestrator.reject(cid, "test cleanup")
