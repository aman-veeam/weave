"""Git worktrees and file access for agents. Every path goes through _resolve so nothing escapes the worktree."""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import uuid
from pathlib import Path

from .. import config
from ..control.policy import clean_path, hidden

AGENT_NAME = "WEAVE Agent"
AGENT_EMAIL = "weave-agent@localhost"


class WorkspaceError(Exception):
    pass


def git(cwd, *args, check=True, timeout: int = 120) -> str:
    # quotepath=off: non-ASCII paths come back verbatim, not quoted (quoting defeated the deny filters).
    # fsmonitor=false: a repo config can never make WEAVE's own git calls run a command.
    if not Path(cwd).is_dir():  # otherwise Popen's bare FileNotFoundError surfaces as an "Internal error"
        hint = " Run `python -m weave demo-init` to create it." if Path(cwd).resolve().parent == config.REPOS.resolve() else ""
        raise WorkspaceError(f"repository folder not found: {cwd}.{hint}")
    r = subprocess.run(["git", "-c", "core.autocrlf=false", "-c", "core.quotepath=off", "-c", "core.fsmonitor=false",
                        *args], cwd=cwd, capture_output=True, timeout=timeout)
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


def run_command(wt: Path, cmd: list[str], extra: list[str] = (), env: dict | None = None,
                timeout_s: int = config.CHECK_TIMEOUT_S) -> dict:
    argv = [a.replace("{python}", sys.executable) for a in cmd] + list(extra)
    exe = shutil.which(argv[0]) if argv else None  # resolves .cmd/.exe wrappers (npm, go) on Windows
    if not exe:
        return {"cmd": " ".join(cmd + list(extra)), "code": -1, "output": f"command not found: {argv[0] if argv else ''}"}
    try:
        r = subprocess.run([exe, *argv[1:]], cwd=wt, env=_sandbox_env(env or {}), capture_output=True,
                           timeout=timeout_s)
        out, code = (r.stdout + r.stderr).decode("utf-8", "replace"), r.returncode
    except subprocess.TimeoutExpired:
        out, code = f"timed out after {timeout_s}s", -1
    except OSError as e:
        out, code = f"could not start: {e}", -1
    return {"cmd": " ".join(cmd + list(extra)), "code": code, "output": out[-6000:]}


_SIZE = re.compile(r"^[1-9][0-9]{0,5}[mg]$")
_CPUS = re.compile(r"^[1-9][0-9]?(\.[0-9])?$")


def sandbox_limits(cell: dict) -> dict:
    """Container limits. The defaults suit a small Python repo; a Go or Node monorepo needs more memory, a bigger /tmp
    (build cache) and longer checks, set per cell: sandbox_memory, sandbox_tmp, sandbox_cpus, sandbox_pids,
    check_timeout_s. sandbox_tmp_exec = true mounts /tmp with exec (Docker's tmpfs is noexec): `go test` builds each
    test binary under /tmp and runs it. The code runs either way; this only lets a compiled test binary start."""
    lim = {"memory": str(cell.get("sandbox_memory", "1g")), "tmp": str(cell.get("sandbox_tmp", "256m")),
           "cpus": str(cell.get("sandbox_cpus", "2")), "pids": cell.get("sandbox_pids", 256),
           "timeout_s": cell.get("check_timeout_s", config.CHECK_TIMEOUT_S), "tmp_exec": cell.get("sandbox_tmp_exec", False)}
    cid = cell.get("id", "?")
    if type(lim["tmp_exec"]) is not bool:
        raise ValueError(f"cell {cid}: sandbox_tmp_exec must be true or false, not {lim['tmp_exec']!r}")
    for key in ("memory", "tmp"):
        if not _SIZE.match(lim[key]):
            raise ValueError(f"cell {cid}: sandbox_{key} must look like 512m or 4g, not {lim[key]!r}")
    if not _CPUS.match(lim["cpus"]):
        raise ValueError(f"cell {cid}: sandbox_cpus must be a number like 2 or 1.5, not {lim['cpus']!r}")
    for key, top in (("pids", 4096), ("timeout_s", 3600)):
        if type(lim[key]) is not int or not 1 <= lim[key] <= top:
            raise ValueError(f"cell {cid}: {'sandbox_pids' if key == 'pids' else 'check_timeout_s'} "
                             f"must be a whole number from 1 to {top}, not {lim[key]!r}")
    return lim


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9-]", "-", s.lower())


_cache_lock = threading.Lock()


def go_cache_volume(cell: dict, cache: str) -> str:
    shared = f"weave-gocache-{_slug(cell.get('id', 'cell'))}"
    return shared if cache == "cell" else f"{shared}--{_slug(cache)}"


def _go_cache(cell: dict, image: str, cache: str) -> list[str]:
    """Docker args for a persistent Go build cache (cells with go_build_cache = true). cache="cell": the cell's shared
    cache, only for compile-only checks (go build/vet never run repo code). Any other value is a change id: that
    change's own cache, copied once from the cell's, for runs that execute agent code (tests), so a bad entry an
    agent plants can never reach another change. Empty: no persistent cache (a throwaway one in /tmp)."""
    if not cache or not cell.get("go_build_cache"):
        return []
    shared, vol = go_cache_volume(cell, "cell"), go_cache_volume(cell, cache)
    root = ["docker", "run", "--rm", "--network", "none", "-u", "0", "--entrypoint", "sh"]
    with _cache_lock:  # a new volume belongs to root: hand it to the sandbox user (uid 10001) before first use
        if vol == shared:
            subprocess.run([*root, "--mount", f"type=volume,src={vol},dst=/c", image, "-c", "chown 10001 /c"],
                           capture_output=True, timeout=120)
        elif subprocess.run(["docker", "volume", "inspect", vol], capture_output=True, timeout=60).returncode:
            subprocess.run([*root, "--mount", f"type=volume,src={shared},dst=/src,readonly",
                            "--mount", f"type=volume,src={vol},dst=/c", image, "-c",
                            "cp -a /src/. /c/ 2>/dev/null; chown -R 10001 /c"], capture_output=True, timeout=900)
    return ["--mount", f"type=volume,src={vol},dst=/gocache", "-e", "GOCACHE=/gocache"]


def drop_go_cache(cell: dict, change_id: str):
    """A closed change's own build cache is no longer needed."""
    if cell.get("go_build_cache") and cell.get("sandbox", "docker") == "docker":
        subprocess.run(["docker", "volume", "rm", "-f", go_cache_volume(cell, change_id)], capture_output=True, timeout=60)


# ---- live-test lane: opt-in per change, runs a human wrote, network only through an allowlist proxy -----------------

LIVE_PROXY_IMAGE = "python:3.12-slim"
LIVE_ARG = re.compile(r"[\w./:=@+,-]{1,120}")


def live_secrets(cell: dict) -> Path:
    """Per cell: an 'env' file (KEY=VALUE lines) plus any key files it points to under /secrets."""
    return config.DATA / "secrets" / "live" / cell["id"]


def _env_file(path: Path) -> dict:
    out = {}
    for line in path.read_text("utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _live_network(cell: dict) -> tuple[str, str]:
    """The cell's internal Docker network (no route out) and its egress proxy, the only member that can reach the
    internet, allowing CONNECT to the cell's live_hosts only. Started on first use, reused after."""
    hosts = sorted({h.lower() for h in cell.get("live_hosts", ["api.github.com"]) if re.fullmatch(r"[A-Za-z0-9.-]{1,200}", h)})
    tag = hashlib.sha256(" ".join(hosts).encode()).hexdigest()[:8]
    net, proxy = f"weave-live-{_slug(cell['id'])}", f"weave-live-proxy-{_slug(cell['id'])}-{tag}"
    run = lambda *a, **k: subprocess.run(list(a), capture_output=True, timeout=120, **k)  # noqa: E731
    with _cache_lock:
        if run("docker", "network", "inspect", net).returncode:
            run("docker", "network", "create", "--internal", net, check=True)
        if run("docker", "inspect", "-f", "{{.State.Running}}", proxy).stdout.strip() != b"true":
            run("docker", "rm", "-f", proxy)
            script = config.ROOT / "sandbox" / "live_proxy.py"
            run("docker", "run", "-d", "--name", proxy, "--network", "bridge", "-u", "65534", "--read-only",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--memory", "128m", "--pids-limit", "64",
                "--mount", f"type=bind,src={script},dst=/proxy.py,readonly", LIVE_PROXY_IMAGE, "python", "/proxy.py", *hosts,
                check=True)
            run("docker", "network", "connect", net, proxy, check=True)
    return net, proxy


def run_live(cell: dict, wt: Path, args: list[str], change_id: str) -> dict:
    """One live run of the cell's live_command plus a human's args (the live-test lane). Like a check, it runs on a
    snapshot in a throwaway container with the same limits, but on the cell's internal network, whose only way out is
    the allowlist proxy, with the cell's live secrets (read-only, this container only). Files the run writes that match
    the cell's live_outputs (recorded fixtures) are copied back into the worktree. Secret values are scrubbed from the
    output before anyone, model or human, sees it."""
    base = list(cell.get("live_command") or [])
    label = "[live] " + " ".join(base + args)
    fail = lambda why: {"cmd": label, "code": -1, "output": why, "files": []}  # noqa: E731
    if not base:
        return fail("this cell has no live_command")
    if cell.get("sandbox", "docker") != "docker":
        return fail("the live-test lane runs only with the Docker sandbox")
    if not all(LIVE_ARG.fullmatch(a) for a in args):
        return fail("each live argument must be 1-120 letters, digits or . / : = @ + , - _")
    env_file = live_secrets(cell) / "env"
    if not env_file.is_file():
        return fail(f"live lane not set up for {cell['id']}: create {env_file} with KEY=VALUE lines (key files go next to it)")
    secrets = [v for v in _env_file(env_file).values() if len(v) >= 6]
    try:
        net, proxy = _live_network(cell)
    except (subprocess.SubprocessError, OSError) as ex:
        return fail(f"could not start the live network or proxy: {ex}")
    lim, image = sandbox_limits(cell), cell.get("sandbox_image", "weave-sandbox:py312")
    name, purl = f"weave-live-{uuid.uuid4().hex[:12]}", f"http://{proxy}:3128"
    snap = snapshot(wt)
    try:
        envs = [x for k, v in {**(cell.get("env") or {}), **(cell.get("live_env") or {})}.items() for x in ("-e", f"{k}={v}")]
        docker = ["docker", "run", "--rm", "--name", name, "--network", net, "--read-only",
                  "--tmpfs", f"/tmp:rw,{'exec,' if lim['tmp_exec'] else ''}size={lim['tmp']}", "--cap-drop", "ALL",
                  "--security-opt", "no-new-privileges", "--pids-limit", str(lim["pids"]), "--memory", lim["memory"],
                  "--cpus", lim["cpus"], "-e", "HOME=/tmp", "-e", f"HTTPS_PROXY={purl}", "-e", f"HTTP_PROXY={purl}",
                  "-e", "NO_PROXY=", *envs, *_go_cache(cell, image, change_id), "--env-file", str(env_file),
                  "--mount", f"type=bind,src={live_secrets(cell).resolve()},dst=/secrets,readonly",
                  "--mount", f"type=bind,src={snap.resolve()},dst=/work", "-w", "/work", image, *base, *args]
        timeout = int(cell.get("live_timeout_s", 1800))
        try:
            r = subprocess.run(docker, capture_output=True, timeout=timeout)
            out, code = (r.stdout + r.stderr).decode("utf-8", "replace"), r.returncode
        except subprocess.TimeoutExpired:
            subprocess.run(["docker", "kill", name], capture_output=True, timeout=30)
            out, code = f"timed out after {timeout}s (container killed)", -1
        for v in secrets:
            out = out.replace(v, "[redacted]")
        files = []
        for pattern in cell.get("live_outputs", []):
            if ".." in pattern or pattern.startswith("/"):
                continue
            for f in sorted(snap.glob(pattern)):
                rel = f.relative_to(snap).as_posix()
                if f.is_file() and not f.is_symlink() and not hidden(rel):
                    dst = wt / rel
                    if not dst.is_file() or dst.read_bytes() != f.read_bytes():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(f, dst)
                        files.append(rel)
        return {"cmd": label, "code": code, "output": out[-6000:], "files": files}
    finally:
        shutil.rmtree(snap, ignore_errors=True)


def _run_docker(cell: dict, wt: Path, cmd: list[str], extra, cache: str = "") -> dict:
    """Run agent-written code in a throwaway container: no network, read-only root and worktree, no capabilities,
    unprivileged user, CPU/memory/process limits. Only this change's worktree is visible; WEAVE's database, other
    repos and the user's home are not. Fails closed: no Docker means the check fails, never a local fallback."""
    name = f"weave-{uuid.uuid4().hex[:12]}"
    lim = sandbox_limits(cell)
    argv = [a.replace("{python}", "python") for a in cmd] + list(extra)
    envs = [x for k, v in (cell.get("env") or {}).items() for x in ("-e", f"{k}={v}")]
    image = cell.get("sandbox_image", "weave-sandbox:py312")
    envs += _go_cache(cell, image, cache)
    docker = ["docker", "run", "--rm", "--name", name, "--network", "none", "--read-only",
              "--tmpfs", f"/tmp:rw,{'exec,' if lim['tmp_exec'] else ''}size={lim['tmp']}", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
              "--pids-limit", str(lim["pids"]), "--memory", lim["memory"], "--cpus", lim["cpus"],
              "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "HOME=/tmp", *envs,
              "--mount", f"type=bind,src={wt.resolve()},dst=/work,readonly", "-w", "/work",
              image, *argv]
    label = "[docker] " + " ".join(cmd + list(extra))
    try:
        r = subprocess.run(docker, capture_output=True, timeout=lim["timeout_s"])
    except FileNotFoundError:
        return {"cmd": label, "code": -1, "output": "sandbox unavailable: docker is not installed (checks fail closed)"}
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", name], capture_output=True, timeout=30)
        return {"cmd": label, "code": -1, "output": f"timed out after {lim['timeout_s']}s (container killed)"}
    out = (r.stdout + r.stderr).decode("utf-8", "replace")
    if r.returncode == 125:  # docker itself failed (daemon down, image missing)
        out = "sandbox unavailable (checks fail closed): " + out
    return {"cmd": label, "code": r.returncode, "output": out[-6000:]}


# ---- Kubernetes sandbox: one throwaway pod per check run, in WEAVE's own namespace ---------------------------------

K8S_POD_START_S = 120               # image pull + scheduling; a slow start fails the check closed, never runs locally
K8S_MAX_SNAPSHOT = 256 * 1024 * 1024
K8S_SANDBOX_POLICY = "weave-sandbox-deny-all"  # the tenant chart creates it; without it sandbox pods could reach out
_SA_NAMESPACE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")


def _k8s_namespace() -> str | None:
    """WEAVE_NAMESPACE, else the pod's own namespace, else None (kubectl's current context: local development)."""
    if os.environ.get("WEAVE_NAMESPACE"):
        return os.environ["WEAVE_NAMESPACE"]
    return _SA_NAMESPACE.read_text().strip() if _SA_NAMESPACE.is_file() else None


def _kubectl(args: list[str], stdin: bytes | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    ns = _k8s_namespace()
    return subprocess.run(["kubectl", *(["--namespace", ns] if ns else []), *args], input=stdin, capture_output=True,
                          timeout=timeout)


def _tar(snap: Path) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for f in sorted(p for p in snap.rglob("*") if p.is_file()):
            info = t.gettarinfo(str(f), f.relative_to(snap).as_posix())
            info.uid = info.gid = 10001
            info.uname = info.gname = ""
            info.mode = 0o644
            with open(f, "rb") as fh:
                t.addfile(info, fh)
    return buf.getvalue()


def _k8s_pod(cell: dict, name: str) -> dict:
    deadline = config.CHECK_TIMEOUT_S + K8S_POD_START_S + 60  # Kubernetes kills the pod even if WEAVE dies mid-run
    env = {"PYTHONDONTWRITEBYTECODE": "1", "HOME": "/tmp", **(cell.get("env") or {})}
    spec = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,  # agent code gets no credentials for the Kubernetes API
        "enableServiceLinks": False,            # and no list of the namespace's services in its environment
        "activeDeadlineSeconds": deadline,
        "terminationGracePeriodSeconds": 0,
        "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
                            "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [{
            "name": "sandbox", "image": cell.get("sandbox_image", "weave-sandbox:py312"), "imagePullPolicy": "IfNotPresent",
            "command": ["sleep", str(deadline)], "workingDir": "/work",
            "env": [{"name": str(k), "value": str(v)} for k, v in env.items()],
            "resources": {"requests": {"cpu": "100m", "memory": "256Mi"},
                          "limits": {"cpu": "2", "memory": "1Gi", "ephemeral-storage": "1Gi"}},
            "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                "capabilities": {"drop": ["ALL"]}},
            # One throwaway volume, mounted twice: /stage is where the snapshot is unpacked, /work is the same files
            # read-only, where the command runs (as the Docker sandbox mounts the worktree).
            "volumeMounts": [{"name": "work", "mountPath": "/stage"},
                             {"name": "work", "mountPath": "/work", "readOnly": True},
                             {"name": "tmp", "mountPath": "/tmp"}]}],
        "volumes": [{"name": "work", "emptyDir": {"sizeLimit": "512Mi"}},
                    {"name": "tmp", "emptyDir": {"sizeLimit": "256Mi"}}],
    }
    runtime = cell.get("sandbox_runtime_class") or os.environ.get("WEAVE_SANDBOX_RUNTIME_CLASS")
    if runtime:  # "gvisor" on GKE Sandbox node pools: a user-space kernel between agent code and the node
        spec["runtimeClassName"] = runtime
    labels = {"app.kubernetes.io/name": "weave-sandbox", "app.kubernetes.io/part-of": "weave",
              "weave.io/role": "sandbox", "weave.io/cell": re.sub(r"[^A-Za-z0-9_.-]", "-", cell["id"])[:63]}
    return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "labels": labels}, "spec": spec}


def _run_k8s(cell: dict, snap: Path, cmd: list[str], extra) -> dict:
    """Run agent-written code in a throwaway pod: no network (a deny-all NetworkPolicy must exist, or nothing runs),
    no service-account token, read-only root, unprivileged, no capabilities, CPU/memory/disk limits, a hard deadline.
    The clean snapshot is streamed in; nothing of WEAVE's (database, keys, other changes) is mounted. Fails closed:
    no kubectl, no API access, no policy or a pod that will not start means the check fails, never a local run."""
    label = "[k8s] " + " ".join(cmd + list(extra))

    def unavailable(why: str) -> dict:
        return {"cmd": label, "code": -1, "output": f"sandbox unavailable (checks fail closed): {why}"[-6000:]}

    policy = cell.get("sandbox_network_policy", K8S_SANDBOX_POLICY)
    payload = _tar(snap)
    if len(payload) > K8S_MAX_SNAPSHOT:
        return unavailable(f"snapshot is {len(payload) // 2**20} MiB, over the {K8S_MAX_SNAPSHOT // 2**20} MiB limit")
    name = f"weave-sbx-{uuid.uuid4().hex[:12]}"
    argv = [a.replace("{python}", "python") for a in cmd] + list(extra)
    script = 'tar -x -f - -C /stage && cd /work && exec "$@"'  # unpack, then run on the read-only mount
    created = False
    try:
        r = _kubectl(["get", "networkpolicy", policy, "-o", "name"])
        if r.returncode:
            return unavailable(f"NetworkPolicy {policy} not found, so the sandbox would have network access. "
                               + r.stderr.decode("utf-8", "replace").strip())
        r = _kubectl(["create", "-f", "-"], json.dumps(_k8s_pod(cell, name)).encode())
        if r.returncode:
            return unavailable("could not create the sandbox pod: " + r.stderr.decode("utf-8", "replace").strip())
        created = True
        r = _kubectl(["wait", "--for=condition=Ready", f"pod/{name}", f"--timeout={K8S_POD_START_S}s"],
                     timeout=K8S_POD_START_S + 30)
        if r.returncode:
            st = _kubectl(["get", "pod", name, "-o", "jsonpath={.status.containerStatuses[0].state}"])
            return unavailable(f"sandbox pod did not start: {r.stderr.decode('utf-8', 'replace').strip()} "
                               + st.stdout.decode("utf-8", "replace"))
        r = _kubectl(["exec", "-i", name, "-c", "sandbox", "--", "sh", "-c", script, "sh", *argv], payload,
                     timeout=config.CHECK_TIMEOUT_S)
        return {"cmd": label, "code": r.returncode, "output": (r.stdout + r.stderr).decode("utf-8", "replace")[-6000:]}
    except FileNotFoundError:
        return unavailable("kubectl is not installed")
    except subprocess.TimeoutExpired:
        return {"cmd": label, "code": -1, "output": f"timed out after {config.CHECK_TIMEOUT_S}s (sandbox pod deleted)"}
    finally:
        if created:
            try:
                _kubectl(["delete", "pod", name, "--ignore-not-found", "--wait=false", "--grace-period=0"], timeout=30)
            except (OSError, subprocess.SubprocessError):
                pass  # activeDeadlineSeconds still ends it


def run_in_cell(cell: dict, wt: Path, cmd: list[str], extra=(), cache: str = "") -> dict:
    """Every check and test run goes through here, so the cell's sandbox setting cannot be bypassed. It runs on a
    clean snapshot, never the live worktree. A cell without an explicit sandbox setting gets Docker (fail closed).
    sandbox = "docker" (a throwaway container), "k8s" (a throwaway pod, for WEAVE running in a cluster) or "local".
    cache: see _go_cache ("cell" for compile-only commands, the change id for anything that runs the code)."""
    snap = snapshot(wt)
    try:
        mode = cell.get("sandbox", "docker")
        if mode == "local":
            return run_command(snap, cmd, extra, cell.get("env"), sandbox_limits(cell)["timeout_s"])
        if mode == "k8s":
            return _run_k8s(cell, snap, cmd, extra)
        return _run_docker(cell, snap, cmd, extra, cache)
    finally:
        shutil.rmtree(snap, ignore_errors=True)


def commit(wt: Path, message: str) -> str | None:
    # `add -A` takes the whole repository the folder sits in: a folder inside another checkout (a relative or stale
    # worktree path) would commit that checkout. Only the top of a worktree of its own is committed.
    top = git(wt, "rev-parse", "--show-toplevel").strip()
    if os.path.normcase(str(Path(top).resolve())) != os.path.normcase(str(Path(wt).resolve())):
        raise WorkspaceError(f"{wt} is not the top of its own git worktree (that is {top}): refusing to commit")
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
