"""Read-only access to a git repository for ingestion: branches, files at a commit, changes between commits.

Everything is read from git objects (`origin/<branch>` refs), never from the working tree, so a local edit or an
uncommitted file can never end up in the index. Every git call uses the same hardening flags as the rest of WEAVE.
"""
import re
import subprocess
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

SHA = re.compile(r"^[0-9a-f]{40}$")
GIT_FLAGS = ["-c", "core.autocrlf=false", "-c", "core.quotepath=off", "-c", "core.fsmonitor=false",
             "-c", "protocol.file.allow=user"]


class GitError(Exception):
    pass


@dataclass(frozen=True)
class Changes:
    """Files to (re)index and files to remove, between two commits. Renames appear as delete + add."""
    upserted: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.upserted and not self.deleted


@dataclass
class GitRepo:
    name: str
    path: Path
    url: str = ""
    patterns: tuple[str, ...] = ("*",)  # remote branches to fetch; ("*",) = all, anything else = only matching ones
    _timeout_s: int = field(default=300, repr=False)
    _transfer_timeout_s: int = field(default=3600, repr=False)  # clone/fetch of a big repo takes longer than a read

    @property
    def fetches_all(self) -> bool:
        return tuple(self.patterns) == ("*",)

    def wants(self, branch: str) -> bool:
        return any(fnmatchcase(branch, p) for p in self.patterns)

    def run(self, *args: str, input_bytes: bytes | None = None, cwd: Path | None = None) -> bytes:
        slow = args[0] in ("clone", "fetch")
        r = subprocess.run(["git", *GIT_FLAGS, *args], cwd=cwd or self.path, input=input_bytes, capture_output=True,
                           timeout=self._transfer_timeout_s if slow else self._timeout_s)
        if r.returncode:
            raise GitError(f"git {' '.join(args[:2])} failed in {self.name}: "
                           f"{r.stderr.decode('utf-8', 'replace').strip()[-400:]}")
        return r.stdout

    # ---- remote ---------------------------------------------------------------------------------------------

    def ensure_cloned(self) -> bool:
        """Clone if the folder is missing. Returns True when a clone happened."""
        if (self.path / ".git").exists():
            return False
        if not self.url:
            raise GitError(f"{self.name}: no clone URL and no local repository at {self.path}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.fetches_all:
            self.run("clone", "--quiet", "--no-checkout", self.url, str(self.path), cwd=self.path.parent)
            return True
        # A full clone would download every branch (thousands in a big repo): start empty, fetch only wanted ones.
        self.run("init", "--quiet", str(self.path), cwd=self.path.parent)
        self.run("remote", "add", "origin", self.url)
        self.fetch()
        return True

    def has_commit(self, sha: str) -> bool:
        """True if this repository holds the commit (false after a force-push dropped it, or a fresh clone)."""
        self._check_sha(sha)
        r = subprocess.run(["git", *GIT_FLAGS, "cat-file", "-e", f"{sha}^{{commit}}"], cwd=self.path, check=False,
                           capture_output=True, timeout=self._timeout_s)
        return r.returncode == 0

    def fetch(self):
        """Update the wanted origin/* branches and drop wanted branches deleted on the remote."""
        if self.fetches_all:
            self.run("fetch", "--quiet", "--prune", "origin", "+refs/heads/*:refs/remotes/origin/*")
            return
        out = self.run("ls-remote", "--heads", "origin")
        remote = [ln.split("\t", 1)[1].removeprefix("refs/heads/") for ln in out.decode("utf-8").splitlines() if "\t" in ln]
        wanted = sorted(b for b in remote if self.wants(b))
        if wanted:  # refspecs on stdin: thousands of branches would overflow a Windows command line
            self.run("fetch", "--quiet", "--stdin", "origin",
                     input_bytes="".join(f"+refs/heads/{b}:refs/remotes/origin/{b}\n" for b in wanted).encode("utf-8"))
        for gone in set(self.branches()) - set(wanted):
            if self.wants(gone):
                self.run("update-ref", "-d", f"refs/remotes/origin/{gone}")

    # ---- reading ----------------------------------------------------------------------------------------------

    def branches(self) -> dict[str, str]:
        """Remote branch name -> commit SHA, from refs/remotes/origin/* (origin/HEAD excluded)."""
        out = self.run("for-each-ref", "--format=%(refname)%00%(objectname)", "refs/remotes/origin/")
        result = {}
        for line in out.decode("utf-8").splitlines():
            ref, sha = line.split("\0")
            name = ref.removeprefix("refs/remotes/origin/")
            if name != "HEAD":
                result[name] = sha
        return result

    def list_files(self, commit: str) -> list[str]:
        """Every file (blob) at the commit. Submodules and symlinks are not files and are left out."""
        self._check_sha(commit)
        out = self.run("ls-tree", "-r", "-z", "--full-tree", commit)
        files = []
        for rec in out.split(b"\0"):
            if not rec:
                continue
            meta, path = rec.split(b"\t", 1)
            mode, kind, _ = meta.split(b" ")
            if kind == b"blob" and mode != b"120000":  # 120000 = symlink
                files.append(path.decode("utf-8"))
        return sorted(files)

    def changes(self, old: str, new: str) -> Changes:
        self._check_sha(old)
        self._check_sha(new)
        out = self.run("diff", "--name-status", "-z", "--no-renames", "--no-ext-diff", old, new)
        parts = out.split(b"\0")
        upserted, deleted = [], []
        for i in range(0, len(parts) - 1, 2):
            status, path = parts[i].decode(), parts[i + 1].decode("utf-8")
            (deleted if status == "D" else upserted).append(path)
        files_at_new = set(self.list_files(new))  # drops symlinks/submodules that diff also reports
        return Changes(tuple(sorted(p for p in upserted if p in files_at_new)), tuple(sorted(deleted)))

    def read_files(self, commit: str, paths: list[str]) -> dict[str, tuple[str, bytes]]:
        """path -> (blob sha, raw bytes) for every path at the commit, with ONE git process."""
        self._check_sha(commit)
        if not paths:
            return {}
        req = "".join(f"{commit}:{p}\n" for p in paths).encode("utf-8")
        out = self.run("cat-file", "--batch", input_bytes=req)
        result, pos = {}, 0
        for p in paths:
            nl = out.index(b"\n", pos)
            header = out[pos:nl].split()
            pos = nl + 1
            if len(header) == 3 and header[1] == b"blob":
                size = int(header[2])
                result[p] = (header[0].decode(), out[pos:pos + size])
                pos += size + 1
        return result

    @staticmethod
    def _check_sha(sha: str):
        if not isinstance(sha, str) or not SHA.match(sha):
            raise GitError(f"not a full commit SHA: {sha!r}")
