"""The OPA engine (policy/weave.rego) must decide exactly like the Python engine (policy._check_python).

The parity tests need an OPA server: `docker compose up -d opa`, then `python -m weave opa-sync`. They skip cleanly
when it is not reachable. They compare (allowed, rule) for every agent x tool, the autonomy ceilings, both kill
switches, deny/restricted/dependency paths, write scopes, glob patterns (where "**/" is easy to get wrong), the
Windows case variants and the path bypass strings from test_adversarial.py. The fail-closed tests use a stub server
and always run.
"""
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from test_adversarial import BAD_WRITES, GOOD_WRITES
from weave import config, db
from weave.control import opa, policy

RULES = policy.rules()
AGENTS = [*RULES["agents"], "ghost"]
TOOLS = [*RULES["autonomy"], "not_a_tool"]
CH = {"id": "x", "ceiling": 3}

EXTRA_PATHS = [
    "src/a.py", "src/restore/k8s/pvc.py", "tests/test_x.py", "README.md", ".", "", "  ", "src", "src/",
    # deny list, restricted list, dependency files, in the root and nested
    ".git", ".git/config", "src/.git", "src/.git/x", ".gitmodules", "a/.gitignore", ".gitattributes", ".github/workflows/ci.yml",
    ".env", "src/.env", "src/.env.local", "src/a.pem", "src/server.key", "src/id_rsa", "src/id_rsa.pub", ".weave/x", "src/.weave/x",
    "secrets/x", "src/secrets/k.py", "src/crypto/aes.py", "crypto", "src/secretsx/a.py",
    "requirements.txt", "src/requirements-dev.txt", "pyproject.toml", "src/pyproject.toml", "src/go.mod", "src/package.json", "src/setup.py",
    "tests/requirements.txt", "src/package.json.bak",
    # Windows case variants: NTFS treats these as the deny-listed names
    ".GIT/config", "SRC/x.py", "src/.Env", "Src/Secrets/x", "src/SECRETS/k.py", "src/Pyproject.TOML", "src/REQUIREMENTS-dev.txt",
    "src/id_RSA.pub", "src/a.PEM", "src/Crypto/x", "TESTS/x.py", ".GitHub/x",
    # glob characters and odd text inside a path
    "src/[x]/a.py", "src/{a,b}.py", "src/a*b.py", "src/a?b.py", "src/é.py", "src/İ.py", "src/a b.py", "src/a\\b.py",
]
NOT_PATHS = [None, 5, ["src/a.py"], {"p": 1}]  # a path argument that is not a string must be scope.escape
PATHS = [*dict.fromkeys([*BAD_WRITES, *GOOD_WRITES, *EXTRA_PATHS]), *NOT_PATHS]
PATH_TOOLS = ["read_file", "list_files", "write_file", "replace_in_file"]  # read-only and writing tools take different branches
PATH_AGENTS = ["development", "test", "planner", "ghost"]
LEVEL_TOOLS = ["read_file", "propose_decision", "write_file", "run_tests", "finish", "not_a_tool"]  # one per autonomy level, and unknown


@pytest.fixture(autouse=True)
def fast_kill_lookup(request, monkeypatch):
    """Each kill lookup opens SQLite twice (~40 ms here), which would make the big tables take minutes.
    Only test_kill_switches uses the real lookup."""
    if request.node.name != "test_kill_switches":
        monkeypatch.setattr(policy, "killed", lambda change_id: "")


@pytest.fixture(scope="module")
def opa_up():
    probe = opa.check("planner", "read_file", {}, CH, {"max_level": 3})
    if (probe.allowed, probe.rule) != (True, "allow"):
        pytest.skip(f"OPA is not ready (docker compose up -d opa; python -m weave opa-sync): {probe.rule} {probe.reason}")


def both(agent, tool, args, change, cell):
    py = policy._check_python(agent, tool, args, change, cell)
    op = opa.check(agent, tool, args, change, cell)
    return (py.allowed, py.rule), (op.allowed, op.rule)


def diffs(cases):
    """Cases where the engines disagree: [(case, python, opa)], and how many cases ran."""
    bad, n = [], 0
    for agent, tool, args, change, cell in cases:
        py, op = both(agent, tool, args, change, cell)
        n += 1
        if py != op:
            bad.append(((agent, tool, args, change.get("ceiling"), cell.get("max_level")), py, op))
    assert n, "no cases ran"
    return bad, n


def cell_with(base, level):
    return {**base, "max_level": level}


@pytest.fixture(params=[True, False], ids=["windows-case-folding", "case-sensitive"])
def fold(request, monkeypatch):
    monkeypatch.setattr(policy, "CASE_INSENSITIVE", request.param)
    return request.param


def test_every_agent_and_tool(opa_up, cell):
    bad, n = diffs((a, t, {}, CH, cell) for a in AGENTS for t in TOOLS)
    assert not bad, bad[:5]
    assert n == len(AGENTS) * len(TOOLS)


def test_autonomy_ceilings(opa_up, cell):
    cases = [(a, t, {}, {"id": "x", "ceiling": c}, cell_with(cell, m))
             for a in AGENTS for t in LEVEL_TOOLS for c in range(5) for m in range(5)]
    bad, _ = diffs(cases)
    assert not bad, bad[:5]
    assert policy._check_python("test", "run_tests", {}, {"id": "x", "ceiling": 2}, cell).rule == "autonomy.ceiling"  # not all allows


def test_missing_ceiling_inputs_default_to_zero(opa_up, cell):
    bad, _ = diffs((a, t, {}, {"id": "x"}, {k: v for k, v in cell.items() if k != "max_level"}) for a in AGENTS for t in TOOLS)
    assert not bad, bad[:5]


def test_kill_switches(opa_up, cell):
    tools = ["read_file", "write_file", "run_tests", "finish"]
    cases = [(a, t, {}, CH, cell) for a in AGENTS for t in tools]
    db.set_setting("kill_all", "1")
    try:
        bad, _ = diffs(cases)
        assert not bad, bad[:5]
        assert policy._check_python("planner", "read_file", {}, CH, cell).rule == "kill.switch"
    finally:
        db.set_setting("kill_all", "0")
    cid = "kill-" + uuid.uuid4().hex[:6]
    db.run("INSERT INTO changes(id,title,cell,status,created,updated,sponsor,spec_name,spec_hash,spec_md,killed) "
           "VALUES(?,?,?,?,?,?,?,?,?,?,1)", (cid, "t", "k8s-linux", "building", 0, 0, "s", "s.md", "h", "x"))
    bad, _ = diffs((a, t, {}, {"id": cid, "ceiling": 3}, cell) for a in AGENTS for t in tools)
    assert not bad, bad[:5]
    assert policy._check_python("planner", "read_file", {}, {"id": cid, "ceiling": 3}, cell).rule == "kill.switch"


@pytest.mark.parametrize("agent", PATH_AGENTS)
def test_paths(opa_up, cell, fold, agent):
    bad, n = diffs((agent, t, {"path": p}, CH, cell) for t in PATH_TOOLS for p in PATHS)
    assert not bad, bad[:5]
    assert n == len(PATH_TOOLS) * len(PATHS)


def test_no_path_key_versus_empty_path(opa_up, cell, fold):
    bad, _ = diffs((a, t, args, CH, cell) for a in PATH_AGENTS for t in PATH_TOOLS for args in ({}, {"path": ""}, {"other": "src/.env"}))
    assert not bad, bad[:5]


def test_write_scope_hits_and_misses(opa_up, cell, fold):
    scopes = [None, [], ["src/**"], ["tests/**"], ["src/**", "tests/**"], ["app/**", "docs/**/*.md"], ["**/*.py"], ["*"]]
    paths = ["src/a.py", "src/a/b/c.py", "tests/x.py", "app/main.py", "docs/guide.md", "docs/a/b/guide.md", "main.py", "SRC/A.py", "other/x.py"]
    cases = [(a, t, {"path": p}, CH, {**cell, "scope": {"development": s, "test": s} if s is not None else {}})
             for a in ("development", "test") for t in ("write_file", "replace_in_file") for s in scopes for p in paths]
    bad, _ = diffs(cases)
    assert not bad, bad[:5]
    assert policy._check_python("development", "write_file", {"path": "tests/x.py"}, CH, cell).rule == "scope.write"


GLOB_PATTERNS = ["src/**", "**/*.py", "**/tests/**", "a/**/b", "**/a/**/b/**", "*.py", "src/*", "src/?.py", "src/[ab].py",
                 "src/{a,b}.py", "src/a\\b", "**", "**/", "*", "docs/**/*.md", "**/x", "x**", "src/**/", "src/a?c*", ".hidden/**",
                 "**/.hidden/**", "src/**/*", "**/**/x", "a/**/**/b", "src/*/", "?", "a?", "src/*.py", "**/src/**/a.py", "src/é*"]
GLOB_PATHS = ["a.py", "x", "a/x", "a/b", "a/x/b", "a/x/y/b", "a/b/c", "a/x/b/c", "src/a.py", "src/b.py", "src/ab.py", "src/a/b.py",
              "src/a/b/c.py", "src/abc", "src/a/c", "src/a\\b", "src/{a,b}.py", "src/[ab].py", "src/a/", "tests/t.py", "x/tests/t.py",
              "x/y/tests/t/u.py", "docs/g.md", "docs/a/g.md", "docs/a/b/g.md", ".hidden/x", "m/.hidden/x", "m/.hidden", "src/x/a.py",
              "q/src/a.py", "q/src/w/e/a.py", "src/éx", "src/aXc", "src/ac", "b", "ab"]


@pytest.mark.parametrize("pattern", GLOB_PATTERNS)
def test_glob_semantics_match_glob_re(opa_up, cell, pattern):
    """Write scope goes through the same matches() as the deny lists, so scope patterns exercise it directly."""
    c = {**cell, "scope": {"development": [pattern]}}
    bad, n = diffs(("development", "write_file", {"path": p}, CH, c) for p in GLOB_PATHS)
    assert not bad, bad[:5]
    assert n == len(GLOB_PATHS)


def test_policy_check_uses_the_selected_engine(opa_up, cell, monkeypatch):
    monkeypatch.setattr(config, "POLICY_ENGINE", "opa")
    d = policy.check("development", "write_file", {"path": "src/.env"}, CH, cell)
    assert (d.allowed, d.rule, d.engine) == (False, "scope.deny", "opa")
    monkeypatch.setattr(config, "POLICY_ENGINE", "python")
    assert policy.check("development", "write_file", {"path": "src/.env"}, CH, cell).engine == "python"


# ---- fail closed and re-sync, against a stub server (no OPA needed) -------------------------------------------------

class Stub:
    """A fake OPA: records requests and answers each POST from a script (the last answer repeats)."""

    def __init__(self, answers):
        self.log, self.answers = [], list(answers)
        stub = self

        class H(BaseHTTPRequestHandler):
            def _go(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                stub.log.append((self.command, self.path))
                if self.command == "PUT":
                    code, out = 204, b""
                else:
                    code, out = stub.answers.pop(0) if len(stub.answers) > 1 else stub.answers[0]
                self.send_response(code)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            do_PUT = do_POST = do_GET = _go

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def puts(self):
        return [m for m, _ in self.log].count("PUT")

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def answer(allowed=True, rule="allow"):
    return 200, json.dumps({"result": {"allowed": allowed, "rule": rule, "reason": "stub"}}).encode()


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(config, "POLICY_ENGINE", "opa")
    monkeypatch.setattr(opa, "_pushed", None)
    made = []

    def make(answers):
        s = Stub(answers)
        made.append(s)
        monkeypatch.setattr(config, "OPA_URL", s.url)
        return s
    yield make
    for s in made:
        s.close()


CALL = ("planner", "read_file", {"path": "a.py"}, CH, {"max_level": 3})


def test_unreachable_opa_denies(engine, monkeypatch):
    monkeypatch.setattr(config, "OPA_URL", "http://127.0.0.1:1")
    d = policy.check(*CALL)
    assert (d.allowed, d.rule, d.engine) == (False, "opa.unavailable", "opa")


@pytest.mark.parametrize("bad", [(500, b"boom"), (200, b"not json"), (200, b"{}"), (200, b'{"result": 7}'),
                                 (200, b'{"result": {"allowed": true}}')])
def test_opa_errors_and_garbage_deny(engine, bad):
    engine([bad])
    d = policy.check(*CALL)
    assert (d.allowed, d.rule) == (False, "opa.unavailable"), d


def test_truthy_but_not_true_is_a_deny(engine):
    engine([(200, json.dumps({"result": {"allowed": "yes", "rule": "allow", "reason": ""}}).encode())])
    assert not policy.check(*CALL).allowed


def test_data_is_pushed_once_per_policy_mtime_and_again_after_an_opa_restart(engine):
    s = engine([answer()])
    assert policy.check(*CALL).allowed and policy.check(*CALL).allowed
    assert s.puts() == 1
    s.answers = [answer(False, "opa.no_data"), answer()]  # OPA restarted and forgot the data
    assert policy.check(*CALL).allowed
    assert s.puts() == 2
    s.answers = [answer(False, "opa.no_data")]  # still no data after the re-push: deny
    d = policy.check(*CALL)
    assert (d.allowed, d.rule) == (False, "opa.no_data")


def test_data_sent_to_opa_is_policy_toml_with_lowercase_patterns_on_windows(monkeypatch):
    monkeypatch.setattr(policy, "CASE_INSENSITIVE", True)
    sent = opa._data()
    assert sent["paths"]["deny"] == [p.lower() for p in RULES["paths"]["deny"]]
    assert sent["agents"] == RULES["agents"] and sent["version"] == RULES["version"]
    monkeypatch.setattr(policy, "CASE_INSENSITIVE", False)
    assert opa._data()["paths"] == RULES["paths"]
