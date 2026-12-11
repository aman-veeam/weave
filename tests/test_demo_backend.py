"""WEAVE_BACKEND=demo drives a change through every gate. With WEAVE_TEST_K8S=1 the checks run in Kubernetes pods."""
import pytest

from test_e2e import SPEC, wait
from weave import config, db
from weave.cell import orchestrator
from weave.control import audit, gateway


def test_demo_backend_reaches_g3_through_review_loop(sandboxed, monkeypatch):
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
    assert any(e["data"]["args"].get("path") == "tests/sneaky.py" for e in denied)
    assert ch["spent"] == 0  # the demo model is free
    assert {r["agent"] for r in db.rows("SELECT agent FROM runs WHERE change_id=?", (cid,))} == \
        {"planner", "development", "test", "review", "validator"}
    orchestrator.reject(cid, "demo test: leave the shared demo repo unmerged")


def test_demo_backend_names_a_step_it_cannot_answer():
    with pytest.raises(gateway.GatewayError, match="no scripted answer"):
        gateway.BACKENDS["demo"]("m", "Role: Something new", [{"role": "user", "content": "x"}])
