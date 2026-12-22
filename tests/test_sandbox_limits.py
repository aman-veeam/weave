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
