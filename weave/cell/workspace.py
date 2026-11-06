"""Git worktrees and file access for agents. Every path goes through _resolve so nothing escapes the worktree."""
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from .. import config
from ..control.policy import clean_path, hidden

AGENT_NAME = "WEAVE Agent"
AGENT_EMAIL = "weave-agent@localhost"


class WorkspaceError(Exception):
    pass


def git(cwd, *args, check=True) -> str:
    # quotepath=off: non-ASCII paths come back verbatim, not quoted (quoting defeated the deny filters).
    # fsmonitor=false: a repo config can never make WEAVE's own git calls run a command.
    r = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.quotepath=off", "-c", "core.fsmonitor=false",
                        *args], cwd=cwd, capture_output=True, timeout=120)
    if check and r.returncode:
        raise WorkspaceError(f"git {' '.join(args[:2])} failed: {r.stderr.decode('utf-8', 'replace')[-400:]}")
    return r.stdout.decode("utf-8", "replace")


def show_many(repo, rev: str, paths: list[str]):
    """(path, text) for every path at rev with ONE git process (`cat-file --batch`), not one `git show` per file."""
    if not paths:
        return []
    req = "".join(f"{rev}:{p}\n" for p in paths).encode("utf-8")
    r = subprocess.run(["git", "cat-file", "--batch"], cwd=repo, input=req, capture_output=True, timeout=300)
    if r.returncode:
        raise WorkspaceError("git cat-file failed: " + r.stderr.decode("utf-8", "replace")[-300:])
    out, pos, res = r.stdout, 0, []
    for p in paths:
        nl = out.index(b"\n", pos)
        header = out[pos:nl].split()
        pos = nl + 1
        if len(header) == 3 and header[1] == b"blob":
            size = int(header[2])
            res.append((p, out[pos:pos + size].decode("utf-8", "replace")))
            pos += size + 1
    return res


def head_sha(repo) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def create_worktree(cell: dict, change_id: str) -> tuple[str, Path, str]:
    repo, base = cell["repo"], cell.get("base_branch", "main")
    branch, path = f"weave/{change_id}", config.WORKTREES / change_id
    config.WORKTREES.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        git(repo, "worktree", "add", "-b", branch, str(path), base)
    return branch, path, git(path, "merge-base", base, "HEAD").strip()


def _resolve(wt: Path, rel: str) -> Path:
    p = clean_path(rel)
    if p is None:
        raise WorkspaceError("path must be relative and inside the repository")
    root = wt.resolve()
    cur = root
    for part in p.split("/"):  # refuse symlinks and junctions: the policy checks the lexical path, so it must be the real one
        cur = cur / part
        if cur.is_symlink() or (hasattr(cur, "is_junction") and cur.is_junction()):
            raise WorkspaceError("path goes through a symlink or junction")
    full = (wt / p).resolve()
    if not full.is_relative_to(root):
        raise WorkspaceError("path resolves outside the repository")
    return full


def list_files(wt: Path, prefix: str = "") -> str:
    files = [f for f in git(wt, "ls-files", "-z", "-co", "--exclude-standard").split("\0") if f and not hidden(f)]
    p = (clean_path(prefix) or "") if prefix else ""
    if p and p != ".":
        files = [f for f in files if f == p or f.startswith(p.rstrip("/") + "/")]
    return "\n".join(files[:400]) or "(no files)"


def read_file(wt: Path, path: str, start: int = 1, end: int = 0) -> str:
    f = _resolve(wt, path)
    if not f.is_file():
        return f"(no such file: {path})"
    lines = f.read_text("utf-8", "replace").splitlines()
    start = max(1, int(start or 1))
    end = min(len(lines), int(end) if end else len(lines))
    return "\n".join(f"{i:4}| {lines[i - 1]}" for i in range(start, end + 1)) or "(empty file)"


def search_code(wt: Path, pattern: str) -> str:
    if not pattern or len(pattern) > 200:
        return "(pattern must be 1-200 characters)"
    out = git(wt, "grep", "-z", "-n", "-I", "-F", "--untracked", "-e", pattern, check=False)
    lines = []
    for rec in out.splitlines():  # -z: "path\0line\0text", so ":" or quotes in a path cannot confuse the filter
        parts = rec.split("\0", 2)
        if len(parts) == 3 and not hidden(parts[0]):  # deny/restricted files never show up
            lines.append(f"{parts[0]}:{parts[1]}:{parts[2]}")
    return "\n".join(lines[:80]) + (f"\n... {len(lines) - 80} more" if len(lines) > 80 else "") if lines else "(no matches)"


def write_file(wt: Path, path: str, content: str) -> str:
    f = _resolve(wt, path)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(content, "utf-8", newline="\n")
    return f"wrote {path} ({len(content.splitlines())} lines)"


def replace_in_file(wt: Path, path: str, old: str, new: str) -> str:
    f = _resolve(wt, path)
    if not f.is_file():
        return f"(no such file: {path})"
    text = f.read_text("utf-8")
    n = text.count(old) if old else 0
    if n != 1:
        return f"(old text found {n} times; it must match exactly once. Read the file and copy the exact text)"
    f.write_text(text.replace(old, new), "utf-8", newline="\n")
    return f"edited {path}"


def _sandbox_env(extra: dict) -> dict:
    """Checks and tests run agent-written code: give them no credentials from our environment."""
    keep = ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "TEMP", "TMP", "WINDIR", "COMSPEC", "PATHEXT", "LANG")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    env.update({str(k): str(v) for k, v in extra.items()})
    return env


def run_command(wt: Path, cmd: list[str], extra: list[str] = (), env: dict | None = None) -> dict:
    argv = [a.replace("{python}", sys.executable) for a in cmd] + list(extra)
    exe = shutil.which(argv[0]) if argv else None  # resolves .cmd/.exe wrappers (npm, go) on Windows
    if not exe:
        return {"cmd": " ".join(cmd + list(extra)), "code": -1, "output": f"command not found: {argv[0] if argv else ''}"}
    try:
        r = subprocess.run([exe, *argv[1:]], cwd=wt, env=_sandbox_env(env or {}), capture_output=True,
                           timeout=config.CHECK_TIMEOUT_S)
        out, code = (r.stdout + r.stderr).decode("utf-8", "replace"), r.returncode
    except subprocess.TimeoutExpired:
        out, code = f"timed out after {config.CHECK_TIMEOUT_S}s", -1
    except OSError as e:
        out, code = f"could not start: {e}", -1
    return {"cmd": " ".join(cmd + list(extra)), "code": code, "output": out[-6000:]}


def _run_docker(cell: dict, wt: Path, cmd: list[str], extra) -> dict:
    """Run agent-written code in a throwaway container: no network, read-only root and worktree, no capabilities,
    unprivileged user, CPU/memory/process limits. Only this change's worktree is visible; WEAVE's database, other
    repos and the user's home are not. Fails closed: no Docker means the check fails, never a local fallback."""
    name = f"weave-{uuid.uuid4().hex[:12]}"
    argv = [a.replace("{python}", "python") for a in cmd] + list(extra)
    envs = [x for k, v in (cell.get("env") or {}).items() for x in ("-e", f"{k}={v}")]
    docker = ["docker", "run", "--rm", "--name", name, "--network", "none", "--read-only",
              "--tmpfs", "/tmp:rw,size=256m", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
              "--pids-limit", "256", "--memory", "1g", "--cpus", "2",
              "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp", *envs,
              "--mount", f"type=bind,src={wt.resolve()},dst=/work,readonly", "-w", "/work",
              cell.get("sandbox_image", "weave-sandbox:py312"), *argv]
    label = "[docker] " + " ".join(cmd + list(extra))
    try:
        r = subprocess.run(docker, capture_output=True, timeout=config.CHECK_TIMEOUT_S)
    except FileNotFoundError:
        return {"cmd": label, "code": -1, "output": "sandbox unavailable: docker is not installed (checks fail closed)"}
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", name], capture_output=True, timeout=30)
        return {"cmd": label, "code": -1, "output": f"timed out after {config.CHECK_TIMEOUT_S}s (container killed)"}
    out = (r.stdout + r.stderr).decode("utf-8", "replace")
    if r.returncode == 125:  # docker itself failed (daemon down, image missing)
        out = "sandbox unavailable (checks fail closed): " + out
    return {"cmd": label, "code": r.returncode, "output": out[-6000:]}


def run_in_cell(cell: dict, wt: Path, cmd: list[str], extra=()) -> dict:
    """Every check and test run goes through here, so the cell's sandbox setting cannot be bypassed. It runs on a
    clean snapshot, never the live worktree. A cell without an explicit sandbox setting gets Docker (fail closed)."""
    snap = snapshot(wt)
    try:
        if cell.get("sandbox", "docker") == "local":
            return run_command(snap, cmd, extra, cell.get("env"))
        return _run_docker(cell, snap, cmd, extra)
    finally:
        shutil.rmtree(snap, ignore_errors=True)


def commit(wt: Path, message: str) -> str | None:
    git(wt, "add", "-A")
    if not git(wt, "status", "--porcelain").strip():
        return None
    git(wt, "-c", f"user.name={AGENT_NAME}", "-c", f"user.email={AGENT_EMAIL}", "commit", "-q", "-m", message)
    return head_sha(wt)


def diff(wt: Path, base: str) -> str:
    # --text etc.: a .gitattributes "-diff" or a textconv driver cannot hide an edit from reviewers or the secret scan
    return git(wt, "diff", "--text", "--no-ext-diff", "--no-textconv", f"{base}..HEAD")


def changed_files(wt: Path, base: str) -> list[str]:
    return [l for l in git(wt, "diff", "-z", "--name-only", f"{base}..HEAD").split("\0") if l]


def snapshot(wt: Path) -> Path:
    """What checks and tests run on: a fresh copy of exactly what git would commit (tracked + untracked, never
    ignored), minus deny/restricted paths. Ignored helper files (a conftest hidden by .gitignore) and secrets are
    simply not there, so checks test the reviewed diff and cannot print a secret back to the model."""
    dest = Path(tempfile.mkdtemp(prefix="weave-snap-"))
    for rel in git(wt, "ls-files", "-z", "-co", "--exclude-standard").split("\0"):
        if not rel or hidden(rel):
            continue
        src = wt / rel
        if src.is_symlink() or not src.is_file():
            continue
        d = dest / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, d)
    return dest
