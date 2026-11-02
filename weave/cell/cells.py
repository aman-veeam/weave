"""Cell registry, read from cells.toml (the agent-card catalog for v1)."""
import tomllib
from pathlib import Path

from .. import config


def all_cells() -> dict[str, dict]:
    with open(config.CELLS_FILE, "rb") as f:
        raw = tomllib.load(f).get("cells", {})
    out = {}
    for cid, c in raw.items():
        repo = c["repo"]
        path = config.DATA / repo[len("@data/"):] if repo.startswith("@data/") else Path(repo)
        if not path.is_absolute():
            path = config.CELLS_FILE.parent / path
        out[cid] = {**c, "id": cid, "repo": path.resolve(), "scope": c.get("scope", {})}
    return out


def get(cell_id: str) -> dict:
    cells = all_cells()
    if cell_id not in cells:
        raise KeyError(f"unknown cell {cell_id}")
    return cells[cell_id]


def route(workload: str, platform: str) -> str | None:
    """Pick the cell for a workload/platform guess. None means a human has to choose."""
    w, p = (workload or "").lower(), (platform or "").lower()
    cells = all_cells()
    hits = [cid for cid, c in cells.items() if c["workload"].lower() in w or (w and w in c["workload"].lower())]
    if len(hits) > 1 and p:
        hits = [cid for cid in hits if cells[cid]["platform"].lower() in p or p in cells[cid]["platform"].lower()] or hits
    if len(hits) == 1:
        return hits[0]
    return next(iter(cells)) if len(cells) == 1 else None
