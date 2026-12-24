"""The opt-in live-test lane: runs a human wrote, network only through the allowlist proxy, secrets scrubbed."""
import re
import shutil
import subprocess

import pytest

from conftest import docker_problem
from test_adversarial import client  # noqa: F401 - the shared logged-in console client
from test_graph import _change
from weave import config, db
from weave.cell import cells, orchestrator, workspace
from weave.graph import change_graph as cg

PROBE = '''
import os, socket, urllib.request
def get(url):
    try:
        return str(urllib.request.urlopen(url, timeout=20).status)
    except Exception as ex:
        return type(ex).__name__ + ": " + str(ex)[:80]
print("allowed:", get("https://api.github.com/zen"))
print("other:", get("https://example.com/"))
try:
    socket.create_connection(("1.1.1.1", 443), timeout=5); print("direct: open")
except OSError as ex:
    print("direct: blocked", type(ex).__name__)
print("secret:", os.environ.get("LIVE_TOKEN"))
os.makedirs("out", exist_ok=True)
open("out/rec.jsonl", "w").write("{}\\n")
open("out/other.txt", "w").write("not an output")
'''


def _live_cell(cell, monkeypatch, **extra):
    live = {**cell, "id": "live-probe", "sandbox": "docker", "sandbox_image": "weave-sandbox:py312",
            "live_command": ["python", "probe.py"], "live_hosts": ["api.github.com"], "live_outputs": ["out/*.jsonl"], **extra}
    real = cells.all_cells
    monkeypatch.setattr(cells, "all_cells", lambda: {**real(), "live-probe": live})
    return live


def test_live_runs_are_validated_and_audited(cell, monkeypatch):
    _live_cell(cell, monkeypatch)
    cid = _change(cell, "escalated")
    db.run("UPDATE changes SET cell='live-probe' WHERE id=?", (cid,))
    for runs, why in [("", "at least one"), ("-x; rm -rf /", "Not allowed"), ("\n".join(["-a"] * 6), "At most")]:
        with pytest.raises(orchestrator.GateError, match=why):
            orchestrator.set_live_lane(cid, True, runs)
    orchestrator.set_live_lane(cid, True, "-run-roundtrip organization_repository_setting\n\n-run-incremental x", "record it")
    ch = orchestrator.get(cid)
    assert ch["live_lane"] == 1 and ch["live_runs"] == [["-run-roundtrip", "organization_repository_setting"], ["-run-incremental", "x"]]
    orchestrator.set_live_lane(cid, False)
    assert orchestrator.get(cid)["live_lane"] == 0 and orchestrator.get(cid)["live_runs"] == []


def test_a_cell_without_a_live_command_has_no_lane(cell):
    cid = _change(cell, "escalated")
    with pytest.raises(orchestrator.GateError, match="no live_command"):
        orchestrator.set_live_lane(cid, True, "-x")


def test_the_lane_runs_after_the_commit_and_commits_recordings(cell, monkeypatch, tmp_path):
    _live_cell(cell, monkeypatch)
    cid = _change(cell, "building")
    db.run("UPDATE changes SET cell='live-probe', live_lane=1, live_runs=?, worktree=? WHERE id=?",
           ('[["-a"]]', str(tmp_path), cid))
    seen, commits = [], []
    monkeypatch.setattr(workspace, "run_live", lambda c, wt, args, change_id: seen.append((args, change_id)) or
                        {"cmd": "[live] python probe.py -a", "code": 0, "output": "ok", "files": ["out/rec.jsonl"]})
    monkeypatch.setattr(workspace, "commit", lambda wt, msg: commits.append(msg) or "abc123")
    cg._live(orchestrator.get(cid))
    assert seen == [(["-a"], cid)] and "live-test lane recordings" in commits[0]
    assert orchestrator.latest(cid, "live")["files"] == ["out/rec.jsonl"]
    db.run("UPDATE changes SET live_lane=0 WHERE id=?", (cid,))
    seen.clear()
    cg._live(orchestrator.get(cid))
    assert not seen  # off: nothing runs


def test_live_run_needs_its_secrets(cell, monkeypatch, tmp_path):
    live = _live_cell(cell, monkeypatch)
    r = workspace.run_live(live, tmp_path, ["-a"], "c1")
    assert r["code"] == -1 and "not set up" in r["output"]


@pytest.mark.skipif(bool(docker_problem()), reason="needs Docker")
def test_live_network_reaches_only_the_allowlist(cell, monkeypatch, tmp_path):
    live = _live_cell(cell, monkeypatch)
    sec = workspace.live_secrets(live)
    sec.mkdir(parents=True, exist_ok=True)
    (sec / "env").write_text("LIVE_TOKEN=s3cr3t-value-123\n", "utf-8")
    (tmp_path / "probe.py").write_text(PROBE, "utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)
    if subprocess.run(["docker", "image", "inspect", "weave-sandbox:py312"], capture_output=True).returncode:
        pytest.skip("weave-sandbox:py312 is not built")
    try:
        r = workspace.run_live(live, tmp_path, [], "c-live")
        out = r["output"]
        assert r["code"] == 0, out
        assert "403" in re.search(r"other: (.*)", out).group(1)  # the proxy refuses any other host
        assert "direct: blocked" in out  # no route out except the proxy
        assert "s3cr3t-value-123" not in out and "secret: [redacted]" in out
        assert re.search(r"allowed: (.*)", out).group(1) != "", out
        assert "403" not in re.search(r"allowed: (.*)", out).group(1), out  # the allowlisted host is not refused
        assert r["files"] == ["out/rec.jsonl"] and (tmp_path / "out/rec.jsonl").is_file()
        assert not (tmp_path / "out/other.txt").exists()  # only live_outputs come back
    finally:
        subprocess.run(["docker", "rm", "-f", *[n for n in subprocess.run(
            ["docker", "ps", "-aq", "--filter", "name=weave-live-proxy-live-probe"], capture_output=True, text=True).stdout.split()]],
            capture_output=True)
        subprocess.run(["docker", "network", "rm", "weave-live-live-probe"], capture_output=True)
        shutil.rmtree(sec, ignore_errors=True)


def test_live_card_turns_the_lane_on(cell, client, monkeypatch):  # noqa: F811
    _live_cell(cell, monkeypatch)
    cid = _change(cell, "escalated")
    db.run("UPDATE changes SET cell='live-probe' WHERE id=?", (cid,))
    page = client.get(f"/change/{cid}").text
    assert "Live-test lane" in page and "Not set up yet" in page and 'style="' not in page
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert client.post(f"/change/{cid}/live-lane/on", data={"csrf": csrf, "runs": "-run-roundtrip x"}).status_code == 303
    page = client.get(f"/change/{cid}").text
    assert "Live-test lane is ON" in page and "python probe.py -run-roundtrip x" in page
    assert config.DATA.name  # secrets live under WEAVE_HOME, never in the repo
