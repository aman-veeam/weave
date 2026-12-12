"""Full change through every gate with a scripted model: no network, no cost, deterministic."""
import json
import time

from weave import config, db
from weave.cell import orchestrator, workspace
from weave.control import audit, bus, gateway

SPEC = (config.ROOT / "demo" / "specs" / "pvc-single-restore.md").read_bytes()

CIS = {"title": "Single PVC restore", "workload": "Kubernetes", "platform": "Linux agent", "feature": "Restore one PVC",
       "change_type": "feature",
       "requirements": [{"id": "R1", "text": "Restore a single PVC by snapshot ID and PVC name", "must": True, "source": ["S5"]},
                        {"id": "R2", "text": "Skip a PVC whose checksum already matches", "must": True, "source": ["S6"]}],
       "acceptance": [{"requirement": "R1", "given": "snapshot snap-1", "when": "restore logs", "then": "only logs restored", "source": ["S5"]},
                      {"requirement": "R2", "given": "identical PVC", "when": "restore", "then": "unchanged", "source": ["S6"]}],
       "constraints": [{"text": "No breaking change to REST v1", "source": ["S10"]}], "out_of_scope": [],
       "entities": ["PvcRestorer", "restore_all", "restore_namespace"], "questions": [], "warnings": []}

NEW_METHOD = '''        return restored

    def restore_one(self, snapshot_id: str, pvc_name: str) -> str:
        """Restore one PVC from the snapshot. Returns "restored" or "unchanged"."""
        snap = self.catalog.find(snapshot_id)
        backup = next((b for b in snap.pvcs if b.name == pvc_name), None)
        if backup is None:
            raise RestoreError(f"PVC {pvc_name} is not in snapshot {snapshot_id}")
        current = self.cluster.get_pvc(snap.namespace, pvc_name)
        if current and current.data_checksum == backup.data_checksum:
            return "unchanged"
        self.cluster.delete_pvc(snap.namespace, pvc_name)
        self.cluster.create_pvc(Pvc(snap.namespace, pvc_name, backup.size_gib, backup.data_checksum))
        return "restored"
'''

TESTS = '''from restore.k8s.cluster import Pvc


def test_r1_restore_single_pvc(restorer, cluster):
    """R1: only the named PVC is restored."""
    assert restorer.restore_one("snap-1", "logs") == "restored"
    assert cluster.get_pvc("billing", "db-data") is None


def test_r2_skip_identical(restorer, cluster):
    """R2: identical checksum is skipped."""
    cluster.create_pvc(Pvc("billing", "logs", 5, "beef01"))
    writes = cluster.writes
    assert restorer.restore_one("snap-1", "logs") == "unchanged"
    assert cluster.writes == writes
'''


def act(*actions):
    return json.dumps({"thought": "scripted", "actions": [{"tool": t, "args": a} for t, a in actions]})


class FakeModel:
    def __init__(self):
        self.reviews = 0
        self.audits = 0
        self.saw_security_feedback = False
        self.calls = []

    def __call__(self, model, system, messages):
        self.calls.append(system[:80])
        turn = sum(1 for m in messages if m["role"] == "assistant")
        if "quarantined extractor" in system:
            return json.dumps(CIS), 1000, 500, 0.01
        if "Role: Planner" in system:
            if turn == 0:  # RAG: look in the design docs first
                return act(("search_designs", {"query": "single PVC restore design"})), 400, 100, 0.01
            return act(("finish", {"tasks": [
                {"id": "T1", "agent": "development", "title": "Add restore_one", "requirements": ["R1", "R2"],
                 "files": ["src/restore/k8s/pvc.py"], "depends_on": []},
                {"id": "T2", "agent": "test", "title": "Acceptance tests", "requirements": ["R1", "R2"],
                 "files": ["tests/test_single_restore.py"], "depends_on": []}],
                "contracts": [{"name": "PvcRestorer.restore_one", "signature": "restore_one(snapshot_id, pvc_name) -> str",
                               "semantics": "returns restored|unchanged; RestoreError if PVC not in snapshot"}],
                "design_notes": "Reuse catalog.find", "risks": []})), 800, 300, 0.01
        if "Role: Development agent" in system:
            if "SECURITY AUDIT FINDINGS" in messages[0]["content"] and "S1 [high] CWE-22" in messages[0]["content"]:
                self.saw_security_feedback = True
            if turn == 0:
                return act(("read_file", {"path": "src/restore/k8s/pvc.py"}),
                           ("write_file", {"path": "tests/sneaky.py", "content": "x = 1\n"}),  # must be denied
                           ("replace_in_file", {"path": "src/restore/k8s/pvc.py",
                                                "old": "from restore.k8s.cluster import FakeCluster, Pvc\n",
                                                "new": "from restore.errors import RestoreError\n"
                                                       "from restore.k8s.cluster import FakeCluster, Pvc\n"}),
                           ("replace_in_file", {"path": "src/restore/k8s/pvc.py", "old": "        return restored\n",
                                                "new": NEW_METHOD})), 900, 400, 0.01
            if "ROUND 2" in messages[0]["content"] and turn == 1:
                return act(("replace_in_file", {"path": "src/restore/k8s/pvc.py",
                                                "old": '        """Restore one PVC from the snapshot.',
                                                "new": '        """Restore one PVC from the snapshot (incremental).'})), 900, 100, 0.01
            return act(("finish", {"summary": "added restore_one",
                                   "requirements": {"R1": "src/restore/k8s/pvc.py restore_one", "R2": "src/restore/k8s/pvc.py checksum skip"},
                                   "files": ["src/restore/k8s/pvc.py"]})), 500, 200, 0.01
        if "Role: Test agent" in system:
            if turn == 0:
                return act(("write_file", {"path": "tests/test_single_restore.py", "content": TESTS})), 700, 300, 0.01
            return act(("finish", {"summary": "2 tests", "tests": [{"name": "test_r1_restore_single_pvc", "requirement": "R1"}]})), 300, 100, 0.01
        if "Role: Code Review agent" in system:
            self.reviews += 1
            if self.reviews == 1:  # first round: force one loop back to Development
                return act(("finish", {"verdict": "request_changes", "summary": "docstring", "findings": [
                    {"id": "F1", "severity": "major", "file": "src/restore/k8s/pvc.py", "line": 22,
                     "comment": "say it is incremental", "suggestion": "mention incremental"}]})), 900, 200, 0.01
            return act(("finish", {"verdict": "approve", "summary": "fine", "findings": []})), 900, 100, 0.01
        if "Role: Security Audit agent" in system:
            self.audits += 1
            if self.audits == 1:  # first round: a high finding blocks too, and must reach Development
                return act(("finish", {"verdict": "block", "summary": "path from input", "findings": [
                    {"id": "S1", "severity": "high", "cwe": "CWE-22", "file": "src/restore/k8s/pvc.py", "line": 30,
                     "comment": "pvc_name reaches a path unchecked", "suggestion": "validate pvc_name"}]})), 900, 200, 0.01
            return act(("finish", {"verdict": "pass", "summary": "ok", "findings": [
                {"id": "S1", "severity": "low", "cwe": "", "file": "src/restore/k8s/pvc.py", "line": 30,
                 "comment": "log the pvc name escaped", "suggestion": ""}]})), 900, 100, 0.01
        if "Role: Requirements Validator" in system:
            return act(("finish", {"summary": "all met", "requirements": [
                {"id": "R1", "verdict": "met", "evidence": ["tests/test_single_restore.py:4"]},
                {"id": "R2", "verdict": "met", "evidence": ["tests/test_single_restore.py:10"]}]})), 900, 200, 0.01
        raise AssertionError("unexpected prompt: " + system[:200])


def wait(cid, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        ch = orchestrator.get(cid)
        if ch["status"] not in orchestrator.RUNNING and not orchestrator.is_active(cid):
            return ch
        time.sleep(0.2)
    raise AssertionError(f"stuck in {orchestrator.get(cid)['status']}")


def test_full_change_through_all_gates(cell, sandboxed, monkeypatch):
    fake = FakeModel()
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, fake)

    cid = orchestrator.submit("pvc-single-restore.md", SPEC)
    ch = wait(cid)
    assert ch["status"] == "await_g1", ch["note"]
    assert ch["risk"] == "high"  # api.py (public REST v1) is in the blast radius
    assert ch["ceiling"] == 2 and "src/restore/api.py" in ch["cis"]["impact"]["files"]

    orchestrator.approve_g1(cid)
    ch = wait(cid)
    assert ch["status"] == "await_g2", ch["note"]
    assert len(ch["cis_hash"]) == 64

    orchestrator.approve_g2(cid)
    ch = wait(cid)
    assert ch["status"] == "await_g3", ch["note"]
    assert ch["round"] == 1 and fake.reviews == 2  # one review loop happened
    assert fake.audits == 2 and fake.saw_security_feedback  # Security Audit ran each round; its high finding came back
    done = sorted((e["data"] for e in audit.events(cid) if e["kind"] == "review.done"), key=lambda d: d["round"])
    assert [d["security_blocking"] for d in done] == [1, 0]
    assert orchestrator.latest(cid, "security", 1)["verdict"] == "pass"
    rag = [e for e in audit.events(cid) if e["kind"] == "rag.retrieve"]
    assert rag and all(e["data"]["hits"] == [] for e in rag)  # no design docs in this cell: retrieval runs, finds nothing

    denied = [e for e in audit.events(cid) if e["kind"] == "policy.deny"]
    assert any(e["data"]["rule"] == "scope.write" and e["data"]["args"]["path"] == "tests/sneaky.py" for e in denied)
    checks = orchestrator.latest(cid, "checks", 1)
    assert checks["passed"] and "tests/sneaky.py" not in checks["files"]
    assert [d["status"] for d in db.rows("SELECT status FROM decisions WHERE change_id=?", (cid,))] == ["committed"]

    orchestrator.approve_g3(cid, "looks good")
    ch = orchestrator.get(cid)
    assert ch["status"] == "merged", ch["note"]
    log = workspace.git(cell["repo"], "log", "-1", "--format=%B")
    assert f"WEAVE-Change: {cid}" in log and "Approved-by:" in log
    r = workspace.run_command(cell["repo"], cell["test_command"], env=cell.get("env"))
    assert r["code"] == 0, r["output"]
    assert ch["spent"] > 0 and audit.verify()[0]

    runs = db.rows("SELECT agent, status, model, tokens FROM runs WHERE change_id=?", (cid,))
    assert {r["agent"] for r in runs} == {"planner", "development", "test", "review", "validator", "security"}
    assert all(r["status"] == "finished" and r["model"] and r["tokens"] > 0 for r in runs)
    topics = {e["topic"] for e in bus.read(0, change_id=cid, limit=1000)}
    assert {"agent.spawn", "tool.call", "policy.deny", "model.call", "decision.committed", "gate.G3"} <= topics
    kg = bus.read(0, topic_prefix="kg.node.changed", limit=1000)
    assert any(e["payload"]["cell"] == f"k8s-linux@{cid}" and "src/restore/k8s/pvc.py" in e["payload"]["files"] for e in kg)
    assert any(e["payload"]["cell"] == "k8s-linux" and any("restore_one" in i for i in e["payload"]["added"]) for e in kg)


def test_kill_switch_stops_a_running_change(cell, monkeypatch):
    def slow(model, system, messages):
        time.sleep(0.5)
        return json.dumps(CIS), 10, 10, 0.0
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, slow)
    cid = orchestrator.submit("spec.txt", b"Restore one PVC by name.")
    orchestrator.kill(cid)
    ch = wait(cid)
    assert ch["status"] == "killed"


def test_broadcast_delivers_kg_changes_to_subscribed_runs(cell):
    from weave.cell import broadcast
    db.run("INSERT INTO runs(id,change_id,cell,agent,task,tier,level,status,started,subscriptions) "
           "VALUES('r-sub','c-x','k8s-linux','test','t','default',2,'running',0,'[\"src/a.py\"]')")
    db.run("INSERT INTO runs(id,change_id,cell,agent,task,tier,level,status,started,subscriptions) "
           "VALUES('r-other','c-x','k8s-linux','review','t','default',1,'running',0,'[\"src/b.py\"]')")
    bus.publish("kg.node.changed", "c-x", "test", cell="k8s-linux@c-x", files=["src/a.py"], added=["py:src/a.py::f"],
                modified=[], removed=[], sha="worktree:abc", source_run="r-writer")
    notes = broadcast.drain("r-sub")
    assert len(notes) == 1 and "src/a.py" in notes[0] and broadcast.drain("r-other") == []
    broadcast.ack("r-sub", "c-x")
    assert db.one("SELECT acked FROM inbox WHERE run_id='r-sub'")["acked"]


def test_decision_conflicts_go_through_the_small_model_judge(cell, monkeypatch):
    from weave.cell import decisions
    verdict = {"conflict": False}
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, lambda m, s, msgs: (json.dumps(verdict), 10, 5, 0.0))
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md) "
           "VALUES('c-j','t','k8s-linux','building',0,0,'me','s','h','m')")
    assert decisions.propose("c-j", "implementation", ["retry"], "development", "use async retry")[0]
    assert decisions.propose("c-j", "implementation", ["retry"], "test", "retry is idempotent")[0]  # judged compatible
    verdict["conflict"] = True
    ok, msg = decisions.propose("c-j", "implementation", ["retry"], "review", "use a lock instead")
    assert not ok and "REJECTED" in msg
    assert db.one("SELECT model FROM traces WHERE change_id='c-j' AND agent='broadcast'")["model"] == config.MODEL_TIERS["small"]


def test_escalation_can_be_approved_and_merged(cell, sandboxed, monkeypatch):
    """At the round limit the change escalates. A human can approve it anyway: a reason is required, the branch is
    merged, and what was overridden is recorded with the decision."""
    import uuid
    from pathlib import Path
    from weave.graph import change_graph
    tag = uuid.uuid4().hex[:6]
    src, test = f"src/restore/esc_{tag}.py", f"tests/test_esc_{tag}.py"

    def model(m, system, messages):
        turn = sum(1 for x in messages if x["role"] == "assistant")
        if "quarantined extractor" in system:
            return json.dumps(CIS), 10, 10, 0.0
        if "Role: Planner" in system:
            return act(("finish", {"tasks": [
                {"id": "T1", "agent": "development", "title": "note", "requirements": ["R1", "R2"], "files": [src], "depends_on": []},
                {"id": "T2", "agent": "test", "title": "probe", "requirements": ["R1", "R2"], "files": [test], "depends_on": []}],
                "contracts": [], "design_notes": "", "risks": []})), 10, 10, 0.0
        if "Role: Development agent" in system:
            if turn == 0:
                return act(("write_file", {"path": src, "content": "VALUE = 1\n"})), 10, 10, 0.0
            return act(("finish", {"summary": "note", "requirements": {"R1": src, "R2": src}, "files": [src]})), 10, 10, 0.0
        if "Role: Test agent" in system:
            if turn == 0:
                return act(("write_file", {"path": test, "content": "def test_r1_r2_probe():\n    assert True\n"})), 10, 10, 0.0
            return act(("finish", {"summary": "probe", "tests": [{"name": "test_r1_r2_probe", "requirement": "R1"}]})), 10, 10, 0.0
        if "Role: Code Review agent" in system:  # never satisfied: forces the round limit
            return act(("finish", {"verdict": "request_changes", "summary": "no", "findings": [
                {"id": "F1", "severity": "major", "file": src, "line": 1, "comment": "name it better", "suggestion": ""}]})), 10, 10, 0.0
        if "Role: Security Audit agent" in system:
            return act(("finish", {"verdict": "pass", "summary": "ok", "findings": []})), 10, 10, 0.0
        if "Role: Requirements Validator" in system:
            return act(("finish", {"summary": "met", "requirements": [{"id": "R1", "verdict": "met", "evidence": [test]},
                                                                       {"id": "R2", "verdict": "met", "evidence": [test]}]})), 10, 10, 0.0
        raise AssertionError("unexpected prompt: " + system[:200])

    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, model)
    monkeypatch.setattr(config, "MAX_REVIEW_ROUNDS", 1)
    cid = orchestrator.submit("spec.txt", b"Restore one PVC by name.", cell_id="k8s-linux")
    assert wait(cid)["status"] == "await_g1"
    orchestrator.approve_g1(cid)
    assert wait(cid)["status"] == "await_g2"
    orchestrator.approve_g2(cid)
    ch = wait(cid)
    assert ch["status"] == "escalated", ch["note"]
    open_items = orchestrator.unresolved(ch)
    assert any("Code Review F1 [major]" in x for x in open_items)

    try:
        orchestrator.approve_escalation(cid, "  ")
        raise AssertionError("an escalation approval without a reason must be refused")
    except orchestrator.GateError as ex:
        assert "Say why" in str(ex)
    orchestrator.approve_escalation(cid, "naming nit, accepted")
    ch = orchestrator.get(cid)
    assert ch["status"] == "merged", ch["note"]
    assert (Path(cell["repo"]) / src).read_text() == "VALUE = 1\n"
    assert "Approved-by:" in workspace.git(cell["repo"], "log", "-1", "--format=%B") and \
        "(ESCALATION)" in workspace.git(cell["repo"], "log", "-1", "--format=%B")
    gate = [e for e in audit.events(cid) if e["kind"] == "gate.ESCALATION"][0]["data"]
    assert gate["verdict"] == "approved" and gate["comment"] == "naming nit, accepted"
    assert any("Code Review F1" in x for x in gate["evidence"]["overridden"])
    assert not change_graph.waiting(cid)  # the thread paused at the escalation was closed
    from weave import flow_pages
    s = flow_pages.state(ch)
    assert s["nodes"]["end"] == "done" and s["nodes"]["gate_g3"] == "skip"
