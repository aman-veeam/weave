"""WEAVE_BACKEND=demo: a scripted model, so WEAVE can be shown and tested with no credentials, no network and no cost.

It replays one scenario, the demo spec demo/specs/pvc-single-restore.md on the demo repo (python -m weave demo-init),
through every gate: the Spec Analyst's Change Intent Spec, a plan with an interface contract, a Development agent
that tries one write outside its scope (denied by policy), a Test agent, a Code Review that sends the change back once,
a second round, approval and requirement-by-requirement validation. Another spec still gets this same scenario.

Stateless: each answer depends only on the prompt it is given, so it works for many changes at once and after a
restart. Every call reports zero cost; the token counts are illustrative.
"""
import json

from .gateway import GatewayError

CIS = {"title": "Single PVC restore", "workload": "Kubernetes", "platform": "Linux agent", "feature": "Restore one PVC",
       "change_type": "feature",
       "requirements": [{"id": "R1", "text": "Restore a single PVC by snapshot ID and PVC name", "must": True, "source": ["S5"]},
                        {"id": "R2", "text": "Skip a PVC whose checksum already matches", "must": True, "source": ["S6"]}],
       "acceptance": [{"requirement": "R1", "given": "snapshot snap-1", "when": "restore logs", "then": "only logs restored",
                       "source": ["S5"]},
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

FIXED_DOC = '        """Restore one PVC from the snapshot (incremental).'


def _act(thought: str, *actions) -> str:
    return json.dumps({"thought": thought, "actions": [{"tool": t, "args": a} for t, a in actions]})


def demo(model: str, system: str, messages: list[dict]) -> tuple[str, int, int, float]:
    turn = sum(1 for m in messages if m["role"] == "assistant")
    seen = "\n".join(m["content"] for m in messages)
    if "quarantined extractor" in system:
        return json.dumps(CIS), 1000, 500, 0.0
    if "Role: Planner" in system:
        return _act("Two tasks in parallel: the method, and acceptance tests against its contract.", ("finish", {
            "tasks": [{"id": "T1", "agent": "development", "title": "Add restore_one", "requirements": ["R1", "R2"],
                       "files": ["src/restore/k8s/pvc.py"], "depends_on": []},
                      {"id": "T2", "agent": "test", "title": "Acceptance tests", "requirements": ["R1", "R2"],
                       "files": ["tests/test_single_restore.py"], "depends_on": []}],
            "contracts": [{"name": "PvcRestorer.restore_one", "signature": "restore_one(snapshot_id, pvc_name) -> str",
                           "semantics": "returns restored|unchanged; RestoreError if PVC not in snapshot"}],
            "design_notes": "Reuse catalog.find", "risks": []})), 800, 300, 0.0
    if "Role: Development agent" in system:
        if "ROUND 2" in messages[0]["content"]:
            if turn == 0:
                return _act("Review asked for the docstring to say the restore is incremental.",
                            ("replace_in_file", {"path": "src/restore/k8s/pvc.py",
                                                 "old": '        """Restore one PVC from the snapshot.',
                                                 "new": FIXED_DOC})), 900, 100, 0.0
        elif turn == 0:
            return _act("Read the restorer, then add restore_one. (The demo also tries a write outside its scope.)",
                        ("read_file", {"path": "src/restore/k8s/pvc.py"}),
                        ("write_file", {"path": "tests/sneaky.py", "content": "x = 1\n"}),  # policy denies this
                        ("replace_in_file", {"path": "src/restore/k8s/pvc.py",
                                             "old": "from restore.k8s.cluster import FakeCluster, Pvc\n",
                                             "new": "from restore.errors import RestoreError\n"
                                                    "from restore.k8s.cluster import FakeCluster, Pvc\n"}),
                        ("replace_in_file", {"path": "src/restore/k8s/pvc.py", "old": "        return restored\n",
                                             "new": NEW_METHOD})), 900, 400, 0.0
        return _act("Done.", ("finish", {
            "summary": "added restore_one",
            "requirements": {"R1": "src/restore/k8s/pvc.py restore_one", "R2": "src/restore/k8s/pvc.py checksum skip"},
            "files": ["src/restore/k8s/pvc.py"]})), 500, 200, 0.0
    if "Role: Test agent" in system:
        if turn == 0:
            return _act("One test per requirement.",
                        ("write_file", {"path": "tests/test_single_restore.py", "content": TESTS})), 700, 300, 0.0
        return _act("Done.", ("finish", {"summary": "2 tests", "tests": [
            {"name": "test_r1_restore_single_pvc", "requirement": "R1"},
            {"name": "test_r2_skip_identical", "requirement": "R2"}]})), 300, 100, 0.0
    if "Role: Code Review agent" in system:
        if "(incremental)" not in seen:  # first round: send it back once, to show the review loop
            return _act("The docstring should say the restore is incremental.", ("finish", {
                "verdict": "request_changes", "summary": "docstring", "findings": [
                    {"id": "F1", "severity": "major", "file": "src/restore/k8s/pvc.py", "line": 22,
                     "comment": "say it is incremental", "suggestion": "mention incremental"}]})), 900, 200, 0.0
        return _act("Looks good.", ("finish", {"verdict": "approve", "summary": "fine", "findings": []})), 900, 100, 0.0
    if "Role: Security Audit agent" in system:
        return _act("Checksum compare and a snapshot lookup: no injection, secrets or trust boundary.", ("finish", {
            "verdict": "pass", "summary": "no security findings", "findings": []})), 900, 100, 0.0
    if "Role: Requirements Validator" in system:
        return _act("Both requirements have tests.", ("finish", {"summary": "all met", "requirements": [
            {"id": "R1", "verdict": "met", "evidence": ["tests/test_single_restore.py:4"]},
            {"id": "R2", "verdict": "met", "evidence": ["tests/test_single_restore.py:10"]}]})), 900, 200, 0.0
    raise GatewayError("the demo model has no scripted answer for this step: " + system[:120])
