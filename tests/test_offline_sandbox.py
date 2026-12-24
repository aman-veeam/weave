"""Builders compile and test their own work offline; grounding and traceability see Go code as it really is."""
import subprocess
from pathlib import Path

from weave.cell import agents, intake, orchestrator, workspace
from weave.graph import change_graph


def _repo(tmp_path: Path, files: dict) -> tuple[Path, str]:
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, "utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)
    return tmp_path, workspace.head_sha(tmp_path)


def test_development_may_run_tests_in_the_sandbox(cell):
    from weave.control import policy
    assert "run_tests" in policy.rules()["agents"]["development"]["tools"]
    assert policy.rules()["autonomy"]["run_tests"] == 2


def test_run_tests_with_a_path_uses_the_cell_folder_command(tmp_path, monkeypatch):
    wt, _ = _repo(tmp_path, {"internal/x/x_test.go": "package x\n"})
    seen = {}
    monkeypatch.setattr(workspace, "run_in_cell", lambda cell, wt, cmd, extra=(), cache="": seen.update(
        cmd=cmd, extra=extra, cache=cache) or {"code": 0, "output": "ok"})
    cell = {"id": "go", "test_command": ["go", "test", "./..."],
            "test_path_command": ["go", "test", "-C", "{dir}", "-count=1", "./..."]}
    run = agents.Run({"id": "c1"}, cell, "test", "T1", wt)
    assert agents._execute(run, "run_tests", {"path": "internal/x/x_test.go"}, wt).startswith("exit code 0")
    assert seen == {"cmd": ["go", "test", "-C", "internal/x", "-count=1", "./..."], "extra": [], "cache": "c1"}
    agents._execute(run, "run_tests", {"path": "internal/x"}, wt)
    assert seen["cmd"][3] == "internal/x"
    agents._execute(run, "run_tests", {}, wt)
    assert seen["cmd"] == ["go", "test", "./..."] and seen["extra"] == []


def test_grounding_finds_constants_and_keys_the_graph_does_not_index(tmp_path):
    wt, sha = _repo(tmp_path, {"docs/notes.md": "L1Organization is described here\n",
                               "pkg/levels.go": "package pkg\nconst L1Organization = 1\n",
                               "conf/a.yaml": "restore_priority: 6\n"})
    cell = {"repo": wt}
    assert intake.grep_files(cell, "L1Organization", sha) == ["pkg/levels.go", "docs/notes.md"]  # code first
    assert intake.grep_files(cell, "restore_priority", sha) == ["conf/a.yaml"]
    assert intake.grep_files(cell, "OrganizationRepositorySetting", sha) == []  # truly new: the author is asked


def test_go_tests_in_packages_count_for_traceability(tmp_path):
    wt, _ = _repo(tmp_path, {"connector/org_test.go": "package connector\n// R4: GET error aborts\nfunc TestX(t *testing.T) {}\n"})
    ch = {"id": "c-trace", "cis": {"requirements": [{"id": "R4", "text": "t"}, {"id": "R5", "text": "u"}]},
          "plan": {"tasks": []}}
    rows = {r["id"]: r for r in orchestrator.traceability(ch, ["connector/org_test.go"], wt)}
    assert rows["R4"]["tests"] == ["connector/org_test.go:2"] and "no test" not in rows["R4"]["gap"]
    assert "no test" in rows["R5"]["gap"]


def test_none_observed_is_not_a_constraint_violation():
    for text in ["None observed against the stated constraints", "No violations", "N/A", "nothing"]:
        assert change_graph._NONE.match(text)
    assert not change_graph._NONE.match("No error handling for a failed GET breaks C3")
