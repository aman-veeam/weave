"""Demo setup: clones every cell's test repo (cells.toml `url`, the RW-AMER-PROD-TEST org) into WEAVE_HOME and
builds its code graph. Push is disabled in each clone: WEAVE merges approved changes locally and never pushes."""
import os
import shutil
import stat
import sys

from . import config
from .cell import cells, workspace
from .knowledge import codegraph

NO_PUSH = "no-push://weave-never-pushes"
PYTEST_NO_TESTS = 5


def init(force: bool = False):
    wanted = {cid: c for cid, c in cells.all_cells().items() if c.get("url")}
    existing = [c["repo"] for c in wanted.values() if c["repo"].exists()]
    if existing and not force:
        sys.exit(f"{', '.join(map(str, existing))} already exist. Use --force to recreate them "
                 "(deletes them and every WEAVE worktree).")
    if existing:
        for wt in config.WORKTREES.glob("*"):
            shutil.rmtree(wt, ignore_errors=True)
    config.REPOS.mkdir(parents=True, exist_ok=True)
    for cid, cell in wanted.items():
        clone(cell)
        st = codegraph.build(cell, force=True)
        r = workspace.run_in_cell(cell, cell["repo"], cell["test_command"])
        tests = "pass" if r["code"] == 0 else "none yet" if r["code"] == PYTEST_NO_TESTS else "FAIL"
        print(f"{cid}: {cell['repo']} @ {st['sha'][:10]}, code graph {st['nodes']} nodes / {st['edges']} edges, "
              f"baseline tests: {tests}")
    print(f"Sample specs: {config.ROOT / 'demo' / 'specs'}")


def clone(cell: dict):
    url, dst = cell["url"], cell["repo"]
    if not url.startswith("https://"):
        raise ValueError(f"cell {cell['id']}: url must be https://, got {url!r}")
    if dst.exists():
        shutil.rmtree(dst, onexc=_writable_and_retry)
    workspace.git(config.REPOS, "clone", "-q", "--single-branch", "--branch", cell.get("base_branch", "main"),
                  "--", url, str(dst))
    workspace.git(dst, "remote", "set-url", "--push", "origin", NO_PUSH)


def _writable_and_retry(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)  # git marks object files read-only; Windows refuses to delete those
    func(path)
