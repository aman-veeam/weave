"""WEAVE_BACKEND=demo drives a change through every gate. With WEAVE_TEST_K8S=1 the checks run in Kubernetes pods."""
import pytest

from test_e2e import SPEC, wait
from weave import config, db, demo
from weave.cell import orchestrator
from weave.control import audit, gateway


def test_demo_backend_reaches_g3_through_review_loop(sandboxed, monkeypatch, capsys):
    # The demo script edits the pristine demo repo; other tests merge their changes into the shared one.
    demo.init(force=True)
    capsys.readouterr()
    monkeypatch.setitem(gateway.BACKENDS, config.BACKEND, gateway.BACKENDS["demo"])
    cid = orchestrator.submit("pvc-single-restore.md", SPEC)
    ch = wait(cid)
    assert ch["status"] == "await_g1", ch["note"]
    orchestrator.approve_g1(cid)
    assert wait(cid)["status"] == "await_g2"
    orchestrator.approve_g2(cid)
    ch = wait(cid, timeout=300)
    assert ch["status"] == "await_g3", ch["note"]
    assert ch["round"] == 1  # the demo reviewer sends the change back once

    checks = orchestrator.latest(cid, "checks", 1)
    assert checks["passed"], checks
    if sandboxed == "k8s":
        ran = [r for r in checks["results"] if r["name"].startswith("[")]  # the cell's commands, not the scans
        assert ran and all(r["name"].startswith("[k8s]") for r in ran), checks["results"]
    denied = [e for e in audit.events(cid) if e["kind"] == "policy.deny"]
    assert any(e["data"].get("args", {}).get("path") == "tests/sneaky.py" for e in denied)  # a context deny has no args
    assert ch["spent"] == 0  # the demo model is free
    assert {r["agent"] for r in db.rows("SELECT agent FROM runs WHERE change_id=?", (cid,))} == \
        {"planner", "development", "test", "review", "security", "validator"}
    orchestrator.reject(cid, "demo test: leave the shared demo repo unmerged")


def test_demo_backend_names_a_step_it_cannot_answer():
    with pytest.raises(gateway.GatewayError, match="no scripted answer"):
        gateway.BACKENDS["demo"]("m", "Role: Something new", [{"role": "user", "content": "x"}])


def test_demo_backend_defaults_to_the_classic_runtime():
    """Deep Agents needs tool calling, which the scripted demo model has not: a demo tenant must work as installed."""
    import os
    import subprocess
    import sys
    code = "from weave import config; print(config.AGENT_RUNTIME)"

    def runtime(**env):
        e = {k: v for k, v in os.environ.items() if k not in ("WEAVE_AGENT_RUNTIME", "WEAVE_BACKEND")}
        return subprocess.run([sys.executable, "-c", code], env={**e, **env}, capture_output=True, text=True,
                              check=True).stdout.strip()

    assert runtime(WEAVE_BACKEND="demo") == "classic"
    assert runtime(WEAVE_BACKEND="claude-cli") == "deep"
    assert runtime(WEAVE_BACKEND="demo", WEAVE_AGENT_RUNTIME="deep") == "deep"  # an explicit choice still wins
