"""The two local models the knowledge service uses, pinned to exact Hugging Face commits.

Models are downloaded once (`python -m weave rag-fetch-models`) into C:\\weave-data\\models and loaded from that
folder afterwards, fully offline. Pinning the commit means a changed upload on the Hub cannot change our models.
"""
import os
import re
from dataclasses import dataclass
from pathlib import Path

from .. import config

REPO_ID = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
COMMIT = re.compile(r"^[0-9a-f]{40}$")


def models_dir() -> Path:
    """WEAVE_MODELS overrides the default C:\\weave-data\\models (tests keep WEAVE_HOME in a temp folder)."""
    return Path(os.environ.get("WEAVE_MODELS") or config.DATA / "models")


@dataclass(frozen=True)
class ModelSpec:
    repo_id: str
    revision: str  # full git commit of the model repo on the Hub

    def __post_init__(self):
        if not REPO_ID.match(self.repo_id):
            raise ValueError(f"repo_id must look like 'owner/name', got {self.repo_id!r}")
        if not COMMIT.match(self.revision):
            raise ValueError(f"revision must be a full 40-character commit hash, got {self.revision!r}")

    @property
    def name(self) -> str:
        return self.repo_id.split("/", 1)[1]

    @property
    def model_id(self) -> str:
        """Stored with every index, so vectors from different models are never mixed."""
        return f"{self.repo_id}@{self.revision[:12]}"

    @property
    def local_dir(self) -> Path:
        return models_dir() / f"{self.name}@{self.revision[:12]}"

    def is_downloaded(self) -> bool:
        return (self.local_dir / "config.json").is_file() and any(self.local_dir.glob("*.safetensors"))

    def require(self) -> Path:
        if not self.is_downloaded():
            raise FileNotFoundError(f"model {self.model_id} is not downloaded; run `python -m weave rag-fetch-models`")
        return self.local_dir

    def download(self) -> Path:
        """The only network access in the knowledge service. Needs WEAVE_ALLOW_DOWNLOAD=1 (set by the CLI)."""
        from huggingface_hub import snapshot_download
        snapshot_download(repo_id=self.repo_id, revision=self.revision, local_dir=str(self.local_dir))
        return self.require()


EMBEDDER = ModelSpec("Qwen/Qwen3-Embedding-0.6B", "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3")  # D2
RERANKER = ModelSpec("Qwen/Qwen3-Reranker-0.6B", "e61197ed45024b0ed8a2d74b80b4d909f1255473")   # D4
