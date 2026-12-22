"""The only code that talks to GitHub. When the agents' checks and reviews pass, WEAVE pushes the change's branch and
opens a pull request; the G3 approval and the merge happen on GitHub. Why this module exists: the clones keep a push guard (origin's push URL is `no-push://...`), so
every push names the GitHub URL explicitly, one branch at a time, never forced, never the base branch.
Git runs over the cell's URL (SSH or HTTPS: git's own login). Pull requests go through the GitHub API over HTTPS with
a token (WEAVE_GITHUB_TOKEN, GITHUB_TOKEN, or the file WEAVE_HOME/secrets/github_token); the GitHub CLI is not used.
Commands are argument lists, never a shell. The URL is parsed strictly: only https://github.com/<owner>/<repo> or
git@github.com:<owner>/<repo>."""
import json
import os
import re
import subprocess
import urllib.error
import urllib.request

from .. import config

SLUG = re.compile(r"^(?:https://github\.com/|git@github\.com:)([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?$")
API = "https://api.github.com"
CHANGE_BRANCH = re.compile(r"^weave/[A-Za-z0-9._-]{1,100}$")
BASE_BRANCH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,100}$")
PR_URL = re.compile(r"/pull/(\d+)\s*$")
TIMEOUT = 120


class GitHubError(Exception):
    """Safe-to-show message."""


def repo_slug(url: str) -> str:
    m = SLUG.match(url or "")
    if not m or m.group(2) in (".", ".."):
        raise GitHubError("The cell's url is not a GitHub repository "
                          "(expected https://github.com/<owner>/<repo>.git or git@github.com:<owner>/<repo>.git)")
    return f"{m.group(1)}/{m.group(2)}"


def _run(cmd: list[str], cwd=None, what: str = "command") -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise GitHubError(f"{what} timed out after {TIMEOUT} s")
    if r.returncode:
        tail = (r.stderr.decode("utf-8", "replace").strip() or r.stdout.decode("utf-8", "replace").strip())[-300:]
        raise GitHubError(f"{what} failed: {tail}")
    return r.stdout.decode("utf-8", "replace")


def token_file():
    return config.DATA / "secrets" / "github_token"


def _token() -> str:
    tok = (os.environ.get("WEAVE_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if not tok and token_file().is_file():
        tok = token_file().read_text("utf-8").strip()
    if not tok:
        raise GitHubError(f"No GitHub token: put a token with pull-request access (authorized for the org's SSO) in "
                          f"{token_file()} or set WEAVE_GITHUB_TOKEN")
    return tok


def _api(method: str, path: str, body: dict | None = None):
    """One GitHub API call over HTTPS. path starts with '/'. Returns the decoded JSON. The token never appears in
    an error message."""
    req = urllib.request.Request(API + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {_token()}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "weave"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        try:
            why = json.loads(e.read() or b"{}").get("message", "")
        except ValueError:
            why = ""
        raise GitHubError(f"GitHub API {method} {path.split('?')[0]} failed: HTTP {e.code} {why}"[:300])
    except (urllib.error.URLError, TimeoutError) as e:
        raise GitHubError(f"GitHub API {method} {path.split('?')[0]} failed: {getattr(e, 'reason', e)}"[:300])
    return json.loads(data or b"null")


_REVIEW = "author { login } state submittedAt body"
_PR_QUERY = ("query($owner: String!, $name: String!, $number: Int!) { repository(owner: $owner, name: $name) { "
             "pullRequest(number: $number) { state reviewDecision mergeable headRefOid updatedAt url "
             "mergedBy { login } mergeCommit { oid } "
             f"latestReviews(first: 100) {{ nodes {{ {_REVIEW} }} }} reviews(last: 100) {{ nodes {{ {_REVIEW} }} }} }} }} }}")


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
    owner = slug.split("/")[0]
    found = _api("GET", f"/repos/{slug}/pulls?state=open&head={owner}:{head}&per_page=1") or []
    if found:
        return {"url": found[0]["html_url"], "number": int(found[0]["number"]), "reused": True}
    pr = _api("POST", f"/repos/{slug}/pulls", {"title": title, "head": head, "base": base, "body": body}) or {}
    if not PR_URL.search(pr.get("html_url", "")):
        raise GitHubError("GitHub did not return the pull request URL")
    return {"url": pr["html_url"], "number": int(pr["number"]), "reused": False}


def pr_state(slug: str, number: int) -> dict:
    """The PR as GitHub's GraphQL API describes it: state (OPEN, MERGED, CLOSED), reviewDecision, the reviews
    (latestReviews: one per reviewer), mergedBy, mergeCommit, mergeable, headRefOid, updatedAt and url."""
    owner, name = slug.split("/")
    out = _api("POST", "/graphql", {"query": _PR_QUERY, "variables": {"owner": owner, "name": name, "number": int(number)}}) or {}
    if out.get("errors"):
        raise GitHubError(f"GitHub API: {out['errors'][0].get('message', 'query failed')}"[:300])
    pr = ((out.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not pr:
        raise GitHubError(f"Pull request #{int(number)} not found in {slug}")
    for k in ("latestReviews", "reviews"):
        pr[k] = (pr.get(k) or {}).get("nodes") or []
    pr["reviewDecision"] = pr.get("reviewDecision") or ""
    return pr


def pr_comments(slug: str, number: int) -> list[dict]:
    """The PR's inline review comments (path, line, body, created_at, user)."""
    return _api("GET", f"/repos/{slug}/pulls/{int(number)}/comments?per_page=100") or []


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
