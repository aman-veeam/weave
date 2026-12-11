"""The only code that talks to GitHub. When the agents' checks and reviews pass, WEAVE pushes the change's branch and
opens a pull request; the G3 approval and the merge happen on GitHub. Why this module exists: the clones keep a push guard (origin's push URL is `no-push://...`), so
every push names the GitHub URL explicitly, one branch at a time, never forced, never the base branch.
Commands are argument lists, never a shell. The URL is parsed strictly: only https://github.com/<owner>/<repo>."""
import json
import os
import re
import shutil
import subprocess

SLUG = re.compile(r"^https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?$")
CHANGE_BRANCH = re.compile(r"^weave/[A-Za-z0-9._-]{1,100}$")
BASE_BRANCH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,100}$")
PR_URL = re.compile(r"/pull/(\d+)\s*$")
TIMEOUT = 120


class GitHubError(Exception):
    """Safe-to-show message."""


def repo_slug(url: str) -> str:
    m = SLUG.match(url or "")
    if not m or m.group(2) in (".", ".."):
        raise GitHubError("The cell's url is not a GitHub repository (expected https://github.com/<owner>/<repo>.git)")
    return f"{m.group(1)}/{m.group(2)}"


def _run(cmd: list[str], cwd=None, what: str = "command") -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}
    try:
        r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise GitHubError(f"{what} timed out after {TIMEOUT} s")
    if r.returncode:
        tail = (r.stderr.decode("utf-8", "replace").strip() or r.stdout.decode("utf-8", "replace").strip())[-300:]
        raise GitHubError(f"{what} failed: {tail}")
    return r.stdout.decode("utf-8", "replace")


def _gh(*args: str) -> str:
    exe = shutil.which("gh")
    if not exe:
        raise GitHubError("The GitHub CLI (gh) is not installed or not on PATH. Install it and run `gh auth login`")
    return _run([exe, *args], what=f"gh {args[0]} {args[1]}")


def _git(repo, *args: str) -> str:
    return _run(["git", "-c", "core.fsmonitor=false", *args], cwd=repo, what=f"git {args[0]}")


def push_branch(repo, url: str, branch: str):
    """Push `branch` to refs/heads/<branch> at url. A plain refspec: no `+`, so a non-fast-forward is refused."""
    if not CHANGE_BRANCH.match(branch):
        raise GitHubError(f"Refusing to push {branch!r}: only weave/<change-id> branches are pushed")
    _git(repo, "push", "--", url, f"{branch}:refs/heads/{branch}")


def find_or_create_pr(slug: str, base: str, head: str, title: str, body: str) -> dict:
    """The open PR for this head branch, created if there is none. {url, number, reused}."""
    if not BASE_BRANCH.match(base) or not CHANGE_BRANCH.match(head):
        raise GitHubError("Invalid branch name for the pull request")
    found = json.loads(_gh("pr", "list", "--repo", slug, "--head", head, "--state", "open",
                           "--json", "number,url", "--limit", "1") or "[]")
    if found:
        return {"url": found[0]["url"], "number": int(found[0]["number"]), "reused": True}
    url = _gh("pr", "create", "--repo", slug, "--base", base, "--head", head, "--title", title, "--body", body).strip()
    m = PR_URL.search(url)
    if not m:
        raise GitHubError("gh did not return the pull request URL")
    return {"url": url.splitlines()[-1], "number": int(m.group(1)), "reused": False}


def pr_state(slug: str, number: int) -> dict:
    """gh's view of the PR: state (OPEN, MERGED, CLOSED), reviewDecision, the reviews (latestReviews: one per
    reviewer), mergedBy, mergeCommit, mergeable, headRefOid, updatedAt and url."""
    return json.loads(_gh("pr", "view", str(int(number)), "--repo", slug, "--json",
                          "state,reviewDecision,latestReviews,reviews,mergedBy,mergeCommit,mergeable,headRefOid,updatedAt,url"))


def pr_comments(slug: str, number: int) -> list[dict]:
    """The PR's inline review comments (path, line, body, created_at, user)."""
    return json.loads(_gh("api", f"repos/{slug}/pulls/{int(number)}/comments?per_page=100") or "[]")


def fast_forward_base(repo, url: str, base: str) -> bool:
    """Fetch the base branch from GitHub into the clone. The clone's branch is moved only forward, and only when that
    cannot disturb anyone: a checked-out branch needs a clean tree. Returns False when it was left where it was."""
    if not BASE_BRANCH.match(base):
        raise GitHubError("Invalid base branch name")
    _git(repo, "fetch", "--no-tags", "--", url, base)
    new = _git(repo, "rev-parse", "FETCH_HEAD^{commit}").strip()
    old = _git(repo, "rev-parse", f"refs/heads/{base}").strip()
    if old == new:
        return True
    try:
        _git(repo, "merge-base", "--is-ancestor", old, new)
    except GitHubError:
        return False  # the local branch has commits GitHub does not: not ours to rewrite
    if _git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == base:
        if _git(repo, "status", "--porcelain", "--untracked-files=no").strip():
            return False
        _git(repo, "merge", "--ff-only", new)
    else:
        _git(repo, "update-ref", f"refs/heads/{base}", new, old)
    return True
