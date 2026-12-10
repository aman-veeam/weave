"""Demo setup: copies demo/k8s-restore into WEAVE_HOME as a real git repo and builds its code graph."""
import shutil
import sys

from . import config
from .cell import cells, workspace
from .knowledge import codegraph


def init(force: bool = False):
    src, dst = config.ROOT / "demo" / "k8s-restore", config.REPOS / "k8s-restore"
    if dst.exists():
        if not force:
            sys.exit(f"{dst} already exists. Use --force to recreate it (deletes it and its WEAVE worktrees).")
        for wt in config.WORKTREES.glob("*"):
            shutil.rmtree(wt, ignore_errors=True)
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    workspace.git(dst, "init", "-q", "-b", "main")
    workspace.git(dst, "add", "-A")
    workspace.git(dst, "-c", "user.name=WEAVE demo", "-c", "user.email=demo@localhost", "commit", "-q", "-m", "Initial import")
    cell = cells.get("k8s-linux")
    st = codegraph.build(cell, force=True)
    r = workspace.run_in_cell(cell, dst, cell["test_command"])
    print(f"Demo repo ready at {dst}\nCode graph: {st['nodes']} nodes, {st['edges']} edges @ {st['sha'][:10]}\n"
          f"Baseline tests: {'pass' if r['code'] == 0 else 'FAIL'}\nSample specs: {config.ROOT / 'demo' / 'specs'}")
