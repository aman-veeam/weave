"""Which repositories the knowledge service indexes, read from rag_sources.toml in the project folder."""
import re
import tomllib
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from .. import config
from .gitsource import GitRepo

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
URL = re.compile(r"^(?:https://[A-Za-z0-9][A-Za-z0-9.-]*/|git@[A-Za-z0-9][A-Za-z0-9.-]*:)[A-Za-z0-9_][A-Za-z0-9._/-]*\.git$")  # HTTPS or SSH


def sources_file() -> Path:
    return config.ROOT / "rag_sources.toml"


@dataclass(frozen=True)
class RepoSource:
    name: str
    url: str
    branches: tuple[str, ...] = ("*",)  # glob patterns over remote branch names

    def __post_init__(self):
        if not NAME.match(self.name):
            raise ValueError(f"repo name {self.name!r} must match {NAME.pattern}")
        if not URL.match(self.url):
            raise ValueError(f"repo url {self.url!r} must be an https://host/... .git or git@host:... .git URL")
        if not self.branches or not all(isinstance(b, str) and b for b in self.branches):
            raise ValueError("branches must be a non-empty list of patterns")

    def wants(self, branch: str) -> bool:
        return any(fnmatchcase(branch, pattern) for pattern in self.branches)

    def git(self, base_dir: Path) -> GitRepo:
        return GitRepo(self.name, base_dir / self.name, self.url, self.branches)


@dataclass(frozen=True)
class Sources:
    checkout_dir: Path
    repos: tuple[RepoSource, ...]

    def get(self, name: str) -> RepoSource:
        for r in self.repos:
            if r.name == name:
                return r
        raise KeyError(f"unknown repo {name!r}; known: {[r.name for r in self.repos]}")


def load_sources(path: Path | None = None) -> Sources:
    path = path or sources_file()
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    group = raw.get("checkout_dir", "repos/knowledge")
    checkout = Path(group) if Path(group).is_absolute() else config.DATA / group
    repos = tuple(RepoSource(r["name"], r["url"], tuple(r.get("branches", ["*"]))) for r in raw.get("repos", []))
    names = [r.name for r in repos]
    if len(names) != len(set(names)):
        raise ValueError(f"duplicate repo names in {path}")
    return Sources(checkout, repos)
