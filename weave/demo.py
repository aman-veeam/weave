"""Demo setup: copies demo/k8s-restore into WEAVE_HOME as a real git repo and builds its code graph.
clone_cells() clones the cells that have a `url` (the RW-AMER-PROD-TEST repos); WEAVE never pushes to them."""
import os
import shutil
import stat
import sys

from . import config
from .cell import cells, workspace
from .knowledge import codegraph


def init(force: bool = False, if_missing: bool = False):
    src, dst = config.ROOT / "demo" / "k8s-restore", config.REPOS / "k8s-restore"
    if dst.exists():
        if if_missing and not force:  # a pod's start-up step: the repo survives restarts on the data volume
            print(f"Demo repo already at {dst}; leaving it as it is.")
            return
        if not force:
            sys.exit(f"{dst} already exists. Use --force to recreate it (deletes it and its WEAVE worktrees).")
        for wt in config.WORKTREES.glob("*"):
            shutil.rmtree(wt, ignore_errors=True)
        shutil.rmtree(dst, onexc=_writable_and_retry)
    shutil.copytree(src, dst)
    workspace.git(dst, "init", "-q", "-b", "main")
    workspace.git(dst, "add", "-A")
    workspace.git(dst, "-c", "user.name=WEAVE demo", "-c", "user.email=demo@localhost", "commit", "-q", "-m", "Initial import")
    cell = cells.get("k8s-linux")
    st = codegraph.build(cell, force=True)
    r = workspace.run_in_cell(cell, dst, cell["test_command"])
    print(f"Demo repo ready at {dst}\nCode graph: {st['nodes']} nodes, {st['edges']} edges @ {st['sha'][:10]}\n"
          f"Baseline tests: {'pass' if r['code'] == 0 else 'FAIL'}\nSample specs: {config.ROOT / 'demo' / 'specs'}")


NO_PUSH = "no-push://weave-never-pushes"
PYTEST_NO_TESTS = 5


def clone_cells(force: bool = False):
    """Clone every cell with a `url` into WEAVE_HOME, build its code graph and run its baseline tests."""
    wanted = {cid: c for cid, c in cells.all_cells().items() if c.get("url")}
    config.REPOS.mkdir(parents=True, exist_ok=True)
    for cid, cell in wanted.items():
        if cell["repo"].exists() and not force:
            print(f"{cid}: {cell['repo']} already exists (use --force to re-clone)")
            continue
        clone(cell)
        st = codegraph.build(cell, force=True)
        r = workspace.run_in_cell(cell, cell["repo"], cell["test_command"])
        tests = "pass" if r["code"] == 0 else "none yet" if r["code"] == PYTEST_NO_TESTS else "FAIL"
        print(f"{cid}: {cell['repo']} @ {st['sha'][:10]}, code graph {st['nodes']} nodes / {st['edges']} edges, "
              f"baseline tests: {tests}")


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
