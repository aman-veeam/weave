"""Per-cell sandbox limits: defaults unchanged for small repos, larger limits for Go/Node monorepo cells."""
import subprocess

import pytest

from weave import config
from weave.cell import workspace


def test_defaults_match_the_small_repo_sandbox():
    assert workspace.sandbox_limits({"id": "c"}) == {"memory": "1g", "tmp": "256m", "cpus": "2", "pids": 256,
                                                     "timeout_s": config.CHECK_TIMEOUT_S, "tmp_exec": False}


def test_cell_overrides_every_limit():
    lim = workspace.sandbox_limits({"id": "c", "sandbox_memory": "8g", "sandbox_tmp": "6g", "sandbox_cpus": "4",
                                    "sandbox_pids": 2048, "check_timeout_s": 1800, "sandbox_tmp_exec": True})
    assert lim == {"memory": "8g", "tmp": "6g", "cpus": "4", "pids": 2048, "timeout_s": 1800, "tmp_exec": True}


@pytest.mark.parametrize("key,value", [
    ("sandbox_memory", "8"), ("sandbox_memory", "8gb"), ("sandbox_memory", "-1g"), ("sandbox_tmp", "4g,exec"),
    ("sandbox_cpus", "all"), ("sandbox_cpus", "0"), ("sandbox_pids", 0), ("sandbox_pids", "256"),
    ("sandbox_pids", 99999), ("check_timeout_s", 0), ("check_timeout_s", 7200), ("check_timeout_s", True),
    ("sandbox_tmp_exec", "yes"), ("sandbox_tmp_exec", 1),
])
def test_bad_values_are_refused_with_the_key_name(key, value):
    with pytest.raises(ValueError, match=key):
        workspace.sandbox_limits({"id": "c", key: value})


def test_docker_run_uses_the_cell_limits(tmp_path, monkeypatch):
    seen = {}

    def fake_run(argv, capture_output, timeout):
        seen["argv"], seen["timeout"] = argv, timeout
        return subprocess.CompletedProcess(argv, 0, b"ok", b"")

    monkeypatch.setattr(workspace.subprocess, "run", fake_run)
    cell = {"id": "c", "sandbox_image": "img", "sandbox_memory": "8g", "sandbox_tmp": "6g", "sandbox_cpus": "4",
            "sandbox_pids": 2048, "check_timeout_s": 1800}
    assert workspace._run_docker(cell, tmp_path, ["go", "test", "./..."], ())["code"] == 0
    a = seen["argv"]
    assert a[a.index("--memory") + 1] == "8g" and a[a.index("--cpus") + 1] == "4"
    assert a[a.index("--pids-limit") + 1] == "2048" and "/tmp:rw,size=6g" in a  # noexec unless the cell asks
    assert "--network" in a and a[a.index("--network") + 1] == "none" and "--read-only" in a
    assert seen["timeout"] == 1800


def test_docker_timeout_message_uses_the_cell_timeout(tmp_path, monkeypatch):
    def fake_run(argv, capture_output, timeout):
        if argv[:2] == ["docker", "kill"]:
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(workspace.subprocess, "run", fake_run)
    r = workspace._run_docker({"id": "c", "check_timeout_s": 42}, tmp_path, ["true"], ())
    assert r["code"] == -1 and "42s" in r["output"]


def test_tmp_exec_is_opt_in(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(workspace.subprocess, "run",
                        lambda argv, capture_output, timeout: seen.update(argv=argv) or subprocess.CompletedProcess(argv, 0, b"", b""))
    workspace._run_docker({"id": "c", "sandbox_tmp": "6g", "sandbox_tmp_exec": True}, tmp_path, ["go", "test"], ())
    assert "/tmp:rw,exec,size=6g" in seen["argv"]


def test_an_unfinished_clone_is_not_complete(tmp_path):
    from weave import demo
    repo = tmp_path / "r"
    workspace.git(tmp_path, "init", "-q", "-b", "main", str(repo))
    cell = {"repo": repo, "base_branch": "main"}
    assert not demo._clone_complete(cell)                      # no commit on main, no push guard
    workspace.git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
    workspace.git(repo, "remote", "add", "origin", "https://example.invalid/o/r.git")
    assert not demo._clone_complete(cell)                      # still no push guard
    workspace.git(repo, "remote", "set-url", "--push", "origin", demo.NO_PUSH)
    assert demo._clone_complete(cell)
    assert not demo._clone_complete({"repo": tmp_path / "missing", "base_branch": "main"})


def _record_docker(monkeypatch, volume_exists=True):
    calls = []

    def fake(argv, capture_output, timeout):
        calls.append(argv)
        code = 1 if argv[:3] == ["docker", "volume", "inspect"] and not volume_exists else 0
        return subprocess.CompletedProcess(argv, code, b"", b"")
    monkeypatch.setattr(workspace.subprocess, "run", fake)
    return calls


def test_compile_checks_share_the_cell_go_cache(tmp_path, monkeypatch):
    calls = _record_docker(monkeypatch)
    cell = {"id": "Go_Cell", "sandbox_image": "img", "go_build_cache": True}
    workspace._run_docker(cell, tmp_path, ["go", "vet", "./..."], (), cache="cell")
    chown, run = calls
    assert "chown 10001 /c" in chown and chown[chown.index("--network") + 1] == "none"
    assert "type=volume,src=weave-gocache-go-cell,dst=/gocache" in run and "GOCACHE=/gocache" in run
    assert "--read-only" in run and "--cap-drop" in run


def test_code_runs_get_the_change_own_cache_copied_once_from_the_cell(tmp_path, monkeypatch):
    calls = _record_docker(monkeypatch, volume_exists=False)
    cell = {"id": "go", "sandbox_image": "img", "go_build_cache": True}
    workspace._run_docker(cell, tmp_path, ["go", "test", "./..."], (), cache="261224-abc123")
    inspect, seed, run = calls
    assert inspect[-1] == "weave-gocache-go--261224-abc123"
    assert "type=volume,src=weave-gocache-go,dst=/src,readonly" in seed and "type=volume,src=weave-gocache-go--261224-abc123,dst=/c" in seed
    assert "type=volume,src=weave-gocache-go--261224-abc123,dst=/gocache" in run
    assert not any(a == "type=volume,src=weave-gocache-go,dst=/gocache" for a in run)  # never the shared cache


def test_no_cache_without_the_cell_setting_or_a_cache_key(tmp_path, monkeypatch):
    calls = _record_docker(monkeypatch)
    workspace._run_docker({"id": "py", "sandbox_image": "img"}, tmp_path, ["pytest"], (), cache="cell")
    workspace._run_docker({"id": "go", "sandbox_image": "img", "go_build_cache": True}, tmp_path, ["go", "test"], ())
    assert len(calls) == 2 and not any("gocache" in a for c in calls for a in c)


def test_a_timed_out_check_escalates_instead_of_a_new_round(monkeypatch):
    from weave.graph import change_graph as cg
    ch = {"id": "c1", "cell": "x", "worktree": "/w", "round": 0, "plan": {"base_sha": "b"}}
    cell = {"checks": [["go", "vet", "./..."]], "scope": {"development": ["**"]}}
    status = []
    monkeypatch.setattr(cg, "_load", lambda state: ch)
    monkeypatch.setattr(cg.cells, "get", lambda cid: cell)
    monkeypatch.setattr(cg.workspace, "run_in_cell", lambda c, wt, cmd, cache="": {
        "cmd": "[docker] go vet ./...", "code": -1, "output": "timed out after 1800s (container killed)"})
    monkeypatch.setattr(cg.workspace, "diff", lambda wt, base: "")
    monkeypatch.setattr(cg.workspace, "changed_files", lambda wt, base: ["a.go"])
    monkeypatch.setattr(cg.o, "log", lambda *a: None)
    monkeypatch.setattr(cg.o, "set_status", lambda cid, s, note: status.append((s, note)))
    monkeypatch.setattr(cg.audit, "record", lambda *a, **k: None)
    assert cg.check_node({}).goto == "escalate"
    assert status[0][0] == "escalated" and "not a code failure" in status[0][1]
