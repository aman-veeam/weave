import functools
import json
import os
import shutil
import subprocess
import tempfile
import uuid

# Must happen before any weave import: config reads WEAVE_HOME once.
os.environ["WEAVE_HOME"] = tempfile.mkdtemp(prefix="weave-test-")
os.environ["WEAVE_KEYS"] = tempfile.mkdtemp(prefix="weave-test-keys-")
os.environ["WEAVE_RAG"] = "0"  # no real models in WEAVE tests; tests/rag inject their own WeaveKnowledge
# The scripted FakeModel speaks the classic loop's JSON actions; the deep-loop tests switch runtime themselves.
os.environ["WEAVE_AGENT_RUNTIME"] = "classic"

import pytest  # noqa: E402

from weave import demo  # noqa: E402
from weave.cell import cells, workspace  # noqa: E402


MADE: list[str] = []  # changes a test inserted straight into the database (test_graph._change)


@pytest.fixture(autouse=True)
def close_made_changes():
    """A row left in a running status would be picked up by a later test's resume_all and run for real, against
    whatever worktree path the row names. Close every such row when its test ends."""
    yield
    if MADE:
        from weave import db
        for cid in MADE:
            db.run("UPDATE changes SET status='rejected' WHERE id=? AND status IN "
                   "('intake','planning','building','checking','reviewing')", (cid,))
        MADE.clear()


@pytest.fixture(autouse=True)
def plan_gate_lane(request, monkeypatch):
    """The gate-flow tests walk the separate plan approval (G2). policy.toml keeps it for critical risk only, so here
    every class but low keeps it, as before. A test marked policy_lanes sees policy.toml as it is."""
    if request.node.get_closest_marker("policy_lanes"):
        return
    from weave.control import policy
    real = policy.risk_profile
    monkeypatch.setattr(policy, "risk_profile", lambda risk: {**real(risk), "fast_lane": risk == "low" and real(risk).get("fast_lane", False)})


@pytest.fixture(scope="session")
def cell():
    demo.init(force=True)
    return cells.get("k8s-linux")


@functools.cache
def docker_problem() -> str:
    """Why the Docker sandbox cannot run here ("" when it can): no CLI, daemon down, or no permission to reach it."""
    if not shutil.which("docker"):
        return "docker is not installed"
    try:
        r = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        return "docker daemon did not answer"
    return "" if r.returncode == 0 else r.stderr.decode("utf-8", "replace").strip()[:200]


@pytest.fixture
def sandboxed(cell, monkeypatch):
    """Runs a test's checks in a sandbox this machine has: Kubernetes when WEAVE_TEST_K8S=1 (a fresh namespace with the
    deny-all policy), else Docker when its daemon answers, else a local subprocess. For tests about the gate flow,
    whose agent code is scripted; containment itself is tested by the sandbox tests, which skip instead."""
    ns = None
    if os.environ.get("WEAVE_TEST_K8S"):
        ns = "weave-test-" + uuid.uuid4().hex[:6]
        deny = {"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                "metadata": {"name": workspace.K8S_SANDBOX_POLICY},
                "spec": {"podSelector": {"matchLabels": {"weave.io/role": "sandbox"}}, "policyTypes": ["Ingress", "Egress"]}}
        subprocess.run(["kubectl", "create", "namespace", ns], check=True, capture_output=True)
        subprocess.run(["kubectl", "-n", ns, "create", "-f", "-"], input=json.dumps(deny).encode(), check=True,
                       capture_output=True)
        monkeypatch.setenv("WEAVE_NAMESPACE", ns)
        mode = "k8s"
    else:
        mode = "docker" if not docker_problem() else "local"
    real = cells.all_cells
    monkeypatch.setattr(cells, "all_cells", lambda: {k: {**v, "sandbox": mode} for k, v in real().items()})
    yield mode
    if ns:
        subprocess.run(["kubectl", "delete", "namespace", ns, "--wait=false"], capture_output=True)
